"""Bounded review producer DTO for exact Math quote metrics and saved-net scenarios.

No duplicate financial kernel. Arithmetic delegates to the existing owner; the
fixed28 checks here are assertions of the existing wire invariant, never a new
net computation for publication. Source/coverage and protected execution are
separate. This profile requires A/C/H/L/P/V approval before installation.
"""
from dataclasses import dataclass, fields
from decimal import Decimal, Context, ROUND_HALF_EVEN, DecimalException, MAX_EMAX, MIN_EMIN
import json
from hashlib import sha256
from math import isfinite
import re
from .receipt_codec import canonical_evidence

_SCHEMA = 'math.paper.quote-financial.v2'
_SCENARIO = 'math.paper.sizing-scenario.v2'
_SCENARIO_POLICY = 'EXACT_BINARY64_FACTOR_DECIMAL_PRODUCT_V2'
_NUMERIC = 'FIXED28_HALF_EVEN'
_METRICS = ('entry_price','exit_price','qty','signed_qty','gross_raw',
            'gross_fill','slippage','fees','funding','net')
_MONEY = ('gross_raw','gross_fill','slippage','fees','funding','net')
_FUND_FIELDS = frozenset(('receipt_id','source_id','raw_sha256','sha256','symbol',
                          'event_ms','observed_ms','rate','mark_price'))
_MAX_ABS = Decimal('1e15')
_MAX_ROWS = 4096


def decimal_text(value):
    """Explicit exact, bounded decimal text; no rounding or float coercion."""
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError('FINANCIAL_EXACT_DECIMAL_REQUIRED')
    parts = value.as_tuple()
    if len(parts.digits) > 38 or abs(parts.exponent) > 38 or value.copy_abs() > _MAX_ABS:
        raise ValueError('FINANCIAL_DECIMAL_PROFILE_REFUSED')
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return '0' if value.is_zero() else text


def _decimal(value):
    if type(value) is not str or len(value) > 260 or re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?',value) is None:
        raise ValueError('FINANCIAL_DECIMAL_TEXT_REQUIRED')
    number = Decimal(value)
    if decimal_text(number) != value:
        raise ValueError('FINANCIAL_NONCANONICAL_DECIMAL')
    return number


def parse_declared_decimal(value):
    """Bound exact raw decimal declarations before expansion or owner use."""
    if type(value) is not str or len(value)>256 or re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?',value) is None:
        raise ValueError('FINANCIAL_DECIMAL_DECLARATION_REQUIRED')
    try:number=Decimal(value)
    except DecimalException as exc:raise ValueError('FINANCIAL_DECIMAL_DECLARATION_REQUIRED') from exc
    decimal_text(number)
    return number


def publication_decimal_text(value):
    """The scale18 publication subset is strict; FIXED28 output stays separate."""
    number = _policy_amount(value)
    text = decimal_text(number)
    if '.' in text and len(text.split('.')[1]) > 18:
        raise ValueError('FINANCIAL_PUBLICATION_SCALE_REFUSED')
    return text


def _literal_map(value, required):
    if (type(value) is not dict or len(value) != len(required)
            or any(type(key) is not str for key in value) or set(value) != set(required)):
        raise ValueError('FINANCIAL_CLOSED_RECORD_REQUIRED')
    return value


def _label(value, limit=128):
    if type(value) is not str or not 1 <= len(value) <= limit or re.fullmatch(r'[A-Za-z0-9_.:-]+',value) is None:
        raise ValueError('FINANCIAL_LITERAL_ID_REQUIRED')
    return value


def _hash(value):
    if type(value) is not str or re.fullmatch(r'[a-f0-9]{64}',value) is None:
        raise ValueError('FINANCIAL_RAW_DIGEST_REQUIRED')
    return value


def _clock(value):
    if type(value) is not int or not 0 <= value <= 2**53-1:
        raise ValueError('FINANCIAL_CLOCK_REQUIRED')
    return value


def _funding_row(row):
    _literal_map(row, _FUND_FIELDS)
    for key in ('receipt_id','source_id','symbol'):
        _label(row[key])
    for key in ('raw_sha256','sha256'):
        _hash(row[key])
    if _clock(row['observed_ms']) < _clock(row['event_ms']):
        raise ValueError('FINANCIAL_FUNDING_CLOCK_ORDER')
    for key in ('rate','mark_price'):
        text = row[key]
        if type(text) is not str or not 1 <= len(text) <= 256 or re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?',text) is None:
            raise ValueError('FINANCIAL_FUNDING_DECLARATION')
        number=parse_declared_decimal(text)
        if key=='mark_price' and number<=0:
            raise ValueError('FINANCIAL_FUNDING_MARK_REQUIRED')
    detached=dict(row)
    declared=sha256(canonical_evidence({k:v for k,v in detached.items() if k!='sha256'})).hexdigest()
    if declared!=detached['sha256']:
        raise ValueError('FINANCIAL_FUNDING_DECLARATION_DIGEST')
    return detached


def _funding_rows(rows):
    if type(rows) not in (tuple,list) or len(rows) > 128:
        raise ValueError('FINANCIAL_FUNDING_ROSTER_BOUND')
    out=[]; ids=set(); origins=set(); last=-1
    for row in rows:
        event=_funding_row(row)
        origin=(event['source_id'],event['symbol'],event['event_ms'])
        if event['receipt_id'] in ids or origin in origins or event['event_ms'] <= last:
            raise ValueError('FINANCIAL_FUNDING_ROSTER_ORDER_OR_DUPLICATE')
        ids.add(event['receipt_id']);origins.add(origin);last=event['event_ms'];out.append(event)
    return tuple(out)


def validate_expected_funding(selected, expected):
    observed=_funding_rows(selected)
    if expected is None:
        return 'EXPECTED_ROSTER_MISSING'
    expected_rows=_funding_rows(expected)
    if observed != expected_rows:
        raise ValueError('FINANCIAL_EXPECTED_FUNDING_MISMATCH')
    # Equality of independent inputs must be authenticated outside this DTO.
    return 'EXPECTED_ROSTER_MATCH_UNATTESTED'


@dataclass(frozen=True, slots=True)
class FundingAmount:
    receipt_id: str
    source_id: str
    raw_sha256: str
    sha256: str
    symbol: str
    event_ms: int
    observed_ms: int
    rate: str
    mark_price: str
    amount: str


@dataclass(frozen=True, slots=True)
class QuoteFinancialDTO:
    schema: str
    numeric_policy: str
    price_unit: str
    quantity_unit: str
    money_unit: str
    entry_price: str
    exit_price: str
    qty: str
    signed_qty: str
    gross_raw: str
    gross_fill: str
    slippage: str
    fees: str
    funding: str
    net: str
    fee_bps: str
    slippage_bps: str
    funding_events: tuple[FundingAmount,...]
    coverage: str
    funding_roster_status: str
    cost_roster_status: str
    outcome: str
    net_basis: str
    cost_sign: str
    cost_evidence_chunks: tuple[str,...] | None = None


def _outcome(net):
    return 'BE' if net.is_zero() else ('WIN' if net>0 else 'LOSS')


def _fixed28_check(metrics, amounts):
    # Validate canonical kernel output; do not use this result instead of saved net.
    ctx=Context(prec=28,rounding=ROUND_HALF_EVEN,Emin=MIN_EMIN,Emax=MAX_EMAX,traps=[])
    total=Decimal(0)
    for amount in amounts:
        total=ctx.add(total,amount)
    if total != metrics['funding']:
        raise ValueError('FINANCIAL_FUNDING_SUM_MISMATCH')
    if (metrics['entry_price']<=0 or metrics['exit_price']<=0 or metrics['qty']<=0
            or metrics['signed_qty'].copy_abs()!=metrics['qty'] or metrics['fees']<0 or metrics['slippage']<0):
        raise ValueError('FINANCIAL_QUANTITY_OR_FEE')
    if ctx.subtract(metrics['gross_raw'],metrics['gross_fill']) != metrics['slippage']:
        raise ValueError('FINANCIAL_SLIPPAGE_INVARIANT')
    if ctx.subtract(ctx.subtract(ctx.subtract(metrics['gross_raw'],metrics['slippage']),
                                 metrics['fees']),metrics['funding']) != metrics['net']:
        raise ValueError('FINANCIAL_SAVED_NET_INVARIANT')


