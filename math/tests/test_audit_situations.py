"""Situations at levels and trades without a stop against slow, literal readings of the same rules."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import engine, run_situations as rs  # noqa: E402

DAY = 1440


def market(n=20 * DAY, seed=1, vol=.0009):
    g = np.random.default_rng(seed)
    c = 30_000 * np.exp(np.cumsum(g.normal(0, vol, n)))
    o = np.r_[30_000, c[:-1]]
    h, l = np.maximum(o, c) * (1 + g.exponential(vol / 3, n)), np.minimum(o, c) * (1 - g.exponential(vol / 3, n))
    f = np.full(n, np.nan)
    f[480::480] = g.normal(.0001, .0002, len(f[480::480]))
    t = 1_600_041_600_000 + np.arange(n) * 60_000
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "funding": f}


def literal(m, p, start, life):
    """The docstring of the module, read once more, one level at a time."""
    found, c, h, l = [], m["c"], m["h"], m["l"]
    state, w, touches, seen = "wait", 0, 0, set()
    for j in range(start - 1, min(len(c), start + life)):
        reached = l[j] <= p * (1 + rs.TOL) and h[j] >= p * (1 - rs.TOL)
        if state == "wait":
            if reached and j >= start:
                seen.add("AWAY")
            if abs(c[j] / p - 1) >= .006:
                state, w, near, missed = "coming", int(np.sign(c[j] - p)), False, False
            else:
                continue
        if j < start:
            continue
        x = w * (c[j] / p - 1)
        beyond = (p - l[j]) / p if w > 0 else (h[j] - p) / p
        if state in ("coming", "at", "broken"):
            for name, d in (("LIMIT", 0), ("DEEP", .003)):
                if beyond > d and name not in seen:
                    seen.add(name)
                    found.append((j, name, w))
        if state == "coming":
            if beyond >= -rs.TOL:
                touches += 1
                if touches < 4:
                    found.append((j, f"TOUCH{touches}", w))
                state, since, deepest = "at", j, max(beyond, 0)
            else:
                if x >= .02 and "AWAY" not in seen and not touches:
                    seen.add("AWAY")
                    found.append((j, "AWAY", w))
                if x <= .002 and not near:
                    near = True
                    found.append((j, "NEAR", w))
                elif near and not missed and x >= .004:
                    missed = True
                    found.append((j, "MISS", w))
                elif near and missed and x >= .006:
                    near = missed = False
                continue
        if state == "at":
            deepest = max(deepest, beyond)
            if x >= .003:
                found.append((j, "REBOUND" if deepest <= .001 else "SWEEP", w))
                state = "left"
            elif x <= -.002:
                found.append((j, "BREAK", w))
                state = "broken"
                continue
            elif j == since + 60:
                found.append((j, "STALL", w))
        if state == "broken":
            if x >= .003:
                found.append((j, "FAILED", w))
                state = "left"
            elif x <= -.006:
                found.append((j, "RUN", w))
                state = "gone"
                continue
        if state == "left":
            if x <= -.002:
                state = "broken"
            elif x >= .006:
                state, near, missed = "coming", False, False
            continue
        back = (h[j] - p) / p if w > 0 else (p - l[j]) / p
        if state == "gone" and back >= -rs.TOL:
            found.append((j, "RETEST", w))
            state = "again"
        if state == "again" and abs(x) >= .003:
            found.append((j, "RETESTOK" if x < 0 else "RETESTBAD", w))
            break
    return found


def test_every_situation_agrees_with_a_literal_reading():
    m = market()
    g = np.random.default_rng(3)
    start = np.sort(g.integers(1, len(m["t"]) - 10, 300))
    price = m["c"][start] * (1 + g.normal(0, .01, 300))
    ev = rs._walk(m["h"], m["l"], m["c"], price, start, 5 * DAY)
    seen = set()
    for q in range(len(price)):
        got = sorted((int(j), rs.SITUATIONS[s], int(w)) for _, j, s, w in ev[ev[:, 0] == q])
        assert got == sorted(literal(m, price[q], int(start[q]), 5 * DAY))
        seen |= {x[1] for x in got}
    assert seen == set(rs.SITUATIONS)


def signals_of(m, n=400, rests=False, seed=5):
    g = np.random.default_rng(seed)
    fill = np.sort(g.integers(2, len(m["t"]) - 1, n))
    side = g.choice([-1, 1], n)
    px = (m["h"][fill] + m["l"][fill]) / 2 if rests else m["o"][fill]
    goal = np.where(g.random(n) < .3, np.nan, px * (1 + side * g.uniform(.01, .05, n)))
    return {"fill": fill, "side": side, "px": px, "rests": rests, "goal": goal, "level": px, "start": fill - 1, "born": m["t"][fill] - 600_000}


@pytest.mark.parametrize("rests", (False, True))
def test_exits_worst_loss_and_result_agree_with_a_minute_by_minute_walk(rests):
    m = market()
    q, k = signals_of(m, rests=rests), rs.Market(m)
    rows, why, price = k.exits(q)
    for c in range(0, len(rs.CONFIGS), 7):
        goal, d, hold = rs.CONFIGS[c]
        gross, net, paid = k.result(q, rows[:, c], why[:, c], price[:, c])
        for r in range(0, 400, 9):
            i, s, px = q["fill"][r], q["side"][r], q["px"][r]
            tp = px * (1 + s * goal) if goal != "NEXT" else q["goal"][r] if q["goal"][r] == q["goal"][r] else px * (1 + s * .04)
            sl, j, owed = round(px * (1 - s * d), 1) if d else None, i, 0.0
            while True:
                if j > i and m["funding"][j] == m["funding"][j]:
                    owed += s * m["funding"][j] * m["o"][j] / px
                if sl and j > i and (m["o"][j] - sl) * s <= 0:
                    want = engine.SL, m["o"][j]
                elif sl and ((m["l"][j] if s > 0 else m["h"][j]) - sl) * s <= 0:
                    want = engine.SL, sl
                elif ((m["h"][j] if s > 0 else m["l"][j]) - tp) * s > 0 and not (rests and j == i):
                    want = engine.TP, tp
                elif hold and j - i + 1 >= hold and j < len(m["t"]) - 1:
                    want = engine.TIME, m["c"][j]
                elif j == len(m["t"]) - 1:
                    want = engine.GAP, m["c"][j]
                else:
                    j += 1
                    continue
                break
            assert (rows[r, c], price[r, c]) == (j, pytest.approx(want[1]))
            assert why[r, c] == want[0]
            assert paid[r] == pytest.approx(owed, abs=1e-10)
            fee = (.0002 if rests else .00075) + (.0002 if want[0] == engine.TP else .00075) * want[1] / px
            assert net[r] == pytest.approx((want[1] / px - 1) * s - fee - owed, abs=1e-10)


def test_daily_values_add_up_and_count_open_losses():
    m = market()
    q, k = signals_of(m), rs.Market(m)
    c = rs.DEFAULT
    rows, why, price = (x[:, 0] for x in k.exits(q, (rs.CONFIGS[c],)))
    _, net, _ = k.result(q, rows, why, price)
    d = k.daily(q, rows, net)
    assert d.sum() == pytest.approx(net.sum())
    day = 9                                        # the sum up to a day's close: closed trades and the value of the open ones
    last = k.last[day]
    done, live = rows <= last, (q["fill"] <= last) & (rows > last)
    paid = np.array([np.nansum(m["funding"][i + 1:last + 1] * m["o"][i + 1:last + 1]) for i in q["fill"]]) * q["side"] / q["px"]
    value = ((m["c"][last] / q["px"] - 1) * q["side"] - paid)[live].sum()
    assert live.any() and d[:day + 1].sum() == pytest.approx(net[done].sum() + value)


def test_record_and_second_reading(monkeypatch):
    m = market(120 * DAY)
    k = rs.Market(m)
    monkeypatch.setattr(rs.evaluate, "HOLDOUT", "2020-12-15")
    monkeypatch.setattr(rs.evaluate, "periods", lambda end: [(int(m["t"][60 * DAY]), int(m["t"][80 * DAY]))])
    table = rs.usual(k)
    for rests in (False, True):
        q = signals_of(m, 900, rests)
        record, save, rows = rs.one(k, "X", q, table, 100)
        assert set(save) == {"BASE", "WF", "2026"} and len(rows) == len(rs.CONFIGS)
        for x in save.values():
            pick, ok = rs.verify(m, q, x, 200)
            assert ok.all(), dict(zip(rs.CHECKS, (~ok).sum(0)))
        i, j = q["fill"], save["BASE"][:, 2].astype(int)
        s = q["side"]
        low = [min((m["l"][a:b + 1].min() / p - 1) if e > 0 else (1 - m["h"][a:b + 1].max() / p), 0) for a, b, p, e in zip(i, j, q["px"], s)]
        assert save["BASE"][:, 8] == pytest.approx(np.array(low))
        spoiled = save["BASE"].copy()
        spoiled[:, 4] *= 1.0001
        assert not rs.verify(m, q, spoiled, 200)[1].all(1).any()


def test_one_at_a_time_and_one_signal_per_zone():
    assert rs.alone(np.array([1, 3, 5, 9]), np.array([5, 4, 7, 12])).tolist() == [0, 3]
    keep = rs._thin(np.array([10, 20, 30, 200]), np.array([1, 1, -1, 1]), np.array([100., 100.1, 100., 100.]), .0015, 60)
    assert keep.tolist() == [True, False, True, True]
