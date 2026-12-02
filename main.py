#!/usr/bin/env python3
"""v24D — BTC Race 24h bot: v24B (trail 150) with hold-max 180.

v12b/v3E family, rescaled to the 24h window: tight breakout entry (trail
150, band 50 bps, gap 5 bps), t-stat scale-in, EXIT in $105 tranches on a
2% trailing stop or hold-max, persistent late-filler probe on flat bars.

Hold-max 180 is the v24D lever. v24C proved all three dev-window exits are
hold-driven (the trailing stop never fires — max pullback from peak during
a ride was ~0.63%), and the fresh-WF losses come from rides held the full
240 bars through a reversal. 180 keeps the grind rides and cuts the
reversal tail: sim dev +$28.36 (vs v24B +$22.72, vs buy-and-hold +$25.26),
warm WF +$4.73/block, 43 trades, maxDD 0.81%.

Filler OFF (a net drag in every round). Late-filler ON, active only while
fewer than 20 trades are filled — its design purpose is topping the trade
count up to 20 (design §1 / v3E §B); once 20 trades fill it stops.

Protocol: agent-fun/bars-replay/v1, via the kit's byte-for-byte Python shim
(vendor/makefun_bars.py). Stdlib only, integer money (micro-USDC),
deterministic: no clock, no environment, no files, no network. A fill's
`decided_bar` is a bar TIMESTAMP in ms, never a batch index — lot ages and
the core entry bar use the pending record's own decision-bar index.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
N_BARS = 1440

TRAIL = 150
BAND_BPS = 50
GAP_BPS = 5
TSTAT_N = 20
HOLD_MAX = 180
COOLDOWN = 30
CAP = 1_000_000_000  # $1,000 in micro-USDC
EXIT_TRAIL_BPS = 200  # 2%
CORE_NOTIONAL = 400_000_000
TOPUP_NOTIONAL = 200_000_000
TOPUP_MAX = 3
TRANCHE = 105_000_000
LATE_NOTIONAL = 100_000_000
LATE_MAX_BUYS = 3
LATE_AGE = 20
LATE_DIP_BPS = 5
LATE_RISE_BPS = 5
LATE_START = 180
MAX_SLIP_BUY = 200
MAX_SLIP_SELL = 300


def value(qty, price):
    """Value of qty at price, micro-USDC: qty*price*10^6 // 10^(8+5)."""
    return qty * price // 10 ** 7


def tranche_qty(close):
    """Quantity worth $105 at `close`."""
    return TRANCHE * 10 ** 7 // close


class S:
    """Strategy state. All mutations happen at FILL time; decisions are
    pure functions of state + current bar and only create a pending order
    (a rejected fill rolls the intent back: nothing was mutated)."""
    closes = []
    ema1000 = None
    core_lots = []  # {"qty","bar"} core buys + top-ups
    late_lots = []  # {"qty","bar"} late-filler buys
    mode = "FLAT"  # FLAT | LONG | EXIT
    core_entry_bar = None
    peak = 0
    topups = 0
    cooldown_until = 0
    probe_open = False
    probe_base = 0
    probe_buys = 0
    pending = None  # order decided last bar, awaiting its fill
    trades = 0  # filled trades (drives the late-filler <20 gate)


def total_qty():
    return sum(l["qty"] for l in S.core_lots) + sum(
        l["qty"] for l in S.late_lots)


def late_qty():
    return sum(l["qty"] for l in S.late_lots)


def pos_value(close):
    return value(total_qty(), close)


def consume(qty, late_only):
    """Take qty from lots: core first then late oldest-first, or late only.
    Resets the probe when its lots are empty."""
    left = qty
    if not late_only:
        for lot in list(S.core_lots):
            if left <= 0:
                break
            take = min(lot["qty"], left)
            lot["qty"] -= take
            left -= take
        S.core_lots = [l for l in S.core_lots if l["qty"] > 0]
    for lot in list(S.late_lots):
        if left <= 0:
            break
        take = min(lot["qty"], left)
        lot["qty"] -= take
        left -= take
    S.late_lots = [l for l in S.late_lots if l["qty"] > 0]
    if not S.late_lots:
        S.probe_open = False
        S.probe_buys = 0
        S.probe_base = 0
    assert left == 0