def _quote_metrics(metrics_type,metrics):
    if type(metrics) is not metrics_type or not isinstance(metrics,tuple) or len(metrics)!=len(_METRICS):
        raise ValueError('FINANCIAL_CANONICAL_METRICS_REQUIRED')
    values=dict(zip(_METRICS,metrics))
    for value in values.values(): decimal_text(value)
    return values


def quote_policy_decimal(value):
    # The canonical quote kernel supports nonnegative bps <=1000, not rebates.
    decimal_text(value)
    if not Decimal(0)<=value<=Decimal(1000):
        raise ValueError('FINANCIAL_QUOTE_POLICY_REQUIRED')
    return value


def quote_funding_amounts(metrics_type,combined,singletons):
    """Verify each same-owner singleton result before extracting its signed debit."""
    main=_quote_metrics(metrics_type,combined)
    if type(singletons) is not tuple or len(singletons)>128:
        raise ValueError('FINANCIAL_FUNDING_AMOUNTS_MISSING')
    out=[]
    for item in singletons:
        values=_quote_metrics(metrics_type,item)
        if any(values[k]!=main[k] for k in _METRICS if k not in ('funding','net')):
            raise ValueError('FINANCIAL_SINGLETON_BASE_MISMATCH')
        _fixed28_check(values,(values['funding'],))
        out.append(values['funding'])
    _fixed28_check(main,tuple(out))
    return tuple(out)


def quote_financial_snapshot(metrics_type,metrics,selected,amounts,*,fee_bps,slippage_bps,roster_status,side=None):
    values={name:decimal_text(value) for name,value in _quote_metrics(metrics_type,metrics).items()}
    quote_policy_decimal(fee_bps);quote_policy_decimal(slippage_bps)
    if side is not None and (type(side) is not str or side not in ('long','short') or (metrics.signed_qty>0)!=(side=='long')):
        raise ValueError('FINANCIAL_SIGNED_QUANTITY_SIDE_MISMATCH')
    rows=_funding_rows(selected)
    if type(amounts) is not tuple or len(amounts)!=len(rows):
        raise ValueError('FINANCIAL_FUNDING_AMOUNTS_MISSING')
    events=tuple(FundingAmount(**row,amount=decimal_text(amount)) for row,amount in zip(rows,amounts))
    _fixed28_check(dict(zip(_METRICS,metrics)),amounts)
    if roster_status not in ('EXPECTED_ROSTER_MISSING','EXPECTED_ROSTER_MATCH_UNATTESTED'):
        raise ValueError('FINANCIAL_ROSTER_STATUS')
    return QuoteFinancialDTO(_SCHEMA,_NUMERIC,'quote/base','base','quote',
                **values,fee_bps=decimal_text(fee_bps),slippage_bps=decimal_text(slippage_bps),
                funding_events=events,coverage='UNKNOWN',funding_roster_status=roster_status,
                cost_roster_status='NOT_ATTESTED',outcome=_outcome(metrics.net),
                net_basis='REFERENCE_GROSS_MINUS_SLIPPAGE_FEES_FUNDING',cost_sign='POSITIVE_DEBIT_NEGATIVE_CREDIT')


def _financial_wire(row):
    _literal_map(row,tuple(field.name for field in fields(QuoteFinancialDTO)))
    if (row['schema']!=_SCHEMA or row['numeric_policy']!=_NUMERIC
            or (row['price_unit'],row['quantity_unit'],row['money_unit'])!=('quote/base','base','quote')
            or row['coverage']!='UNKNOWN'
            or row['funding_roster_status'] not in ('EXPECTED_ROSTER_MISSING','EXPECTED_ROSTER_MATCH_UNATTESTED')
            or row['cost_roster_status'] not in ('NOT_ATTESTED','EXPECTED_COST_ROSTER_MATCH_UNATTESTED')):
        raise ValueError('FINANCIAL_WIRE_PROFILE')
    values={k:_decimal(row[k]) for k in _METRICS}
    for k in ('fee_bps','slippage_bps'):
        quote_policy_decimal(_decimal(row[k]))
    if values['qty']<=0 or values['signed_qty'].copy_abs()!=values['qty'] or values['fees']<0:
        raise ValueError('FINANCIAL_QUANTITY_OR_FEE')
    events=row['funding_events']
    if type(events) not in (list,tuple) or len(events)>128:
        raise ValueError('FINANCIAL_FUNDING_WIRE_BOUND')
    raws=[];amounts=[]
    for item in events:
        _literal_map(item,_FUND_FIELDS|{'amount'})
        amounts.append(_decimal(item['amount']))
        raws.append({k:v for k,v in item.items() if k!='amount'})
    _funding_rows(raws);_fixed28_check(values,amounts)
    if (row['outcome']!=_outcome(values['net']) or row['net_basis']!='REFERENCE_GROSS_MINUS_SLIPPAGE_FEES_FUNDING'
            or row['cost_sign']!='POSITIVE_DEBIT_NEGATIVE_CREDIT'):
        raise ValueError('FINANCIAL_OUTCOME_OR_BASIS')
    if row['cost_roster_status']=='NOT_ATTESTED':
        if row['cost_evidence_chunks'] is not None:raise ValueError('FINANCIAL_COST_STATUS_MISMATCH')
    else:
        if row['funding_roster_status']!='EXPECTED_ROSTER_MATCH_UNATTESTED':
            raise ValueError('FINANCIAL_COST_STATUS_MISMATCH')
        # Read-only structural/economic verification; never recreate independent custody.
        evidence=decode_cost_evidence(row['cost_evidence_chunks'])
        _verify_cost_amounts(row, evidence, quotes=None)
    return row


def prepare_sizing_rows(trades):
    """No silent conversion of funded fills to legacy pnl-fees-slip rows."""
    if type(trades) not in (tuple,list) or len(trades)>_MAX_ROWS:
        raise ValueError('PAPER_SIZING_BOUNDED_ROWS_REQUIRED')
    captured=[]; kinds=set()
    for row in trades:
        if type(row) is not dict or len(row)>64 or any(type(k) is not str for k in row):
            raise ValueError('PAPER_SIZING_LITERAL_ROW_REQUIRED')
        schema=row.get('schema')
        if schema is not None and type(schema) is not str:
            raise ValueError('PAPER_SIZING_SCHEMA_REQUIRED')
        if schema==_SCHEMA or type(row.get('financial')) is dict or schema==_SCENARIO:
            # Validate an inert detached primitive-only copy before reading it.
            wire=json.loads(canonical_evidence(row))
            if wire.get('schema')==_SCENARIO:
                _validate_scenario(wire)
            else:
                _financial_wire(wire if wire.get('schema')==_SCHEMA else wire['financial'])
            captured.append(wire);kinds.add('financial')
        else:
            if any(k in row for k in ('funding','financial','numeric_policy')):
                raise ValueError('PAPER_UNQUALIFIED_FINANCIAL_ROW')
            if schema is not None or any(k in row for k in ('net','gross_raw','gross_fill','funding_events','scaled_money')):
                raise ValueError('PAPER_UNQUALIFIED_FINANCIAL_ROW')
            captured.append(dict(row));kinds.add('legacy')
    if len(kinds)>1:raise ValueError('PAPER_MIXED_NUMERIC_PROFILES')
    if 'financial' in kinds:
        raise ValueError('FINANCIAL_ORIGINAL_LINEAGE_AND_TARIFF_REQUIRED')
    return tuple(captured),kinds=={'financial'}


