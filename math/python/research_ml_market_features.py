"""Causal external-series and live-microstructure feature attachment for research ML.

Provenance: donor YehorBabenko88/strattester, branch feat/research-e2e-cli
(head b610591), path strattester/ml/market_features.py, blob
36ec9b7726afce5e93b5dcfdadb92f04bea66c8c (functions attach_external_series,
attach_live_microstructure). Numerical formulas are retained; Math validates finite values and explicit clocks.

Adaptation: rows are Math ``research_ml.FeatureRow`` records; the donor's
``known_at`` and explicit ``maturity_ms`` must both precede Math ``decision_ms``. Values are returned as
a read-only mapping like ``research_ml.build_feature_rows``. Observations are
caller-supplied (Grid history via the versioned adapter); nothing here reads
a market store or exchange.

Not ported: donor ``enrich_research_features`` (it depends on Strattester's
SMC/levels/volume-profile/volatility research modules, whose Math owners have
different, declared-availability contracts); see the triage owner decision.
"""
from dataclasses import replace
from types import MappingProxyType
import math

from research_ml import FeatureRow


def _clock(value):
    if type(value) is not int or not 0 <= value <= 2**53-1:
        raise ValueError('ML_OBSERVATION_CLOCK')
    return value


def _number(value):
    if type(value) not in (int, float) or not abs(value) <= 1e100 or not math.isfinite(value):
        raise ValueError('ML_OBSERVATION_NUMBER')
    return float(value)


def _value(observation, key, default=0.):
    return _number(observation.get(key, default))


def _rows(rows):
    rows = tuple(rows)
    previous = -1
    for row in rows:
        if type(row) is not FeatureRow:
            raise ValueError('ML_FEATURE_ROW')
        decision, available, maturity = map(_clock, (row.decision_ms, row.feature_available_hi_ms, row.feature_maturity_ms))
        if decision <= previous or max(available, maturity) >= decision:
            raise ValueError('ML_FEATURE_CLOCK')
        previous = decision
        _freeze(row.values)
    return rows


def _observations(observations):
    out = []
    for observation in observations:
        if type(observation) is not dict or 'known_at' not in observation or 'maturity_ms' not in observation:
            raise ValueError('ML_OBSERVATION_CLOCK_REQUIRED')
        item = dict(observation)
        _clock(item['known_at']); _clock(item['maturity_ms'])
        for key in ('t', 'open_time', 'funding_time'):
            if key in item and _clock(item[key]) > min(item['known_at'], item['maturity_ms']):
                raise ValueError('ML_OBSERVATION_EVENT_ORDER')
        out.append(item)
    return sorted(out, key=lambda x: (x['known_at'], x['maturity_ms']))


def _freeze(values):
    return MappingProxyType({key: _number(value) for key, value in values.items()})


def _attached(row, values, dependencies):
    return replace(row, values=_freeze(values),
                   feature_available_hi_ms=max([row.feature_available_hi_ms]+[x['known_at'] for x in dependencies]),
                   feature_maturity_ms=max([row.feature_maturity_ms]+[x['maturity_ms'] for x in dependencies]))


def attach_external_series(rows, *, open_interest=(), long_short_ratio=(), funding=(),
                           open_interest_bar_ms=300_000, long_short_bar_ms=300_000):
    """Attach caller-declared observations with explicit known_at and maturity_ms.

    Both dependency clocks must strictly precede the Math decision. Bar durations
    are checked configuration only; they never substitute for declared clocks.
    """
    if _clock(open_interest_bar_ms) == 0 or _clock(long_short_bar_ms) == 0:
        raise ValueError('ML_OBSERVATION_DURATION')
    series = [_observations(x) for x in (open_interest, long_short_ratio, funding)]
    # Validate all supplied values, including observations outside this slice.
    for observations, key in zip(series, ('value', 'long_short_ratio', 'rate')):
        for item in observations:
            if key not in item: raise ValueError('ML_OBSERVATION_VALUE_REQUIRED')
            value = _value(item, key)
            if key != 'rate' and value < 0: raise ValueError('ML_OBSERVATION_NUMBER')
    out = []
    for row in _rows(rows):
        values = dict(row.values); dependencies = []
        oi, ls, fd = [[x for x in observations if max(x['known_at'], x['maturity_ms']) < row.decision_ms]
                      for observations in series]
        if oi:
            cur = _value(oi[-1], 'value'); prev = _value(oi[-2], 'value') if len(oi)>1 else cur
            values['open_interest'] = cur
            values['open_interest_change'] = cur / prev - 1. if prev else 0.
            dependencies.extend(oi[-2:])
        if ls:
            values['long_short_ratio'] = _value(ls[-1], 'long_short_ratio'); dependencies.append(ls[-1])
        if fd:
            values['funding_rate'] = _value(fd[-1], 'rate'); dependencies.append(fd[-1])
        out.append(_attached(row, values, dependencies))
    return tuple(out)


