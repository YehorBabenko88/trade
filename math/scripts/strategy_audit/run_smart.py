"""Smart money and price gaps as simulated strategies, tested like every other one.

    python -m strategy_audit.run_smart assess <directory>      (audit-smart.json, smart-trades.npz)
    python -m strategy_audit.run_smart publish <directory>     (POSTGRES_DSN; ``smart_money 1.0``)

SETUPS on closed bars of 5m, 15m, 1h and 4h (``smart.structure``), named ``SMC_<bars>_<setup>`` and ``GAP_<bars>_<setup>``:

    OB        first return of the price into an order block, towards the break that made it
    OBFVG     the same, the move also left an imbalance;  OBSWEEP  the same, after the stops of the other side were swept
    OBHTF     the same, with the trend of the longer bars and in the cheap half of their range (long; short: the dear half)
    FULL      all three at once
    BREAKER   an order block the price closed through: first return from the other side
    FVG       first return into an imbalance, with it;  FVGHTF  with the trend and in the right half of the longer bars
    IFVG      an imbalance the price closed through: first return from the other side
    SWEEP     a swing was swept and the bar closed back: against the sweep;  SWEEPEQ  only equal highs or lows
    BOS CHOCH the break itself
    GAP FILL  as soon as an imbalance exists: towards its closing;  GAP GO  away from it
    GAP_CME_FILL / GO  Chicago's bitcoin futures were closed from Friday 16:00 to Sunday 17:00 Chicago time until they
              began to trade round the clock (29 May 2026): the price at the reopening against the one at the close, from
              ``WEEKEND`` on, towards the Friday price or away from it. Prices of the perpetual stand for the futures.

ENTRY at the open of the next minute: ``touch`` after the minute that reached the zone, ``confirm`` after a bar that closes
in the direction of the trade beyond the middle of the zone, at most 3 bars after the touch, no close through it before.
Setups without a zone enter after their bar; there ``confirm`` waits for one more bar in the direction.
STOP beyond the zone (sweep: its extreme; break: the last opposite swing; gap to be closed: the end of its move) and
``PAD`` ATR, at least ``LEAST`` away. TARGET 2 or 3 times that distance, or ``pool``: the last opposite swing, the stops
resting there, when it is at least as far as the stop (else twice the stop). To close a gap: half of it, all of it, or 2.
A zone lives ``LIFE`` bars, a trade ``HOLD`` bars at most. One position at a time per strategy.

CHOICE. Six settings per strategy; the one for each half year is chosen on the years before it, 2026 is sealed
(``evaluate``). All of this was written before any result was looked at.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from . import data, engine, evaluate, smart as sm, stats
from .engine import njit

STRATEGY = ("smart_money", "1.0")
FRAMES = {"5M": (5, 60), "15M": (15, 240), "1H": (60, 1440), "4H": (240, 1440)}       # minutes, minutes of the longer bars
LIFE, HOLD, WAIT, PAD, LEAST = 200, 96, 3, .1, .002
WEEKEND, ALWAYS_OPEN = .005, "2026-05-29"
SETUPS = ("OB", "OBFVG", "OBSWEEP", "OBHTF", "FULL", "BREAKER", "FVG", "FVGHTF", "IFVG", "SWEEP", "SWEEPEQ", "CHOCH", "BOS", "FILL", "GO")
ENTRIES, TARGETS, FILLS = ("touch", "confirm"), ("2r", "3r", "pool"), ("half", "full", "2r")
CHECKS = ("known_before_fill", "fill_is_next_open", "zone_untouched_before", "exit_matches_prices", "result_adds_up")


def title(frame, setup):
    return f"{'GAP' if setup in ('FILL', 'GO') else 'SMC'}_{frame}_{setup}"


# ------------------------------------------------------------------ zones and entries

@njit(cache=True)
def _return(h, l, c, o, bar_end, first, side, lo, hi, until):
    """For each zone the minute that first reaches it from ``first`` on, and the first bar that closes through it (or -1)."""
    n = len(c)
    touch, through = np.full(len(first), -1), np.full(len(first), -1)
    for k in range(len(first)):
        s, b = side[k], -1
        for j in range(first[k], min(n, until[k])):
            if touch[k] < 0 and (l[j] <= hi[k] if s > 0 else h[j] >= lo[k]):
                touch[k] = j
            if touch[k] >= 0 and bar_end[j] and (c[j] < lo[k] if s > 0 else c[j] > hi[k]):
                through[k] = j
                break
    return touch, through


def confirmed(b, bar, side, middle, lo, hi):
    """The first of the bars ``bar`` .. ``bar + WAIT`` that closes with the trade beyond ``middle``; -1 when none does or one closes through."""
    out, open_ = np.full(len(bar), -1), np.ones(len(bar), bool)
    for d in range(WAIT + 1):
        q = bar + d
        ok = open_ & (q < len(b["c"])) & (bar >= 0)
        q = np.minimum(q, len(b["c"]) - 1)
        c, o = b["c"][q], b["o"][q]
        gone = np.where(side > 0, c < lo, c > hi)
        good = ok & ~gone & ((c - o) * side > 0) & ((c - middle) * side > 0)
        out[good] = q[good]
        open_ &= ok & ~gone & ~good
    return out


def longer(m, wide, now):
    """Trend and place of prices in the range between the last swings of the longer bars, as known at ``now``."""
    b = data.resample(m, wide)
    _, state = sm.structure(b)
    k = np.searchsorted(b["t"] + wide * data.MIN, now, side="right") - 1
    ok = k >= 0
    pick = lambda x: np.where(ok, x[np.maximum(k, 0)], np.nan)                                       # noqa: E731
    return pick(state["trend"]), pick(state["top"]), pick(state["bottom"])


def candidates(m, frame):
    """{setup: columns}: decision minute row for both entries (-1: none), side, zone, stop price, pool, times."""
    width, wide = FRAMES[frame]
    b = data.resample(m, width)
    ev, state = sm.structure(b)
    n = len(m["t"])
    bar_end = np.zeros(n, bool)
    bar_end[b["i1"] - 1] = True
    bar_of = np.full(n, -1)
    bar_of[b["i1"] - 1] = np.arange(len(b["t"]))
    inside = np.searchsorted(b["i1"], np.arange(n), side="right")                 # the bar a minute belongs to (or the next full one)
    close = b["i1"] - 1                                                             # last minute of each bar
    atr = state["atr"]

    def pack(bar, side, lo, hi, stop, touch_row, confirm_row, born, zone=True):
        """Rows are the last minute known at the decision; the fill is one later."""
        a = atr[bar]
        pool = np.where(side > 0, state["top"][bar], state["bottom"][bar])
        return {"touch": touch_row, "confirm": confirm_row, "side": side, "lo": lo, "hi": hi, "stop": stop - side * PAD * a, "pool": pool,
                "known": close[bar], "born": b["t"][born], "zone": np.full(len(bar), zone)}

    def zones(bar, side, lo, hi, stop, born, first=None):
        begin = close[bar] + 1 if first is None else first
        touch, through = _return(m["h"], m["l"], m["c"], m["o"], bar_end, begin, side, lo, hi, begin + LIFE * width)
        good = touch >= 0
        q = np.where(good, inside[np.maximum(touch, 0)], -1)
        sure = confirmed(b, q, side, (lo + hi) / 2, lo, hi)
        # a confirming bar is the one of the touch or later
        return pack(bar, side, lo, hi, stop, touch, np.where(sure >= 0, close[np.maximum(sure, 0)], -1), born), through

    def turned(z, through):
        """A zone closed through works the other way from that close on."""
        k = np.flatnonzero(through >= 0)
        bar = bar_of[through[k]]
        side, lo, hi = -z["side"][k], z["lo"][k], z["hi"][k]
        ok = bar >= 0
        k, bar, side, lo, hi = k[ok], bar[ok], side[ok], lo[ok], hi[ok]
        return zones(bar, side, lo, hi, np.where(side > 0, lo, hi), np.searchsorted(b["t"], z["born"][k]))[0]

    def pick(kind):
        k = np.flatnonzero(ev["kind"] == kind)
        return {f: v[k] for f, v in ev.items()}

    out = {}
    trend, top, bottom = longer(m, wide, b["t"] + width * data.MIN)

    def agrees(e):
        i, mid = e["bar"], (e["low"] + e["high"]) / 2
        with np.errstate(invalid="ignore"):
            cheap = np.where(e["side"] > 0, mid <= (top[i] + bottom[i]) / 2, mid >= (top[i] + bottom[i]) / 2)
        return (trend[i] == e["side"]) & cheap
    for kind, names in ((sm.OB, ("OB", "BREAKER")), (sm.FVG, ("FVG", "IFVG"))):
        e = pick(kind)
        z, through = zones(e["bar"], e["side"], e["low"], e["high"], np.where(e["side"] > 0, e["low"], e["high"]), e["origin"])
        only = lambda ok: {f: v[ok] for f, v in z.items()}                                          # noqa: E731,B023
        out[names[0]], out[names[1]] = z, turned(z, through)
        with_trend = agrees(e)
        if kind == sm.OB:
            fvg, swept = e["fvg"] == 1, e["swept"] == 1
            out.update(OBFVG=only(fvg), OBSWEEP=only(swept), OBHTF=only(with_trend), FULL=only(fvg & swept & with_trend))
        else:
            out["FVGHTF"] = only(with_trend)
            end = np.where(e["side"] > 0, b["h"][e["bar"]], b["l"][e["bar"]])                       # the end of the move
            i = e["bar"]
            for name, s, stop in (("FILL", -e["side"], end), ("GO", e["side"], np.where(e["side"] > 0, e["low"], e["high"]))):
                out[name] = pack(i, s, e["low"], e["high"], stop, close[i], next_bar(b, close, i, s), e["origin"], True)
    for name, kind in (("SWEEP", sm.SWEEP), ("BOS", sm.BOS), ("CHOCH", sm.CHOCH)):
        e = pick(kind)
        i, s = e["bar"], e["side"]
        z = pack(i, s, e["low"], e["high"], e["stop"], close[i], next_bar(b, close, i, s), e["origin"], False)
        out[name] = z
        if name == "SWEEP":
            out["SWEEPEQ"] = {f: v[e["equal"] == 1] for f, v in z.items()}
    return {title(frame, k): out[k] for k in SETUPS}


def next_bar(b, close, i, side):
    q = np.minimum(i + 1, len(b["c"]) - 1)
    ok = (i + 1 < len(b["c"])) & ((b["c"][q] - b["o"][q]) * side > 0)
    return np.where(ok, close[q], -1)


def weekends(m):
    """Chicago's closures: row of the last minute before the close and before the reopening, of every full weekend."""
    from zoneinfo import ZoneInfo
    chicago = ZoneInfo("America/Chicago")
    at = lambda ms: datetime.fromtimestamp(int(ms) / 1000, timezone.utc)                             # noqa: E731
    day = at(m["t"][0]).date()
    day += timedelta(days=(4 - day.weekday()) % 7)
    until, out = min(datetime.fromisoformat(ALWAYS_OPEN).date(), at(m["t"][-1]).date()), []
    while day < until:
        shut, opened = (datetime(d.year, d.month, d.day, h, tzinfo=chicago).timestamp() * 1000 for d, h in ((day, 16), (day + timedelta(days=2), 17)))
        a, z = np.searchsorted(m["t"], (shut, opened)) - 1
        if a >= 0 and z + 1 < len(m["t"]) and m["t"][a] == shut - data.MIN and m["t"][z] == opened - data.MIN:
            out.append((a, z))
        day += timedelta(days=7)
    return np.array(out, "i8").reshape(-1, 2)