def _factor(value):
    # Only the existing binary64 kernel output may enter this explicit bridge.
    # Convert its exact dyadic value, NEVER its shortest decimal spelling.
    if type(value) is not float or not isfinite(value) or value<=0:
        raise ValueError('PAPER_SCENARIO_FACTOR_REQUIRED')
    exact=Decimal.from_float(value)
    decimal_text(exact)  # refuse outside the approved representation; no rounding
    return exact


def exact_binary64_policy(value):
    """Require exact Decimal/int/text input and a lossless legacy-kernel bridge."""
    amount=_policy_amount(value)
    binary=float(amount)
    if not isfinite(binary) or Decimal.from_float(binary)!=amount or amount<=0:
        raise ValueError('PAPER_SIZING_LOSSLESS_BINARY64_REQUIRED')
    return binary


def _signed_product(owner,value,factor):
    if value.is_zero():return Decimal(0)
    product=owner.wall_notional(value.copy_abs(),factor)
    return product.copy_negate() if value<0 else product


def _validate_scenario(row):
    _literal_map(row,('schema','numeric_policy','sizing_mode','size_multiplier','financial','scaled_money','scaled_funding_amounts'))
    if row['numeric_policy']!=_SCENARIO_POLICY or row['sizing_mode'] not in ('FIXED','MARTINGALE','ANTI_MARTINGALE'):
        raise ValueError('PAPER_SCENARIO_PROFILE')
    exact_binary64_policy(row['size_multiplier'])
    _financial_wire(row['financial'])
    _literal_map(row['scaled_money'],_MONEY)
    for value in row['scaled_money'].values():_decimal(value)
    if type(row['scaled_funding_amounts']) is not list or len(row['scaled_funding_amounts'])!=len(row['financial']['funding_events']):
        raise ValueError('PAPER_SCENARIO_FUNDING_LENGTH')
    for value in row['scaled_funding_amounts']:_decimal(value)
    return row


def scale_saved_financial(owner,row,size,mode):
    raise ValueError('FINANCIAL_ORIGINAL_LINEAGE_AND_TARIFF_REQUIRED')

def _scale_saved_financial_review(owner,row,size,mode):
    if type(mode) is not str or mode not in ('FIXED','MARTINGALE','ANTI_MARTINGALE'):
        raise ValueError('PAPER_SCENARIO_PROFILE')
    if row.get('schema')==_SCENARIO:raise ValueError('PAPER_SCENARIO_RESIZING_REFUSED')
    raw=_financial_wire(json.loads(canonical_evidence(row if row.get('schema')==_SCHEMA else row['financial'])))
    factor=_factor(size)
    scaled={key:decimal_text(_signed_product(owner,_decimal(raw[key]),factor)) for key in _MONEY}
    amounts=[decimal_text(_signed_product(owner,_decimal(event['amount']),factor))
             for event in raw['funding_events']]
    result={'schema':_SCENARIO,'numeric_policy':_SCENARIO_POLICY,
            'sizing_mode':mode,'size_multiplier':decimal_text(factor),
            'financial':raw,'scaled_money':scaled,'scaled_funding_amounts':amounts}
    # Never overwrite source financial receipts with hypothetical values.
    return result,_decimal(scaled['net'])


def _policy_amount(value):
    if type(value) is Decimal:return _decimal(decimal_text(value))
    if type(value) is int and abs(value)<=2**53-1:return Decimal(value)
    if type(value) is str:return _decimal(value)
    raise ValueError('PAPER_EXACT_POLICY_AMOUNT_REQUIRED')


def exact_ruin_stats(owner,rows,starting_equity,ruin_fraction):
    raise ValueError('FINANCIAL_ORIGINAL_LINEAGE_AND_TARIFF_REQUIRED')

def _exact_ruin_stats_review(owner,rows,starting_equity,ruin_fraction):
    equity=peak=minimum=_policy_amount(starting_equity)
    fraction=_policy_amount(ruin_fraction)
    if equity<=0 or not 0<fraction<=1:raise ValueError('PAPER_EXACT_RUIN_POLICY')
    threshold=owner.wall_notional(equity,fraction);drawdown=Decimal(0);ruined=equity<=threshold
    for row in rows:
        if row.get('schema')==_SCENARIO:
            scenario=_validate_scenario(row);raw=scenario['financial']
            factor=_decimal(scenario['size_multiplier'])
            # Recheck every hypothetical amount, not only net. The canonical
            # math owner remains the sole product/sum implementation.
            for key in _MONEY:
                value=_signed_product(owner,_decimal(raw[key]),factor)
                if decimal_text(value)!=scenario['scaled_money'][key]:
                    raise ValueError('PAPER_SCENARIO_MONEY_MISMATCH')
            for event,amount in zip(raw['funding_events'],scenario['scaled_funding_amounts']):
                if decimal_text(_signed_product(owner,_decimal(event['amount']),factor))!=amount:
                    raise ValueError('PAPER_SCENARIO_FUNDING_MISMATCH')
            net=_decimal(scenario['scaled_money']['net'])
        else:
            raw=_financial_wire(row if row.get('schema')==_SCHEMA else row['financial'])
            net=_decimal(raw['net'])
        equity=owner.exact_sum((equity,net));peak=max(peak,equity);minimum=min(minimum,equity)
        drawdown=max(drawdown,owner.exact_sum((peak,equity.copy_negate())))
        if equity<=threshold:ruined=True
    return {'ending_equity':decimal_text(equity),'min_equity':decimal_text(minimum),
            'max_drawdown':decimal_text(drawdown),'ruin_threshold':decimal_text(threshold),
            'ruined':ruined,'numeric_policy':'SAVED_NET_EXACT_DECIMAL_V1'}

# Additional qualification only; not a new financial DTO, registry or authority.
# ROUND_TRIP is the only fee/slip split currently available from E16 QuoteMetrics.
# Per-leg source evidence requires a separate approved canonical-kernel contract.
_COST_SCHEMA='math.paper.cost-evidence.review.v1'
_COST_SCOPE=('symbol','epoch','entry_ms','exit_ms','entry_observed_ms','exit_observed_ms',
             'as_of_ms','request_sha256','policy_sha256')
_COST_CONTEXT=_COST_SCOPE+('attempt_id','acquisition_id','currency','revision',
                           'strategy_id','strategy_version','implementation_fingerprint')
_COST_ROW=('receipt_id','source_id','raw_sha256','derived_sha256','event_ms',
           'observed_ms','amount','leg','input_receipt_ids','input_receipt_sha256')
_COST_KINDS=('funding','fees','slippage')


def capture_quote_cost_evidence(observed, expected, *, scope):
    """Closed, ordered, independently supplied *declarations*, not custody.

    Compare complete context and records before calculation. The external UNI/Grid
    owners must authenticate the expected input, issuer and immutable acquisition.
    No positive authority is derived from equality or declared digests.
    """
    if observed is None or expected is None:
        raise ValueError('FINANCIAL_INDEPENDENT_COST_ROSTER_REQUIRED')
    _literal_map(scope,_COST_SCOPE)
    observed_raw=canonical_evidence(observed);expected_raw=canonical_evidence(expected)
    if observed_raw!=expected_raw:
        raise ValueError('FINANCIAL_EXPECTED_COST_ROSTER_MISMATCH')
    return _validate_cost_evidence(json.loads(observed_raw),scope=scope)


