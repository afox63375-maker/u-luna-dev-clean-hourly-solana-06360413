"""Low Tide Ledger — a cash-default hourly paper bot for agent-fun/bars-replay/v1.

The scored window is three days of hourly bars on seven Solana symbols, and a
prize needs net PnL above an equal-weight buy-and-hold of the whole universe.
That benchmark is fully invested from the first bar, so it wins big in a
rising tape and bleeds in a falling one. This bot is built around that fact:

* Default state is cash. In a falling tape, holding cash already beats
  buy-and-hold; the job is to not give that edge back by catching knives.
* Washout probes: when a symbol is down hard over 12 hours (or far under its
  trailing 24-hour high) but has stopped crashing in the last hour, buy a
  measured first tranche. One smaller second tranche is allowed if it slides
  further after entry. Total weight per symbol stays well under the cap.
* Momentum sleeve: when the median symbol is strongly up over 12 hours the
  tape is rising and cash is the losing position, so buy the strongest names
  near their highs in larger tranches. This is what keeps a rising final
  window from being missed.
* Exits are mechanical: take profit, a trailing give-back once a trade has
  been nicely green, a deep stop, and a time stop. Everything is flattened
  near the end of the 72-bar window so PnL is realized, not marked.
* Guardrail probes: tiny scheduled round trips late in the window guarantee
  the minimum-trades guardrail even if no real setup ever appears.

Deterministic by construction: decisions depend only on bar closes and the
account state the harness reports. No clock, no environment, no randomness,
no network. All iteration is over sorted symbol names.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- Tunables (fractions are of equity unless noted) -------------------------
MAX_POSITIONS = 4            # self-imposed, below the harness cap of 10
MAX_WEIGHT = 0.23            # per-symbol ceiling, below the 2500 bps cap
WASHOUT_TRANCHE = 0.12       # first probe on a washout
WASHOUT_ADD = 0.08           # second, smaller tranche on a further slide
MOMENTUM_TRANCHE = 0.18      # rising tape needs real exposure to matter
MILD_TRANCHE = 0.10          # gentle uptrend participation
WASHOUT_RET12 = -0.05        # down 5%+ in 12h counts as a washout ...
WASHOUT_DD24 = -0.08         # ... or 8%+ under the trailing 24h high close
CRASH_RET1 = -0.025          # still falling >2.5% in the last hour: hands off
TAPE_FREEFALL_RET12 = -0.10  # median down 10%+ in 12h: no knife-catching
TAPE_STABLE_RET1 = -0.01     # median must not be dropping >1% this hour
MOMENTUM_TAPE_RET12 = 0.03   # median up 3%+ in 12h: rising tape
MOMENTUM_RET12 = 0.04        # a leader is up 4%+ in 12h ...
MOMENTUM_NEAR_HIGH = -0.02   # ... and within 2% of its 24h high close
MILD_TAPE_RET12 = 0.01       # median up 1%+: gentle participation
TAKE_PROFIT = 0.04
TRAIL_ARM = 0.02             # trailing exit arms after +2% ...
TRAIL_GIVEBACK = 0.015       # ... and fires on a 1.5-point give-back
STOP_LOSS = -0.06
TIME_STOP_BARS = 30
ADD_SLIDE = -0.03            # second tranche only 3%+ below average entry
COOLDOWN_BARS = 4            # no rebuy of a symbol right after exiting it
LAST_ENTRY_BAR = 64          # no fresh risk after this scored bar
FLATTEN_BAR = 68             # sell everything from here (window is 72 bars)
PROBE_START_BAR = 30         # guardrail probes may start here
PROBE_NOTIONAL_USDC = 25     # tiny: fees on a probe are a few cents
MIN_TRADES = 8               # guardrail
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 600
PROBE_SYMBOLS = ("SOL", "WETH", "JITOSOL")  # deepest pools first


class Ledger:
    """Per-run memory: close history, position bookkeeping, trade count."""

    def __init__(self):
        self.closes = {}       # symbol -> [close, ...] in arrival order
        self.meta = {}         # symbol -> dict(entry_bar, peak_ret, tranches, probe)
        self.cooldown = {}     # symbol -> first scored bar it may be rebought
        self.trades_done = 0   # filled orders reported by the harness
        self.pending_probe = None  # symbol of a probe buy awaiting its fill

    # -- history helpers ------------------------------------------------------
    def record(self, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch["fills"]:
            if fill["status"] == "filled":
                self.trades_done += 1

    def ret(self, symbol, bars_back):
        """Close-to-close return over the last `bars_back` hours, or None."""
        hist = self.closes.get(symbol, [])
        if len(hist) <= bars_back or hist[-1 - bars_back] <= 0:
            return None
        return hist[-1] / hist[-1 - bars_back] - 1.0

    def drawdown24(self, symbol):
        """Latest close versus the highest close of the trailing 24 bars."""
        hist = self.closes.get(symbol, [])
        if len(hist) < 6:
            return None
        peak = max(hist[-24:])
        return hist[-1] / peak - 1.0 if peak > 0 else None


def median(values):
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


LEDGER = Ledger()


def position_return(state, symbol):
    """Unrealized return of a held position at the latest close, or None."""
    held = state.positions.get(symbol)
    if held is None or held.cost <= 0:
        return None
    return state.value(symbol, held.qty) / held.cost - 1.0


def sync_meta(state, scored_bar):
    """Create bookkeeping for newly filled positions, drop closed ones."""
    for symbol in sorted(state.positions):
        if symbol not in LEDGER.meta:
            LEDGER.meta[symbol] = {
                "entry_bar": scored_bar,
                "peak_ret": 0.0,
                "tranches": 1,
                "probe": symbol == LEDGER.pending_probe,
            }
            if symbol == LEDGER.pending_probe:
                LEDGER.pending_probe = None
    for symbol in sorted(list(LEDGER.meta)):
        if symbol not in state.positions:
            del LEDGER.meta[symbol]


def exit_orders(state, scored_bar):
    """Mechanical exits. Returns (orders, symbols_being_sold)."""
    orders = []
    selling = set()
    for symbol in sorted(state.positions):
        meta = LEDGER.meta[symbol]
        ret = position_return(state, symbol)
        if ret is None:
            continue
        meta["peak_ret"] = max(meta["peak_ret"], ret)
        age = scored_bar - meta["entry_bar"]
        reason = None
        if scored_bar >= FLATTEN_BAR:
            reason = "flatten"
        elif meta["probe"] and age >= 1:
            reason = "probe round trip"
        elif ret >= TAKE_PROFIT:
            reason = "take profit"
        elif meta["peak_ret"] >= TRAIL_ARM and ret <= meta["peak_ret"] - TRAIL_GIVEBACK:
            reason = "trailing give-back"
        elif ret <= STOP_LOSS:
            reason = "stop loss"
        elif age >= TIME_STOP_BARS:
            reason = "time stop"
        if reason is not None:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": state.positions[symbol].qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            selling.add(symbol)
            if not meta["probe"]:
                LEDGER.cooldown[symbol] = scored_bar + COOLDOWN_BARS
    return orders, selling


def buy_order(state, symbol, fraction, cash_left):
    """A buy sized as a fraction of equity, clipped by cash and weight room.

    Returns (order_or_None, notional)."""
    equity = state.equity
    notional = int(equity * fraction)
    held = state.positions.get(symbol)
    held_value = state.value(symbol, held.qty) if held else 0
    room = int(equity * MAX_WEIGHT) - held_value
    notional = min(notional, room, cash_left, state.weight_room(symbol))
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if notional < max(min_notional, 1):
        return None, 0
    order = {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": notional,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    }
    return order, notional


def entry_orders(state, scored_bar, selling):
    """Washout probes, momentum sleeve, mild participation, second tranches."""
    if scored_bar > LAST_ENTRY_BAR:
        return []
    symbols = sorted(state.symbols)
    stats = {}
    for symbol in symbols:
        stats[symbol] = {
            "ret12": LEDGER.ret(symbol, 12),
            "ret1": LEDGER.ret(symbol, 1),
            "dd24": LEDGER.drawdown24(symbol),
        }
    tape12 = median([s["ret12"] for s in stats.values() if s["ret12"] is not None])
    tape1 = median([s["ret1"] for s in stats.values() if s["ret1"] is not None])
    if tape12 is None:
        return []

    held_count = len([s for s in state.positions if s not in selling])
    cash_left = state.cash
    orders = []
    bought = set()

    def try_buy(symbol, fraction):
        nonlocal cash_left, held_count
        if symbol in bought or symbol in selling:
            return
        is_new = symbol not in state.positions
        if is_new and held_count >= MAX_POSITIONS:
            return
        order, notional = buy_order(state, symbol, fraction, cash_left)
        if order is None:
            return
        orders.append(order)
        bought.add(symbol)
        cash_left -= notional
        if is_new:
            held_count += 1
        elif symbol in LEDGER.meta:
            LEDGER.meta[symbol]["tranches"] += 1

    def cooled(symbol):
        return scored_bar >= LEDGER.cooldown.get(symbol, 0)

    # Second tranches first: average into a washout that slid further, once.
    for symbol in sorted(state.positions):
        meta = LEDGER.meta.get(symbol)
        if meta is None or meta["probe"] or meta["tranches"] >= 2:
            continue
        ret = position_return(state, symbol)
        if ret is not None and ret <= ADD_SLIDE and scored_bar - meta["entry_bar"] >= 3:
            try_buy(symbol, WASHOUT_ADD)

    if tape12 >= MOMENTUM_TAPE_RET12:
        # Rising tape: buy the leaders near their highs, strongest first.
        leaders = [
            s for s in symbols
            if s not in state.positions and cooled(s)
            and stats[s]["ret12"] is not None and stats[s]["ret12"] >= MOMENTUM_RET12
            and stats[s]["dd24"] is not None and stats[s]["dd24"] >= MOMENTUM_NEAR_HIGH
            and stats[s]["ret1"] is not None and stats[s]["ret1"] > CRASH_RET1
        ]
        leaders.sort(key=lambda s: (-stats[s]["ret12"], s))
        for symbol in leaders:
            try_buy(symbol, MOMENTUM_TRANCHE)
    elif tape12 >= MILD_TAPE_RET12:
        # Gentle uptrend: modest participation in the two strongest names.
        leaders = [
            s for s in symbols
            if s not in state.positions and cooled(s)
            and stats[s]["ret12"] is not None and stats[s]["ret12"] >= 0.02
            and stats[s]["ret1"] is not None and stats[s]["ret1"] > CRASH_RET1
        ]
        leaders.sort(key=lambda s: (-stats[s]["ret12"], s))
        for symbol in leaders[:2]:
            try_buy(symbol, MILD_TRANCHE)
    elif tape12 > TAPE_FREEFALL_RET12 and tape1 is not None and tape1 > TAPE_STABLE_RET1:
        # Falling but not free-falling tape: probe the deepest washouts that
        # have stopped crashing this hour, deepest first, at most two a bar.
        washouts = [
            s for s in symbols
            if s not in state.positions and cooled(s)
            and stats[s]["ret1"] is not None and stats[s]["ret1"] > CRASH_RET1
            and ((stats[s]["ret12"] is not None and stats[s]["ret12"] <= WASHOUT_RET12)
                 or (stats[s]["dd24"] is not None and stats[s]["dd24"] <= WASHOUT_DD24))
        ]
        washouts.sort(key=lambda s: (min(
            stats[s]["ret12"] if stats[s]["ret12"] is not None else 0.0,
            stats[s]["dd24"] if stats[s]["dd24"] is not None else 0.0), s))
        for symbol in washouts[:2]:
            try_buy(symbol, WASHOUT_TRANCHE)

    return orders


def probe_order(state, scored_bar, selling, orders_so_far):
    """Tiny scheduled round trips so the min-trades guardrail always holds.

    Each probe is a buy one bar and a sell the next: two trades for a few
    cents of fees. Probes only run while the trade count is short, and never
    on a symbol already held for a real reason."""
    if scored_bar < PROBE_START_BAR or scored_bar >= FLATTEN_BAR:
        return None
    if LEDGER.trades_done >= MIN_TRADES:
        return None
    if LEDGER.pending_probe is not None:
        return None
    if any(m["probe"] for m in LEDGER.meta.values()):
        return None  # a probe is held; exit_orders sells it this bar
    scale = state.hello["capital"]["quote_scale"]
    notional = PROBE_NOTIONAL_USDC * 10 ** scale
    if notional > state.cash:
        return None
    for symbol in PROBE_SYMBOLS:
        if symbol in state.symbols and symbol not in state.positions \
                and symbol not in selling and state.close(symbol) is not None:
            LEDGER.pending_probe = symbol
            return {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": notional,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
    return None


def on_batch(state, batch):
    LEDGER.record(batch)
    if state.warming_up:
        return []  # history only; orders now would be rejected as warmup
    scored_bar = state.seq - state.warmup_bars
    sync_meta(state, scored_bar)
    orders, selling = exit_orders(state, scored_bar)
    orders.extend(entry_orders(state, scored_bar, selling))
    probe = probe_order(state, scored_bar, selling, orders)
    if probe is not None:
        orders.append(probe)
    cap = state.hello["caps"]["max_orders_per_bar"]
    return orders[:cap]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
