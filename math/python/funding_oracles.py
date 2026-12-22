"""Offline declared funding roster comparator; numerical work uses existing SDK."""
from decimal import Decimal
from market_math import paper_quote_metrics_scale18


def funding_model_review(*, side, raw_entry, raw_exit, notional, fee_bps, slippage_bps,
                         entry_ms, exit_ms, evaluation_ms, expected_times, observed,
                         rate_unit, funding_basis, exit_boundary, provenance=None):
    """Events: (settlement_ms, available_ms, mark, rate), caller declared.
    Rates have one mandatory roster-wide tag; mixed units are not supported.

    Exact equality with expected roster is structural, not proof of completeness.
    Endpoints are ambiguous and rejected. No entry-time knowledge claim.
    """
    if type(rate_unit) is not str or rate_unit not in ('BPS','FRACTION'):
        raise ValueError('FUNDING_RATE_UNIT')
    if funding_basis != 'MARK_QUANTITY':
        raise ValueError('FUNDING_BASIS_UNSUPPORTED')
    if exit_boundary != 'REJECT_AMBIGUOUS_ENDPOINTS':
        raise ValueError('FUNDING_BOUNDARY_UNSUPPORTED')
    def clock(v): return type(v) is int and 0<=v<=4102444800000
    if not all(map(clock,(entry_ms,exit_ms,evaluation_ms))) or not entry_ms<exit_ms<=evaluation_ms:
        raise ValueError('FUNDING_CLOCK')
    if type(expected_times) is not tuple or type(observed) is not tuple or len(expected_times)>128 or len(observed)!=len(expected_times):
        raise ValueError('FUNDING_ROSTER')
    if not all(clock(t) and entry_ms<t<exit_ms for t in expected_times) or any(a>=b for a,b in zip(expected_times,expected_times[1:])):
        raise ValueError('FUNDING_EXPECTED_ORDER')
    # Optional explicit source declaration; never authenticate a caller assertion.
    if provenance is not None:
        import re
        if (type(provenance) is not dict or set(provenance)!={'source_sha256','expected_schedule_sha256','rate_unit','quote_currency','quantity_unit'}
            or any(type(provenance[k]) is not str or re.fullmatch('[0-9a-f]{64}',provenance[k]) is None for k in ('source_sha256','expected_schedule_sha256'))
            or provenance['rate_unit'] != rate_unit
            or any(type(provenance[k]) is not str or re.fullmatch('[A-Z0-9]{1,16}',provenance[k]) is None for k in ('quote_currency','quantity_unit'))):
            raise ValueError('FUNDING_PROVENANCE_DECLARATION')
    pairs=[]
    for t,row in zip(expected_times,observed):
        if type(row) is not tuple or len(row)!=4: raise ValueError('FUNDING_EVENT')
        event,available,mark,rate=row
        if not clock(event) or event!=t or not clock(available) or not event<=available<evaluation_ms:
            raise ValueError('FUNDING_EVENT_ASSOCIATION')
        if type(mark) is not Decimal or type(rate) is not Decimal: raise ValueError('FUNDING_DECIMAL_REQUIRED')
        if not rate.is_finite(): raise ValueError('FUNDING_RATE_DOMAIN')
        if rate_unit == 'BPS':
            p=rate.as_tuple()
            if len(p.digits)>38 or abs(p.exponent)>34 or rate.copy_abs()>Decimal(10000):
                raise ValueError('FUNDING_RATE_DOMAIN')
            rate=Decimal((p.sign,p.digits,p.exponent-4))
        pairs.append((mark,rate))
    metrics=paper_quote_metrics_scale18(side,raw_entry,raw_exit,notional,fee_bps,slippage_bps,tuple(pairs))
    return {'metrics':metrics,'roster_match':True,'rate_unit':rate_unit,'funding_basis':funding_basis,'exit_boundary':exit_boundary,'funding_completeness':'NOT_ATTESTED',
            'provenance':dict(provenance) if provenance is not None else None,'provenance_status':'CALLER_DECLARED_NOT_ATTESTED' if provenance is not None else 'NOT_ATTESTED','source_authentication':'NOT_EVALUATED','historical_coverage':'NOT_ATTESTED',
            'expected_roster_origin':'CALLER_DECLARED','entry_time_knowledge':'NOT_ATTESTED','execution_authority':False,'trading_authorized':False}
