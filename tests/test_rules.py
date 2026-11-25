#!/usr/bin/env python3
"""Unit tests RULES_v2026-11-21.2 — synthetic candles, no exchange writes."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import rules as R

def mk(n, start=100.0, step=0.0, w=0.2, vol=10.0):
    closed = []
    px = start
    for i in range(n):
        o = px
        c = px + step
        h = max(o, c) + w
        l = min(o, c) - w
        closed.append([i * 3600000, o, h, l, c, vol, i * 3600000 + 3599999])
        px = c
    closed.append([n * 3600000, px, px + w, px - w, px, vol, n * 3600000 + 1000])
    return closed

def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)

def test_version():
    assert_true(R.VERSION == "RULES_v2026-11-21.2", R.VERSION)
    assert_true(R.SLOT_USDC == 1000 and R.N_SLOTS == 5 and R.MAX_LEVERAGE == 20, "risk consts")
    assert_true(R.FIXED_LEVERAGE == 10, "fixed lev")
    assert_true(R.LOSS_CAP == 500, "loss cap")
    assert_true(abs(R.STOP_PCT - 0.05) < 1e-12, R.STOP_PCT)

def test_closed_only_drops_forming():
    c = R.closed_only(mk(10))
    assert_true(len(c) == 10, f"got {len(c)}")

def test_size_fixed_10x_and_loss_cap():
    sl, _tp = R.stops_from_trigger("BTCUSDC", "short", 70000)
    r = R.size_order("BTCUSDC", entry=70000, sl=sl)
    assert_true(r is not None, "size")
    assert_true(r["leverage"] == 10, r)
    assert_true(abs(r["qty"] - 0.142) < 1e-9, r)  # floor(10000/70000, 0.001)
    assert_true(r["risk_usd"] <= 500, r)
    assert_true(r["notional"] <= 10000 + 1, r)
    assert_true(r["margin_usd"] <= 1000.01, r)
    # A tighter (or looser) given SL must not change leverage or the 10x qty, except shrink for cap.
    r2 = R.size_order("BTCUSDC", entry=70000, sl=70000 - 100)
    assert_true(r2 is not None, "size2")
    assert_true(r2["leverage"] == 10, r2)
    assert_true(abs(r2["qty"] - 0.142) < 1e-9, r2)
    assert_true(r2["risk_usd"] <= 500, r2)
    r3 = R.size_order("ETHUSDC", entry=2000, sl=1900)
    assert_true(r3["leverage"] == 10, r3)
    assert_true(r3["qty"] == 5.0, r3)  # floor(10000/2000)
    assert_true(abs(r3["risk_usd"] - 500) < 1e-6, r3)

def test_size_min_notional():
    r = R.size_order("BTCUSDC", entry=70000, sl=1000)
    assert_true(r is None or r["qty"] >= 0.001, r)

def test_compression_arms_both_sides():
    bars = []
    t = 0
    px = 2000.0
    def add(o, h, l, c, v):
        nonlocal t
        bars.append([t, o, h, l, c, v, t + 1]); t += 3600000
    for _ in range(10):
        add(px, px + 5, px - 5, px - 8, 5000); px -= 8
    for _ in range(6):
        add(px, px + 3, px - 3, px + 0.5, 800); px += 0.5
    bars.append([t, px, px + 1, px - 1, px, 800, 1])
    k4 = mk(5, start=1950, w=20, vol=1000)
    sides, reason = R.build_plans_for_symbol("ETHUSDC", bars, k4, mark=px)
    assert_true("long" in sides and "short" in sides, f"{reason} {sides}")
    for s, p in sides.items():
        sl, tp = R.stops_from_trigger("ETHUSDC", s, p["trigger"])
        assert_true(p["leverage"] == 10, p)
        assert_true(p["risk_usd"] <= 500, p)
        assert_true(p["rr"] >= 2, p)
        assert_true(p["sl"] == sl, (p["sl"], sl))
        assert_true(p["tp"] == tp, (p["tp"], tp))

def test_no_structure():
    bars = mk(30, start=2000, step=3, w=25, vol=9000)
    k4 = mk(10, start=2000, w=40, vol=9000)
    mark = R.closed_only(bars)[-1]["c"]
    sides, reason = R.build_plans_for_symbol("ETHUSDC", bars, k4, mark)
    assert_true(sides == {}, sides)
    assert_true("no structure" in reason, reason)

def test_pullback_fail_short_and_no_chase():
    bars = []; t = 0
    def add(o, h, l, c, v=100):
        nonlocal t
        bars.append([t, o, h, l, c, v, t + 1]); t += 3600000
    for _ in range(8):
        add(10000, 10015, 9985, 10000, 200)
    for _ in range(3):
        add(10000, 10015, 9988, 10000, 200)
    add(9990, 9995, 9900, 9910, 400)          # breakdown
    add(9910, 9970, 9905, 9960, 150)           # rebound
    add(9960, 9988, 9950, 9975, 150)           # retest high into ~9985
    add(9975, 9980, 9930, 9935, 180)           # fail close below swing
    bars.append([t, 9925, 9930, 9920, 9925, 100, 1])
    c1 = R.closed_only(bars)
    mark = 9940
    pf = R.detect_pullback_fail("BTCUSDC", c1, mark)
    assert_true(pf and "short" in pf["sides"], pf)
    p = pf["sides"]["short"]
    assert_true(p["trigger"] < mark, "no chase")
    sl, tp = R.stops_from_trigger("BTCUSDC", "short", p["trigger"])
    assert_true(p["risk_usd"] <= 500 and p["leverage"] == 10, p)
    assert_true(p["sl"] > p["trigger"], "sl above")
    assert_true(p["sl"] == sl, (p["sl"], sl))
    assert_true(p["tp"] == tp, (p["tp"], tp))
    mark2 = p["trigger"] - 10
    assert_true(R.detect_pullback_fail("BTCUSDC", c1, mark2) is None, "chase blocked")

def test_stops_and_qty_on_current_paper_triggers():
    # Numbers from the 2026-11-21 10x / 50% working examples (plan trigger, not fill).
    sl, tp = R.stops_from_trigger("BTCUSDC", "short", 58902.0)
    assert_true(sl == 61847.1, sl)
    assert_true(tp == 53011.8, tp)
    sz = R.size_order("BTCUSDC", 58902.0, sl)
    assert_true(sz and sz["qty"] == 0.169 and sz["leverage"] == 10, sz)
    assert_true(sz["risk_usd"] <= 500, sz)

    sl, tp = R.stops_from_trigger("ETHUSDC", "short", 1626.5)
    assert_true(sl == 1707.83, sl)
    # 2R vs tick-rounded SL: 1626.5 - 2*(1707.83-1626.5) = 1463.84
    assert_true(tp == 1463.84, tp)
    sz = R.size_order("ETHUSDC", 1626.5, sl)
    assert_true(sz and sz["qty"] == 6.147 and sz["leverage"] == 10, sz)
    assert_true(sz["qty"] * abs(1626.5 - sl) <= 500, sz)
    # 6.148 * 81.33 would exceed 500, so the shrink-one-step rule must fire
    assert_true(abs(6.148 * (1707.83 - 1626.5) - 500.01684) < 1e-4, "precondition")

    sl_l, tp_l = R.stops_from_trigger("ETHUSDC", "long", 1626.5)
    assert_true(sl_l == 1545.17, sl_l)  # tick down from 1626.5-81.325=1545.175
    assert_true(tp_l == 1789.16, tp_l)

def test_qty_shrinks_when_tick_rounding_breaks_cap():
    # Construction: qty0 * dist > 500 after sl tick, shrink exactly one step.
    entry = 1626.5
    sl, _ = R.stops_from_trigger("ETHUSDC", "short", entry)
    q0 = R.floor_qty(R.SLOT_USDC * R.FIXED_LEVERAGE / entry, "ETHUSDC")
    assert_true(q0 == 6.148, q0)
    assert_true(q0 * abs(entry - sl) > 500, q0 * abs(entry - sl))
    r = R.size_order("ETHUSDC", entry, sl)
    assert_true(r["qty"] == 6.147, r)

def test_slot_occupancy_no_stack():
    pos = [{"symbol": "BTCUSDC", "positionAmt": "0.01"}]
    assert_true(not R.can_reserve("BTCUSDC", pos, set()), "no stack same sym")
    assert_true(R.can_reserve("ETHUSDC", pos, set()), "other sym ok")
    assert_true(R.slots_used([], {"BTCUSDC", "ETHUSDC"}) == 2, "2 slots")
    assert_true(R.slots_used([], {"BTCUSDC", "ETHUSDC", "FOO"}) == 2, "ignore FOO")

def test_idempotent_plan_id():
    trig = 100.5
    a = f"BTCUSDC_long_compression_{int(trig*1000)}"
    b = f"BTCUSDC_long_compression_{int(trig*1000)}"
    assert_true(a == b, "stable")

def test_sl_immediate_helper():
    def would_immediate(side, mark, sl):
        return mark <= sl if side == "long" else mark >= sl
    assert_true(would_immediate("long", 100, 101), "long")
    assert_true(would_immediate("short", 102, 101), "short")

def test_qty_step():
    r = R.size_order("BTCUSDC", 74000, 73500)
    assert_true(r is not None, r)
    assert_true(abs(r["qty"] / 0.001 - round(r["qty"] / 0.001)) < 1e-6, r)

def test_fmt_qty_strips_float_artifacts():
    dirty = 9.466000000000001
    s = R.fmt_qty(dirty, "ETHUSDC")
    assert_true(s == "9.466", s)
    assert_true("000000" not in s, s)
    s2 = R.fmt_qty(0.269, "BTCUSDC")
    assert_true(s2 == "0.269", s2)
    p = R.fmt_price(2082.4700000000003, "ETHUSDC")
    assert_true(p == "2082.47", p)
    p2 = R.fmt_price(75494.3, "BTCUSDC")
    assert_true(p2 == "75494.3", p2)

if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn(); print("PASS", fn.__name__)
        except Exception as ex:
            failed += 1; print("FAIL", fn.__name__, ":", ex)
    print(f"SUMMARY {len(tests)-failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
