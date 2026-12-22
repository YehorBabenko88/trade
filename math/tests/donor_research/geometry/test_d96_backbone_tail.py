"""D96 causal stage only; no full adapter, provider or owner-budget acceptance."""
import math
import random

import pytest
from math_research import _historical_geometry as stage


def _historical_reference(closes, window):
    # Original arithmetic/order from donor 072d2221, blob 7cf2b4064.
    # Reference only, not a second production implementation.
    logs = [math.log(p) for p in closes]
    returns = [logs[i] - logs[i - 1] for i in range(1, len(logs))]
    points = []
    for end in range(window, len(returns) + 1):
        segment = returns[end - window:end]
        avg = sum(segment) / window
        variance = sum((r - avg) ** 2 for r in segment) / window
        points.append((segment[-1], math.sqrt(variance), sum(segment)))
    return points


def _bits(points):
    return [[v.hex() for v in point] for point in points]


def test_exact_selected_windows():
    rng = random.Random(14696)
    for n in (3, 8, 17, 40, 64, 257):
        histories = (tuple(100 + i * .2 for i in range(n)),
                     tuple(100. for _ in range(n)),
                     tuple(1e-300 if i % 2 else 1e300 for i in range(n)),
                     tuple(10. ** rng.uniform(-300, 300) for _ in range(n)))
        for prices in histories:
            for window in (2, min(6, n - 1), n - 1):
                for cap in (1, 2, 7, n + 1):
                    want = _historical_reference(prices, window)[-cap:]
                    assert _bits(stage._backbone_tail(prices, window=window,
                                                      max_points=cap)) == _bits(want)


def test_prefix_and_window_boundary():
    prices = tuple(100 + math.sin(i / 3) for i in range(32))
    first = stage._backbone_tail(prices, window=8, max_points=100)
    extended = stage._backbone_tail(prices + (500., 200., 1000.),
                                    window=8, max_points=100)
    assert _bits(extended[:len(first)]) == _bits(first)
    assert len(stage._backbone_tail(prices, window=8, max_points=1)) == 1
    assert stage._backbone_tail((1., 2., 3.), window=2, max_points=7)


@pytest.mark.parametrize('bad', [0., -1., float('nan'), float('inf'), True, '1'])
def test_invalid_unselected_prefix_refused_before_log(bad, monkeypatch):
    prices = (bad,) + (100.,) * 63
    def no_log(_):
        pytest.fail('must refuse before any logarithm')
    monkeypatch.setattr(stage, 'log', no_log)
    with pytest.raises(ValueError):
        stage._backbone_tail(prices, window=4, max_points=7)


@pytest.mark.parametrize('window,cap', [(True,7),(2.0,7),(1,7),(64,7),(4,True),(4,0)])
def test_bad_internal_parameters(window, cap):
    with pytest.raises(ValueError):
        stage._backbone_tail((100.,) * 64, window=window, max_points=cap)


def test_only_needed_log_windows(monkeypatch):
    prices = tuple(100. + i for i in range(4096))
    logs = []
    def counted_log(p):
        logs.append(p)
        return math.log(p)
    monkeypatch.setattr(stage, 'log', counted_log)
    actual = stage._backbone_tail(prices, window=4, max_points=7)
    assert _bits(actual) == _bits(_historical_reference(prices, 4)[-7:])
    assert logs == list(prices[-11:])


def _reference_digest(symbol, timeframe, times, closes):
    import hashlib
    import json
    raw = json.dumps({"symbol": symbol, "timeframe": timeframe,
                      "timestamps": times, "closes": closes},
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def test_full_history_identity_includes_unselected_prefix():
    prices = tuple(100. + i for i in range(64))
    times = tuple(range(64))
    changed = (999.,) + prices[1:]
    for symbol, timeframe in (("BTCUSDT", "1m"), ('БТК"\\雪', 'μ\n😀')):
        a = stage._full_history_digest(symbol, timeframe, times, prices)
        b = stage._full_history_digest(symbol, timeframe, times, changed)
        assert a == _reference_digest(symbol, timeframe, times, prices)
        assert b == _reference_digest(symbol, timeframe, times, changed)
        assert a != b
    assert _bits(stage._backbone_tail(prices, window=4, max_points=7)) == _bits(
        stage._backbone_tail(changed, window=4, max_points=7))


def test_full_history_identity_binary64_and_escaping():
    prices = (1e-300, 1e300, math.nextafter(1., 2.), math.nextafter(0., 1.), 1.)
    times = (0, 1, 2, 2**53, 2**63 + 1)
    symbol, timeframe = 'X"\\\x00😀', 'µ\n'
    assert stage._full_history_digest(symbol, timeframe, times, prices) == _reference_digest(
        symbol, timeframe, times, prices)


@pytest.mark.parametrize('bad', [True, '1', 1.25, -1, 0, 2])
def test_strict_clock_refused_before_hash(bad, monkeypatch):
    def no_hash():
        pytest.fail('must refuse before creating digest')
    monkeypatch.setattr(stage, 'sha256', no_hash)
    with pytest.raises(ValueError):
        stage._full_history_digest('BTCUSDT', '1m', (0, bad, 2, 3), (1., 2., 3., 4.))


def test_full_history_digest_streams_without_changing_bytes(monkeypatch):
    import hashlib
    import json
    times = tuple(range(4096))
    prices = tuple(100. + i for i in times)
    raw = json.dumps({"symbol": "BTCUSDT", "timeframe": "1m", "timestamps": times,
                      "closes": prices}, separators=(",", ":"), allow_nan=False).encode("utf-8")
    chunks = []
    class Probe:
        def __init__(self):
            self.hash = hashlib.sha256()
        def update(self, part):
            chunks.append(len(part))
            self.hash.update(part)
        def hexdigest(self):
            return self.hash.hexdigest()
    monkeypatch.setattr(stage, 'sha256', Probe)
    assert stage._full_history_digest('BTCUSDT', '1m', times, prices) == hashlib.sha256(raw).hexdigest()
    assert sum(chunks) == len(raw)
    assert len(chunks) > 4096 and max(chunks) < 100