def chicago_gaps(m):
    w = weekends(m)
    a, z = w[:, 0], w[:, 1]
    was, now = m["c"][a], m["c"][z]
    k = np.flatnonzero(np.abs(now / was - 1) >= WEEKEND)
    a, z, was, now = a[k], z[k], was[k], now[k]
    up = np.where(now > was, 1, -1)
    hour = z + 60
    last = len(m["t"]) - 1
    out = {}
    for name, side in (("FILL", -up), ("GO", up)):
        sure = np.where((hour <= last) & ((m["c"][np.minimum(hour, last)] - now) * side > 0), hour, -1)   # an hour later it moves that way
        out[f"GAP_CME_{name}"] = {"touch": z, "confirm": sure, "side": side, "lo": np.minimum(was, now), "hi": np.maximum(was, now),
                                  "stop": now + up * np.abs(now - was) if name == "FILL" else was, "pool": np.full(len(z), np.nan), "known": z, "born": m["t"][a], "zone": np.ones(len(z), bool)}
    return out


# ------------------------------------------------------------------ trades

def variants(m, z, name, hold):
    """{setting: (Trades, index of the zone of each trade)}."""
    out, fills = {}, name.endswith("_FILL")
    for entry in ENTRIES:
        row = z[entry] + 1
        k = np.flatnonzero((z[entry] >= 0) & (row < len(m["t"])))
        k = k[np.argsort(row[k], kind="stable")]
        i, s = row[k], z["side"][k]
        px = m["o"][i]
        risk = np.maximum((px - z["stop"][k]) * s, LEAST * px)
        dead = ~((px - z["stop"][k]) * s > 0)                                                        # opened beyond its own stop
        stop = np.where(dead, np.nan, np.round(px - s * risk, 1))                                    # on the price steps of the exchange
        far = np.where(s > 0, z["lo"][k], z["hi"][k]) if not fills else np.where(s > 0, z["hi"][k], z["lo"][k])
        for goal in FILLS if fills else TARGETS:
            if goal in ("2r", "3r"):
                target = px + s * int(goal[0]) * risk
            elif goal == "pool":
                pool = z["pool"][k]
                target = np.where((pool - px) * s >= risk, pool, px + s * 2 * risk)
            else:
                target = far if goal == "full" else (z["lo"][k] + z["hi"][k]) / 2
                target = np.where((target - px) * s > 0, target, np.nan)                             # already closed: nothing to trade
            ok = stop if goal not in ("half", "full") else np.where(np.isfinite(target), stop, np.nan)
            tr = engine.simulate(m, i, s, ok, np.round(target, 1), np.full(len(k), hold), floor=False)
            if len(tr):
                out[f"{entry}/{goal}"] = tr, k[tr.signal]
    return out


