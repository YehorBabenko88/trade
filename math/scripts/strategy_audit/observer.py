"""The observer: is the history whole, are the simulated trades possible, do the statistics belong to them, do the modules know of each other.

    python -m strategy_audit.observer look <directory> [seed]        (POSTGRES_DSN, read only; observer.json)

It repairs nothing and trusts nobody: the prices come from the database, compared with the exchange itself, and the trades of every
journal are drawn anew each day and followed minute by minute with rules written here, not with the code that made them.

DATA         order of open, high, low and close; delta; minutes that are missing though the exchange has trades in them; whole days compared
             with the exchange, with the footprint and with the research copy; order book and derivatives; archive days; the live minutes.
TRADES       the entry and the exit at prices of their minutes; exit after entry; no signal from the future; target and stop on their sides
             and not passed earlier; result = prices, costs = what was paid.
STATISTICS   number and mean of the stored trades against the record shown to the user.
LINKS        every journal reaches the learning, the learning and the hypotheses are recent, every source of words is alive.

A check that fails becomes a wish FIX on the board (``needs``) and stands on the page «Матдвижок» until it is gone.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from .data import DAY, MIN

KLINE = "https://api.bybit.com/v5/market/kline?category=linear&symbol={}&interval=1&start={}&end={}&limit=1000"
AGENT = {"User-Agent": "market-data-reader/1.0"}
EVERY, DAYS, TRADES, NAMES = 20 * 3600, 6, 1500, 6
TICK, NEAR, CENT = .5, 3e-4, .011                         # a tick of early years; slippage inside a price; rounding of 100 USD
BOOK_FROM = "2023-01-18"
WORSE = .01
CHEAPEST, DEAREST = .0003, .0021                          # both sides together: maker twice; taker and slippage twice, on a price that moved
MOVED = {"moving_exits", "learned_filter"}                # their stop is not where it was set at the entry
BASKET = {"grid_baskets"}                                 # one row is one order of a grid: target and stop are those of the basket
FEW = .005                                                # of the trades told by the second: the book is known in steps, a thrust between two of them is not seen
SECONDS = {"second_scalper", "flow_scalp", "learned_filter"}


def file_of(directory):
    return Path(directory) / "observer.json"


def load(directory):
    f = file_of(directory)
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def check(group, key, text, counted, bad, why=""):
    return {"group": group, "key": key, "text": text, "counted": int(counted), "bad": int(bad), "ok": not bad, "why": why}


def day_text(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def klines(symbol, start, end, sleep=time.sleep):
    """{minute: (open, high, low, close, volume)} as the exchange tells it now. Slow: the live collector uses the same address."""
    out, tries = {}, 0
    while start < end:
        stop = min(start + 999 * MIN, end - MIN)
        with urllib.request.urlopen(urllib.request.Request(KLINE.format(symbol, start, stop), headers=AGENT), timeout=30) as r:
            answer = json.loads(r.read())
        sleep(.5)
        if answer.get("retCode") == 10006 and tries < 4:                         # too many visits
            tries += 1
            sleep(10 * tries)
            continue
        if answer.get("retCode") != 0:
            raise ValueError(f"exchange: {answer.get('retMsg')}")
        out.update({int(k[0]): tuple(map(float, k[1:6])) for k in answer["result"]["list"]})
        start = stop + MIN
    return out


# ------------------------------------------------------------------ data

def same_minutes(ours, theirs):
    """Minutes of ours that differ from theirs in high, low, close (a tick) or volume (one per thousand and one unit)."""
    bad = []
    for t, (o, h, l, c, v) in ours.items():                                      # noqa: E741
        k = theirs.get(t)
        if k is None or max(abs(h - k[1]), abs(l - k[2]), abs(c - k[3])) > TICK or abs(v - k[4]) > .001 * k[4] + .01:
            bad.append(t)
    return bad


def minutes_of(con, symbol, start, end):
    rows = con.execute("""SELECT (extract(epoch FROM ts)*1000)::bigint,open,high,low,close,buy_volume+sell_volume FROM candles_1m
                          WHERE symbol=%s AND ts>=to_timestamp(%s) AND ts<to_timestamp(%s)""", (symbol, start / 1000, end / 1000)).fetchall()
    return {int(r[0]): tuple(float(x) for x in r[1:]) for r in rows}


def lost(con, symbol, last, known, get=klines):
    """Missing minutes of finished days in which the exchange has trades. ``known``: days asked before, {day: minutes lost}."""
    rows = con.execute("""SELECT (extract(epoch FROM date_trunc('day',ts,'UTC'))*1000)::bigint d,count(*) FROM candles_1m
                          WHERE symbol=%s GROUP BY 1 ORDER BY 1""", (symbol,)).fetchall()
    have = {int(d): int(n) for d, n in rows}
    days = [d for d in range(min(have) + DAY, last, DAY) if have.get(d, 0) < 1440]
    for d in days:
        was = known.get(day_text(d))
        if was and was[0] == have.get(d, 0):
            continue
        ours, theirs = minutes_of(con, symbol, d, d + DAY), get(symbol, d, d + DAY)
        known[day_text(d)] = [have.get(d, 0), sum(v[4] > 0 and t not in ours for t, v in theirs.items())]
    names = {day_text(d) for d in days}
    return {k: v for k, v in known.items() if k in names}


def of_data(con, directory, symbol, rng, old, get=klines):
    one = lambda sql, *a: con.execute(sql, a).fetchone()                         # noqa: E731
    now = int(time.time() * 1000)
    last = now // DAY * DAY - DAY                                                # yesterday may still be loading: days before it are finished
    n, bad = one("""SELECT count(*),count(*) FILTER (WHERE open IS NULL OR high<greatest(open,close,low) OR low>least(open,close) OR buy_volume<0 OR sell_volume<0
                    OR abs(delta-(buy_volume-sell_volume))>1e-6) FROM candles_1m WHERE symbol=%s""", symbol)
    yield check("DATA", "candles", "Свечи: максимум, минимум и дельта сходятся", n, bad)
    known = lost(con, symbol, last, dict(old.get("lost") or {}), get)
    gone = {k: v[1] for k, v in known.items() if v[1]}
    yield check("DATA", "lost", "Пропущенные минуты, в которых на бирже были сделки", sum(1440 - v[0] for v in known.values()), sum(gone.values()), ", ".join(f"{k}: {v}" for k, v in sorted(gone.items(), key=lambda x: -x[1])[:5])) | {"lost": known}
    first = one("SELECT (extract(epoch FROM min(ts))*1000)::bigint FROM candles_1m WHERE symbol=%s", symbol)[0] // DAY + 1
    days = sorted({int(d) * DAY for d in rng.integers(first, last // DAY, DAYS)} | {last - DAY})
    with np.load(Path(directory) / "minutes.npz") as f:
        t, copy = f["t"], {k: f[k] for k in "ohlc"}
    count = differ = prints = wrong = rows = apart = 0
    where, where2, where3 = [], [], []
    for d in days:
        ours = minutes_of(con, symbol, d, d + DAY)
        off = same_minutes(ours, get(symbol, d, d + DAY))
        count, differ = count + len(ours), differ + len(off)
        where += [f"{day_text(d)}: {len(off)}"] if off else []
        fp = con.execute("""SELECT count(*),count(*) FILTER (WHERE abs(f.v-(c.buy_volume+c.sell_volume))>1e-3+1e-6*f.v OR abs(f.d-c.delta)>1e-3+1e-6*f.v OR f.lo<c.low-%s OR f.hi>c.high+%s) FROM
                            (SELECT ts,sum(buy_volume+sell_volume) v,sum(buy_volume-sell_volume) d,min(price) lo,max(price) hi FROM footprint_1m WHERE symbol=%s AND ts>=to_timestamp(%s) AND ts<to_timestamp(%s) GROUP BY ts) f
                            JOIN candles_1m c ON c.symbol=%s AND c.ts=f.ts""", (TICK * 20, TICK * 20, symbol, d / 1000, (d + DAY) / 1000, symbol)).fetchone()
        prints, wrong = prints + fp[0], wrong + fp[1]
        where2 += [f"{day_text(d)}: {fp[1]}"] if fp[1] else []
        if d + DAY <= t[-1]:
            a, b = np.searchsorted(t, (d, d + DAY))
            mine = {int(x): k for k, x in enumerate(t[a:b], a)}
            off = sum(x not in mine or any(abs(copy[c][mine[x]] - v[q]) > 1e-6 for q, c in enumerate("ohlc")) for x, v in ours.items()) + sum(x not in ours for x in mine)
            rows, apart = rows + len(ours), apart + off
            where3 += [f"{day_text(d)}: {off}"] if off else []
    yield check("DATA", "exchange", f"Свечи совпадают с биржей ({len(days)} случайных дней)", count, differ, "; ".join(where))
    yield check("DATA", "footprint", "Кластеры дают объём и дельту своих свечей (те же дни)", prints, wrong, "; ".join(where2))
    yield check("DATA", "copy", "Копия для расчётов совпадает с базой (те же дни)", rows, apart, "; ".join(where3))
    n, bad = one("SELECT count(*),count(*) FILTER (WHERE status NOT IN ('done','complete','completed','loaded','imported')) FROM trade_archive_backfill WHERE symbol=%s AND archive_date<to_timestamp(%s)::date", symbol, (last - DAY) / 1000)
    yield check("DATA", "archive", "Дни архива сделок загружены", n, bad)
    n, bad = one("""SELECT count(*),count(*) FILTER (WHERE h.n IS NULL OR h.n<1300) FROM generate_series(%s::date,to_timestamp(%s)::date,'1 day') d
                    LEFT JOIN (SELECT (ts AT TIME ZONE 'UTC')::date d,count(*) n FROM orderbook_history_1m WHERE symbol=%s GROUP BY 1) h ON h.d=d.d""", BOOK_FROM, (last - 2 * DAY) / 1000, symbol)
    yield check("DATA", "book_days", "Дни стакана полные (не меньше 1300 минут из 1440)", n, bad)
    n, bad = one("SELECT count(*),count(*) FILTER (WHERE spread_bps<0 OR mid<=0 OR near_bid_avg<0 OR near_ask_avg<0) FROM orderbook_history_1m WHERE symbol=%s", symbol)
    yield check("DATA", "book", "Стакан: спред и глубина не отрицательные", n, bad)
    n, holes, late = one("""SELECT count(*),count(*) FILTER (WHERE gap>interval '2 hours'),extract(epoch FROM now()-max(ts))/3600 FROM
                            (SELECT ts,ts-lag(ts) OVER (ORDER BY ts) gap FROM derivatives_metrics WHERE symbol=%s) x""", symbol)
    yield check("DATA", "derivatives", "Открытый интерес и фандинг без дыр длиннее двух часов", n, holes + (late > 3), f"последняя запись {late:.1f} ч назад")
    n, bad, late = one("""SELECT count(*),count(*) FILTER (WHERE quality_status<>'GOOD'),extract(epoch FROM now()-max(ts))/60 FROM candles_1m
                          WHERE symbol=%s AND ts>now()-interval '24 hours'""", symbol)
    yield check("DATA", "live", "Живой сбор: последние сутки", n, late > 10 or bad > .02 * n, f"не полных минут {bad}, последняя {late:.0f} мин назад")


# ------------------------------------------------------------------ trades

def journals(con, symbol):
    return [r[:2] for r in con.execute("SELECT strategy_id,strategy_version FROM strategy_journal_state WHERE symbol=%s ORDER BY 1,2", (symbol,)).fetchall()]


COLUMNS = "variant,level_id,direction,entry_ts,entry_price,notional,take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl"


def drawn(con, key, symbol, variants, rng, many=TRADES):
    """Trades of random variants from random moments on."""
    out, pick = [], rng.permutation(len(variants))[:30]
    for k in pick:
        v = variants[k]
        lo, hi = con.execute("SELECT min(entry_ts),max(entry_ts) FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant)=(%s,%s,%s,%s)", (*key, symbol, v)).fetchone()
        if lo is None:
            continue
        out += con.execute(f"""SELECT {COLUMNS} FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant)=(%s,%s,%s,%s) AND entry_ts>=%s
                               ORDER BY entry_ts LIMIT %s""", (*key, symbol, v, lo + (hi - lo) * float(rng.random()) * .9, many // len(pick) + 1)).fetchall()
    return out


class Prices:
    def __init__(self, m):
        self.t, self.o, self.h, self.l, self.c = (m[k] for k in "tohlc")
        self.paid = np.cumsum(np.nan_to_num(m["funding"]) * m["o"]) if "funding" in m else np.zeros(len(self.t))

    def at(self, ms):
        k = int(np.searchsorted(self.t, ms // MIN * MIN))
        return k if k < len(self.t) and self.t[k] == ms // MIN * MIN else -1


FAULTS = {"minute": "минуты входа или выхода нет в истории", "entry": "вход по цене, которой не было", "exit": "выход по цене, которой не было", "order": "выход раньше входа", "future": "сигнал позже входа",
          "sides": "тейк или стоп не на своей стороне", "passed": "цена прошла тейк или стоп раньше выхода", "result": "результат не равен ценам", "costs": "издержки не сходятся"}


def faults(p, r, signal_ms=None, moved=False, basket=False):
    """What is impossible about one closed trade, a row of ``COLUMNS``."""
    variant, _, direction, enter, px, usd, tp, sl, leave, out, reason, gross, fees, net = r
    a, b, s = int(enter.timestamp() * 1000), int(leave.timestamp() * 1000), 1 if direction in ("LONG", "BUY", "long") else -1
    if b < a:
        return ["order"]
    bad, i, j = [], p.at(a), p.at(b)
    if signal_ms is not None and signal_ms > a:
        bad.append("future")
    if i < 1 or j < 0:
        return [*bad, "minute"]

    def inside(x, first, last=None):
        """Between the lowest and highest price from the close before minute ``first`` on: an order that waits is also filled by a jump over it."""
        k = slice(first, (last if last is not None else first) + 1)
        return min(p.l[k].min(), p.c[first - 1]) * (1 - NEAR) - TICK <= x <= max(p.h[k].max(), p.c[first - 1]) * (1 + NEAR) + TICK
    averaged = moved or variant.startswith("RV_GRID")                            # the mean price of several orders filled one after the other
    # a waiting order filled at its own price when the market was already better costs us money: allowed up to WORSE. Never a price better than there was
    if not inside(px, i, j if averaged else i) and not (s * (px - p.c[i]) > 0 and abs(px / p.c[i] - 1) < WORSE):
        bad.append("entry")
    if reason == "LIQ":                                                          # the liquidation price must be met; the result is the whole margin
        if not inside(sl, j) or s * (sl - out) < -TICK:
            bad.append("exit")
    elif reason == "TP":                                                         # a waiting order: the price came to it or went beyond
        if s * ((p.h[j] if s > 0 else p.l[j]) - out) < -(px * NEAR + TICK) and not inside(out, j):
            bad.append("exit")
    elif not any(inside(out, k) for k in (j, j + 1) if k < len(p.t)):            # an exit at a time is told by the minute that ended or by the one that begins
        bad.append("exit")
    if not moved and not basket:
        # a target "one per cent after funding" goes on with the funding paid: where it was met counts
        goal, stop = out if reason == "TP" else tp, sl if reason in ("SL", "LIQ") else None
        if (tp is not None and s * (tp - px) < -TICK) or (stop is not None and s * (px - stop) < -TICK):
            bad.append("sides")
        if j - i > 2:
            hi, lo = p.h[i + 1:j - 1].max(), p.l[i + 1:j - 1].min()
            good, worst = (hi, lo) if s > 0 else (lo, hi)
            beyond = px * NEAR + TICK
            if (goal is not None and s * (good - goal) > beyond) or (stop is not None and s * (stop - worst) > beyond):
                bad.append("passed")
    if abs(gross - usd * s * (out / px - 1)) > CENT * usd / 100:
        bad.append("result")
    funding = usd * s * (p.paid[j] - p.paid[i]) / px
    least, most = CHEAPEST * usd, DEAREST * usd * max(1, out / px)
    slack = CENT * usd / 100 + abs(funding) * .02 + usd * 1e-3 * (abs(p.paid[min(j + 1, len(p.t) - 1)] - p.paid[j - 1]) > 0 or p.paid[i] != p.paid[i - 1])          # at the very minute of a payment either is right
    if abs(net - (gross - fees)) > CENT * usd / 100 or not any(least - slack <= fees - x <= most + slack for x in (funding, 0) if x or abs(funding) < 3e-3 * usd):
        bad.append("costs")
    return bad


def of_trades(con, p, symbol, rng):
    from .journal_export import _distinct
    for key in journals(con, symbol):
        variants = [r[0] for r in _distinct(con, "variant", "(strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*key, symbol))]
        if not variants:
            continue
        rows = [r for r in drawn(con, key, symbol, variants, rng) if r[8] is not None and r[9] is not None and r[11] is not None]
        ids = [r[1] for r in rows]
        told = dict(con.execute("SELECT signal_id,(detail->>'signal_ms')::float8 FROM strategy_signal_details WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) AND signal_id=ANY(%s) AND detail ? 'signal_ms'",
                                (*key, symbol, ids)).fetchall()) if ids else {}
        found, example = {}, {}
        for r in rows:
            for f in faults(p, r, told.get(r[1]), key[0] in MOVED, key[0] in BASKET):
                found[f] = found.get(f, 0) + 1
                example.setdefault(f, f"{r[0]} {r[3]:%Y-%m-%d %H:%M:%S}")
        why = "; ".join(f"{FAULTS[f]}: {n} ({example[f]})" for f, n in sorted(found.items(), key=lambda x: -x[1]))
        few = {f for f, n in found.items() if f == "passed" and key[0] in SECONDS and n <= FEW * len(rows)}
        yield check("TRADES", f"{key[0]}-{key[1]}", f"{key[0]} {key[1]}", len(rows), max((n for f, n in found.items() if f not in few), default=0), why) | {"faults": found}


# ------------------------------------------------------------------ statistics

def of_statistics(con, symbol, rng):
    """The stored trades of a strategy's default setting against ``whole_history`` of its record."""
    for key in journals(con, symbol):
        rows = con.execute("""SELECT name,metrics->'whole_history',metrics->'holdout' FROM strategy_config_stats WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) AND config='*'
                              AND (metrics->'whole_history'->>'trades')::int>0 ORDER BY name""", (*key, symbol)).fetchall()
        if not rows:
            continue
        seen, bad, why = 0, 0, []
        for k in rng.permutation(len(rows)):
            if seen == NAMES:
                break
            name, whole, _ = rows[k]
            n, mean, n_old, mean_old = con.execute("""SELECT count(*),avg(net_pnl/notional)*1e4,count(*) FILTER (WHERE exit_ts<'2026-01-01Z'),avg(net_pnl/notional) FILTER (WHERE exit_ts<'2026-01-01Z')*1e4
              FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant)=(%s,%s,%s,%s)""", (*key, symbol, f"{name}_BASE")).fetchone()
            if not n:
                continue
            seen += 1
            told = whole["trades"], whole.get("net_bps")
            fits = any(abs(c - told[0]) <= max(2, .005 * told[0]) and (told[1] is None or abs(float(v) - told[1]) <= max(.3, .02 * abs(told[1]))) for c, v in ((n, mean), (n_old, mean_old)) if c)
            if not fits:
                bad += 1
                why.append(f"{name}: в таблице {told[0]} и {told[1]}, по сделкам {n} и {float(mean):.2f}")
        if seen:
            yield check("STATISTICS", f"{key[0]}-{key[1]}", f"{key[0]} {key[1]}: таблица и сделки", seen, bad, "; ".join(why[:3]))


