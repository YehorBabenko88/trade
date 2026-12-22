"""Canonical offline paper execution in the proposed single Math strategy owner.

Ported from meta_analyse/src/meta_analyse/core.py at pinned source
9d0fb5c79a5da13b23f8daa066035b09f676a6fc.

Expects a CLOSED minute whose POC has already been calculated by the
canonical Math SDK from MarketData-sourced data. It never computes POC, connects
to an exchange, persists market rows, or submits an order. Its trade
arithmetic is execution-fill accounting, not a statistical/math kernel.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace as replace_record
from .contracts import (DataRequirement, StrategyDefinition,
                        StrategyRegistry, strategy_fingerprint, strategy_identity, historical_lineage, PAPER_POLICY_DEFAULTS)
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import os
import json
import re
from .receipt_codec import canonical_json, canonical_evidence
from .financial_dto import (QuoteFinancialDTO, quote_financial_snapshot, validate_expected_funding,
                            prepare_sizing_rows, scale_saved_financial, exact_ruin_stats,
                            decimal_text, quote_policy_decimal, quote_funding_amounts,
                            capture_quote_cost_evidence, verify_quote_cost_amounts, exact_binary64_policy,
                            parse_declared_decimal, encode_cost_evidence, validate_expected_cost_context)

D = Decimal


@dataclass(frozen=True)
class Position:
    symbol: str
    side: str
    entry: Decimal
    target: Decimal
    stop: Decimal
    size: Decimal
    entry_time: datetime
    entry_fee: Decimal


@dataclass(frozen=True)
class PaperFill:
    symbol: str
    side: str
    entry: Decimal
    exit: Decimal
    reason: str
    gross: Decimal
    fees: Decimal
    net: Decimal
    exit_time: datetime
    # None means legacy fill did not expose a complete decomposition; never 0.
    financial: QuoteFinancialDTO | None = None


@dataclass(frozen=True)
class ClosedMinute:
    """Math-computed POC; source authenticity is NOT implied by this DTO."""
    start: datetime
    poc: Decimal
    complete: bool
    source: str = "UNATTESTED"


@dataclass(frozen=True)
class ExecutionTrade:
    symbol: str
    time: datetime
    price: Decimal


def _paper_math():
    import market_math
    return market_math


def _policy_decimal(value):
    if type(value) not in (str,int,Decimal):raise ValueError('Decimal policy value required')
    return D(value)


def _paper_price(value):
    # Validate without applying execution rounding to a raw observed price/POC.
    if _paper_math().candle_ohlcv_valid(value,value,value,value,D(0)) is not True:raise ValueError('bounded Decimal paper price required')
    return value


class PaperEngine:
    """Deterministic paper-only next-minute POC strategy; starts disabled."""

    def __init__(self, *, notional=D(PAPER_POLICY_DEFAULTS['notional']), threshold=D(PAPER_POLICY_DEFAULTS['threshold']),
                 stop_pct=D(PAPER_POLICY_DEFAULTS['stop_pct']), fee_rate=D(PAPER_POLICY_DEFAULTS['fee_rate']),
                 slippage_bps=D(PAPER_POLICY_DEFAULTS['slippage_bps'])):
        owner=_paper_math()
        values=tuple(_policy_decimal(value) for value in (notional,threshold,stop_pct,fee_rate,slippage_bps))
        amount,threshold_value,stop_value,rate,bps=values
        owner.paper_position_size(amount,D(1));owner.paper_entry_side(D(1),D(1),threshold_value)
        owner.paper_stop_price(D(1),'short',stop_value);owner.paper_entry_fee(amount,rate)
        owner.adverse_execution_price(D(1),'long',bps,True)
        self.notional,self.threshold,self.stop_pct,self.fee_rate,self.slippage_bps=values
        self.reference: dict[str, tuple[datetime, Decimal]] = {}
        self.positions: dict[str, Position] = {}
        self.fills: list[PaperFill] = []
        self.last_trade_time: dict[str, datetime] = {}
        # Distinguish event time from the as-of/availability used by quote execution.
        self.last_quote_available_time: dict[str, datetime] = {}
        self.enabled = False

    def _execution_floor(self,symbol):
        clocks=(self.last_trade_time.get(symbol),self.last_quote_available_time.get(symbol))
        return max((value for value in clocks if value is not None),default=None)

    @staticmethod
    def _minute_start(timestamp: datetime) -> datetime:
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise ValueError("aware execution timestamp required")
        return timestamp.astimezone(timezone.utc).replace(second=0, microsecond=0)

    def on_closed_minute(self, symbol: str, minute: ClosedMinute) -> None:
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("invalid symbol")
        if type(minute.complete) is not bool:raise ValueError('literal minute completeness required')
        if not minute.complete:
            self.reference.pop(symbol, None)
            return
        start = self._minute_start(minute.start)
        if start != minute.start.astimezone(timezone.utc):
            raise ValueError("minute start not aligned")
        if not isinstance(minute.poc,Decimal):raise ValueError('Decimal POC required')
        poc=_paper_price(minute.poc)
        previous = self.reference.get(symbol)
        if previous is not None and start < previous[0]:
            raise ValueError("out-of-order closed minute")
        self.reference[symbol] = (start, poc)

    def on_math_closed_minute(self, symbol, start, request, *, compute=None):
        """Consume the installed canonical Math SDK, never a local POC copy.

        Caller-supplied snapshot digest is UNATTESTED by the SDK. This method
        is offline/paper-only and does not qualify public MarketData market feeds.
        """
        if (not isinstance(request, dict)
                or request.get("schema") != "math.market.compute.v1"
                or request.get("execution_authority") is not False
                or not isinstance(request.get("operations"), list)
                or len(request["operations"]) != 1
                or not isinstance(request["operations"][0], dict)
                or request["operations"][0].get("operation") != "volume_profile_poc"):
            raise ValueError("invalid Math POC request")
        if compute is None:
            from market_compute_api import compute_batch
            compute = compute_batch
        result = compute(request)
        if (not isinstance(result, dict)
                or result.get("schema") != "math.market.result.v1"
                or result.get("execution_authority") is not False
                or result.get("trading_authorized") is not False
                or result.get("provenance") != "CALLER_SUPPLIED_UNATTESTED"
                or result.get("source") != request.get("source")
                or not isinstance(result.get("results"), list)
                or len(result["results"]) != 1
                or not isinstance(result["results"][0], dict)
                or result["results"][0].get("operation") != "volume_profile_poc"
                or result["results"][0].get("value") is None):
            raise ValueError("Math POC result not admitted")
        minute = ClosedMinute(
            self._minute_start(start),
            D(result["results"][0]["value"]),
            True,
            "CALLER_SUPPLIED_UNATTESTED",
        )
        self.on_closed_minute(symbol, minute)

    def on_gap(self, symbol: str) -> None:
        """Invalidate possible new entries; retain existing positions."""
        self.reference.pop(symbol, None)

    def _candidate_fill(self,position,raw_exit,reason,when):
        owner=_paper_math();exit_price=owner.adverse_execution_price(raw_exit,position.side,self.slippage_bps,False)
        gross,fees,net=owner.paper_fill_metrics(position.side,position.entry,exit_price,position.size,position.entry_fee,self.fee_rate)
        return PaperFill(position.symbol,position.side,position.entry,exit_price,reason,gross,fees,net,when)

    def execute_signal(self,signal,bars,*,bar_ms,as_of_ms,available_from_ms=0,ambiguity_policy='SL_FIRST'):
        """Bounded offline OHLC model, staged completely before engine commit.

        Continuous OHLC is an explicit model assumption, not observed tick order.
        Intrabar-fill targets need post-entry close proof under SL_FIRST; the
        caller must explicitly select and retain the optimistic TP_FIRST model.
        """
        from .research_signals import validate_signal_batch,SignalExecution,SignalNotFilled
        if self.enabled is not True:raise ValueError('paper engine disabled')
        rows=validate_signal_batch(signal,bars,bar_ms=bar_ms,as_of_ms=as_of_ms,available_from_ms=available_from_ms,ambiguity_policy=ambiguity_policy)
        if signal.symbol in self.positions:raise ValueError('paper instrument already has a position')
        prior=self._execution_floor(signal.symbol)
        if prior is not None and _timestamp(signal.decision_ms)<prior:raise ValueError('out-of-order signal decision')
        first=signal.decision_ms if signal.entry_kind=='market' else (signal.decision_ms//bar_ms+1)*bar_ms
        entry_index=None;raw_entry=None;entry_at_open=True
        for index,bar in enumerate(rows):
            if bar.start_ms<first:continue
            if signal.entry_kind=='market':entry_index=index;raw_entry=bar.open;break
            favorable=bar.open<=signal.entry_price if signal.side=='long' else bar.open>=signal.entry_price
            if favorable:entry_index=index;raw_entry=bar.open;break
            if bar.low<=signal.entry_price<=bar.high:entry_index=index;raw_entry=signal.entry_price;entry_at_open=False;break
        if entry_index is None:raise SignalNotFilled('signal entry not filled')
        owner=_paper_math();entry=owner.adverse_execution_price(raw_entry,signal.side,self.slippage_bps,True)
        size=owner.paper_position_size(self.notional,entry);entry_fee=owner.paper_entry_fee(self.notional,self.fee_rate)
        position=Position(signal.symbol,signal.side,entry,signal.target,signal.stop,size,_timestamp(rows[entry_index].start_ms),entry_fee)
        raw_exit=None;reason=None;exit_ms=None
        for index in range(entry_index,len(rows)):
            bar=rows[index];at_open=index>entry_index or entry_at_open
            stop_gap=bar.open<=signal.stop if signal.side=='long' else bar.open>=signal.stop
            target_gap=bar.open>=signal.target if signal.side=='long' else bar.open<=signal.target
            if at_open and stop_gap:raw_exit=bar.open;reason='stop_gap'
            elif at_open and target_gap:raw_exit=signal.target;reason='target_gap'
            else:
                stop_hit=bar.low<=signal.stop if signal.side=='long' else bar.high>=signal.stop
                target_hit=bar.high>=signal.target if signal.side=='long' else bar.low<=signal.target
                if index==entry_index and not entry_at_open and ambiguity_policy=='SL_FIRST':
                    target_hit=target_hit and (bar.close>=signal.target if signal.side=='long' else bar.close<=signal.target)
                if stop_hit and (not target_hit or ambiguity_policy=='SL_FIRST'):raw_exit=signal.stop;reason='stop'
                elif target_hit:raw_exit=signal.target;reason='target'
            if reason is not None:exit_ms=bar.start_ms;break
        if reason is None:raw_exit=rows[-1].close;exit_ms=rows[-1].start_ms;reason='end_of_data'
        fill=self._candidate_fill(position,raw_exit,reason,_timestamp(exit_ms))
        model='OHLC_CONSERVATIVE_NO_TICK_ORDER' if ambiguity_policy=='SL_FIRST' else 'OHLC_OPTIMISTIC_NO_TICK_ORDER'
        result=SignalExecution(rows[entry_index].start_ms,exit_ms,size,fill,model)
        self.last_trade_time[signal.symbol]=fill.exit_time;self.reference.pop(signal.symbol,None);self.fills.append(fill)
        return result

    def execute_scale_plan(self, plan, bars, *, bar_ms, as_of_ms, available_from_ms=0):
        """Stage conservative scaled-limit OHLC execution in this sole engine.

        One target per bar; stop first; new intrabar entries require close proof
        for a target. Final target closes the exact remainder and cancels pending
        entries. Break-even changes apply from the next bar. Tick order, source
        authenticity and real execution are not established by this model.
        """
        from .scale_execution import (validate_scale_batch, ScaleEntryFill,
                                      ScaleExitFill, ScaleExecution)
        from .research_signals import SignalNotFilled
        if self.enabled is not True:
            raise ValueError('paper engine disabled')
        notional, fee_rate, slippage_bps = self.notional, self.fee_rate, self.slippage_bps
        plan, rows = validate_scale_batch(plan, bars, bar_ms=bar_ms, as_of_ms=as_of_ms,
                                         available_from_ms=available_from_ms)
        if plan.symbol in self.positions:
            raise ValueError('paper instrument already has a position')
        prior = self._execution_floor(plan.symbol)
        if prior is not None and _timestamp(plan.decision_ms) < prior:
            raise ValueError('out-of-order scale decision')
        owner = _paper_math()

        def checked_state(events):
            state = owner.paper_scale_accounting(plan.side, tuple(events), fee_rate)
            if type(state) is not owner.PaperScaleState or type(state.closed) is not bool:
                raise ValueError('SCALE_MATH_STATE_TYPE_REQUIRED')
            optional = ('current_entry_price', 'entry_mean', 'exit_mean')
            for name in state._fields:
                value = getattr(state, name)
                if name == 'closed' or value is None and name in optional:
                    continue
                if type(value) is not D or not value.is_finite():
                    raise ValueError('SCALE_MATH_PLAIN_FINITE_STATE_REQUIRED')
            return state

        pending = list(enumerate(plan.entries))
        entries, exits, events = [], [], []
        state = checked_state(events)
        target_index = 0
        active_stop = plan.stop
        first = (plan.decision_ms // bar_ms + 1) * bar_ms
        for bar in rows:
            if bar.start_ms < first:
                continue
            remaining_pending = []
            intrabar_entry = False
            for index, leg in pending:
                favorable = (bar.open <= leg.price if plan.side == 'long'
                             else bar.open >= leg.price)
                if not favorable and not bar.low <= leg.price <= bar.high:
                    remaining_pending.append((index, leg))
                    continue
                raw_entry = bar.open if favorable else leg.price
                metrics = owner.paper_scale_entry_metrics(
                    plan.side, raw_entry, notional, leg.fraction, slippage_bps)
                if (type(metrics) is not owner.PaperScaleEntryMetrics
                        or type(metrics.price) is not D or not metrics.price.is_finite()
                        or type(metrics.quantity) is not D or not metrics.quantity.is_finite()):
                    raise ValueError('SCALE_MATH_ENTRY_METRICS_REQUIRED')
                events.append(owner.PaperScaleEvent('ENTRY', metrics.price, metrics.quantity))
                state = checked_state(events)
                entries.append(ScaleEntryFill(index, bar.start_ms, metrics.price,
                                              metrics.quantity, leg.fraction))
                intrabar_entry = intrabar_entry or not favorable
            pending = remaining_pending
            if not entries:
                continue
            stop_gap = (bar.open <= active_stop if plan.side == 'long'
                        else bar.open >= active_stop)
            stop_hit = (bar.low <= active_stop if plan.side == 'long'
                        else bar.high >= active_stop)
            if stop_gap or stop_hit:
                raw_exit = bar.open if stop_gap else active_stop
                price = owner.adverse_execution_price(raw_exit, plan.side, slippage_bps, False)
                quantity = state.remaining_quantity
                events.append(owner.PaperScaleEvent('EXIT', price, quantity))
                state = checked_state(events)
                exits.append(ScaleExitFill(bar.start_ms, price, quantity, 'SL'))
                break
            target = plan.targets[target_index]
            target_hit = (bar.open >= target.price or bar.high >= target.price
                          if plan.side == 'long'
                          else bar.open <= target.price or bar.low <= target.price)
            if intrabar_entry:
                target_hit = target_hit and (bar.close >= target.price if plan.side == 'long'
                                            else bar.close <= target.price)
            if target_hit:
                # The last target releases the exact remainder, without epsilon.
                fraction = D(1) if target_index == len(plan.targets) - 1 else target.fraction
                quantity = owner.paper_scale_target_quantity(
                    state.remaining_quantity, state.opened_quantity, fraction)
                price = owner.adverse_execution_price(target.price, plan.side, slippage_bps, False)
                events.append(owner.PaperScaleEvent('EXIT', price, quantity))
                state = checked_state(events)
                exits.append(ScaleExitFill(bar.start_ms, price, quantity, 'TP' + str(target_index + 1)))
                target_index += 1
                if state.closed:
                    break
                if plan.move_stop_to_entry_after_first_target and target_index == 1:
                    active_stop = state.current_entry_price
        if not entries:
            raise SignalNotFilled('scale entry not filled')
        if not state.closed:
            bar = rows[-1]
            quantity = state.remaining_quantity
            price = owner.adverse_execution_price(bar.close, plan.side, slippage_bps, False)
            events.append(owner.PaperScaleEvent('EXIT', price, quantity))
            state = checked_state(events)
            exits.append(ScaleExitFill(bar.start_ms, price, quantity, 'EOD'))
        if not state.closed or state.entry_mean is None or state.exit_mean is None:
            raise ValueError('SCALE_COMPLETE_ACCOUNTING_REQUIRED')
        fill = PaperFill(plan.symbol, plan.side, state.entry_mean, state.exit_mean,
                         'scale_' + exits[-1].reason.lower(), state.gross_pnl, state.fees,
                         state.net_pnl, _timestamp(exits[-1].time_ms))
        result = ScaleExecution(plan.symbol, entries[0].time_ms, exits[-1].time_ms,
                                state.opened_quantity, tuple(entries), tuple(exits), fill,
                                tuple(index for index, _ in pending))
        # This is the sole commit point, after all admission and accounting.
        self.last_trade_time[plan.symbol] = fill.exit_time
        self.reference.pop(plan.symbol, None)
        self.fills.append(fill)
        return result

    def execute_quote(self,*,open_decision,close_decision,quotes,funding,latency_ms,max_quote_age_ms,max_hold_ms,now_ms,fee_bps,expected_funding_receipts=None,cost_evidence=None,expected_cost_evidence=None,expected_context=None):
        """Positive execution is held until actual UNI/Grid admission exists.

        The declared quote/funding/cost roster never proves authenticated
        completeness or a current immutable attempt. Refuse before any Math,
        state mutation, store, or callback. No caller-supplied boolean grant.
        """
        raise RuntimeError('UNI_PAPER_QUOTE_ADMISSION_REQUIRED')

    def _prepare_quote_review(self,*,open_decision,close_decision,quotes,funding,latency_ms,max_quote_age_ms,max_hold_ms,now_ms,fee_bps,expected_funding_receipts=None,cost_evidence=None,expected_cost_evidence=None,expected_context=None):
        """Private pure-domain REVIEW staging, no state commit or execution grant.

        Existing sole canonical Math calculation; no second engine/runner or
        public SDK path. Test-only extraction/recording diagnostics until the
        authenticated original-tuple controller and tariff are bound.
        """
        from .causal_quotes import validate_causal_schedule,QuoteExecution,_decimal_value
        if self.enabled is not True:raise ValueError('paper engine disabled')
        args=dict(open_decision=open_decision,close_decision=close_decision,quotes=quotes,funding=funding,latency_ms=latency_ms,max_quote_age_ms=max_quote_age_ms,max_hold_ms=max_hold_ms,now_ms=now_ms)
        # Validate bounded closed shapes before making the detached snapshot.
        validate_causal_schedule(**args);args=json.loads(canonical_json(args))
        selected=validate_causal_schedule(**args,return_receipts=True);a=args['open_decision'];symbol=a['symbol'];side=a['side'];x,y=args['quotes']
        roster_status=validate_expected_funding(selected,expected_funding_receipts)
        if roster_status!='EXPECTED_ROSTER_MATCH_UNATTESTED':
            raise ValueError('FINANCIAL_EXPECTED_FUNDING_REQUIRED')
        # All timestamps, policies and numeric declarations before any owner call.
        fee_bps=quote_policy_decimal(fee_bps);quote_policy_decimal(self.slippage_bps)
        decimal_text(self.notional)
        if self.notional<=0:raise ValueError('FINANCIAL_POSITIVE_NOTIONAL_REQUIRED')
        decision=_timestamp(a['decision_ms']);exit_time=_timestamp(y['event_ms']);available_through=_timestamp(args['now_ms'])
        prior=self._execution_floor(symbol)
        if prior is not None and decision<prior:raise ValueError('out-of-order quote decision')
        if symbol in self.positions:raise ValueError('paper instrument already has a position')
        book_rows=tuple(tuple(_decimal_value(row[key]) for key in ('bid','ask')) for row in (x,y))
        funding_rows=tuple(tuple(_decimal_value(row[key]) for key in ('mark_price','rate')) for row in args['funding']['events'])
        for pair in (*book_rows,*funding_rows):
            for value in pair:decimal_text(value)
        policy={'notional':decimal_text(self.notional),'fee_bps':decimal_text(fee_bps),
                'slippage_bps':decimal_text(self.slippage_bps),'numeric_policy':'FIXED28_HALF_EVEN'}
        scope={'symbol':symbol,'epoch':x['epoch'],'entry_ms':x['event_ms'],'exit_ms':y['event_ms'],
               'entry_observed_ms':x['observed_ms'],'exit_observed_ms':y['observed_ms'],'as_of_ms':args['now_ms'],
               'request_sha256':sha256(canonical_evidence(args)).hexdigest(),
               'policy_sha256':sha256(canonical_evidence(policy)).hexdigest()}
        evidence=capture_quote_cost_evidence(cost_evidence,expected_cost_evidence,scope=scope)
        validate_expected_cost_context(evidence,expected_context)
        ctx=evidence['context']
        definition=next((item for item in STRATEGIES.discover() if item.id==ctx['strategy_id'] and item.version==ctx['strategy_version']),None)
        if definition is None or definition.enabled is not True or definition.implementation is not type(self):
            raise ValueError('FINANCIAL_QUOTE_STRATEGY_REQUIRED')
        if strategy_identity(definition)['fingerprint']!=ctx['implementation_fingerprint']:
            raise ValueError('FINANCIAL_COST_IMPLEMENTATION_MISMATCH')
        owner=_paper_math();book=getattr(owner,'paper_quote_book_valid',None);funding_valid=getattr(owner,'paper_quote_funding_valid',None);calculate=getattr(owner,'paper_quote_metrics',None)
        if not callable(book) or not callable(funding_valid) or not callable(calculate):raise ValueError('CAUSAL_MATH_CAPABILITY_UNAVAILABLE')
        if any(book(*pair) is not True for pair in book_rows):raise ValueError('invalid causal quote book')
        if any(funding_valid(*pair) is not True for pair in funding_rows):raise ValueError('invalid causal funding event')
        raw_entry=D(x['ask'] if side=='long' else x['bid']);raw_exit=D(y['bid'] if side=='long' else y['ask'])
        pairs=tuple((D(row['mark_price']),D(row['rate'])) for row in selected)
        metrics=calculate(side,raw_entry,raw_exit,self.notional,fee_bps,self.slippage_bps,pairs)
        # Same canonical Math function, singleton funding rows; no second formula.
        # V must price the bounded additional calls before runtime admission.
        singletons=tuple(calculate(side,raw_entry,raw_exit,self.notional,fee_bps,
                                self.slippage_bps,(pair,)) for pair in pairs)
        amounts=quote_funding_amounts(owner.QuoteMetrics,metrics,singletons)
        finance=quote_financial_snapshot(owner.QuoteMetrics,metrics,selected,amounts,
                     fee_bps=fee_bps,slippage_bps=self.slippage_bps,roster_status=roster_status,side=side)
        status=verify_quote_cost_amounts(finance,evidence,(x,y))
        finance=replace_record(finance,cost_roster_status=status,cost_evidence_chunks=encode_cost_evidence(evidence))
        fill=PaperFill(symbol,side,metrics.entry_price,metrics.exit_price,'causal_quote',metrics.gross_fill,metrics.fees,metrics.net,exit_time,finance)
        result=QuoteExecution(symbol,side,x['event_ms'],y['event_ms'],metrics,fill)
        # No local state mutation on UNKNOWN, including watermark/reference.
        return result

    def on_trade(self, trade: ExecutionTrade) -> PaperFill | None:
        if not self.enabled:return None
        if not isinstance(trade.symbol,str) or not trade.symbol:raise ValueError('invalid symbol')
        timestamp=self._minute_start(trade.time)
        if not isinstance(trade.price,Decimal):raise ValueError('Decimal execution price required')
        symbol=trade.symbol;prior=self._execution_floor(symbol)
        if prior is not None and trade.time<prior:raise ValueError('out-of-order paper execution')
        owner=_paper_math();price=_paper_price(trade.price)
        position=self.positions.get(symbol)
        if position is not None:
            if position.side=='long':
                triggered='stop' if price<=position.stop else 'target' if price>=position.target else ''
                raw=min(price,position.stop) if triggered=='stop' else position.target
            else:
                triggered='stop' if price>=position.stop else 'target' if price<=position.target else ''
                raw=max(price,position.stop) if triggered=='stop' else position.target
            if not triggered:
                self.last_trade_time[symbol]=trade.time;return None
            fill=self._candidate_fill(position,raw,triggered,trade.time)
            self.last_trade_time[symbol]=trade.time;self.fills.append(fill);del self.positions[symbol]
            return fill
        reference=self.reference.get(symbol)
        if not reference or timestamp!=reference[0]+timedelta(minutes=1):
            self.last_trade_time[symbol]=trade.time;return None
        poc=reference[1];side=owner.paper_entry_side(price,poc,self.threshold)
        if side is None:
            self.last_trade_time[symbol]=trade.time;return None
        entry=owner.adverse_execution_price(price,side,self.slippage_bps,True)
        stop=owner.paper_stop_price(entry,side,self.stop_pct)
        if stop<=0:raise ValueError('positive paper stop required')
        if entry==poc:
            self.last_trade_time[symbol]=trade.time;return None
        size=owner.paper_position_size(self.notional,entry);fee=owner.paper_entry_fee(self.notional,self.fee_rate)
        candidate=Position(symbol,side,entry,poc,stop,size,trade.time,fee)
        self.last_trade_time[symbol]=trade.time;self.positions[symbol]=candidate;self.reference.pop(symbol,None)
        return None


# One application registry instance, using the ONLY implementation owned by
# math_paper.contracts. Registration is inert: no workers, collectors or orders.
STRATEGIES = StrategyRegistry()
STRATEGIES.register(StrategyDefinition(
    id="poc_next_minute",
    version="2",
    requirements=(
        DataRequirement("public_trades"),
        DataRequirement("candles", ("1m",), required=False),
    ),
    implementation=PaperEngine,
))


STRATEGIES.register(StrategyDefinition(id='ohlc_signal',version='1',requirements=(DataRequirement('candles'),),implementation=PaperEngine,feature_versions=('conservative_ohlc_v1','math_paper28_v1')))

REPLAY_SCHEMA = "terminan.paper.replay.v2"
REPLAY_RESULT = "math.paper.result.v4"
_MAX_EVENTS = 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SYMBOL = re.compile(r"[A-Z0-9]{2,30}")
_RUN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _timestamp(value):
    if type(value) is not int or not 0 <= value <= 4102444800000:
        raise ValueError("invalid UTC millisecond timestamp")
    return _EPOCH + timedelta(milliseconds=value)


def _serialize(value, *, decimal_encoder=str):
    if isinstance(value, Decimal):
        return decimal_encoder(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _serialize(item,decimal_encoder=decimal_encoder) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_serialize(item,decimal_encoder=decimal_encoder) for item in value]
    return value


def replay_paper(request, *, compute=None):
    # Historical result wire and PaperEngine implementation identity stay exact.
    return _replay_paper(request, compute=compute, reference_context_sha256=None)


def replay_paper_reference_review(request, *, original_context_sha256, compute=None):
    """Fresh offline replay with versioned reference evidence, never a cache retry.

    This sidecar is generated by observing the existing transition exactly once.
    It remains a proposal for the same UNI journal association, not a second
    journal, resume token or authentication of the supplied context digest.
    """
    from .paper_receipts import _digest
    return _replay_paper(request, compute=compute,
                         reference_context_sha256=_digest(original_context_sha256))


def _replay_paper(request, *, compute, reference_context_sha256):
    """Run bounded deterministic *offline* paper replay, never market orders.

    Every closed minute obtains POC from the installed canonical Math SDK.
    The request's source SHA is caller-supplied, NOT authenticated MarketData data.
    This isolated Math candidate admits only the original stateless mode.
    A configured legacy ledger is refused before execution. UNI owns physical
    persistence; durable lookup/record/UNKNOWN semantics require its approved
    receipt contract before migration can be activated. No persistence fallback.
    """
    expected = {"schema", "run_id", "source", "parameters", "events"}
    if (type(request) is not dict or
            set(request) not in (expected, expected | {"strategy"},
                                 expected | {"comparison"},
                                 expected | {"strategy", "comparison"}) or
            request["schema"] != REPLAY_SCHEMA or
            type(request["run_id"]) is not str or
            not _RUN_ID.fullmatch(request["run_id"])):
        raise ValueError("invalid paper replay contract")
    request_bytes = canonical_evidence(request)
    if len(request_bytes) > 262144:
        raise ValueError("paper replay body limit")
    request=json.loads(request_bytes)  # Detach caller-owned mutable DTOs before hashing/execution.
    events = request["events"]
    params = request["parameters"]
    if (type(events) is not list or not 1 <= len(events) <= _MAX_EVENTS or
            type(params) is not dict or
            not set(params).issubset({
                "notional", "threshold", "stop_pct", "fee_rate", "slippage_bps"
            }) or any(type(value) is not str for value in params.values())):
        raise ValueError("paper replay policy or event limit")
    if (type(request["source"]) is not dict or
            set(request["source"]) != {"snapshot_sha256", "as_of_ms", "units"}):
        raise ValueError("invalid Math source envelope")
    source = request["source"]
    digest = source["snapshot_sha256"]
    if (type(digest) is not str or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or type(source["as_of_ms"]) is not int
            or not 0 <= source["as_of_ms"] <= 4102444800000
            or source["units"] != {"price": "quote/base", "volume": "base"}):
        raise ValueError("invalid source identity or units")

    for value in params.values():parse_declared_decimal(value)

    # MarketData historical variant/fold metadata is a *caller assertion*, not a
    # qualified MarketData dataset or proof that a non-POC strategy was executed.
    # Only the actual registered POC BASE algorithm is currently supported.
    comparison = request.get("comparison")
    if "comparison" in request and comparison is None:
        raise ValueError("missing MarketData comparison context")
    if comparison is not None:
        if (type(comparison) is not dict or set(comparison) != {
                "schema", "dataset_id", "dataset_hash", "strategy_name",
                "setup", "variant", "fold", "comparison_group", "symbol"
        } or comparison["schema"] != "terminan.market_data.comparison.v1"
                or type(comparison["dataset_id"]) is not str
                or not _RUN_ID.fullmatch(comparison["dataset_id"])
                or type(comparison["dataset_hash"]) is not str
                or not re.fullmatch("[0-9a-f]{64}", comparison["dataset_hash"])
                or comparison["strategy_name"] != "poc_next_minute"
                or comparison["setup"] != "POC"
                or comparison["variant"] != "BASE"
                or type(comparison["fold"]) is not int
                or not 0 <= comparison["fold"] <= 1000
                or type(comparison["symbol"]) is not str
                or not _SYMBOL.fullmatch(comparison["symbol"])
                or comparison["comparison_group"] != (
                    request["run_id"] + ":" + comparison["symbol"] + ":POC")
                or any(type(item) is not dict or
                       item.get("symbol") != comparison["symbol"]
                       for item in events)):
            raise ValueError("unqualified MarketData comparison context")
    request_sha256 = sha256(request_bytes).hexdigest()
    ledger_path = os.environ.get("TERMINAN_PAPER_LEDGER")
    if ledger_path:
        raise RuntimeError('UNI_PAPER_RECEIPT_CONTRACT_REQUIRED')
    definition=next(item for item in STRATEGIES.discover() if item.id=='poc_next_minute')
    choice = request.get("strategy", {
        "id": definition.id, "version": definition.version,
    })
    if (type(choice) is not dict or set(choice) != {"id", "version"}
            or type(choice["id"]) is not str
            or type(choice["version"]) is not str
            or choice["id"] != definition.id
            or choice["version"] != definition.version
            or not definition.enabled):
        raise ValueError("strategy not registered or disabled")
    identity = strategy_identity(definition)
    lineage = {**historical_lineage(definition), "implementation_fingerprint": identity["fingerprint"]}
    execution_request_sha256 = sha256(canonical_evidence({
        "schema": "math.paper.execution-request.v2", "request_sha256": request_sha256,
        "result_schema": REPLAY_RESULT,
        "implementation_fingerprint": identity["fingerprint"],
    })).hexdigest()
    previous_ms=-1
    for event in events:
        if type(event) is not dict or type(event.get('kind')) is not str:
            raise ValueError('invalid paper replay event')
        kind=event['kind'];stamp=event.get('event_ms');_timestamp(stamp)
        if not previous_ms<=stamp<=source['as_of_ms']:
            raise ValueError('out-of-order replay or event follows source as_of')
        previous_ms=stamp
        if type(event.get('symbol')) is not str or not _SYMBOL.fullmatch(event['symbol']):
            raise ValueError('invalid paper replay symbol')
        common={'kind','event_ms','symbol'}
        if kind=='closed_minute':
            if set(event)!=common|{'profile','close'} or stamp<60000 or stamp%60000:
                raise ValueError('invalid closed-minute event')
        elif kind=='trade':
            if set(event)!=common|{'price'} or type(event['price']) is not str:
                raise ValueError('invalid trade event')
            price=parse_declared_decimal(event['price'])
            if price<=0:raise ValueError('positive replay price required')
        elif kind=='gap':
            if set(event)!=common:raise ValueError('invalid source gap event')
        else:raise ValueError('unknown replay event kind')
    engine = PaperEngine(**params)
    engine.enabled = True  # Only offline simulated fills; no live order route.
    previous_ms = -1
    # Only the versioned fresh REVIEW lane records additional ephemeral lineage.
    # Do not expose it on the historical v4 result or mutate the engine class.
    reference_trace = [] if reference_context_sha256 is not None else None
    reference_by_symbol = {} if reference_trace is not None else None
    entry_by_symbol = {} if reference_trace is not None else None
    for sequence, event in enumerate(events, 1):
        if type(event) is not dict or "kind" not in event:
            raise ValueError("invalid paper replay event")
        kind = event["kind"]
        stamp = event.get("event_ms")
        timestamp = _timestamp(stamp)
        if stamp>source["as_of_ms"]:raise ValueError("event follows source as_of")
        if stamp < previous_ms:
            raise ValueError("out-of-order replay events")
        previous_ms = stamp
        symbol = event.get("symbol")
        if type(symbol) is not str or not _SYMBOL.fullmatch(symbol):
            raise ValueError("invalid paper replay symbol")
        if reference_trace is not None:
            had_position = symbol in engine.positions
        if kind == "closed_minute":
            if set(event) != {"kind", "event_ms", "symbol", "profile", "close"}:
                raise ValueError("invalid closed-minute event")
            if stamp<60000 or stamp % 60000:
                raise ValueError("closed minute must be published at minute boundary")
            math_request = {
                "schema": "math.market.compute.v1",
                "execution_authority": False,
                "source": request["source"],
                "operations": [{
                    "operation": "volume_profile_poc",
                    "input": {"profile": event["profile"], "close": event["close"]},
                }],
            }
            engine.on_math_closed_minute(
                symbol, timestamp - timedelta(minutes=1),
                math_request, compute=compute,
            )
        elif kind == "trade":
            if set(event) != {"kind", "event_ms", "symbol", "price"}:
                raise ValueError("invalid trade event")
            if type(event["price"]) is not str:
                raise ValueError("invalid execution price encoding")
            engine.on_trade(ExecutionTrade(symbol, timestamp, D(event["price"])))
        elif kind == "gap":
            if set(event) != {"kind", "event_ms", "symbol"}:
                raise ValueError("invalid source gap event")
            engine.on_gap(symbol)
        else:
            raise ValueError("unknown replay event kind")
        if reference_trace is not None:
            if kind in ('closed_minute','gap'):
                previous = reference_by_symbol.pop(symbol, None)
                if previous is not None:
                    previous['state'] = 'INVALIDATED'
                if kind == 'closed_minute':
                    declared = {'bar_sequence':sequence,'entry_sequence':None,
                                'entry_time':None,'exit_sequence':None,'exit_time':None,
                                'state':'PENDING'}
                    reference_trace.append(declared);reference_by_symbol[symbol]=declared
            elif not had_position and symbol in engine.positions:
                declared = reference_by_symbol.pop(symbol)
                declared.update(state='CONSUMED',entry_sequence=sequence,entry_time=timestamp.isoformat())
                entry_by_symbol[symbol]=declared
            elif had_position and symbol not in engine.positions:
                declared = entry_by_symbol.pop(symbol)
                declared.update(exit_sequence=sequence,exit_time=timestamp.isoformat())
    result = {
        "schema": REPLAY_RESULT,
        "run_id": request["run_id"],
        "strategy": {
            "id": definition.id,
            "version": definition.version,
            "fingerprint": identity["fingerprint"],
            "implementation_identity": identity,
            "historical_lineage": lineage,
        },
        "status": "OFFLINE_UNATTESTED",
        "provenance": "CALLER_SUPPLIED_UNATTESTED",
        "execution_authority": False,
        "trading_authorized": False,
        "source": request["source"],
        "request_sha256": request_sha256,
        "execution_request_sha256": execution_request_sha256,
        "coverage": "UNKNOWN",
        "encoding": "math.paper.ascii-safe-int.v1",
        "events_processed": len(events),
        "fills": [_serialize(asdict(fill),decimal_encoder=decimal_text) for fill in engine.fills],
        "open_positions": {
            symbol: _serialize(asdict(position),decimal_encoder=decimal_text)
            for symbol, position in sorted(engine.positions.items())
        },
        "state": {
            "reference": _serialize(engine.reference,decimal_encoder=decimal_text),
            "last_trade_time": _serialize(engine.last_trade_time),
            "last_quote_available_time": _serialize(engine.last_quote_available_time),
            "enabled": engine.enabled,
            "policy": {key: _serialize(getattr(engine, key),decimal_encoder=decimal_text) for key in
                       ("notional", "threshold", "stop_pct", "fee_rate", "slippage_bps")},
        },
    }
    if comparison is not None:
        result["comparison"] = {
            **comparison,
            "status": "CALLER_SUPPLIED_UNATTESTED",
            "dataset_qualified": False,
            "strategy_executed": "poc_next_minute",
            "history_requirements": [
                {"dataset": requirement.dataset,
                 "timeframes": list(requirement.timeframes),
                 "required": requirement.required,
                 "coverage_verified": False}
                for requirement in definition.requirements
            ],
        }
        result["receipt_checkpoint"] = {
            "state": "COMPLETE_RESULT_ONLY",
            "resumable": False,
            "events_processed": len(events),
            "request_sha256": request_sha256,
        }
    result["result_sha256"] = sha256(canonical_evidence(result)).hexdigest()
    if reference_trace is None:
        return result
    from .paper_receipts import _REFERENCE_LIFECYCLE, _reference_identity
    raw = canonical_evidence(result)
    for declared in reference_trace:
        b=declared['bar_sequence']
        declared['reference_sha256']=sha256(canonical_evidence(_reference_identity(
            result, events[b-1], b, reference_context_sha256, request_sha256))).hexdigest()
    trace = {'schema':_REFERENCE_LIFECYCLE,'request_sha256':request_sha256,
             'result_sha256':sha256(raw).hexdigest(),'context_sha256':reference_context_sha256,
             'entries':reference_trace}
    lifecycle_raw=canonical_evidence(trace)
    if len(lifecycle_raw)>262144:raise ValueError('REFERENCE_LIFECYCLE_BOUND')
    return {'result':result,'lifecycle':trace,'lifecycle_sha256':sha256(lifecycle_raw).hexdigest(),
            'custody':'NOT_ATTESTED','execution_authority':False,'publication':'BLOCKED','resumable':False}


# Execution/sizing state policy and arithmetic are Math-owned.
def apply_sizing(trades,mode='FIXED',base_size=1,multiplier=2,max_steps=3,max_size=4):
    if mode not in ('FIXED','MARTINGALE','ANTI_MARTINGALE'):raise ValueError('unknown sizing mode')
    if type(max_steps) is not int or not 0<=max_steps<=1_000_000:raise ValueError('invalid sizing step limit')
    owner=_paper_math();out=[];step=0
    trades, financial = prepare_sizing_rows(trades)
    if financial:
        base_size,multiplier,max_size=map(exact_binary64_policy,(base_size,multiplier,max_size))
        if base_size>max_size:
            raise ValueError('PAPER_FINANCIAL_SIZING_BASE_EXCEEDS_CAP')
    for row in trades:
        candidate=dict(row)
        size=owner.paper_scale_value(base_size,1.0) if mode=='FIXED' else owner.paper_size_multiplier(base_size,multiplier,step,max_size)
        candidate['sizing_mode']=mode;candidate['size_multiplier']=size
        if financial:
            candidate, net = scale_saved_financial(owner, row, size, mode)
        else:
            for field in ('pnl','fees','slippage','mfe','mae'):
                if field in candidate and candidate[field] is not None:candidate[field]=owner.paper_scale_value(candidate[field],size)
            net=owner.paper_net_pnl(candidate.get('pnl',0),candidate.get('fees',0),candidate.get('slippage',0))
        out.append(candidate)
        if mode=='MARTINGALE':step=min(max_steps,step+1) if net<0 else 0
        elif mode=='ANTI_MARTINGALE':step=min(max_steps,step+1) if net>0 else 0
    return out


def ruin_stats(trades,starting_equity=100,ruin_fraction=Decimal("0.5")):
    owner=_paper_math();trades, financial = prepare_sizing_rows(trades)
    if financial:
        return exact_ruin_stats(owner,trades,starting_equity,ruin_fraction)
    equity=peak=owner.paper_scale_value(starting_equity,1.0)
    minimum=equity;drawdown=0.0;ruined=False
    threshold=owner.paper_scale_value(equity,ruin_fraction)
    for row in trades:
        net=owner.paper_net_pnl(row.get('pnl',0),row.get('fees',0),row.get('slippage',0))
        equity,peak,minimum,drawdown=owner.paper_equity_update(equity,peak,minimum,drawdown,net)
        if equity<=threshold:ruined=True
    return dict(ending_equity=equity,min_equity=minimum,max_drawdown=drawdown,ruin_threshold=threshold,ruined=ruined)


def _prepare_scale18_quote_review(*, original_schedule, original_policy,
                                  expected_funding_receipts, cost_evidence,
                                  expected_cost_evidence, expected_context):
    """New explicitly versioned pure PaperEngine review lane, never execution.

    No registry addition, constructor, state change, persisted fill, public
    admission, implicit legacy profile change or claimed loaded origin. Kept
    outside the legacy class to preserve its exact source-based fingerprint.
    B/E/K must bind the new installed owner, tariff and protected UNI attempt
    before any route can be exposed. Public execute_quote remains deny-only.
    """
    from .financial_dto import _prepare_scale18_review
    return _prepare_scale18_review(_paper_math(),original_schedule=original_schedule,
        original_policy=original_policy,expected_funding_receipts=expected_funding_receipts,
        cost_evidence=cost_evidence,expected_cost_evidence=expected_cost_evidence,
        expected_context=expected_context)


def _prepare_scale18_sizing_review(rows, **policy):
    from .financial_dto import _scale18_sizing_review
    return _scale18_sizing_review(_paper_math(), rows, **policy)


def _prepare_scale18_ruin_review(rows, *, starting_equity, fraction, original_bundle_sha256):
    from .financial_dto import _scale18_original_ruin_review
    return _scale18_original_ruin_review(_paper_math(), rows, starting_equity=starting_equity,
        fraction=fraction, original_bundle_sha256=original_bundle_sha256)


def _prepare_scale18_sizing_v26_review(rows, *, counter, call_costs, **policy):
    from .financial_dto import _scale18_sizing_v26_review
    return _scale18_sizing_v26_review(_paper_math(),rows,counter=counter,call_costs=call_costs,**policy)


def _prepare_scale18_ruin_v26_review(rows, *, counter, call_costs, **policy):
    from .financial_dto import _scale18_ruin_v26_review
    return _scale18_ruin_v26_review(_paper_math(),rows,counter=counter,call_costs=call_costs,**policy)
