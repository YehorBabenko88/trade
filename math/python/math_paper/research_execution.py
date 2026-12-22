"""Math-owned research execution permit and closed-window readiness over frozen inputs.

Provenance: donor YehorBabenko88/strattester, branch
agent7/gateway-canonical-owned-copy-20261111 (head dfb5a29), path
strattester/engine/executor.py, blob cbe8fc2049e623d39d99c4f388f8ed0ee36476aa (latest change 2289ea2,
"keep direct strategy admission and reads in one snapshot"). The never-merged
donor hardening (bound ResearchExecutionPermit, strict timeframe grammar,
closed-window/lookback requirement windows, exact on-grid coverage) is kept
with donor semantics. Grid main grid/backtest/engine/executor.py still carries
the pre-hardening executor; relocating that engine is an owner decision.

Boundary: Math never reads a market store. ``execute_frozen_strategy`` only
runs over an already frozen, adapter-supplied dataset view (see
``math_paper.research_handoff.FrozenDatasets``); no live data, no order
execution and no trading authority are introduced here.
"""
from dataclasses import dataclass
import re
import time

from .contracts import StrategyDefinition, strategy_fingerprint

# Datasets whose row counts cannot establish event-history completeness.
EVENT_HISTORY_DATASETS = frozenset(('funding', 'public_trades', 'orderbook_l2', 'liquidations'))


@dataclass(frozen=True)
class StrategyResult:
    strategy_id: str
    strategy_version: str
    fingerprint: str
    output: object


def _valid_research_reason(reason):
    return type(reason) is str and bool(reason.strip()) and len(reason) <= 256


@dataclass(frozen=True)
class ResearchExecutionPermit:
    """Explicit research permission bound to one exact strategy identity."""
    strategy_id: str
    version: str
    fingerprint: str
    reason: str

    @classmethod
    def for_strategy(cls, definition, *, reason):
        if not _valid_research_reason(reason):
            raise ValueError('explicit research reason required')
        return cls(definition.id, definition.version, strategy_fingerprint(definition), reason)


def require_execution_permission(definition, research_permission=None):
    """Disabled strategies run only with a permit bound to id/version/fingerprint."""
    if not isinstance(definition, StrategyDefinition):
        raise TypeError('strategy definition required')
    if definition.enabled is not True:
        permit = research_permission
        if (type(permit) is not ResearchExecutionPermit or not _valid_research_reason(permit.reason) or
                any(type(value) is not str for value in (permit.strategy_id, permit.version, permit.fingerprint)) or
                (permit.strategy_id, permit.version, permit.fingerprint) !=
                (definition.id, definition.version, strategy_fingerprint(definition))):
            raise ValueError('disabled strategy: explicit research context permission required')


def step_ms(timeframe):
    """Strict timeframe grammar; unsupported values are refused, never defaulted."""
    tf = str(timeframe).lower()
    if re.fullmatch('[1-9][0-9]{0,4}[mhd]', tf) is None:
        raise ValueError('unsupported timeframe')
    return int(tf[:-1]) * {'m': 60_000, 'h': 3_600_000, 'd': 86_400_000}[tf[-1]]


def _min_observations(req):
    return getattr(req, 'min_observations', 1)


def _lookback_ms(req):
    return getattr(req, 'lookback_ms', None)