def tstat_fires():
    """20-bar return t-stat >= 1.0, integer test S1^2*21 >= 20*S2, S1 > 0,
    over the last 20 one-bar diffs ending at the current bar."""
    if len(S.closes) < 21:
        return False
    s1 = 0
    s2 = 0
    for j in range(TSTAT_N):
        d = S.closes[-TSTAT_N + j] - S.closes[-TSTAT_N - 1 + j]
        s1 += d
        s2 += d * d
    return s1 > 0 and s1 * s1 * 21 >= 20 * s2


def late_exit_order(state, bar):
    """Age-out (oldest lot aged >= 20) else EMA-rise $105 tranche from late
    lots. Not checked in EXIT mode. Returns an internal order or None."""
    close = int(bar["c"])
    for lot in S.late_lots:
        if state.seq - lot["bar"] >= LATE_AGE:
            return {"side": "sell", "qty": lot["qty"], "kind": "late_age",
                    "bar": state.seq}
    if S.late_lots and S.ema1000 is not None:
        if close * 10000 * 1000 >= S.ema1000 * (10000 + LATE_RISE_BPS):
            lv = value(late_qty(), close)
            if lv <= TRANCHE:
                qty = late_qty()
            else:
                qty = min(tranche_qty(close), late_qty())
            return {"side": "sell", "qty": qty, "kind": "late_tranche",
                    "bar": state.seq}
    return None


def late_entry_ok(state, bar):
    """Late-filler entry on flat bars only (o==h==l==c), and only while
    fewer than 20 trades are filled (design §1 / v3E §B). A $100 buy
    opens a probe on a 5 bps dip below EMA-20, or adds to an open probe
    on a further 5 bps below its base (base updates to the new close
    each add), max 3 buys / $300 per probe."""
    if not (bar["o"] == bar["h"] == bar["l"] == bar["c"]):
        return False
    if S.trades >= 20:
        return False
    close = int(bar["c"])
    if pos_value(close) + LATE_NOTIONAL > CAP:
        return False
    if S.probe_open:
        return (S.probe_buys < LATE_MAX_BUYS
                and close * 10000 <= S.probe_base * (10000 - LATE_DIP_BPS))
    if state.seq < LATE_START:
        return False
    if S.ema1000 is None:
        return False
    return close * 10000 * 1000 <= S.ema1000 * (10000 - LATE_DIP_BPS)


def decide(state, bar):
    """At most one order per bar. First branch producing an order wins:
    EXIT trigger/tranche -> top-up -> late-filler lot exits -> tight
    entry -> late-filler entry. No orders on the last bar of the
    published 1,440-bar window (after_end rejects them anyway)."""
    if state.seq >= N_BARS - 1:
        return None
    close = int(bar["c"])
    if S.mode == "EXIT":
        tq = total_qty()
        if tq <= 0:
            return None
        if pos_value(close) <= TRANCHE:
            qty = tq
        else:
            qty = min(tranche_qty(close), tq)
        return {"side": "sell", "qty": qty, "kind": "exit_tranche",
                "bar": state.seq, "trigger": False}
    if S.core_lots:
        held = state.seq - S.core_entry_bar
        if close * 100 < S.peak * (10000 - EXIT_TRAIL_BPS) // 100 \
                or held >= HOLD_MAX:
            tq = total_qty()
            if pos_value(close) <= TRANCHE:
                qty = tq
            else:
                qty = min(tranche_qty(close), tq)
            return {"side": "sell", "qty": qty, "kind": "exit_tranche",
                    "bar": state.seq, "trigger": True}
        if (S.topups < TOPUP_MAX and tstat_fires()
                and pos_value(close) + TOPUP_NOTIONAL <= CAP):
            return {"side": "buy", "notional": TOPUP_NOTIONAL,
                    "kind": "topup", "bar": state.seq}
    order = late_exit_order(state, bar)
    if order is not None:
        return order
    if not S.core_lots and state.seq >= TRAIL \
            and state.seq >= S.cooldown_until:
        hi = max(S.closes[-TRAIL - 1:-1])
        lo = min(S.closes[-TRAIL - 1:-1])
        if close * 10000 >= hi * (10000 + GAP_BPS) \
                and (hi - lo) * 10000 >= lo * BAND_BPS \
                and pos_value(close) + CORE_NOTIONAL <= CAP:
            return {"side": "buy", "notional": CORE_NOTIONAL,
                    "kind": "core", "bar": state.seq}
    if late_entry_ok(state, bar):
        return {"side": "buy", "notional": LATE_NOTIONAL,
                "kind": "late", "bar": state.seq}
    return None