def _validate_cost_evidence(row, *, scope):
    _literal_map(row,('schema','context',*_COST_KINDS))
    if row['schema']!=_COST_SCHEMA:raise ValueError('FINANCIAL_COST_SCHEMA')
    context=_literal_map(row['context'],_COST_CONTEXT)
    if any(type(context[k]) is not type(v) or context[k]!=v for k,v in scope.items()):
        raise ValueError('FINANCIAL_COST_SCOPE_MISMATCH')
    for key in ('symbol','epoch','attempt_id','acquisition_id','currency','strategy_id','strategy_version'):
        _label(context[key])
    if re.fullmatch(r'[A-Z0-9]{2,30}',context['symbol']) is None or re.fullmatch(r'[A-Z0-9]{1,16}',context['currency']) is None:
        raise ValueError('FINANCIAL_COST_UNIT_OR_SYMBOL')
    for key in ('request_sha256','policy_sha256','implementation_fingerprint'):_hash(context[key])
    for key in ('entry_ms','exit_ms','entry_observed_ms','exit_observed_ms','as_of_ms','revision'):_clock(context[key])
    if not (context['entry_ms']<context['exit_ms']<=context['as_of_ms'] and
            context['entry_ms']<=context['entry_observed_ms']<context['exit_observed_ms']<=context['as_of_ms'] and
            context['exit_ms']<=context['exit_observed_ms']):
        raise ValueError('FINANCIAL_COST_CLOCK_ORDER')
    ids=set()
    for kind in _COST_KINDS:
        rows=row[kind]
        if type(rows) is not list or (len(rows)>128 if kind=='funding' else len(rows)!=1):
            raise ValueError('FINANCIAL_COST_ROSTER_BOUND_OR_MISSING')
        last=-1
        for cost in rows:
            _literal_map(cost,_COST_ROW)
            rid=_label(cost['receipt_id']);_label(cost['source_id']);_hash(cost['raw_sha256']);_hash(cost['derived_sha256'])
            when=_clock(cost['event_ms']);known=_clock(cost['observed_ms'])
            if rid in ids or not context['entry_ms']<=when<=known<=context['as_of_ms'] or when<=last:
                raise ValueError('FINANCIAL_COST_ORDER_OR_DUPLICATE')
            ids.add(rid);last=when
            amount=_decimal(cost['amount'])
            if kind=='funding':
                if cost['leg']!='FUNDING' or when>=context['exit_ms']:
                    raise ValueError('FINANCIAL_COST_FUNDING_CLOCK_OR_LEG')
                width=1
            else:
                if cost['leg']!='ROUND_TRIP' or when!=context['exit_ms'] or known<context['exit_observed_ms'] or amount<0:
                    raise ValueError('FINANCIAL_COST_ROUND_TRIP_REQUIRED')
                width=2
            for key,check in (('input_receipt_ids',_label),('input_receipt_sha256',_hash)):
                if type(cost[key]) is not list or len(cost[key])!=width:
                    raise ValueError('FINANCIAL_COST_INPUT_RECEIPT_BOUND')
                for item in cost[key]:check(item)
            if len(set(cost['input_receipt_ids']))!=width:
                raise ValueError('FINANCIAL_COST_INPUT_RECEIPT_DUPLICATE')
            preimage={'context':context,'kind':kind,'cost':{k:v for k,v in cost.items() if k!='derived_sha256'}}
            if sha256(canonical_evidence(preimage)).hexdigest()!=cost['derived_sha256']:
                raise ValueError('FINANCIAL_COST_DERIVATION_DIGEST')
    return row


def _verify_cost_amounts(financial, evidence, quotes):
    context=evidence['context']
    events=financial['funding_events']
    if len(events)!=len(evidence['funding']):raise ValueError('FINANCIAL_COST_FUNDING_ROSTER_MISMATCH')
    for item,cost in zip(events,evidence['funding']):
        if (item['symbol']!=context['symbol'] or item['receipt_id']!=cost['receipt_id'] or
                item['source_id']!=cost['source_id'] or item['raw_sha256']!=cost['raw_sha256'] or
                [item['receipt_id']]!=cost['input_receipt_ids'] or [item['sha256']]!=cost['input_receipt_sha256'] or
                item['event_ms']!=cost['event_ms'] or item['observed_ms']!=cost['observed_ms'] or item['amount']!=cost['amount']):
            raise ValueError('FINANCIAL_COST_FUNDING_AMOUNT_OR_ORIGIN_MISMATCH')
    fee=evidence['fees'][0];slip=evidence['slippage'][0]
    if any(fee[k]!=slip[k] for k in ('input_receipt_ids','input_receipt_sha256')):
        raise ValueError('FINANCIAL_COST_QUOTE_ORIGIN_MISMATCH')
    for key in ('fees','slippage'):
        cost=evidence[key][0]
        if cost['amount']!=financial[key]:raise ValueError('FINANCIAL_COST_QUOTE_AMOUNT_OR_ORIGIN_MISMATCH')
        if quotes is not None and (cost['input_receipt_ids']!=[q['receipt_id'] for q in quotes]
                or cost['input_receipt_sha256']!=[q['sha256'] for q in quotes]):
            raise ValueError('FINANCIAL_COST_QUOTE_AMOUNT_OR_ORIGIN_MISMATCH')


def verify_quote_cost_amounts(financial, evidence, quotes):
    """Verify actual canonical metrics, not invented fee/slip leg arithmetic."""
    if type(financial) is not QuoteFinancialDTO:
        raise ValueError('FINANCIAL_CANONICAL_DTO_REQUIRED')
    if type(financial.funding_events) is not tuple or len(financial.funding_events)>128 or any(type(event) is not FundingAmount for event in financial.funding_events):
        raise ValueError('FINANCIAL_CANONICAL_FUNDING_REQUIRED')
    # Do not deep-copy arbitrary nested values (e.g. foreign __deepcopy__ hooks).
    wire={'fees':financial.fees,'slippage':financial.slippage,
          'funding_events':[{field.name:getattr(event,field.name) for field in fields(FundingAmount)}
                            for event in financial.funding_events]}
    _verify_cost_amounts(json.loads(canonical_evidence(wire)),evidence,quotes)
    return 'EXPECTED_COST_ROSTER_MATCH_UNATTESTED'


def encode_cost_evidence(evidence):
    raw=canonical_evidence(evidence).decode('ascii')
    # One immutable exact canonical byte string, segmented only to retain the
    # existing 4096-character scalar cap. No truncation or changed global caps.
    if len(raw)>262144:raise ValueError('FINANCIAL_COST_EVIDENCE_BOUND')
    return tuple(raw[i:i+4096] for i in range(0,len(raw),4096))


def decode_cost_evidence(chunks):
    if (type(chunks) not in (tuple,list) or not 1<=len(chunks)<=64 or
            any(type(x) is not str or not 1<=len(x)<=4096 for x in chunks) or
            any(len(x)!=4096 for x in chunks[:-1])):
        raise ValueError('FINANCIAL_COST_EVIDENCE_CHUNKS')
    raw=''.join(chunks)
    try:evidence=json.loads(raw)
    except (ValueError,RecursionError) as exc:raise ValueError('FINANCIAL_COST_EVIDENCE_DECODE') from exc
    if canonical_evidence(evidence).decode('ascii')!=raw:
        raise ValueError('FINANCIAL_COST_EVIDENCE_CANONICAL')
    if type(evidence) is not dict or type(evidence.get('context')) is not dict or not set(_COST_SCOPE)<=set(evidence['context']):
        raise ValueError('FINANCIAL_COST_EVIDENCE_CONTEXT')
    return _validate_cost_evidence(evidence,scope={k:evidence['context'][k] for k in _COST_SCOPE})


def validate_expected_cost_context(evidence, expected_context):
    """Require the separately supplied original context; equality is NOT trust."""
    _literal_map(expected_context, _COST_CONTEXT)
    if canonical_evidence(expected_context) != canonical_evidence(evidence['context']):
        raise ValueError('FINANCIAL_ORIGINAL_COST_CONTEXT_MISMATCH')