def attach_live_microstructure(rows, snapshots=(), *, max_age_ms=15000):
    """Attach only snapshots known by row. Missing/stale data are explicit, never silently zero-valued."""
    snaps = _observations(snapshots)
    _clock(max_age_ms)
    for snapshot in snaps:
        for key, value in snapshot.items():
            if key in ('book_reset', 'book_gap', 'trade_gap'):
                if type(value) is not bool: raise ValueError('ML_OBSERVATION_FLAG')
            elif key not in ('known_at', 'maturity_ms', 't', 'open_time', 'funding_time'):
                if _number(value) < 0: raise ValueError('ML_OBSERVATION_NUMBER')
    out = []; j = -1

    def ratio(a, b): return a / b if b else 0.0

    def imb(a, b): return ratio(a - b, a + b)
    for row in _rows(rows):
        known = row.decision_ms
        while j + 1 < len(snaps) and snaps[j + 1]['known_at'] < known: j += 1
        values = dict(row.values)
        eligible = [x for x in snaps[:j+1] if x['maturity_ms'] < known]
        dependencies = []
        if not eligible:
            values.update({'micro_available': 0.0, 'micro_stale': 0.0, 'micro_age_ms': -1.0})
        else:
            s = eligible[-1]; sk = s['known_at']; age = known - sk
            dependencies = [s]
            if age > max_age_ms:
                values.update({'micro_available': 0.0, 'micro_stale': 1.0, 'micro_age_ms': float(age)})
            else:
                bid = _value(s, 'bid'); ask = _value(s, 'ask'); mid = (bid + ask) / 2 if bid and ask else 0.0
                b1 = _value(s, 'bid_depth_1'); a1 = _value(s, 'ask_depth_1')
                b5 = _value(s, 'bid_depth_5'); a5 = _value(s, 'ask_depth_5')
                b25 = _value(s, 'bid_depth_25'); a25 = _value(s, 'ask_depth_25')
                buy = _value(s, 'buy_volume'); sell = _value(s, 'sell_volume'); total = buy + sell
                lb = _value(s, 'large_buy_volume'); lsv = _value(s, 'large_sell_volume'); large = lb + lsv
                addb = _value(s, 'added_bid'); adda = _value(s, 'added_ask')
                remb = _value(s, 'removed_bid'); rema = _value(s, 'removed_ask')
                values.update({
                    'micro_available': 1.0, 'micro_stale': 0.0, 'micro_age_ms': float(age),
                    'micro_book_reset': float(bool(s.get('book_reset', False))),
                    'micro_book_gap': float(bool(s.get('book_gap', False))),
                    'micro_trade_gap': float(bool(s.get('trade_gap', False))),
                    'micro_spread_pct': ratio(ask - bid, mid),
                    'micro_depth_imbalance_1': imb(b1, a1), 'micro_depth_imbalance_5': imb(b5, a5),
                    'micro_depth_imbalance_25': imb(b25, a25),
                    'micro_trade_delta': buy - sell, 'micro_trade_imbalance': ratio(buy - sell, total),
                    'micro_trade_count': _value(s, 'trade_count'),
                    'micro_large_trade_share': ratio(large, total),
                    'micro_large_trade_imbalance': ratio(lb - lsv, large),
                    'micro_added_liquidity_imbalance': imb(addb, adda),
                    'micro_removed_liquidity_imbalance': imb(remb, rema),
                    'micro_book_pressure': imb(b1 + .5 * b5, a1 + .5 * a5),
                    'micro_buy_absorption': ratio(buy, rema + adda),
                    'micro_sell_absorption': ratio(sell, remb + addb),
                })
                if mid and b1 + a1:
                    mp = (ask * b1 + bid * a1) / (b1 + a1)
                    values['micro_microprice_vs_mid'] = ratio(mp - mid, mid)
                else:
                    values['micro_microprice_vs_mid'] = 0.0
        out.append(_attached(row, values, dependencies))
    return tuple(out)