def requirement_window(req, start, end, timeframe, closed_before_ms=None):
    """Align to the bar grid, clip to closed bars and bound by declared lookback."""
    step = step_ms(timeframe)
    if any(type(x) is not int or not 0 <= x <= 2**53-1 for x in (start, end, closed_before_ms) if x is not None):
        raise ValueError('invalid research window clock')
    if start is not None and end is not None and start > end:
        raise ValueError('invalid research window bounds')
    if start is not None:
        start = ((start + step - 1) // step) * step
    if end is not None:
        end = (end // step) * step
    if end is not None and closed_before_ms is not None:
        end = min(end, ((closed_before_ms - step) // step) * step)
    lookback = None if req is None else _lookback_ms(req)
    if lookback is not None and end is not None:
        lower = ((end + step - lookback + step - 1) // step) * step
        start = lower if start is None else max(start, lower)
    return start, end


def coverage_ready(store, symbol, dataset, timeframe, start_ms, end_ms, minimum=1, closed_before_ms=None):
    if dataset in EVENT_HISTORY_DATASETS:
        # Fixed-rate or aggregated-row counts do not establish event history.
        return False
    step = step_ms(timeframe)
    cov = store.coverage(symbol, dataset, timeframe, step_ms=step, start_ms=start_ms, end_ms=end_ms)
    if cov.count < minimum or cov.gaps or cov.earliest is None or cov.latest is None:
        return False
    start_ms = cov.earliest if start_ms is None else start_ms
    end_ms = cov.latest if end_ms is None else end_ms
    if end_ms < start_ms:
        return False
    if start_ms % step or end_ms % step or cov.earliest != start_ms or cov.latest != end_ms:
        return False
    closed_before_ms = int(time.time() * 1000) if closed_before_ms is None else closed_before_ms
    if end_ms + step > closed_before_ms:
        return False
    expected = ((int(end_ms) - int(start_ms)) // step) + 1
    if cov.count != expected:
        return False
    validator = getattr(store, 'validate_range', None)
    return validator is not None and validator(symbol, dataset, timeframe, start_ms, end_ms, step)


def requirements_ready(definition, store, symbol, start_ms=None, end_ms=None, closed_before_ms=None):
    for req in definition.requirements:
        dataset = getattr(req.dataset, 'value', req.dataset)
        if req.required:
            for tf in req.timeframes or ('1m',):
                start, end = requirement_window(req, start_ms, end_ms, tf, closed_before_ms)
                if not coverage_ready(store, symbol, dataset, tf, start, end, _min_observations(req), closed_before_ms):
                    return False
    return True


@dataclass(frozen=True)
class FrozenStrategyContext:
    """Read-only, cancellable view over a frozen dataset object for one symbol."""
    store: object
    symbol: str
    start_ms: int | None = None
    end_ms: int | None = None
    requirements: tuple = ()
    cancel: object = lambda: False
    closed_before_ms: int | None = None
    # Consistency with the enclosing owned record, not source authentication.
    timed_source_binding: tuple[str, str, str] | None = None

    def timed_history(self, request):
        """Evaluate an explicitly timed request over this admitted snapshot.

        No new execution authority; existing strategy permission and data
        readiness still gate the enclosing owned execution.
        """
        if not any(getattr(req.dataset, 'value', req.dataset) == 'candles'
                   and '1m' in (req.timeframes or ('1m',))
                   for req in self.requirements):
            raise ValueError('TIMED_WINDOW_BINDING')
        binding = self.timed_source_binding
        if (type(binding) is not tuple or len(binding) != 3 or
                any(type(value) is not str or not value for value in binding)):
            raise ValueError('TIMED_SOURCE_BINDING_UNAVAILABLE')
        if type(request) is not dict:
            raise ValueError('TIMED_REQUEST_BINDING')
        source, market = request.get('source'), request.get('market')
        if (type(source) is not dict or type(market) is not dict or
                any(type(value) is not str for value in (
                    source.get('identity'), source.get('source_revision'),
                    market.get('market_type'))) or
                (source.get('identity'), source.get('source_revision'),
                 market.get('market_type')) != binding):
            raise ValueError('TIMED_SOURCE_BINDING')
        start, end = self._window('candles', '1m')
        return self.store.evaluate_timed_history(
            self.symbol, start, end, self.closed_before_ms, request,
            cancel=self.cancel)

    def candles(self, timeframe='1m'):
        start, end = self._window('candles', timeframe)
        for row in self.store.iter_candles(self.symbol, timeframe, start_ms=start, end_ms=end):
            if self.cancel():
                raise InterruptedError('research cancelled')
            yield row

    def public_trade_aggregates(self, timeframe='1m'):
        start, end = self._window('public_trade_aggregates', timeframe)
        for row in self.store.iter_public_trade_aggregates(self.symbol, timeframe, start_ms=start, end_ms=end):
            if self.cancel():
                raise InterruptedError('research cancelled')
            yield row

    def coverage(self, dataset, timeframe='1m'):
        start, end = self._window(getattr(dataset, 'value', dataset), timeframe)
        return self.store.coverage(self.symbol, getattr(dataset, 'value', dataset), timeframe,
                                   step_ms=step_ms(timeframe), start_ms=start, end_ms=end)

    def _window(self, dataset, timeframe):
        req = next((r for r in self.requirements
                    if getattr(r.dataset, 'value', r.dataset) == dataset and timeframe in (r.timeframes or ('1m',))), None)
        return requirement_window(req, self.start_ms, self.end_ms, timeframe, self.closed_before_ms)


def execute_frozen_strategy(definition, frozen, symbol, checkpoint=None, start_ms=None, end_ms=None, *,
                            research_permission=None, cancel=lambda: False, closed_before_ms=None,
                            timed_source_binding=None):
    """Run one strategy over a frozen snapshot (``research_snapshot_active``)."""
    require_execution_permission(definition, research_permission)
    if cancel():
        raise InterruptedError('research cancelled')
    if any(req.required for req in definition.requirements) and not getattr(frozen, 'research_snapshot_active', False):
        raise RuntimeError('coherent research snapshot unavailable')
    if not requirements_ready(definition, frozen, symbol, start_ms=start_ms, end_ms=end_ms, closed_before_ms=closed_before_ms):
        raise RuntimeError('strategy requirements are not ready')
    impl = definition.implementation()
    context = FrozenStrategyContext(frozen, symbol, start_ms, end_ms, definition.requirements,
                                    cancel, closed_before_ms, timed_source_binding)
    if hasattr(impl, 'run_context'):
        output = impl.run_context(context, checkpoint=checkpoint)
    else:
        candle_req = next((r for r in definition.requirements
                           if getattr(r.dataset, 'value', r.dataset) == 'candles'), None)
        if candle_req is None or not candle_req.timeframes:
            raise RuntimeError('legacy strategy interface requires candle history')
        output = impl.run(context.candles(candle_req.timeframes[0]), checkpoint=checkpoint)
    return StrategyResult(definition.id, definition.version, strategy_fingerprint(definition), output)