# ------------------------------------------------------------------ links

def of_links(con, directory, symbol, now=None):
    from .journal_export import DERIVED
    now, home = now or time.time(), Path(directory)
    age = lambda f: (now - f.stat().st_mtime) / 3600 if f.exists() else 1e9      # noqa: E731
    keys = [k for k in journals(con, symbol) if k[0] not in DERIVED and con.execute("SELECT 1 FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) LIMIT 1", (*k, symbol)).fetchone()]
    known = json.loads((home / "audit-learning.json").read_text(encoding="utf-8")) if (home / "audit-learning.json").exists() else {"names": []}
    unread = [f"{a} {b}" for a, b in keys if [a, b] not in known["names"]]
    fresh = [k for k in unread if con.execute("SELECT updated_at>now()-interval '2 days' FROM strategy_journal_state WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*k.split(" "), symbol)).fetchone()[0]]
    yield check("LINKS", "learning", "Обучение видит каждый журнал сделок", len(keys), len(unread) - len(fresh), ("ждут следующего обучения: " + ", ".join(fresh)) if fresh else ", ".join(unread))
    for key, file, hours, text in (("learned", "audit-learning.json", 60, "Обучение проведено недавно"), ("minutes", "minutes.npz", 24 * 9, "Копия минут для расчётов не старше девяти дней")):
        h = age(home / file)
        yield check("LINKS", key, text, 1, h > hours, f"{h:.0f} ч назад")
    done = sorted((home / "hypotheses").glob("round-????.json"))
    h = age(done[-1]) if done else 1e9
    yield check("LINKS", "rounds", "Движок гипотез работает", len(done), h > 12, f"последний раунд {h:.0f} ч назад")
    for name, file in (("переводчики", "atoms.npz"), ("собранные переводчики", "made-atoms.npz"), ("другие биржи", "../outside/atoms.npz"), ("футпринт", "../footprint-atoms.npz")):
        f = home / "hypotheses" / file
        if not f.exists():
            yield check("LINKS", f"words {name}", f"Слова движка: {name}", 0, 1, "файла нет")
            continue
        with np.load(f) as z:
            words, x = z["words"].tolist(), z["atoms"]
            end = x[:, -2000:] if x.ndim == 2 else x
            dead = [w for w, v in zip(words, np.isfinite(end).any(axis=1)) if not v]
        yield check("LINKS", f"words {name}", f"Слова движка: {name}", len(words), len(dead), "молчат в последние недели: " + ", ".join(dead[:4]) if dead else "")


# ------------------------------------------------------------------ look

def look(directory, seed=None, symbol="BTCUSDT", dsn=None, log=print):
    import psycopg

    from . import data
    sys.stdout.reconfigure(encoding="utf-8")
    began, old = time.time(), load(directory)
    seed = int(seed) if seed is not None else int(began // 86400)
    rng, found, p = np.random.default_rng(seed), [], Prices(data.load(directory))
    with psycopg.connect(dsn or os.environ["POSTGRES_DSN"], autocommit=True) as con:
        con.execute("SET default_transaction_read_only=on")
        con.execute("SET statement_timeout='300s'")
        for part in (lambda: of_data(con, directory, symbol, rng, old), lambda: of_trades(con, p, symbol, rng), lambda: of_statistics(con, symbol, rng), lambda: of_links(con, directory, symbol)):
            try:
                for c in part():
                    found.append(c)
                    log("ok  " if c["ok"] else "BAD ", c["group"], c["text"], c["counted"], c["bad"], c["why"][:600], flush=True)
            except Exception as exc:                                             # one part that cannot look does not blind the others
                found.append(check("LINKS", f"observer {len(found)}", "Наблюдатель не смог проверить часть", 0, 1, repr(exc)[:200]))
                log("BAD  observer", repr(exc)[:400], flush=True)
    out = {"made_ms": int(time.time() * 1000), "seconds": round(time.time() - began), "seed": seed, "lost": next((c.pop("lost") for c in found if "lost" in c), old.get("lost") or {}), "checks": found}
    part = file_of(directory).with_suffix(".part")
    part.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, file_of(directory))
    return out


def due(directory, now=None):
    return (now or time.time()) - load(directory).get("made_ms", 0) / 1000 > EVERY


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "look":
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    look(*sys.argv[2:4])
