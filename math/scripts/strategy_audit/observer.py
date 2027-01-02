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

import csv
import gzip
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
TRADES_FILE = "https://public.bybit.com/trading/{0}/{0}{1}.csv.gz"
AGENT = {"User-Agent": "market-data-reader/1.0"}
DAYS, TRADES, NAMES = 6, 1500, 6
TICK, NEAR, CENT = .5, 3e-4, .011                         # a tick of early years; slippage inside a price; rounding of 100 USD
BOOK_FROM = "2023-01-19"                                  # the first whole day of the archive of the book
WORSE = .02
GONE = {"2020-03-28": 3}                                  # minutes the archive of trades does not hold: only the exchange's candle is left, without buyers and sellers
PARTLY = {"moving_exits", "learned_filter"}               # of their trades only a part is stored: the page shows examples, the table counts all
NO_FUNDING = {"legacy_grid", "volatility_harvest", "poc_reversion"}        # the first journals never counted it (under 1 bp per trade on average); all later ones must
CUT, CUT_COSTS = 30 * DAY, .0055                          # a trade of another journal valued after 30 days keeps the fee of its real exit: up to 0.53 % apart, 0.002 % on average
CHEAPEST, DEAREST = .0003, .0021                          # both sides together: maker twice; taker and slippage twice, on a price that moved
MOVED = {"moving_exits", "learned_filter"}                # their stop is not where it was set at the entry
BASKET = {"grid_baskets"}                                 # one row is one order of a grid: target and stop are those of the basket
FEW = .005                                                # of the trades told by the second: the book is known in steps, a thrust between two of them is not seen
PAIRS, PARTS, CHANCE = {"hedge_pairs"}, {"winners_losers"}, 4.5
SECONDS = {"second_scalper", "flow_scalp", "learned_filter", "book_tape_scalp", "density_bounce", "tape_patterns"}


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


