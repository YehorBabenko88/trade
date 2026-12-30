"""Smart money structure and gap strategies on made prices."""
import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "math/scripts"))
pytest.importorskip("numba")
from strategy_audit import data, engine, run_smart as rs, smart as sm  # noqa: E402

FIXTURE = ROOT / "terminan/tests/fixtures/smart_money.json"


def walk(n, seed=1, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    t = int(np.datetime64(start, "ms").astype("i8")) + np.arange(n) * 60_000
    c = np.round(40_000 * np.exp(np.cumsum(rng.standard_t(4, n) * 4e-4)), 1)
    o = np.r_[c[0], c[:-1]]
    h = np.round(np.maximum(o, c) * (1 + np.abs(rng.normal(0, 2e-4, n))), 1)
    l = np.round(np.minimum(o, c) * (1 - np.abs(rng.normal(0, 2e-4, n))), 1)
    m = {"t": t, "o": o, "h": h, "l": l, "c": c, "funding": np.full(n, np.nan)}
    m.update({k: np.ones(n) for k in ("v", "buy", "sell", "n")})
    m["funding"][t % engine.FUNDING_MS == 0] = 1e-4
    return m


def bars(rows):
    o, h, l, c = np.array(rows, float).T
    return {"t": np.arange(len(c)) * 60_000, "o": o, "h": h, "l": l, "c": c}


def events(b):
    ev, state = sm.structure(b)
    return [(int(ev["bar"][k]), sm.KINDS[ev["kind"][k]], int(ev["side"][k]), ev["low"][k], ev["high"][k]) for k in range(len(ev["bar"]))], ev, state


def test_a_known_picture():
    flat = [(100, 101, 99, 100.2)] * 20
    rows = flat + [(100, 104, 100, 103), (103, 103.5, 101, 101.5), (101.5, 102, 98, 100), (100, 100.5, 99.2, 99.5), (99.5, 100, 99.1, 99.8),   # high 104 at 20, low 98 at 22
                   (99.8, 100, 97.5, 98.6),                                                                                                      # 25 sweeps the low
                   (98.6, 99, 98.2, 98.4), (98.4, 102.5, 98.4, 102.4), (102.4, 107, 102.3, 106.5), (106.5, 108, 105, 107)]                       # 28 breaks 104
    got, ev, _ = events(bars(rows))
    assert (22, "SWING_HIGH", 1, 104, 104) in got and (24, "SWING_LOW", -1, 98, 98) in got
    assert (25, "SWEEP", 1, 98, 98) in got
    assert (28, "BOS", 1, 104, 104) in got
    assert (28, "OB", 1, 98.2, 99) in got                       # the last falling bar before the move
    k = got.index((28, "OB", 1, 98.2, 99))
    assert ev["fvg"][k] == 1 and ev["swept"][k] == 1
    assert (28, "FVG", 1, 99, 102.3) in got and (29, "FVG", 1, 102.5, 105) in got


def test_nothing_of_the_future_is_used():
    m = walk(90_000)
    cut = 60_000
    part = {k: v[:cut] for k, v in m.items()}
    for frame in ("5M", "1H"):
        whole, early = rs.candidates(m, frame), rs.candidates(part, frame)
        for name in whole:
            for entry in rs.ENTRIES:
                def seen(z):
                    ok = (z[entry] >= 0) & (z[entry] < cut - 500)
                    return sorted(zip(*(z[f][ok].tolist() for f in (entry, "side", "lo", "hi", "stop"))))
                assert seen(whole[name]) == seen(early[name]), (name, entry)


def test_trades_pass_the_second_reading_and_a_forged_one_does_not():
    m, seen = walk(60_000, 3), 0
    for name, z, hold in rs.every(m):
        for setting, (tr, zone) in rs.variants(m, z, name, hold).items():
            assert rs.verify(m, z, tr, zone, setting.split("/")[0]) == {}, (name, setting)
            seen += len(tr)
    assert seen > 1000
    name, z, hold = next(iter(rs.every(m)))
    tr, zone = rs.variants(m, z, name, hold)["touch/2r"]
    tr.gross[0] += .001
    tr.entry[1] += 1
    bad = rs.verify(m, z, tr, zone, "touch")
    assert bad["result_adds_up"] and bad["fill_is_next_open"]


def test_a_broken_block_works_the_other_way_only_after_the_break():
    m = walk(60_000, 5)
    out = rs.candidates(m, "5M")
    z = out["SMC_5M_BREAKER"]
    assert len(z["side"]) > 20
    ok = z["touch"] >= 0
    assert (z["touch"][ok] > z["known"][ok]).all()
    c = m["c"][z["known"]]
    assert np.where(z["side"] < 0, c < z["lo"], c > z["hi"]).all()


def test_chicago_weekends_follow_its_clock_and_end():
    n = 14 * 1440
    m = walk(n, 1, "2024-03-04")                                # summer time begins there on 10 March
    w = rs.weekends(m)
    at = [str(m["t"][k].astype("datetime64[ms]"))[:16] for k in w.ravel()]
    assert at == ["2024-03-08T21:59", "2024-03-10T21:59", "2024-03-15T20:59", "2024-03-17T21:59"]
    assert len(rs.weekends(walk(n, 1, "2026-06-01"))) == 0


def test_the_chart_gets_the_same_answer():
    """The fixture that terminan/tests/js/smart_money.test.mjs reads is what this code finds."""
    b = data.resample(walk(400 * 15, 7), 15)
    got, ev, state = events(b)
    made = {"rows": [[int(b["t"][k]), b["o"][k], b["h"][k], b["l"][k], b["c"][k]] for k in range(len(b["t"]))],
            "events": [[int(ev[f][k]) if f in ("bar", "kind", "side", "origin", "fvg", "swept", "equal") else float(ev[f][k]) for f in sm.FIELDS] for k in range(len(ev["bar"]))]}
    made = json.loads(json.dumps(made).replace("NaN", "null"))
    if not FIXTURE.exists():
        FIXTURE.write_text(json.dumps(made), encoding="utf-8")
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == made
    assert len(made["events"]) > 100
