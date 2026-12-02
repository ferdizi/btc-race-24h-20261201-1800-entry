"""BTC Race 24h bot v24G — replica of the server-confirmed v24D winner, then
trail/band levers. Written fresh from V24A-DESIGN.md + the v24B/v24C/v24D
BUILD-LOG interpretations (no old main.py/sim.py read).

Strategy (v24D, hold-max 180): tight LONG breakout (trail 150, band 50 bps,
gap 5 bps, core buy $400) + $200 top-ups on a 20-bar t-stat (max 3/ride) +
EXIT mode (close < peak x (1-2%) or held >= hold-max) selling $105 tranches
same-bar, then $105/bar, remainder <= $105 sold whole + late-filler on flat
bars (dip 5 bps under EMA-20, $100 buys, max 3/probe, age-out 20 bars,
$105 tranche exits) gated to <20 filled trades. One order per bar.
Integer money (micro-USDC), stdlib only, deterministic, no clock/network.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- v24D parameters (replica base) ---
TRAIL = 120
BAND_BPS = 50
GAP_BPS = 5
HOLD_MAX = 180
COOLDOWN = 30
CAP = 1_000_000_000
CORE_NOTIONAL = 400_000_000
TOPUP_NOTIONAL = 200_000_000
TOPUP_MAX = 3
EXIT_PCT_BPS = 200  # 2% trailing
TRANCHE = 105_000_000
LATE_NOTIONAL = 100_000_000
LATE_MAX_BUYS = 3
LATE_START = 180
LATE_AGE = 20
MAX_SLIP_BUY = 200
MAX_SLIP_SELL = 300
LAST_SEQ = 1439

# --- replica-search switches (resolved by the replica gate; documented) ---
TRANCHE_MODE = "split"  # "split": $105 worth of qty; "whole": whole lots
HELD_BASE = "decision"  # held counts from the core decision bar
COOLDOWN_BASE = "fill"  # cooldown counts from the EXIT-end (fill) bar
TIGHT_LATE = "allow"  # tight entry allowed while late lots are open

S = {}


def reset():
    S.clear()
    S.update(
        {
            "closes": [],
            "ema1000": None,
            "core_lots": [],  # [qty, decision_bar, kind] oldest first
            "late_lots": [],  # [qty, decision_bar] oldest first
            "core_entry_bar": None,
            "peak": None,
            "exit_mode": False,
            "cooldown_until": 0,
            "topups": 0,
            "probe_base": None,
            "probe_buys": 0,
            "filled_trades": 0,
            "pending": None,  # one outstanding intent
            "sent": 0,
        }
    )


reset()


def value(qty, price):
    return qty * price // 10**7


def total_qty():
    return sum(lot[0] for lot in S["core_lots"]) + sum(lot[0] for lot in S["late_lots"])


def pos_value(close):
    return value(total_qty(), close)


def reduce_lots(lots, qty):
    """Remove qty from lots oldest-first, splitting the last lot if needed."""
    left = qty
    out = []
    for lot in lots:
        if left <= 0:
            out.append(lot)
            continue
        take = lot[0] if lot[0] <= left else left
        left -= take
        if lot[0] - take > 0:
            out.append([lot[0] - take, lot[1], lot[2]] if len(lot) > 2 else [lot[0] - take, lot[1]])
    return out


def tranche_qty(lots, close):
    """Qty for one $105 tranche from lots (oldest first). Sells everything
    when the lots' total value is <= $105."""
    tot_qty = sum(lot[0] for lot in lots)
    if value(tot_qty, close) <= TRANCHE:
        return tot_qty
    if TRANCHE_MODE == "split":
        return TRANCHE * 10**7 // close
    cum = 0
    qty = 0
    for lot in lots:
        cum += value(lot[0], close)
        qty += lot[0]
        if cum >= TRANCHE:
            break
    return qty


def _apply_sell(kind, qty, seq, dec_seq):
    if kind == "exit":
        core_total = sum(lot[0] for lot in S["core_lots"])
        from_core = qty if qty <= core_total else core_total
        S["core_lots"] = reduce_lots(S["core_lots"], from_core)
        S["late_lots"] = reduce_lots(S["late_lots"], qty - from_core)
    else:  # late-ageout / late-tranche: late lots only
        S["late_lots"] = reduce_lots(S["late_lots"], qty)
    if total_qty() == 0:
        S["exit_mode"] = False
        if COOLDOWN_BASE == "fill":
            S["cooldown_until"] = seq + COOLDOWN
        else:
            S["cooldown_until"] = dec_seq + COOLDOWN
    if not S["late_lots"]:
        S["probe_base"] = None
        S["probe_buys"] = 0


def tstat_ok(seq):
    closes = S["closes"]
    if seq < 20:
        return False
    s1 = 0
    s2 = 0
    for i in range(seq - 19, seq + 1):
        d = closes[i] - closes[i - 1]
        s1 += d
        s2 += d * d
    return s1 > 0 and s1 * s1 * 21 >= 20 * s2