def traded(symbol, day):
    """{minute: (high, low, volume)} of the exchange's own file of trades of a finished day."""
    out = {}
    with urllib.request.urlopen(urllib.request.Request(TRADES_FILE.format(symbol, day), headers=AGENT), timeout=120) as r, gzip.open(r, "rt", encoding="ascii") as f:
        for row in csv.DictReader(f):
            k, px, size = int(float(row["timestamp"]) // 60) * MIN, float(row["price"]), float(row["size"])
            h, l, v = out.get(k, (px, px, 0.0))                                  # noqa: E741
            out[k] = max(h, px), min(l, px), v + size
    return out


# ------------------------------------------------------------------ data

def told_apart(ours, symbol, day, off, known, get=traded):
    """The minutes of ``off`` that are our fault. The exchange's candles and its file of trades contradict each other on some days (February to
    April 2021 above all); ours come from the file. Asked once per day: ``known`` keeps {day: minutes in which the two differ}."""
    if not off or known.get(day) == len(off):
        return []
    try:
        file = get(symbol, day)
    except OSError:                                                              # no answer is no excuse: the difference stands
        return off
    bad = [t for t in off if t not in file or abs(ours[t][1] - file[t][0]) > .01 or abs(ours[t][2] - file[t][1]) > .01 or abs(ours[t][4] - file[t][2]) > .001 * file[t][2] + .01]
    if not bad:
        known[day] = len(off)
    return bad


def same_minutes(ours, theirs):
    """Minutes of ours that contradict theirs in price (a tick) or volume (one per thousand and one unit).

    A candle of the exchange begins at the close before it, ours at its first trade: their high and low may be that opening. The last of
    several trades of the same instant is not known from the archive: our close must only be a price of their minute. A trade at the very border
    of two minutes may be counted in either: what one has too little its neighbour then has too much."""
    bad, odd = [], {}
    for t, (_, h, l, c, v) in ours.items():                                      # noqa: E741
        k = theirs.get(t)
        if k is None or abs(max(h, k[0]) - k[1]) > TICK or abs(min(l, k[0]) - k[2]) > TICK or not k[2] - TICK <= c <= k[1] + TICK:
            bad.append(t)
        elif abs(v - k[4]) > .001 * k[4] + .01:
            odd[t] = v - k[4]
    return sorted(bad + [t for t, d in odd.items() if not any(abs(d + odd.get(t + n, np.inf)) < .01 for n in (-MIN, MIN))])


def minutes_of(con, symbol, start, end):
    rows = con.execute("""SELECT (extract(epoch FROM ts)*1000)::bigint,open,high,low,close,buy_volume+sell_volume FROM candles_1m
                          WHERE symbol=%s AND ts>=to_timestamp(%s) AND ts<to_timestamp(%s) AND quality_status<>'DEGRADED'""", (symbol, start / 1000, end / 1000)).fetchall()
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


def of_data(con, directory, symbol, rng, old, get=klines, file=traded):
    one = lambda sql, *a: con.execute(sql, a).fetchone()                         # noqa: E731
    now = int(time.time() * 1000)
    last = now // DAY * DAY - DAY                                                # yesterday may still be loading: days before it are finished
    n, bad = one("""SELECT count(*),count(*) FILTER (WHERE open IS NULL OR high<greatest(open,close,low) OR low>least(open,close) OR buy_volume<0 OR sell_volume<0
                    OR abs(delta-(buy_volume-sell_volume))>1e-6) FROM candles_1m WHERE symbol=%s""", symbol)
    yield check("DATA", "candles", "Свечи: максимум, минимум и дельта сходятся", n, bad)
    known = lost(con, symbol, last, dict(old.get("lost") or {}), get)
    gone = {k: v[1] for k, v in known.items() if v[1] and v[1] != GONE.get(k)}
    yield check("DATA", "lost", "Пропущенные минуты, в которых на бирже были сделки (кроме трёх известных в марте 2020)", sum(1440 - v[0] for v in known.values()), sum(gone.values()), ", ".join(f"{k}: {v}" for k, v in sorted(gone.items(), key=lambda x: -x[1])[:5])) | {"lost": known}
    first = one("SELECT (extract(epoch FROM min(ts))*1000)::bigint FROM candles_1m WHERE symbol=%s", symbol)[0] // DAY + 1
    days = sorted({int(d) * DAY for d in rng.integers(first, last // DAY, DAYS)} | {last - DAY})
    with np.load(Path(directory) / "minutes.npz") as f:
        t, copy = f["t"], {k: f[k] for k in "ohlcv"}
    count = differ = prints = wrong = rows = apart = 0
    where, where2, where3, own = [], [], [], dict(old.get("own") or {})
    for d in days:
        ours, theirs = minutes_of(con, symbol, d, d + DAY), get(symbol, d, d + DAY)
        off = told_apart(ours, symbol, day_text(d), same_minutes(ours, theirs), own, file)
        count, differ = count + len(ours), differ + len(off)
        where += [f"{day_text(d)}: {len(off)}"] if off else []
        # the levels of an hour are stored as single precision; an hour with a minute the live collection knows only in part is left out
        fp = con.execute("""SELECT count(*),count(*) FILTER (WHERE abs(b.v-c.v)>.01+1e-4*c.v OR abs(b.d-c.d)>.01+1e-4*c.v OR abs(b.levels-c.v)>.05+1e-3*c.v OR b.low<c.low-%s OR b.high>c.high+%s) FROM
                            (SELECT ts,buy_volume+sell_volume v,buy_volume-sell_volume d,low,high,(SELECT sum(x) FROM unnest(buys||sells) x) levels FROM cluster_bars
                             WHERE symbol=%s AND tf='1h' AND ts>=to_timestamp(%s) AND ts<to_timestamp(%s)) b
                            JOIN (SELECT date_trunc('hour',ts) h,sum(buy_volume+sell_volume) v,sum(delta) d,min(low) low,max(high) high FROM candles_1m WHERE symbol=%s AND ts>=to_timestamp(%s) AND ts<to_timestamp(%s)
                             GROUP BY 1 HAVING bool_and(quality_status<>'DEGRADED')) c ON c.h=b.ts""", (TICK, TICK, symbol, d / 1000, (d + DAY) / 1000, symbol, d / 1000, (d + DAY) / 1000)).fetchone()
        prints, wrong = prints + fp[0], wrong + fp[1]
        where2 += [f"{day_text(d)}: {fp[1]}"] if fp[1] else []
        if d + DAY <= t[-1]:
            a, b = np.searchsorted(t, (d, d + DAY))
            mine = {int(x): k for k, x in enumerate(t[a:b], a)}                  # the copy holds the candles of the exchange
            off = sum(x not in mine or any(abs(copy[c][mine[x]] - v[q]) > (TICK if c != "v" else .001 * v[q] + .01) for q, c in enumerate("ohlcv")) for x, v in theirs.items())
            rows, apart = rows + len(theirs), apart + off
            where3 += [f"{day_text(d)}: {off}"] if off else []
    yield check("DATA", "exchange", f"Свечи совпадают с биржей ({len(days)} случайных дней)", count, differ, "; ".join(where)) | {"own": own}
    yield check("DATA", "footprint", "Кластеры часа дают объём и дельту своих минут (те же дни)", prints, wrong, "; ".join(where2))
    yield check("DATA", "copy", "Копия для расчётов совпадает с биржей (те же дни)", rows, apart, "; ".join(where3))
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
    n, bad, late = one("""SELECT count(*),count(*) FILTER (WHERE quality_status NOT IN ('GOOD','ARCHIVE')),extract(epoch FROM now()-max(ts))/60 FROM candles_1m
                          WHERE symbol=%s AND ts>now()-interval '24 hours'""", symbol)
    yield check("DATA", "live", "Живой сбор: последние сутки", n, late > 10 or bad > .02 * n, f"не полных минут {bad}, последняя {late:.0f} мин назад")


# ------------------------------------------------------------------ trades

def journals(con, symbol):
    """Every (strategy, version) that has a trade, those of the live system too."""
    from .journal_export import _distinct
    return sorted(r[:2] for r in _distinct(con, "strategy_id,strategy_version,symbol") if r[2] == symbol)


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

    def knows(self, when):
        """A live strategy trades on after the last minute of the research copy: such a trade is judged once the copy is renewed."""
        return when.timestamp() * 1000 < self.t[-1] + MIN

    def at(self, ms):
        k = int(np.searchsorted(self.t, ms // MIN * MIN))
        return k if k < len(self.t) and self.t[k] == ms // MIN * MIN else -1


FAULTS = {"minute": "минуты входа или выхода нет в истории", "entry": "вход по цене, которой не было", "exit": "выход по цене, которой не было", "order": "выход раньше входа", "future": "сигнал позже входа",
          "sides": "тейк или стоп не на своей стороне", "passed": "цена прошла тейк или стоп раньше выхода", "result": "результат не равен ценам", "costs": "издержки не сходятся"}


def faults(p, r, signal_ms=None, moved=False, basket=False, half=False, funded=None, free_ms=None, cut=False):
    """What is impossible about one closed trade, a row of ``COLUMNS``.

    ``half``: one half may have been taken earlier at a better price. ``funded``: the journal counts funding (True), does not (False), or
    mixes journals of both kinds (None). ``free_ms``: from then on the rule was allowed to move target and stop (the other leg of a pair was gone).
    ``cut``: may have been valued before its real exit."""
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
    nearest = max(p.h[i], p.c[i - 1]) if s > 0 else min(p.l[i], p.c[i - 1])       # not the close: a wild minute ends far from where it was
    if not inside(px, i, j if averaged else i) and not 0 < s * (px / nearest - 1) < WORSE:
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
        # after the first half was taken the rest runs on without a target; a target "one per cent after funding" goes on with the funding paid: where it was met counts
        goal, stop = out if reason == "TP" else None if half else tp, sl if reason in ("SL", "LIQ") else None
        if (tp is not None and s * (tp - px) < -TICK) or (stop is not None and s * (px - stop) < -TICK):
            bad.append("sides")
        end = j - 1
        if free_ms is not None and free_ms < b:
            end, goal, stop = min(end, p.at(free_ms)), tp, sl
        if end > i + 1:
            hi, lo = p.h[i + 1:end].max(), p.l[i + 1:end].min()
            good, worst = (hi, lo) if s > 0 else (lo, hi)
            beyond = px * NEAR + TICK
            if (goal is not None and s * (good - goal) > beyond) or (stop is not None and s * (stop - worst) > beyond):
                bad.append("passed")
    if abs(gross - usd * s * (out / px - 1)) > CENT * usd / 100:
        first = px * (1 + s * (2 * gross / usd - s * (out / px - 1)))            # where the half must have been taken, if it was
        if not (half and s * (first - px) > 0 and inside(first, i, j)):
            bad.append("result")
    funding = usd * s * (p.paid[j] - p.paid[i]) / px
    least, most = CHEAPEST * usd, DEAREST * usd * max(1, out / px)
    slack = CENT * usd / 100 + abs(funding) * .02 + usd * 1e-3 * (abs(p.paid[min(j + 1, len(p.t) - 1)] - p.paid[j - 1]) > 0 or p.paid[i] != p.paid[i - 1])          # at the very minute of a payment either is right
    if cut and b - a == CUT:
        slack += CUT_COSTS * usd
    if abs(net - (gross - fees)) > CENT * usd / 100 or not any(least - slack <= fees - x <= most + slack for x in {True: (funding,), False: (0,), None: (funding, 0)}[funded]):
        bad.append("costs")
    return bad


def pair_faults(p, r, legs):
    """A result of several legs, shown as one row: each leg must be possible, and together they must give the row."""
    bad = set()
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)              # noqa: E731
    over = min(g["leave_ms"] for g in legs)
    for g in legs:
        bad.update(faults(p, (r[0], None, "LONG" if g["side"] > 0 else "SHORT", at(g["enter_ms"]), g["price"], 100., g["tp"], g["sl"], at(g["leave_ms"]), g["exit"], g["why"],
                              100 * g["gross"], 100 * (g["gross"] - g["net"]), 100 * g["net"]), funded=True, free_ms=over))
    if abs(sum(g["gross"] for g in legs) * r[5] - r[11]) > CENT * r[5] / 100:
        bad.add("result")
    if abs(sum(g["net"] for g in legs) * r[5] - r[13]) > CENT * r[5] / 100 or abs(r[11] - r[12] - r[13]) > CENT * r[5] / 100:
        bad.add("costs")
    return sorted(bad)


def judge_row(p, key, r, told):
    """Faults of a stored row by the rules of the journal the trade comes from: a journal that only chose trades of others tells whose they are."""
    told = told or {}
    if told.get("legs"):
        return pair_faults(p, r, told["legs"])
    origin = told.get("source") or key[0]
    variant, r = r[0], (told.get("source_variant") or r[0], *r[1:])
    # a moved exit is a new trade with its own stop and all costs, whatever journal its entry comes from
    moving = key[0] == "moving_exits" or key[0] == "learned_filter" and variant.endswith("_MOVING")
    return faults(p, r, told.get("signal_ms"), moving or origin in MOVED, origin in BASKET, (told.get("setting") or "").endswith("/half"), True if moving else None if origin == "learned_filter" else origin not in NO_FUNDING, told.get("free_ms"), "source" in told)


def told_of(con, key, symbol, ids):
    return dict(con.execute("""SELECT signal_id,jsonb_build_object('signal_ms',detail->'signal_ms','setting',detail->'setting','source',detail->'source','source_variant',detail->'source_variant',
                               'source_version',detail->'source_version','source_id',detail->'source_id','legs',detail->'legs','free_ms',detail->'free_ms') FROM strategy_signal_details
                               WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) AND signal_id=ANY(%s) AND detail ? 'signal_ms'""", (*key, symbol, ids)).fetchall()) if ids else {}


def same_trade(a, b):
    """Two rows of one trade: entry, side, exit moment and result before costs; the price of the exit may be told as the mean of two halves."""
    return a[2:5] == b[2:5] and a[8] == b[8] and abs(a[11] / a[5] - b[11] / b[5]) < 1e-6


def by_origin(con, p, symbol, r, told):
    """Faults of a trade that a journal only chose, read from the journal it comes from, where its setting is known; None when it is not there."""
    told = told or {}
    if not (told.get("source") and told.get("source_version") and str(told.get("source_id") or "").isdigit()):
        return None
    key, number = (told["source"], told["source_version"]), int(told["source_id"])
    row = con.execute(f"SELECT {COLUMNS} FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant,level_id)=(%s,%s,%s,%s,%s)", (*key, symbol, told.get("source_variant"), number)).fetchone()
    if row is None or not same_trade(row, r):
        return None
    return judge_row(p, key, row, told_of(con, key, symbol, [number]).get(number))


def of_trades(con, p, symbol, rng):
    from .journal_export import _distinct
    for key in journals(con, symbol):
        variants = [r[0] for r in _distinct(con, "variant", "(strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*key, symbol))]
        if not variants:
            continue
        rows = [r for r in drawn(con, key, symbol, variants, rng) if r[8] is not None and r[9] is not None and r[11] is not None and p.knows(r[8])]
        ids = [r[1] for r in rows]
        told = told_of(con, key, symbol, ids)
        found, example, quick = {}, {}, [0, 0]                                   # rows told by the second, and those of them that passed an exit
        for r in rows:
            wrong, by_second = judge_row(p, key, r, told.get(r[1])), ((told.get(r[1]) or {}).get("source") or key[0]) in SECONDS
            if wrong and set(wrong) <= {"exit", "passed", "result"}:              # its own costs and times are judged here in any case
                origin = by_origin(con, p, symbol, r, told.get(r[1]))
                wrong = wrong if origin is None else origin
            quick[0] += by_second
            quick[1] += by_second and "passed" in wrong
            for f in wrong:
                found[f] = found.get(f, 0) + 1
                example.setdefault(f, f"{r[0]} {r[3]:%Y-%m-%d %H:%M:%S}")
        why = "; ".join(f"{FAULTS[f]}: {n} ({example[f]})" for f, n in sorted(found.items(), key=lambda x: -x[1]))
        forgiven = quick[1] if quick[1] <= max(1, FEW * quick[0]) else 0
        yield check("TRADES", f"{key[0]}-{key[1]}", f"{key[0]} {key[1]}", len(rows), max((n - (forgiven if f == "passed" else 0) for f, n in found.items()), default=0), why) | {"faults": found}


# ------------------------------------------------------------------ statistics

def in_pairs(con, key, symbol, name):
    """[(pairs, mean result)] of 2026 of a journal that stores every leg by itself: the record counts pairs. The number of a leg holds the minute its pair began."""
    first = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()) // 60
    return con.execute("""SELECT count(*),avg(net)*1e4 FROM (SELECT sum(net_pnl/notional) net FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant)=(%s,%s,%s,%s)
                          AND level_id>=%s GROUP BY level_id/100) x""", (*key, symbol, f"{name}_WF", first * 1_000_000)).fetchall()


def of_parts(con, key, symbol, name, whole, late):
    """[fault] of a journal that tells of each trade which part of its record it belongs to. Of more than a thousand trades it stores a thousand:
    their mean may differ from the record by chance (``CHANCE`` standard errors)."""
    found = {k: (int(n), float(x), float(sd or 0)) for k, n, x, sd in con.execute("""SELECT d.detail->>'part',count(*),avg(t.net_pnl/t.notional)*1e4,stddev_samp(t.net_pnl/t.notional)*1e4 FROM strategy_journal_trades t
        JOIN strategy_signal_details d ON (d.strategy_id,d.strategy_version,d.symbol,d.signal_id)=(t.strategy_id,t.strategy_version,t.symbol,t.level_id)
        WHERE (t.strategy_id,t.strategy_version,t.symbol,t.variant)=(%s,%s,%s,%s) GROUP BY 1""", (*key, symbol, name)).fetchall()}
    sampled, bad = sum(v[0] for v in found.values()) >= 1000, []
    for part, told in (("whole_history", whole), ("holdout", late)):
        n, mean, sd = found.get(part, (0, 0., 0.))
        if not told or not told.get("trades") and not n:
            continue
        slack = max(.3, .02 * abs(told.get("net_bps") or 0), CHANCE * sd / max(n, 1) ** .5 if sampled else 0)
        if (n > told["trades"] if sampled else n != told["trades"]) or n and abs(mean - told["net_bps"]) > slack:
            bad.append(f"{name}: в таблице {told['trades']} и {told.get('net_bps')}, по сделкам {n} и {mean:.2f}")
    return bad if found else None


def of_statistics(con, symbol, rng):
    """(A grid of three orders tells its result in parts of the whole budget, filled or not.) The stored trades of a strategy against its record: ``whole_history`` of the default setting or, where a journal has none, 2026."""
    for key in journals(con, symbol):
        if key[0] in PARTLY:
            continue
        rows = con.execute("""SELECT name,metrics->'whole_history',metrics->'holdout' FROM strategy_config_stats WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s) AND config='*'
                              AND coalesce(metrics->'whole_history'->>'trades',metrics->'holdout'->>'trades')::int>0 ORDER BY name""", (*key, symbol)).fetchall()
        seen, bad, why = 0, 0, []
        for k in rng.permutation(len(rows)):
            if seen == NAMES:
                break
            name, whole, late = rows[k]
            if key[0] in PARTS:
                wrong = of_parts(con, key, symbol, name, whole, late)
                if wrong is not None:
                    seen, bad, why = seen + 1, bad + bool(wrong), why + wrong
                continue
            told, found = whole or late, []
            if key[0] in PAIRS:
                found += [(c, float(x)) for c, x in in_pairs(con, key, symbol, name) if c]
            for v in () if key[0] in PAIRS else (f"{name}_BASE", name, f"{name}_WF", f"{name}_BEST"):
                n, mean, n_old, mean_old, n_late, mean_late, budget = con.execute("""SELECT count(*),avg(net_pnl/notional)*1e4,count(*) FILTER (WHERE exit_ts<'2026-01-01Z'),avg(net_pnl/notional) FILTER (WHERE exit_ts<'2026-01-01Z')*1e4,
                    count(*) FILTER (WHERE entry_ts>='2026-01-01Z'),avg(net_pnl/notional) FILTER (WHERE entry_ts>='2026-01-01Z')*1e4,avg(net_pnl)*100
                    FROM strategy_journal_trades WHERE (strategy_id,strategy_version,symbol,variant)=(%s,%s,%s,%s)""", (*key, symbol, v)).fetchone()
                found += [(c, float(x)) for c, x in (((n, mean), (n_old, mean_old), (n, budget)) if whole else ((n_late, mean_late),)) if c]
            if not found:
                continue
            seen += 1
            if not any(abs(c - told["trades"]) <= max(2, .005 * told["trades"]) and (told.get("net_bps") is None or abs(x - told["net_bps"]) <= max(.3, .02 * abs(told["net_bps"]))) for c, x in found):
                bad += 1
                why.append(f"{name}: в таблице {told['trades']} и {told.get('net_bps')}, по сделкам " + ", ".join(f"{c} и {x:.2f}" for c, x in found[:3]))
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
    fresh = [k for k in unread if (con.execute("SELECT updated_at>now()-interval '2 days' FROM strategy_journal_state WHERE (strategy_id,strategy_version,symbol)=(%s,%s,%s)", (*k.split(" "), symbol)).fetchone() or [False])[0]]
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
    out = {"made_ms": int(time.time() * 1000), "seconds": round(time.time() - began), "seed": seed, "lost": next((c.pop("lost") for c in found if "lost" in c), old.get("lost") or {}),
           "own": next((c.pop("own") for c in found if "own" in c), old.get("own") or {}), "checks": found}
    part = file_of(directory).with_suffix(".part")
    part.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    data.replace(part, file_of(directory))
    return out


def told(directory):
    """What the page «Матдвижок» shows."""
    seen = load(directory)
    return {"made_ms": seen["made_ms"], "checks": [{k: c[k] for k in ("group", "text", "counted", "bad", "ok", "why")} for c in seen["checks"]]} if seen else None


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "look":
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    look(*sys.argv[2:4])