def verify(m, z, tr, zone, entry):
    """Every trade read again from the raw minutes with other code: {check: failures}."""
    i, j, s = tr.entry, tr.exit, tr.side
    px = m["o"][i]
    bad = dict.fromkeys(CHECKS, 0)
    bad["known_before_fill"] = int((z["known"][zone] >= i).sum())
    bad["fill_is_next_open"] = int((z[entry][zone] + 1 != i).sum())
    stop, goal = px * (1 - s * tr.stop_dist), px * (1 + s * tr.tp_dist)
    F = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
    for k in range(len(tr)):
        a, b = int(i[k]), int(j[k])
        hi, lo = m["h"][a:b + 1], m["l"][a:b + 1]
        eps = px[k] * 1e-9
        lost = lo <= stop[k] + eps if s[k] > 0 else hi >= stop[k] - eps
        won = hi > goal[k] + eps if s[k] > 0 else lo < goal[k] - eps
        out = px[k] * (1 + s[k] * tr.gross[k])
        if tr.reason[k] == engine.SL:
            fine = lost[-1] and not lost[:-1].any() and not won[:-1].any() and lo[-1] - eps <= out <= hi[-1] + eps
        elif tr.reason[k] == engine.TP:
            fine = not lost.any() and not won[:-1].any() and abs(out - goal[k]) <= 2 * eps       # a minute that opened beyond it fills at the order's own, worse price
        else:
            fine = not lost.any() and not won.any() and abs(out - m["c"][b]) <= 2 * eps
        bad["exit_matches_prices"] += not fine
        if z["zone"][zone[k]] and entry == "touch" and z["touch"][zone[k]] != z["known"][zone[k]]:
            p = int(zone[k])
            c, d = int(z["known"][p]) + 1, int(z["touch"][p])
            before = m["l"][c:d] <= z["hi"][p] if z["side"][p] > 0 else m["h"][c:d] >= z["lo"][p]
            there = m["l"][d] <= z["hi"][p] if z["side"][p] > 0 else m["h"][d] >= z["lo"][p]
            bad["zone_untouched_before"] += bool(before.any() or not there)
    c = engine.COSTS
    out = 1 + s * tr.gross
    owed = s * (F[j] - F[i]) / px
    fee = c.taker + c.slip_bps / 1e4 + np.where(tr.reason == engine.TP, c.maker, c.taker + c.slip_bps / 1e4) * out + owed
    bad["result_adds_up"] = int((np.abs(tr.gross - fee - tr.net) > 1e-9).sum())
    return {a: int(b) for a, b in bad.items() if b}


