"""Closed-bar patterns on 1m/5m/15m/1h/4h/1d from the stream of closed minutes.

``PatternEngine.on_minute(row)`` takes one closed minute (``candles_1m`` columns
plus, when known, its footprint as ``row["levels"]``) and returns the patterns
of every timeframe bar that this minute closed. No database access: the
caller persists the events (``grid.pattern_events``).

Causality. A timeframe bar is evaluated once, when the minute that ends it is
processed (or, after a gap, when the first minute of a later period arrives);
its patterns use that bar and earlier bars only. ``known_at`` of an event is
the end of its bar: no consumer may use it earlier.

Footprint patterns need the footprint of every minute of the bar. A bar with a
minute without footprint (archive minutes whose raw footprint was pruned, the
partial bar after a restart) gets candle patterns only.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone

from . import pattern_library as pl

TIMEFRAMES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
FOOTPRINT_TFS = ("1m", "5m", "15m", "1h")
# Swing highs/lows (levels) on these timeframes; 1m swings are noise for levels.
SWING_TFS = ("5m", "15m", "1h", "4h", "1d")
SWING_LEFT = SWING_RIGHT = 2
HISTORY = 60
VWAP_TF = "5m"          # where the VWAP stretch is checked (session VWAP from minutes)
VWAP_SIGMA = 2.0
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def period_start(ts, minutes):
    ts = ts.astimezone(timezone.utc)
    n = int((ts - EPOCH).total_seconds() // 60)
    return EPOCH + timedelta(minutes=n - n % minutes)


def _bar_from_row(row):
    b, s = pl._f(row.get("buy_volume")), pl._f(row.get("sell_volume"))
    return {"open": pl._f(row["open"]), "high": pl._f(row["high"]), "low": pl._f(row["low"]),
            "close": pl._f(row["close"]), "buy_volume": b, "sell_volume": s,
            "delta": pl._f(row.get("delta"), b - s), "trade_count": int(pl._f(row.get("trade_count")))}


class _Series:
    def __init__(self, tf):
        self.tf = tf
        self.minutes = TIMEFRAMES[tf]
        self.bars = deque(maxlen=HISTORY)     # closed bars, oldest first
        self.pocs = deque(maxlen=5)
        self.cur = None                       # the open bar
        self.fp = {}                          # price -> [buy, sell] of the open bar
        self.fp_complete = True


class PatternEngine:
    def __init__(self, timeframes=tuple(TIMEFRAMES)):
        self.timeframes = tuple(timeframes)
        self.series = {}
        self.vwap = {}

    def _get(self, symbol, tf):
        key = (symbol, tf)
        if key not in self.series:
            self.series[key] = _Series(tf)
        return self.series[key]

    def warm(self, symbol, tf, bars):
        """Closed bars (oldest first, without footprint) to restore the history
        of one series after a restart. Emits nothing."""
        s = self._get(symbol, tf)
        for b in bars:
            s.bars.append(dict(b))

    def open_partial(self, symbol, tf, agg):
        """The open bar so far (aggregated minutes before the next one, without
        footprint) after a restart: its footprint patterns are skipped."""
        s = self._get(symbol, tf)
        s.cur = {k: pl._f(agg[k]) for k in ("open", "high", "low", "close", "buy_volume", "sell_volume", "delta")}
        s.cur.update(ts=agg["ts"], minutes=int(agg["minutes"]), trade_count=int(pl._f(agg["trade_count"])),
                     end=agg["ts"] + timedelta(minutes=s.minutes), partial_start=True)
        s.fp, s.fp_complete = {}, False

    def on_minute(self, row):
        """Events of the bars this minute closes: list of dicts
        {symbol, tf, ts, known_at, pattern}."""
        symbol = row["symbol"]
        ts = row["ts"].astimezone(timezone.utc)
        minute = _bar_from_row(row)
        fp = row.get("levels")
        out = []
        for tf in self.timeframes:
            s = self._get(symbol, tf)
            start = period_start(ts, s.minutes)
            if s.cur is not None and s.cur["ts"] != start:
                # A gap: the previous period never got its last minute.
                out += self._close(symbol, s)
            if s.cur is None:
                s.cur = dict(minute, ts=start, minutes=0, end=start + timedelta(minutes=s.minutes))
                s.fp, s.fp_complete = {}, True
                # The first bar after a start is partial unless it starts here.
                if ts != start:
                    s.fp_complete = False
                    s.cur["partial_start"] = True
            else:
                c = s.cur
                c["high"] = max(c["high"], minute["high"])
                c["low"] = min(c["low"], minute["low"])
                c["close"] = minute["close"]
                for k in ("buy_volume", "sell_volume", "delta"):
                    c[k] += minute[k]
                c["trade_count"] += minute["trade_count"]
            s.cur["minutes"] += 1
            if fp:
                for x in fp:
                    p = pl._f(x["price"])
                    acc = s.fp.setdefault(p, [0.0, 0.0])
                    acc[0] += pl._f(x.get("buy_volume"))
                    acc[1] += pl._f(x.get("sell_volume"))
            elif minute["buy_volume"] + minute["sell_volume"] > 0:
                s.fp_complete = False
            if ts + timedelta(minutes=1) >= s.cur["end"]:
                out += self._close(symbol, s)
        if VWAP_TF in self.timeframes:
            state = self.vwap.setdefault(symbol, pl.SessionVWAP()).update(minute, ts.date())
            out += self._vwap_events(symbol, out, state)
        return out

    @staticmethod
    def _vwap_events(symbol, out, state):
        """Close of a 5m bar >= VWAP_SIGMA session sigmas from the session VWAP:
        the mean-reversion anchor (direction back toward VWAP)."""
        closes = [e["ts"] for e in out if e["tf"] == VWAP_TF]
        z = state.get("close_sigma")
        if not closes or z is None or abs(z) < VWAP_SIGMA:
            return []
        ts = max(closes)
        p = pl.Pattern("vwap_stretch", -1 if z > 0 else 1, abs(z), state["vwap"], dict(state))
        return [{"symbol": symbol, "tf": VWAP_TF, "ts": ts,
                 "known_at": ts + timedelta(minutes=TIMEFRAMES[VWAP_TF]), "pattern": p}]

    def _close(self, symbol, s):
        bar = s.cur
        s.cur = None
        fp = [{"price": p, "buy_volume": b, "sell_volume": v} for p, (b, v) in sorted(s.fp.items())]
        complete_fp = s.fp_complete and bool(fp)
        bars = list(s.bars) + [bar]
        pats = list(pl.candle_patterns(bars))
        stats = pl.bar_statistics(bars)
        vz = (stats.get("volume") or {}).get("z")
        d = pl.delta_divergence(bars)
        if d is not None:
            pats.append(d)
        poc = pl._f(pl.footprint_poc(fp)) if complete_fp else None
        if complete_fp and s.tf in FOOTPRINT_TFS:
            pats += pl.footprint_patterns(bars, fp, volume_z=vz)
            s.pocs.append(poc)
            m = pl.poc_migration(list(s.pocs))
            if m is not None:
                pats.append(m)
        elif s.tf in FOOTPRINT_TFS:
            s.pocs.clear()      # migration needs consecutive known POCs
        if s.tf == "1d" and complete_fp:
            pats += pl.volume_nodes(fp)
        if s.tf in SWING_TFS:
            pats += _swing(bars)
        if vz is not None and abs(vz) >= 3:
            pats.append(pl.Pattern("volume_spike", 1 if bar["delta"] > 0 else -1 if bar["delta"] < 0 else 0,
                                   vz, bar["close"], {"volume_z": vz,
                                                      "delta_z": (stats.get("delta") or {}).get("z")}))
        stored = {k: bar[k] for k in ("ts", "open", "high", "low", "close", "buy_volume", "sell_volume",
                                      "delta", "trade_count", "minutes")}
        s.bars.append(stored)
        coverage = {"minutes": bar["minutes"], "expected_minutes": s.minutes, "footprint": complete_fp}
        out = []
        for p in pats:
            feats = dict(p.features)
            feats["bar"] = coverage
            out.append({"symbol": symbol, "tf": s.tf, "ts": bar["ts"], "known_at": bar["end"],
                        "pattern": pl.Pattern(p.pattern, p.direction, p.strength, p.price, feats)})
        return out


def _swing(bars, left=SWING_LEFT, right=SWING_RIGHT):
    """The pivot ``right`` bars before the last one, confirmed by this close."""
    if len(bars) < left + right + 1:
        return []
    i = len(bars) - 1 - right
    piv = bars[i]
    before, after = bars[i - left:i], bars[i + 1:]
    out = []
    if all(pl._f(piv["high"]) > pl._f(b["high"]) for b in before + after):
        out.append(pl.Pattern("swing_high", -1, 1.0, pl._f(piv["high"]), {"pivot_ts": piv["ts"].isoformat()}))
    if all(pl._f(piv["low"]) < pl._f(b["low"]) for b in before + after):
        out.append(pl.Pattern("swing_low", 1, 1.0, pl._f(piv["low"]), {"pivot_ts": piv["ts"].isoformat()}))
    return out
