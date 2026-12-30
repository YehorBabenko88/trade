"""The fast reader of the raw archives agrees with a plain replay of the same messages."""
import gzip
import json
import math
import random
import zipfile

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import seconds as S  # noqa: E402

DAY = 1_700_006_400_000 // 86_400_000 * 86_400_000


def reference(lines, tape, seconds):
    """Rows by the definition in the module's text: dictionaries, one message after another, one second at a time."""
    messages = [json.loads(x) for x in lines]
    rows, books, valid, last, k, update = [], [{}, {}], False, None, 0, None

    def best():
        if not valid or not books[0] or not books[1]:
            return None
        b, a = max(books[0]), min(books[1])
        return (b, a) if b < a else None
    for s in range(-3, seconds):                                                 # messages before midnight only build the book
        begin, seen, inside = DAY + 1000 * s, [best()], best()
        while k < len(messages) and messages[k]["ts"] < begin + 1000:
            d = messages[k]
            k += 1
            if last is not None and d["ts"] < last:
                continue
            missed, update = d["data"]["u"] != (update or 0) + 1, d["data"]["u"]
            if last is not None and d["ts"] - last > S.GAP_MS and d["type"] != "snapshot" and missed:
                valid = False
            last = d["ts"]
            if d["type"] == "snapshot":
                books, valid = [{}, {}], True
            if valid:
                for side, name in enumerate("ba"):
                    for p, q in d["data"][name]:
                        if float(q):
                            books[side][float(p)] = float(q)
                        else:
                            books[side].pop(float(p), None)
            seen.append(best())
            if d["ts"] <= begin + S.LATENCY_MS:
                inside = best()
        now, seen = best(), [x for x in seen if x]
        if now is None or inside is None or begin + 1000 - last > S.GAP_MS:
            rows.append(None)
            continue
        bid, ask = now
        base = math.floor(math.log((bid + ask) / 2) * 1e4) - S.BINS + 1
        depth = np.zeros(2 * S.BINS)
        walls = []
        for side in (0, 1):
            for p, q in books[side].items():
                b = math.floor(math.log(p) * 1e4) - base
                if 0 <= b < 2 * S.BINS:
                    depth[b] += q
            near = [(q, p) for p, q in books[side].items() if (p >= bid * (1 - 1e-3) if side == 0 else p <= ask * (1 + 1e-3))]
            walls.append(max(near)[0])
        t = [x for x in tape if s <= x[0] < s + 1]
        rows.append(dict(bid=bid, ask=ask, bid_lo=min(x[0] for x in seen), bid_hi=max(x[0] for x in seen), ask_lo=min(x[1] for x in seen),
                         ask_hi=max(x[1] for x in seen), bid_in=inside[0], ask_in=inside[1], wall_bid=walls[0], wall_ask=walls[1], base=base, depth=depth,
                         buy=sum(q for _, d, q, _ in t if d == "Buy"), sell=sum(q for _, d, q, _ in t if d == "Sell"),
                         hi=max((p for *_, p in t), default=0), lo=min((p for *_, p in t), default=0), last=t[-1][3] if t else 0))
    return rows[3:]


def compare(x, rows):
    for s, r in enumerate(rows):
        assert x["ok"][s] == (r is not None), s
        if r is None:
            continue
        for name, value in r.items():
            if name == "depth":
                got = S.decode(x["depth"][s])
                assert np.allclose(got[value >= .011], value[value >= .011], rtol=.025), (s, got, value)
                assert (got[value < .009] == 0).all()
            else:
                scale = S.TICKS if name in ("hi", "lo", "last") or name in S.QUOTES and not name.startswith("wall") else 1
                assert x[name][s] == pytest.approx(value * scale, rel=1e-6 if scale == 1 else 0, abs=.01 if scale > 1 else 1e-6), (s, name)


@pytest.mark.parametrize("seed,backwards", [(1, False), (2, True), (3, False)])
def test_rows_equal_a_plain_replay(tmp_path, seed, backwards):
    rng, seconds = random.Random(seed), 90
    mid, lines, ts, levels, number, kept = 27_000.0, [], DAY - 1500, [{}, {}], 1000, 0

    def message(kind, b, a):
        lines.append(json.dumps({"topic": "orderbook.500.BTCUSDT", "type": kind, "ts": ts, "data": {"s": "BTCUSDT", "b": b, "a": a, "u": number, "seq": 7},
                                 "cts": ts - 1}, separators=(",", ":")))
    text = lambda p: f"{p:.2f}"                                                  # noqa: E731
    while ts < DAY + seconds * 1000:
        mid = round(mid + rng.choice((-3, -.5, 0, 0, .5, 3)), 1)
        if not lines or rng.random() < .02:
            levels = [{round(mid - .1 - .7 * i, 1): round(rng.expovariate(.3) + .001, 3) for i in range(90)},
                      {round(mid + .1 + .7 * i, 1): round(rng.expovariate(.3) + .001, 3) for i in range(90)}]
            message("snapshot", *([[text(p), str(q)] for p, q in x.items()] for x in levels))
        else:
            change = [[], []]
            for side, sign in ((0, -1), (1, 1)):
                for p in [p for p in levels[side] if (p - mid) * sign < .05]:
                    del levels[side][p]
                    change[side].append([text(p), "0"])
                for _ in range(rng.randrange(4)):
                    p, q = round(mid + sign * (.1 + rng.randrange(400) / 10), 1), round(rng.expovariate(.3), 3)
                    levels[side][p] = q
                    change[side].append([text(p), str(q)])
            message("delta", *change)
        pause = rng.random() <= .02
        ts += 7000 if pause else rng.choice((20, 100, 100, 180, 700, 1900))
        missed = pause and rng.random() < .5                                     # after half of the pauses an update is missing
        number += 2 if missed else 1
        kept += pause and not missed
    tape = sorted((round(rng.uniform(0, seconds), 4), rng.choice(("Buy", "Sell")), round(rng.expovariate(2) + .001, 3), round(27_000 + rng.gauss(0, 9), 1))
                  for _ in range(300))
    with zipfile.ZipFile(tmp_path / "b.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("x.data", "\n".join(lines) + "\n")
    with gzip.open(tmp_path / "t.gz", "wt", newline="") as f:
        f.write("timestamp,symbol,side,size,price,tickDirection,trdMatchID\n")
        for t, d, q, p in tape[::-1] if backwards else tape:
            f.write(f"{DAY // 1000 + t:.4f},BTCUSDT,{d},{q},{p:.2f},PlusTick,x\n")
    x = S.day_rows(tmp_path / "b.zip", tmp_path / "t.gz", DAY)
    rows = reference(lines, tape, seconds)
    assert 30 < sum(r is not None for r in rows) < seconds                       # the gaps are part of the test
    assert kept or seed == 1                                                    # and pauses the book survives
    compare(x, rows)
    assert not x["ok"][seconds + 10:].any()


def test_an_unknown_line_stops_the_day(tmp_path):
    with zipfile.ZipFile(tmp_path / "b.zip", "w") as z:
        z.writestr("x.data", '{"type":"snapshot","ts":%d,"data":{"b":[["1.0",5]],"a":[]}}\n' % DAY)
    with gzip.open(tmp_path / "t.gz", "wt") as f:
        f.write(f"timestamp,symbol,side,size,price\n{DAY // 1000 + 5}.1,BTCUSDT,Buy,1,27000.0,\n")
    with pytest.raises(ValueError, match="unreadable line"):
        S.day_rows(tmp_path / "b.zip", tmp_path / "t.gz", DAY)