@njit(cache=True)
def _reached(h, l, first, until, price, up):
    out = np.zeros(len(first), np.bool_)
    for k in range(len(first)):
        for j in range(first[k], min(len(h), until[k])):
            if (h[j] >= price[k]) if up[k] else (l[j] <= price[k]):
                out[k] = True
                break
    return out


def closing(m, z, hold):
    """How many gaps close within ``hold`` minutes, beside prices as far away on the OTHER side: is a gap a magnet at all."""
    first = z["touch"] + 1
    k = np.flatnonzero(first + hold < len(m["t"]))
    first, side = first[k], z["side"][k]                         # the side of FILL: towards the closing
    px, far = m["o"][first], np.where(side > 0, z["hi"][k], z["lo"][k])
    ok = (far - px) * side > 0
    first, side, px, far = first[ok], side[ok], px[ok], far[ok]
    closed = _reached(m["h"], m["l"], first, first + hold, far, side > 0)
    other = _reached(m["h"], m["l"], first, first + hold, 2 * px - far, side < 0)
    month = m["t"][first] // (30 * data.DAY)
    lo, hi = stats.ratio_interval(month, closed.astype("f8") - other)
    return {"gaps": len(first), "size_bps": round(float(np.abs(far / px - 1).mean()) * 1e4, 1), "closed": round(float(closed.mean()), 4), "other_side": round(float(other.mean()), 4),
            "difference": [round(float((closed.astype("f8") - other).mean()), 4), round(float(lo), 4), round(float(hi), 4)]}