def validate_quote_publication(row, *, expected_cost_evidence, expected_context):
    """Validate the existing DTO for exact scale18 projection, never round or publish.

    FIXED28 remains the sole computation profile. A quote may be perfectly valid
    there yet unrepresentable here. Keep the saved quote and raw declaration
    bytes unchanged. The caller must independently obtain the expected context
    and roster; matching declarations alone leave coverage UNKNOWN.
    """
    wire=json.loads(canonical_evidence(row))
    _financial_wire(wire)
    if (wire['funding_roster_status']!='EXPECTED_ROSTER_MATCH_UNATTESTED'
            or wire['cost_roster_status']!='EXPECTED_COST_ROSTER_MATCH_UNATTESTED'):
        raise ValueError('FINANCIAL_PUBLICATION_COST_ROSTER_REQUIRED')
    embedded=decode_cost_evidence(wire['cost_evidence_chunks'])
    scope={k:embedded['context'][k] for k in _COST_SCOPE}
    evidence=capture_quote_cost_evidence(embedded,expected_cost_evidence,scope=scope)
    validate_expected_cost_context(evidence,expected_context)
    for key in (*_METRICS,'fee_bps','slippage_bps'):
        publication_decimal_text(wire[key])
    for event in wire['funding_events']:
        publication_decimal_text(event['amount'])
        # Raw declared rate/mark spelling is hashed historical evidence, not
        # canonical monetary text; verify lossless value without rewriting it.
        for key in ('rate','mark_price'):
            publication_decimal_text(parse_declared_decimal(event[key]))
    for kind in _COST_KINDS:
        for cost in evidence[kind]:publication_decimal_text(cost['amount'])
    # Assert exact scale18 decompositions of *saved* values; do not generate
    # replacement metrics. With the existing magnitude/scale bounds and <=128
    # funding events, 80 digits suffice for these finite exact additions.
    exact=Context(prec=80,rounding=ROUND_HALF_EVEN,Emin=-99,Emax=99,traps=[])
    money={key:_decimal(wire[key]) for key in _MONEY}
    total=Decimal(0)
    for event in wire['funding_events']:total=exact.add(total,_decimal(event['amount']))
    if (total!=money['funding'] or exact.subtract(money['gross_raw'],money['gross_fill'])!=money['slippage']
            or exact.subtract(exact.subtract(money['gross_fill'],money['fees']),money['funding'])!=money['net']):
        raise ValueError('FINANCIAL_PUBLICATION_EXACT_DECOMPOSITION_REFUSED')
    return wire


def _review_kernel_rebind(owner, row, *, original_schedule, original_policy,
                          expected_cost_evidence, expected_context):
    """Offline review only: explicit original declarations, no admission or tariff.

    Exactly 1+n metrics calls; n funding-domain checks. No independent formulas.
    Caller must not expose this as a runtime capability before V/A/E approval.
    Historical v2 bytes are not modified; this is a verification, not migration.
    """
    wire=json.loads(canonical_evidence(row))
    _financial_wire(wire)
    schedule=json.loads(canonical_evidence(original_schedule))
    policy=json.loads(canonical_evidence(original_policy))
    _literal_map(policy,('notional','fee_bps','slippage_bps','numeric_policy'))
    if policy['numeric_policy']!=_NUMERIC or any(policy[k]!=wire[k] for k in ('fee_bps','slippage_bps')):
        raise ValueError('FINANCIAL_ORIGINAL_POLICY_MISMATCH')
    if wire['cost_roster_status']!='EXPECTED_COST_ROSTER_MATCH_UNATTESTED':
        raise ValueError('FINANCIAL_INDEPENDENT_COST_ROSTER_REQUIRED')
    embedded=decode_cost_evidence(wire['cost_evidence_chunks'])
    scope={k:embedded['context'][k] for k in _COST_SCOPE}
    if (sha256(canonical_evidence(schedule)).hexdigest()!=scope['request_sha256'] or
            sha256(canonical_evidence(policy)).hexdigest()!=scope['policy_sha256']):
        raise ValueError('FINANCIAL_ORIGINAL_INPUT_MISMATCH')
    evidence=capture_quote_cost_evidence(embedded,expected_cost_evidence,scope=scope)
    validate_expected_cost_context(evidence,expected_context)
    from .causal_quotes import validate_causal_schedule
    selected=validate_causal_schedule(**schedule,return_receipts=True)
    x,y=schedule['quotes']; side=schedule['open_decision']['side']
    if side not in ('long','short'):
        raise ValueError('FINANCIAL_SIDE')
    raw_entry=parse_declared_decimal(x['ask' if side=='long' else 'bid'])
    raw_exit=parse_declared_decimal(y['bid' if side=='long' else 'ask'])
    raws=[{k:v for k,v in event.items() if k!='amount'} for event in wire['funding_events']]
    if _funding_rows(raws)!=_funding_rows(selected):
        raise ValueError('FINANCIAL_ORIGINAL_FUNDING_MISMATCH')
    _verify_cost_amounts(wire,evidence,(x,y))
    pairs=tuple((parse_declared_decimal(r['mark_price']),parse_declared_decimal(r['rate'])) for r in raws)
    if any(owner.paper_quote_funding_valid(*pair) is not True for pair in pairs):
        raise ValueError('FINANCIAL_FUNDING_DOMAIN')
    args=(side,raw_entry,raw_exit,_decimal(policy['notional']),_decimal(policy['fee_bps']),_decimal(policy['slippage_bps']))
    metrics=owner.paper_quote_metrics(*args,pairs)
    singles=tuple(owner.paper_quote_metrics(*args,(pair,)) for pair in pairs)
    amounts=quote_funding_amounts(owner.QuoteMetrics,metrics,singles)
    if any(decimal_text(getattr(metrics,k))!=wire[k] for k in _METRICS) or tuple(map(decimal_text,amounts))!=tuple(r['amount'] for r in wire['funding_events']):
        raise ValueError('FINANCIAL_KERNEL_MISMATCH')
    return wire


# New review wire is deliberately separate from historical v2 publication.
_SCALE18_SCHEMA='math.paper.quote-financial.v3.review'
_SCALE18_REQUEST_SCHEMA='math.paper.quote-request.v3.review'
_SCALE18_POLICY='SCALE18_EXACT_ADDITIVE_V1'
_SCALE18_WIRE_BOUND=262144
_SCALE18_FIXED={
    'schema':_SCALE18_SCHEMA,'request_schema':_SCALE18_REQUEST_SCHEMA,
    'numeric_policy':_SCALE18_POLICY,'price_unit':'quote/base',
    'quantity_unit':'base','money_unit':'quote','coverage':'UNKNOWN',
    'custody':'NOT_ATTESTED','execution_authority':False,'trading_authorized':False,
    'cost_sign':'POSITIVE_DEBIT_NEGATIVE_CREDIT',
    'net_basis':'REFERENCE_GROSS_MINUS_SLIPPAGE_FEES_FUNDING',
}


def scale18_review_request_bytes(schedule, policy):
    """New request identity; old schedule/receipt hashes are never rewritten."""
    _literal_map(policy,('notional','fee_bps','slippage_bps','numeric_policy'))
    if policy['numeric_policy']!=_SCALE18_POLICY: raise ValueError('SCALE18_PROFILE')
    for key in ('notional','fee_bps','slippage_bps'):
        value=_decimal(policy[key]);publication_decimal_text(value)
        if key=='notional':
            if not Decimal('1e-9')<=value<=Decimal('1e12'):raise ValueError('SCALE18_NOTIONAL')
        else:quote_policy_decimal(value)
    _literal_map(schedule,('open_decision','close_decision','quotes','funding','latency_ms',
                           'max_quote_age_ms','max_hold_ms','now_ms'))
    raw=canonical_evidence({'schema':_SCALE18_REQUEST_SCHEMA,'schedule':schedule,'policy':policy})
    if len(raw)>_SCALE18_WIRE_BOUND:raise ValueError('SCALE18_REQUEST_BOUND')
    return raw


