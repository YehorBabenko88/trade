"""Fixed BTCUSDT experiments. Run against a local minute snapshot, without publishing trades.

python -m strategy_audit.run_channel_sweep <snapshot-directory> <output-json>
"""

from datetime import datetime, timezone
import itertools
import json
from pathlib import Path
import sys

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from . import data, engine, evaluate


FRAMES = (1, 3, 5, 15, 30, 60, 120, 240, 360, 720, 1440, data.WEEK_MIN)
WINDOWS = (12, 24)
REWARDS = (1.5, 2.5)


def bars_for(m, frame):
    if frame == 1:
        return {**m, "i1": np.arange(1, len(m["t"]) + 1)}
    return data.resample(m, frame)


def setups(bars, window, frame):
    """Use a prior channel and true range, followed by one completed trigger bar."""
    high, low, close = (bars[key] for key in ("h", "l", "c"))
    if len(close) <= window + 1:
        return
    j = np.arange(window + 1, len(close))
    upper = sliding_window_view(high[1:-1], window).max(axis=1)
    lower = sliding_window_view(low[1:-1], window).min(axis=1)
    tr = np.maximum(high[1:] - low[1:], np.maximum(high[1:] - close[:-1], close[:-1] - low[1:]))
    atr = sliding_window_view(tr[:-1], window).mean(axis=1)
    continuous = bars["t"][j] - bars["t"][j - window - 1] == (window + 1) * frame * data.MIN
    close_position = (close[j] - low[j]) / np.maximum(high[j] - low[j], 1e-12)
    momentum = np.where((close[j] > upper + .1 * atr) & (close_position >= .7), 1,
                        np.where((close[j] < lower - .1 * atr) & (close_position <= .3), -1, 0))
    failed_long = (low[j] < lower - .1 * atr) & (close[j] > lower) & (close_position >= .7)
    failed_short = (high[j] > upper + .1 * atr) & (close[j] < upper) & (close_position <= .3)
    failed = np.where(failed_long & ~failed_short, 1, np.where(failed_short & ~failed_long, -1, 0))
    for name, sides in (("channel_break", momentum), ("failed_channel_break", failed)):
        valid = continuous & (atr > 0) & (sides != 0)
        yield name, j[valid], sides[valid], atr[valid]


def fills(m, bars, frame, j, side, atr, reward):
    idx = bars["i1"][j]
    decision = bars["t"][j] + frame * data.MIN
    valid = (idx < len(m["t"])) & (m["t"][np.minimum(idx, len(m["t"]) - 1)] == decision)
    idx, j, side, atr = idx[valid], j[valid], side[valid], atr[valid]
    opening = m["o"][idx]
    stop_dist = np.maximum(atr, opening * .002)
    stop = opening - side * stop_dist
    target = opening + side * stop_dist * reward
    hold = min(frame * 12, 4 * data.WEEK_MIN)
    trades = engine.simulate(m, idx, side, stop, target, hold, history=frame)
    assert np.array_equal(m["t"][trades.entry], bars["t"][j[trades.signal]] + frame * data.MIN)
    assert not np.any(trades.entry[1:] <= trades.exit[:-1])
    assert np.all(trades.net[trades.reason == engine.TP] >= .01 - 1e-10)
    return trades


def utc(stamp):
    return datetime.fromtimestamp(int(stamp) / 1000, timezone.utc).isoformat()


def metrics(m, trades):
    truncated = ((trades.exit == len(m["t"]) - 1) & (trades.reason == engine.TIME)
                 & (trades.exit - trades.entry + 1 < trades.hold))
    clean = trades.take((trades.reason != engine.GAP) & ~truncated)
    return evaluate.describe(m, clean) | {"sum_usdt_at_100": float(100 * clean.net.sum()), "gap_or_end": len(trades) - len(clean)}


def main(directory, path):
    m = data.load(directory)
    # Avoid the active candle and one minute of ingestion overlap.
    before = int(datetime.now(timezone.utc).timestamp() * 1000) // data.MIN * data.MIN - data.MIN
    m = {key: values[m["t"] < before] for key, values in m.items()}
    cutoff = evaluate.ms(evaluate.HOLDOUT)
    embargo = evaluate.ms("2025-12-30")
    probe = int(np.searchsorted(m["t"], cutoff))
    prefix = {key: values[:probe] for key, values in m.items()}
    result = []
    for frame in FRAMES:
        bars = bars_for(m, frame)
        past = bars_for(prefix, frame)
        for window in WINDOWS:
            for full, truncated in zip(setups(bars, window, frame), setups(past, window, frame), strict=True):
                name, j, side, atr = full
                assert name == truncated[0]
                k = bars["t"][j] + frame * data.MIN <= cutoff
                assert all(np.array_equal(a[k], b) for a, b in zip(full[1:], truncated[1:]))
                for reward in REWARDS:
                    trades = fills(m, bars, frame, j, side, atr, reward)
                    result.append(dict(
                        name=name, frame_minutes=frame, window_bars=window, reward_r=reward,
                        signals=len(j), whole=metrics(m, trades),
                        earlier=metrics(m, trades.take(m["t"][trades.exit] < embargo)),
                        later=metrics(m, trades.take(m["t"][trades.entry] >= cutoff)),
                    ))
        print(f"{frame} minutes: {len(result)} combinations complete", flush=True)
    Path(path).write_text(json.dumps(dict(first=utc(m["t"][0]), last=utc(m["t"][-1]),
                                         minutes=len(m["t"]), missing=int(np.sum(np.diff(m["t"]) // data.MIN - 1)),
                                         results=result), indent=2, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