def default(name):
    return "touch/full" if name.endswith("_FILL") else "touch/2r"


def every(m):
    """(name, zones, longest holding time in minutes) of all strategies."""
    for frame, (width, _) in FRAMES.items():
        for name, z in candidates(m, frame).items():
            yield name, z, HOLD * width
    for name, z in chicago_gaps(m).items():
        yield name, z, 5 * 1440


def assess(directory):
    from .run_neural import settings_row
    sys.stdout.reconfigure(encoding="utf-8")
    m = data.load(directory)
    labels, found, hold_of = stats.regimes(m), [], {}
    for name, z, hold in every(m):
        v, hold_of[name] = variants(m, z, name, hold), hold
        if default(name) in v and len(v[default(name)][0]) >= 30:
            found.append((name, z, v))
    trials = evaluate.TRIALS + sum(len(v) for *_, v in found)
    print(len(found), "strategies,", trials - evaluate.TRIALS, "settings", flush=True)
    records, configs, save, failed, checked = [], {}, {}, {}, 0
    for number, (name, z, v) in enumerate(found, 1):
        kept = {}
        rec = evaluate.assess(m, name, {k: t for k, (t, _) in v.items()}, default(name), trials, labels, runs=20, keep=kept)
        zone_of = {}
        for k, (tr, zone) in v.items():
            bad = verify(m, z, tr, zone, k.split("/")[0])
            checked += len(tr)
            for c, count in bad.items():
                failed[f"{name}|{k}|{c}"] = count
            for e, q in zip(tr.entry.tolist(), zone.tolist()):
                zone_of[k, e] = q
        rec["zones"] = len(z["side"])
        if name.endswith("_FILL"):
            rec["closing"] = closing(m, z, hold_of[name])
        records.append(rec)
        configs[name] = [settings_row(m, k, t, evaluate.ms(evaluate.HOLDOUT)) for k, (t, _) in v.items()]
        wf = rec.get("walk_forward") or {}
        periods = [(evaluate.ms(f["from"]), f["variant"]) for f in wf.get("folds", [])]
        for role, tr in kept.get(name, {}).items():
            when = m["t"][tr.entry]
            if role == "BASE":
                used = [rec["default"]] * len(tr)
            elif role == "2026":
                used = [rec["holdout"]["variant"]] * len(tr)
            else:
                used = [next(x for lo, x in reversed(periods) if t >= lo) for t in when.tolist()]
            q = np.array([zone_of[u, e] for u, e in zip(used, tr.entry.tolist())], "i8")
            save[f"{name}|{role}"] = np.column_stack([tr.entry, tr.exit, tr.side, tr.reason, tr.gross, tr.net, tr.stop_dist, tr.tp_dist, z["lo"][q], z["hi"][q], z["born"][q], m["t"][z["known"][q]] + data.MIN,
                                                      [u.startswith("confirm") for u in used], q]).astype("f8")
        print(evaluate.line(rec), flush=True)
    np.savez_compressed(Path(directory) / "smart-trades.npz", **save)
    out = {"records": records, "configs": configs, "checked": checked, "failed_checks": failed, "minutes_until": int(m["t"][-1])}
    (Path(directory) / "audit-smart.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(checked, "trades read again; failed:", failed or "none")


# ------------------------------------------------------------------ journal

def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, WHY, Store, number
    m = data.load(directory)
    found = json.loads((Path(directory) / "audit-smart.json").read_text(encoding="utf-8"))
    if found["failed_checks"] or found["minutes_until"] != int(m["t"][-1]):
        raise SystemExit("failed checks or other minutes: nothing stored")
    order = [r["strategy"] for r in found["records"]]
    with np.load(Path(directory) / "smart-trades.npz") as f:
        kept = {k: f[k] for k in f.files}
    with Store(STRATEGY, symbol, m, replace=True) as store:
        told = {}

        def rows():
            for key, x in kept.items():
                name, role = key.split("|")
                for i, j, s, why, gross, net, sl, tp, lo, hi, born, known, sure, zone in x.tolist():
                    i, j, s = int(i), int(j), int(s)
                    one = (order.index(name) * 2 + int(sure) + 1) * 10_000_000 + int(zone)
                    px = float(m["o"][i])
                    told[one] = (name, s, lo, hi, born, known, sure, int(m["t"][i]))
                    edge = hi if s > 0 else lo
                    yield (f"{name}_{'BASE' if role == 'BASE' else 'WF'}", one, name.split("_")[1].lower(), name.split("_")[0], float(edge), datetime.fromtimestamp(born / 1000, timezone.utc),
                           "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL, px * (1 + s * tp), px * (1 - s * sl), store.at(j), px * (1 + s * gross), WHY[int(why)],
                           NOTIONAL * gross, NOTIONAL * (gross - net), NOTIONAL * net)
        store.write(rows())
        store.explain((one, {"signal_ms": at, "side": s, "zone": [number(lo, 8), number(hi, 8)], "born_ms": int(born), "known_ms": int(known), "confirmed": bool(sure),
                             "values": {}, "checks": list(CHECKS)}) for one, (name, s, lo, hi, born, known, sure, at) in told.items())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "publish"):
        raise SystemExit(__doc__)
    {"assess": assess, "publish": publish}[sys.argv[1]](*sys.argv[2:])