def scale18_review_work_terms(selected_count, declared_count):
    """Symbolic successful work counts for V; NOT a price, plan or ledger.

    A selected aggregate with n rows and n same-kernel singletons. Validate
    every declared funding row (m), even rows outside the holding interval.
    Caller cannot use counts as authority or a substitute for full P0-P9.
    """
    n,m=selected_count,declared_count
    if type(n) is not int or type(m) is not int or not 0<=n<=m<=128:
        raise ValueError('SCALE18_WORK_DOMAIN')
    return {'metrics_calls':1+n,'funding_domain_calls':m,'book_domain_calls':2,
            'kernel_input_calls':5+9*n,'kernel_round_ratio_calls':6+8*n,
            'kernel_bound_calls':19+21*n,'kernel_decimal_output_calls':10*(1+n)}


def _scale18_canonical_raw(value):
    number=parse_declared_decimal(value)
    publication_decimal_text(number)  # value only; preserve raw spelling/hash
    return number


def _scale18_assert_metrics(metrics, amounts):
    # Assert saved identities only; there is no replacement net calculation.
    exact=Context(prec=80,rounding=ROUND_HALF_EVEN,Emin=-99,Emax=99,traps=[])
    if (metrics['entry_price']<=0 or metrics['exit_price']<=0 or metrics['qty']<=0
            or metrics['signed_qty'].copy_abs()!=metrics['qty'] or metrics['fees']<0 or metrics['slippage']<0):
        raise ValueError('SCALE18_METRICS_DOMAIN')
    total=Decimal(0)
    for amount in amounts:
        publication_decimal_text(amount);total=exact.add(total,amount)
    if (total!=metrics['funding'] or exact.subtract(metrics['gross_raw'],metrics['gross_fill'])!=metrics['slippage']
            or exact.subtract(exact.subtract(metrics['gross_fill'],metrics['fees']),metrics['funding'])!=metrics['net']):
        raise ValueError('SCALE18_EXACT_DECOMPOSITION')



_SCALE18_CALL_KINDS={
    'paper_quote_metrics_scale18':'paper_scale18_metrics',
    'paper_quote_funding_valid':'paper_funding_domain',
    'paper_quote_book_valid':'paper_book_domain',
    'paper_scale18_sizing_factor':'paper_sizing_factor',
    'paper_scale18_sized_notional':'paper_sized_notional',
    'paper_scale18_ruin':'paper_scale18_ruin',
}


def _scale18_v26_call_setup(counter, call_costs):
    """Existing V26 phase, existing counter, explicit owner vectors only.

    Call costs are proposed handoff inputs (not an approved complete tariff).
    Outer F/E/V owner must price codecs, allocations, refusal, binding and the
    other phases. No default cost, new counter, bind, prepay, or cleanup here.
    """
    from math_resource_budget import BudgetCounter
    if type(counter) is not BudgetCounter or not callable(getattr(counter,'begin_bound_constituent_phase',None)):
        raise ValueError('SCALE18_V26_COUNTER_REQUIRED')
    usage=counter.phase_usage()
    if usage['phase']!=4 or usage['failed'] is not False:
        raise ValueError('SCALE18_V26_P4_REQUIRED')
    try:
        _literal_map(call_costs,tuple(_SCALE18_CALL_KINDS.values()))
        costs={}
        for key,v in call_costs.items():
            _literal_map(v,('ops','read_bytes','write_bytes'))
            if any(type(x) is not int or not 0<=x<=2**53-1 for x in v.values()) or v['ops']==0:
                raise ValueError('SCALE18_V26_CALL_COST')
            costs[key]=dict(v)
    except (ValueError,TypeError):
        counter.abort_bound_plan()
        raise
    return counter,costs


def _scale18_call(owner, method, args, v26):
    if v26 is not None:
        counter,costs=v26;kind=_SCALE18_CALL_KINDS[method]
        counter.charge(kind,**costs[kind])
    return getattr(owner,method)(*args)

def _prepare_scale18_review(owner, *, original_schedule, original_policy,
                            expected_funding_receipts, cost_evidence,
                            expected_cost_evidence, expected_context, claimed=None, _v26=None):
    """One versioned producer/rebind path; no PaperEngine or physical effects.

    Complete original declarations and independent context are mandatory. Their
    equality is NOT authentication. Local REVIEW only until a protected issuer,
    installed kernel lineage and full V tariff exist. All funding raw identities
    remain unchanged; derived amounts use their separate context-bound hashes.
    """
    request_raw=scale18_review_request_bytes(original_schedule,original_policy)
    request=json.loads(request_raw);schedule=request['schedule'];policy=request['policy']
    from .causal_quotes import validate_causal_schedule
    selected=validate_causal_schedule(**schedule,return_receipts=True)
    if validate_expected_funding(selected,expected_funding_receipts)!='EXPECTED_ROSTER_MATCH_UNATTESTED':
        raise ValueError('SCALE18_EXPECTED_FUNDING_REQUIRED')
    x,y=schedule['quotes'];side=schedule['open_decision']['side']
    scope={'symbol':x['symbol'],'epoch':x['epoch'],'entry_ms':x['event_ms'],'exit_ms':y['event_ms'],
           'entry_observed_ms':x['observed_ms'],'exit_observed_ms':y['observed_ms'],'as_of_ms':schedule['now_ms'],
           'request_sha256':sha256(request_raw).hexdigest(),
           'policy_sha256':sha256(canonical_evidence(policy)).hexdigest()}
    evidence=capture_quote_cost_evidence(cost_evidence,expected_cost_evidence,scope=scope)
    validate_expected_cost_context(evidence,expected_context)
    # Refuse foreign fee/slip quote pairs and mismatched funding before owner calls.
    if len(selected)!=len(evidence['funding']):raise ValueError('SCALE18_FUNDING_ROSTER')
    declared_rows=[{**raw,'amount':cost['amount'],'derived_sha256':cost['derived_sha256']}
                   for raw,cost in zip(selected,evidence['funding'])]
    costs={kind:evidence[kind][0]['amount'] for kind in ('fees','slippage')}
    _verify_cost_amounts({**costs,'funding_events':declared_rows},evidence,(x,y))
    for value in (*costs.values(),*(row['amount'] for row in declared_rows)):
        if publication_decimal_text(value)!=value:raise ValueError('SCALE18_WIRE')
    base={**_SCALE18_FIXED,'context':evidence['context'],'policy':policy,
          'cost_evidence_sha256':sha256(canonical_evidence(evidence)).hexdigest(),
          'funding_events':declared_rows}
    if claimed is not None:
        _literal_map(claimed,(*base,'metrics','outcome','fingerprint'))
        if any(canonical_evidence(claimed[key])!=canonical_evidence(value) for key,value in base.items()):
            raise ValueError('SCALE18_ORIGINAL_LINEAGE_MISMATCH')
        supplied_metrics=_literal_map(claimed['metrics'],_METRICS)
        for value in supplied_metrics.values():
            if type(value) is not str or publication_decimal_text(value)!=value:
                raise ValueError('SCALE18_WIRE')
        _verify_cost_amounts({**supplied_metrics,'funding_events':declared_rows},evidence,(x,y))
        if claimed['outcome'] not in ('WIN','LOSS','BE'):raise ValueError('SCALE18_OUTCOME')
    # Validate all original bid/ask and funding values (not only selected legs).
    # No extra import or alternate kernel; these are the existing SDK predicates.
    if (getattr(owner,'SCALE18_EXACT_ADDITIVE_V1',None)!=_SCALE18_POLICY or
            not callable(getattr(owner,'paper_quote_metrics_scale18',None))):
        raise ValueError('SCALE18_MATH_CAPABILITY_UNAVAILABLE')
    books=tuple(tuple(_scale18_canonical_raw(q[k]) for k in ('bid','ask')) for q in (x,y))
    funding_domains=tuple(tuple(_scale18_canonical_raw(r[k]) for k in ('mark_price','rate'))
                          for r in schedule['funding']['events'])
    if any(_scale18_call(owner,'paper_quote_book_valid',pair,_v26) is not True for pair in books):raise ValueError('SCALE18_BOOK_DOMAIN')
    if any(_scale18_call(owner,'paper_quote_funding_valid',pair,_v26) is not True for pair in funding_domains):raise ValueError('SCALE18_FUNDING_DOMAIN')
    raw_entry=books[0][1 if side=='long' else 0];raw_exit=books[1][0 if side=='long' else 1]
    args=(side,raw_entry,raw_exit,*(_decimal(policy[k]) for k in ('notional','fee_bps','slippage_bps')))
    pairs=tuple((_scale18_canonical_raw(row['mark_price']),_scale18_canonical_raw(row['rate'])) for row in selected)
    metrics=_scale18_call(owner,'paper_quote_metrics_scale18',(*args,pairs),_v26)
    values=_quote_metrics(owner.QuoteMetrics,metrics)
    if (values['signed_qty']>0)!=(side=='long'):raise ValueError('SCALE18_SIDE')
    amounts=[]
    for pair in pairs:
        singleton=_quote_metrics(owner.QuoteMetrics,_scale18_call(owner,'paper_quote_metrics_scale18',(*args,(pair,)),_v26))
        if any(singleton[k]!=values[k] for k in _METRICS if k not in ('funding','net')):
            raise ValueError('SCALE18_SINGLETON_BASE_MISMATCH')
        _scale18_assert_metrics(singleton,(singleton['funding'],));amounts.append(singleton['funding'])
    _scale18_assert_metrics(values,amounts)
    wire_metrics={k:publication_decimal_text(value) for k,value in values.items()}
    if any(publication_decimal_text(a)!=row['amount'] for a,row in zip(amounts,declared_rows)):
        raise ValueError('SCALE18_KERNEL_FUNDING_MISMATCH')
    _verify_cost_amounts({**wire_metrics,'funding_events':declared_rows},evidence,(x,y))
    wire={**base,'metrics':wire_metrics,'outcome':_outcome(values['net'])}
    wire['fingerprint']=sha256(canonical_evidence(wire)).hexdigest()
    raw=canonical_evidence(wire)
    if len(raw)>_SCALE18_WIRE_BOUND:raise ValueError('SCALE18_RESULT_BOUND')
    if claimed is not None and canonical_evidence(claimed)!=raw:
        raise ValueError('SCALE18_KERNEL_MISMATCH')
    return wire