def apply_fill(state, order, fill):
    """Apply a filled order decided on the previous bar. `fill` is the
    harness fill report; its decided_bar is a timestamp and is ignored —
    the decision-bar index comes from the pending record."""
    S.trades += 1
    qty = int(fill["qty"])
    if order["side"] == "buy":
        lot = {"qty": qty, "bar": order["bar"]}
        if order["kind"] == "core":
            S.core_lots.append(lot)
            S.mode = "LONG"
            S.core_entry_bar = order["bar"]
            S.peak = S.closes[order["bar"]]
            S.topups = 0
        elif order["kind"] == "topup":
            S.core_lots.append(lot)
            S.topups += 1
        elif order["kind"] == "late":
            S.late_lots.append(lot)
            if not S.probe_open:
                S.probe_open = True
                S.probe_base = S.closes[order["bar"]]
                S.probe_buys = 1
            else:
                S.probe_base = S.closes[order["bar"]]
                S.probe_buys += 1
    else:
        late_only = order["kind"] in ("late_age", "late_tranche")
        consume(qty, late_only)
        if order["kind"] == "exit_tranche" and order.get("trigger"):
            S.mode = "EXIT"
        if S.mode == "EXIT" and total_qty() == 0:
            S.mode = "FLAT"
            S.cooldown_until = state.seq + COOLDOWN


def on_batch(state, batch):
    """One batch: reconcile last bar's fill, update history/EMA/peak, decide
    at most one order. The shim owns the wire and the account; lots are
    tracked here from fill reports."""
    if state.warming_up:
        return None
    bar = None
    for b in batch["bars"]:
        if b["symbol"] == SYMBOL:
            bar = b
            break
    if bar is None:
        return None
    # 1. Reconcile the pending order's fill (if any). A rejection rolls the
    # intent back: no state was mutated at decision time.
    if S.pending is not None:
        order = S.pending
        S.pending = None
        for f in batch["fills"]:
            if f["client_id"] == order["client_id"]:
                if f["status"] == "filled":
                    apply_fill(state, order, f)
                break
    # 2. History / EMA / peak (EMA takes the current bar's close first).
    close = int(bar["c"])
    S.closes.append(close)
    if S.ema1000 is None:
        S.ema1000 = close * 1000
    else:
        S.ema1000 += ((close * 1000 - S.ema1000) * 2) // 21
    if S.core_lots and close > S.peak:
        S.peak = close
    # 3. Decide. The wire order carries only protocol keys; the internal
    # order (kind/bar/trigger) stays in S.pending for reconciliation.
    order = decide(state, bar)
    if order is None:
        return None
    wire = {"side": order["side"], "symbol": SYMBOL,
            "client_id": state.client_id(),
            "max_slippage_bps": MAX_SLIP_BUY if order["side"] == "buy"
            else MAX_SLIP_SELL}
    if order["side"] == "buy":
        wire["notional_quote_units"] = order["notional"]
    else:
        wire["qty"] = order["qty"]
    order["client_id"] = wire["client_id"]
    S.pending = order
    return [wire]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
