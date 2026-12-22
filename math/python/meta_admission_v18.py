"""REVIEW ONLY: owner-bound batch call on existing V26 and V16 admission.
No issuer, controller, durable disposal or physical tariff is supplied here.
"""
from decimal import Decimal
from asyncio import CancelledError
from hashlib import sha256
from sys import implementation, getsizeof
from struct import calcsize
from full_operation_v16 import admit, MAX, FORMAT, DOMAINS
from market_math import MAX_ORDERFLOW_BATCH, _orderflow_decimal
from orderflow_metrics import _project_records, _calculate_records


def context_for_count(owner_context, count, kernel_cost, iterator_ops, next_ops):
    if type(owner_context) is not bytes or len(owner_context) != 32:
        raise ValueError('OWNER_CONTEXT')
    if count is not None and (type(count) is not int or not 0 <= count <= MAX):
        raise ValueError('COUNT_DOMAIN')
    if type(kernel_cost) is not tuple or len(kernel_cost) != 5 or any(type(x) is not int or not 0 <= x <= MAX for x in kernel_cost):
        raise ValueError('KERNEL_COST_DOMAIN')
    if any(type(x) is not int or not 1 <= x <= MAX for x in (iterator_ops,next_ops)):
        raise ValueError('ITERATOR_COST_DOMAIN')
    marker = b'\x00' if count is None else b'\x01'+count.to_bytes(8,'big')
    return sha256(b'V18.meta.calculate.count.v1\0'+owner_context+marker+b''.join(x.to_bytes(8,'big') for x in (*kernel_cost,iterator_ops,next_ops))).digest()


def _projection_shallow_floor(max_rows):
    """Necessary CPython projection floor only; not a physical tariff."""
    if implementation.name != 'cpython':
        raise ValueError('META_RUNTIME_UNQUALIFIED')
    return getsizeof([]) + max_rows * (calcsize('P') + getsizeof((None,None,None)))


def run_review(counter, *, bootstrap, source, attempt, owner_context,
               count, bound_context, authenticated_quote, resolver, dispose_rejected,
               kernel_cost, iterator_ops, next_ops, initial_delta=Decimal(0)):
    """Local integration candidate; logical iterator ops only, not a physical tariff. All arguments/callbacks owner-only.
    Independent owner must price outer entry, count+EOF probe,
    resolver, all retained domains, kernel and disposal before entry.
    The fixture kernel_cost is a constituent quote, not a physical tariff.
    """
    # Protected owner supplies the expected 32-byte context. Recomputing
    # its count/cost commitment and authenticating the detailed envelope
    # happen INSIDE V16's independently prepaid bootstrap callback.
    # The outer entry and failed-prepayment path still need owner bounds.
    projection_live = 0
    def verify_after_prepayment(size):
        nonlocal projection_live
        raw = authenticated_quote(size)
        if context_for_count(owner_context,count,kernel_cost,iterator_ops,next_ops) != bound_context:
            raise ValueError('META_CONTEXT_BINDING')
        # Authenticated P2 aggregate must cover iterator construction and
        # every next, including EOF/overflow. No resolver before this check.
        if count is None or count <= MAX_ORDERFLOW_BATCH:
            if type(raw) is not bytes or len(raw) != FORMAT.size:
                raise ValueError('QUOTE_SIZE')
            max_rows = MAX_ORDERFLOW_BATCH if count is None else count
            values = FORMAT.unpack(raw)
            p2 = 10 + 2*(5+len(DOMAINS))
            p2_ops = values[p2]
            projection_live = values[p2+5+DOMAINS.index('python')]
            if projection_live < _projection_shallow_floor(max_rows):
                raise ValueError('META_PROJECTION_FLOOR_UNFUNDED')
            p4 = 10 + 4*(5+len(DOMAINS))
            if not kernel_cost[3] or any(cost > cap for cost, cap in zip(kernel_cost, values[p4:p4+5])):
                raise ValueError('META_KERNEL_UNFUNDED')
            if iterator_ops+(max_rows+1)*next_ops > p2_ops:
                raise ValueError('META_SENTINEL_UNFUNDED')
        return raw
    d = admit(counter, bootstrap=bootstrap, source=source, attempt=attempt,
              owner_context=bound_context, authenticated_quote=verify_after_prepayment,
              dispose_rejected=dispose_rejected)
    try:
        if count is not None and count > MAX_ORDERFLOW_BATCH:
            raise ValueError('META_COUNT_CAP')
        if not isinstance(initial_delta, Decimal) or not initial_delta.is_finite():
            raise ValueError('invalid initial delta')
        _orderflow_decimal(initial_delta)
        counter.close_bound_phase(0,d)
        counter.prepay_bound_phase(1,d)
        stream = resolver()  # only after full admission + P1 prepay
        counter.close_bound_phase(1,d)
        counter.prepay_bound_phase(2,d)
        # Authenticated exact count, bounded projection; EOF/overflow probe
        # is independently included in the owner's P2 quote.
        def prepaid_iterator():
            counter.charge('other',ops=iterator_ops)
            it = iter(stream)
            for _ in range((MAX_ORDERFLOW_BATCH if count is None else count)+1):
                counter.charge('other',ops=next_ops)
                try:
                    item = next(it)
                except StopIteration:
                    return
                yield item
        # Conservatively keep the authenticated P2 Python envelope in logical
        # effect custody through P4 and cleanup; this is not a physical tariff.
        # P2 has already been paid, so this consumes only its allowance.
        counter.reserve_memory(projection_live)
        rows = _project_records(prepaid_iterator(), expected_count=count)
        counter.close_bound_phase(2,d)
        counter.prepay_bound_phase(3,d)
        counter.close_bound_phase(3,d)
        counter.begin_bound_constituent_phase(4,d)
        # All quoted constituent allocation and compute before invocation.
        ops,read,write,live,out = kernel_cost
        counter.charge('other',ops=ops,read_bytes=read,write_bytes=write)
        counter.reserve_memory(live)
        counter.charge_output(out)
        result = _calculate_records(rows,initial_delta)
        counter.close_bound_phase(4,d)
        for i in (5,6,7,8,9):
            counter.prepay_bound_phase(i,d)
            counter.close_bound_phase(i,d)
        return result
    except (Exception, CancelledError) as primary:
        try: counter.abort_bound_plan()
        except (Exception, CancelledError) as exc: primary.add_note('BOUND_ABORT_FAILED: '+type(exc).__name__)
        try: dispose_rejected(attempt,counter)
        except (Exception, CancelledError) as exc:
            primary.add_note('REJECTED_ATTEMPT_DISPOSAL_FAILED: '+type(exc).__name__)
            raise primary from exc
        raise