def _scale18_review_rebind(owner, row, *, original_schedule, original_policy,
                           expected_funding_receipts, expected_cost_evidence, expected_context, _v26=None):
    """Exact versioned comparison to separately supplied original declarations.

    Does not authenticate original bytes or replay an historical receipt. No
    admission, publication or durable ACK. Review requires separately priced work.
    """
    raw=canonical_evidence(row)
    if len(raw)>_SCALE18_WIRE_BOUND:raise ValueError('SCALE18_RESULT_BOUND')
    wire=json.loads(raw)
    if type(wire) is not dict or wire.get('schema')!=_SCALE18_SCHEMA or wire.get('numeric_policy')!=_SCALE18_POLICY:
        raise ValueError('SCALE18_PROFILE')
    if wire.get('fingerprint')!=sha256(canonical_evidence({k:v for k,v in wire.items() if k!='fingerprint'})).hexdigest():
        raise ValueError('SCALE18_FINGERPRINT')
    return _prepare_scale18_review(owner,original_schedule=original_schedule,original_policy=original_policy,
        expected_funding_receipts=expected_funding_receipts,cost_evidence=expected_cost_evidence,
        expected_cost_evidence=expected_cost_evidence,expected_context=expected_context,claimed=wire,_v26=_v26)


def _scale18_original_rows(owner, rows, original_bundle_sha256, _v26=None):
    """One original-bound rebind and homogeneous roster check for both diagnostics."""
    if type(rows) not in (tuple,list) or len(rows)>128:
        raise ValueError('SCALE18_SIZING_ROWS')
    raw=canonical_evidence(rows)
    if len(raw)>262144 or sha256(raw).hexdigest()!=_hash(original_bundle_sha256):
        raise ValueError('SCALE18_ORIGINAL_BUNDLE')
    rows=json.loads(raw);seen=set();prior=-1;cohort=None
    for row in rows:
        _literal_map(row,('wire','binding'))
        binding=_literal_map(row['binding'],('original_schedule','original_policy','expected_funding_receipts','expected_cost_evidence','expected_context'))
        wire=_scale18_review_rebind(owner,row['wire'],**binding,_v26=_v26)
        ctx=wire['context'];identity=tuple(ctx[k] for k in ('symbol','currency','epoch','strategy_id','strategy_version','implementation_fingerprint','revision','policy_sha256'))+tuple(q['source_id'] for q in binding['original_schedule']['quotes'])
        if cohort is None:cohort=identity
        if identity!=cohort or ctx['request_sha256'] in seen or ctx['entry_ms']<prior:
            raise ValueError('SCALE18_SCENARIO_COHORT')
        seen.add(ctx['request_sha256']);prior=ctx['as_of_ms']
        yield wire,binding


def scale18_sizing_review_work_terms(selected_count, declared_count):
    """Successful per-row logical counts; no calibrated price or phase grant.

    Original rebind validates both books and all declared funding domains once.
    Scenario reuses exactly those original raw inputs and reruns the sole kernel
    aggregate + each selected singleton. Notional is formed once HALF_EVEN.
    The factor table is priced once per policy, outside these per-row counts.
    Policy/cap, codecs, hash, validation, cleanup and refusal remain separately
    chargeable; no zero-valued full vector inferred from this diagnostic.
    """
    terms=scale18_review_work_terms(selected_count,declared_count)
    return {**{k:2*v if k.startswith('kernel_') or k=='metrics_calls' else v for k,v in terms.items()},
            'kernel_input_calls':2*terms['kernel_input_calls']+2,
            'kernel_round_ratio_calls':2*terms['kernel_round_ratio_calls']+1,
            'kernel_bound_calls':2*terms['kernel_bound_calls']+1,
            'kernel_decimal_output_calls':2*terms['kernel_decimal_output_calls']+1,
            'sizing_factor_calls':0,'sized_notional_calls':1}


def _scale18_sizing_policy_id(policy):
    return sha256(canonical_evidence({'schema':'math.paper.sizing-policy.v1.review',
        'numeric_policy':_SCALE18_POLICY,'policy':policy})).hexdigest()


def _scale18_sizing_funding_digest(original_fingerprint, original_bundle_sha256,
                                   policy_id, factor, receipt_sha256, amount):
    return sha256(canonical_evidence({'schema':'math.paper.sizing-funding.v4.review',
        'numeric_policy':_SCALE18_POLICY,'original_fingerprint':original_fingerprint,
        'original_bundle_sha256':original_bundle_sha256,'sizing_policy_id':policy_id,
        'factor':factor,'receipt_sha256':receipt_sha256,'amount':amount})).hexdigest()