def decide_buy(notional, kind, seq, close):
    S["pending"] = {"kind": kind, "dec_seq": seq, "dec_close": close}
    S["sent"] += 1
    return [
        {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIP_BUY,
        }
    ]


def decide_sell(qty, kind, seq, close):
    S["pending"] = {"kind": kind, "dec_seq": seq, "dec_close": close, "qty": qty}
    S["sent"] += 1
    return [
        {"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": MAX_SLIP_SELL}
    ]


def on_batch(state, batch):
    seq = state.seq
    bar = state.latest.get(SYMBOL)
    if bar is None:
        return []
    close = int(bar["c"])
    o = int(bar["o"])
    h = int(bar["h"])
    l = int(bar["l"])
    flat = o == h == l == close

    # 1. Fold in the previous bar's fills (one order outstanding at most).
    for fill in batch.get("fills", []):
        if fill.get("symbol") != SYMBOL:
            continue
        if str(fill.get("client_id", "")).startswith("_"):
            continue
        if fill.get("status") == "filled":
            intent = S["pending"]
            S["pending"] = None
            if intent is None:
                continue
            S["filled_trades"] += 1
            kind = intent["kind"]
            qty = int(fill["qty"])
            if kind == "core":
                S["core_lots"].append([qty, intent["dec_seq"], "core"])
                S["core_entry_bar"] = intent["dec_seq"]
                S["peak"] = intent["dec_close"]
                S["topups"] = 0
                S["exit_mode"] = False
            elif kind == "topup":
                S["core_lots"].append([qty, intent["dec_seq"], "topup"])
                S["topups"] += 1
            elif kind in ("late-open", "late-add"):
                S["late_lots"].append([qty, intent["dec_seq"]])
                S["probe_buys"] += 1
                S["probe_base"] = intent["dec_close"]
            else:  # exit / late-ageout / late-tranche
                _apply_sell(kind, qty, seq, intent["dec_seq"])
        else:
            S["pending"] = None

    # 2. History + EMA (current close in the EMA BEFORE decisions).
    S["closes"].append(close)
    if S["ema1000"] is None:
        S["ema1000"] = close * 1000
    S["ema1000"] += ((close * 1000 - S["ema1000"]) * 2) // 21
    ema = S["ema1000"]
    if S["core_lots"] and S["peak"] is not None and close > S["peak"]:
        S["peak"] = close

    if seq >= LAST_SEQ:
        return []

    # 3a. EXIT mode: keep selling $105 tranches.
    if S["exit_mode"]:
        qty = tranche_qty(S["core_lots"] + S["late_lots"], close)
        return decide_sell(qty, "exit", seq, close)

    # 3b. EXIT trigger: trailing stop or hold-max.
    if S["core_lots"]:
        held = seq - S["core_entry_bar"]
        if HELD_BASE == "fill":
            held = seq - (S["core_entry_bar"] + 1)
        if close * 100 < S["peak"] * 98 or held >= HOLD_MAX:
            S["exit_mode"] = True
            qty = tranche_qty(S["core_lots"] + S["late_lots"], close)
            return decide_sell(qty, "exit", seq, close)

    # 3c. Top-up while LONG.
    if (
        S["core_lots"]
        and S["topups"] < TOPUP_MAX
        and tstat_ok(seq)
        and pos_value(close) + TOPUP_NOTIONAL <= CAP
    ):
        return decide_buy(TOPUP_NOTIONAL, "topup", seq, close)

    # 3d. Late-filler lot exits (not in EXIT).
    if S["late_lots"]:
        oldest = S["late_lots"][0]
        if seq - oldest[1] >= LATE_AGE:
            return decide_sell(oldest[0], "late-ageout", seq, close)
        if close * 10**7 >= ema * 10005:
            qty = tranche_qty(S["late_lots"], close)
            return decide_sell(qty, "late-tranche", seq, close)

    # 3e. Tight LONG entry.
    if (
        not S["core_lots"]
        and seq >= S["cooldown_until"]
        and seq >= TRAIL
        and (TIGHT_LATE == "allow" or total_qty() == 0)
        and pos_value(close) + CORE_NOTIONAL <= CAP
    ):
        window = S["closes"][seq - TRAIL : seq]
        high = max(window)
        low = min(window)
        if close * 10000 >= high * (10000 + GAP_BPS) and (high - low) * 10000 >= BAND_BPS * low:
            return decide_buy(CORE_NOTIONAL, "core", seq, close)

    # 3f. Late-filler entry (flat bars only, gated to <20 filled trades).
    if (
        seq >= LATE_START
        and S["filled_trades"] < 20
        and flat
        and pos_value(close) + LATE_NOTIONAL <= CAP
    ):
        if not S["late_lots"]:
            if close * 10**7 <= ema * 9995:
                return decide_buy(LATE_NOTIONAL, "late-open", seq, close)
        elif S["probe_buys"] < LATE_MAX_BUYS and S["probe_base"] is not None:
            if close * 10000 <= S["probe_base"] * 9995:
                return decide_buy(LATE_NOTIONAL, "late-add", seq, close)

    return []


def on_hello(state):
    reset()


makefun_bars.run(on_batch, on_hello=on_hello)