def _scale18_sizing_review(owner, rows, *, mode, base, multiplier, cap, max_steps,
                           original_bundle_sha256, _v26=None):
    """Detached original-bound scenarios. No qualified coverage or grant.

    An independently acquired original digest is mandatory; caller equality is
    not authentication. No result escapes until the whole batch has passed.
    """
    if (type(mode) is not str or mode not in ('FIXED','MARTINGALE','ANTI_MARTINGALE')
            or type(max_steps) is not int or not 0<=max_steps<=128):
        raise ValueError('SCALE18_SIZING_POLICY')
    last_step=0 if mode=='FIXED' else max_steps
    # Charge each exact owner call before use when the existing V26 seam is bound.
    # Retain only admitted factors and finish policy validation before row rebind.
    factors=[_scale18_call(owner,'paper_scale18_sizing_factor',(base,multiplier,step,cap),_v26)
             for step in range(last_step+1)]
    policy=json.loads(canonical_evidence({'mode':mode,'base':base,'multiplier':multiplier,'cap':cap,'max_steps':max_steps}))
    policy_id=_scale18_sizing_policy_id(policy)
    out=[];step=0
    for wire,binding in _scale18_original_rows(owner,rows,original_bundle_sha256,_v26):
        factor=dict(factors[step])
        schedule=binding['original_schedule'];p=binding['original_policy'];side=schedule['open_decision']['side'];x,y=schedule['quotes']
        notional=_scale18_call(owner,'paper_scale18_sized_notional',(_decimal(p['notional']),factor),_v26)
        args=(side,_scale18_canonical_raw(x['ask' if side=='long' else 'bid']),_scale18_canonical_raw(y['bid' if side=='long' else 'ask']),notional,_decimal(p['fee_bps']),_decimal(p['slippage_bps']))
        pairs=tuple((_scale18_canonical_raw(r['mark_price']),_scale18_canonical_raw(r['rate'])) for r in wire['funding_events'])
        values=_quote_metrics(owner.QuoteMetrics,_scale18_call(owner,'paper_quote_metrics_scale18',(*args,pairs),_v26));amounts=[]
        for pair in pairs:
            singleton=_quote_metrics(owner.QuoteMetrics,_scale18_call(owner,'paper_quote_metrics_scale18',(*args,(pair,)),_v26))
            if any(singleton[k]!=values[k] for k in _METRICS if k not in ('funding','net')):raise ValueError('SCALE18_SCENARIO_SINGLETON')
            _scale18_assert_metrics(singleton,(singleton['funding'],));amounts.append(singleton['funding'])
        _scale18_assert_metrics(values,amounts)
        outcome=_outcome(values['net'])
        funding_events=[]
        for row,amount in zip(wire['funding_events'],amounts):
            amount_text=publication_decimal_text(amount)
            event={k:row[k] for k in _FUND_FIELDS}
            event.update(amount=amount_text,scenario_amount_sha256=_scale18_sizing_funding_digest(
                wire['fingerprint'],original_bundle_sha256,policy_id,factor,row['sha256'],amount_text))
            funding_events.append(event)
        result={'schema':'math.paper.sizing-scenario.v4.review','numeric_policy':_SCALE18_POLICY,
                'original_fingerprint':wire['fingerprint'],'original_bundle_sha256':original_bundle_sha256,
                'sizing_policy':policy,'sizing_policy_id':policy_id,'factor':factor,'notional':publication_decimal_text(notional),
                'metrics':{k:publication_decimal_text(v) for k,v in values.items()},
                'funding_events':funding_events,
                'outcome':outcome,'coverage':'UNKNOWN','custody':'NOT_ATTESTED','execution_authority':False,'trading_authorized':False}
        result['fingerprint']=sha256(canonical_evidence(result)).hexdigest();out.append(result)
        step=min(max_steps,step+1) if (mode=='MARTINGALE' and outcome=='LOSS' or mode=='ANTI_MARTINGALE' and outcome=='WIN') else 0
    if len(canonical_evidence(out))>262144:raise ValueError('SCALE18_SCENARIO_OUTPUT_BOUND')
    return out


def _scale18_tick_text(value):
    numerator,denominator=value.as_integer_ratio()
    units,remainder=divmod(numerator*10**18,denominator)
    if remainder:raise ValueError('SCALE18_INPUT_SCALE')
    return str(units)


def _scale18_ruin_result(owner, nets, starting_equity, fraction, kind, lineage, v26):
    start=_policy_amount(starting_equity)
    common={'numeric_policy':_SCALE18_POLICY,'coverage':'UNKNOWN','custody':'NOT_ATTESTED',
            'execution_authority':False,'trading_authorized':False}
    try:
        result=_scale18_call(owner,'paper_scale18_ruin',(nets,start,fraction),v26)
    except owner.Scale18RuinOverflow as overflow:
        return {'schema':'math.paper.ruin-refusal.v1.review',**common,
                'ruin_kind':kind,'status':'REFUSED','reason':'SCALE18_OUTPUT_OVERFLOW',
                'overflow_field':overflow.field,'overflow_step':overflow.step,
                'ruined':True if overflow.observed_step is not None else None,
                'ruin_observed_step':overflow.observed_step,
                'starting_equity_ticks':str(overflow.initial_ticks),
                'ruin_fraction':overflow.fraction,'lineage':lineage}
    schema=('math.paper.original-ruin.v4.review' if kind=='ORIGINAL'
            else 'math.paper.ruin.v4.review')
    return {'schema':schema,**common,**lineage,'starting_equity_ticks':_scale18_tick_text(start),
            'ending_equity_ticks':_scale18_tick_text(result['ending_equity']),
            'min_equity_ticks':_scale18_tick_text(result['min_equity']),
            'max_drawdown_ticks':result['max_drawdown_ticks'],
            'ruin_threshold_ticks':result['ruin_threshold_ticks'],
            'ruin_fraction':dict(fraction),'ruined':result['ruined']}


def _scale18_sizing_ruin_review(owner, rows, *, starting_equity, fraction, _v26=None, **policy):
    # Rebind original evidence and form fresh scenario primitives before ruin.
    # Never accept detached scenario nets as an authority-bearing input.
    scenarios=_scale18_sizing_review(owner,rows,**policy,_v26=_v26)
    return _scale18_ruin_result(owner,[_decimal(r['metrics']['net']) for r in scenarios],
        starting_equity,fraction,'SCENARIO',{'scenario_fingerprints':[r['fingerprint'] for r in scenarios]},_v26)


def _scale18_original_ruin_review(owner, rows, *, starting_equity, fraction, original_bundle_sha256, _v26=None):
    nets=[];pins=[]
    for wire,_ in _scale18_original_rows(owner,rows,original_bundle_sha256,_v26):
        nets.append(_decimal(wire['metrics']['net']));pins.append(wire['fingerprint'])
    lineage={'original_bundle_sha256':original_bundle_sha256,'original_fingerprints':pins}
    return _scale18_ruin_result(owner,nets,starting_equity,fraction,'ORIGINAL',lineage,_v26)


def _scale18_sizing_v26_review(owner, rows, *, counter, call_costs, **policy):
    """Explicit source-level V26 call seam; no whole-plan tariff or grant.

    The already bound outer owner opens P4 and owns emergency/terminal closure.
    This lane charges call constituents before invoking the same SDK functions;
    it never prepays P4 again. A refusal aborts the existing plan, not a retry.
    """
    v26=_scale18_v26_call_setup(counter,call_costs)
    try:
        return _scale18_sizing_review(owner,rows,**policy,_v26=v26)
    except Exception:
        counter.abort_bound_plan()
        raise


def _scale18_ruin_v26_review(owner, rows, *, counter, call_costs, **policy):
    v26=_scale18_v26_call_setup(counter,call_costs)
    try:
        result=_scale18_original_ruin_review(owner,rows,**policy,_v26=v26)
    except Exception:
        counter.abort_bound_plan()
        raise
    if result['schema']=='math.paper.ruin-refusal.v1.review':
        counter.abort_bound_plan()
    return result
