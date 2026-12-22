"""REVIEW adapter only. Protected owner supplies the callbacks and trusted quote.
No issuer, physical allocator, retry registry or second budget is implemented.
"""
from struct import Struct
from asyncio import CancelledError
from math_resource_budget import BudgetCounter, BudgetExceeded, MAX

LIVE_CAP=16_777_216
WIRE_CAP=262_144
DOMAINS=('resolver','raw_input','python','native','fit','encoding','transport','cleanup','other')
# source, attempt, plan, owner context (all 32 bytes); bootstrap 5 axes;
# ten phase rows with 5 axes plus nine disjoint incremental live categories.
FORMAT=Struct('>8s32s32s32s32s'+'Q'*(5+10*(5+len(DOMAINS))))
MAGIC=b'V16FULL\0'
KINDS=('graph.accept', 'graph.append', 'graph.compare', 'graph.component', 'graph.edge', 'graph.group', 'graph.groups_init', 'graph.id', 'graph.init', 'graph.lookup', 'graph.move', 'graph.order', 'graph.pair', 'graph.parent_read', 'graph.parent_write', 'graph.rank_read', 'graph.rank_write', 'graph.scan', 'other', 'serialization')
KEYS=('ops','read_bytes','write_bytes','live_bytes','output_bytes')

def _vector(row):
    if type(row) is not tuple or len(row)!=5 or any(type(x) is not int or not 0<=x<=MAX for x in row):
        raise ValueError('INVALID_BOUND')
    return row

def admit(counter, *, bootstrap, source, attempt, owner_context,
          authenticated_quote, dispose_rejected):
    """Owner-only entry. Both callbacks must be existing protected owner seams.
    bootstrap is trusted independently of quote and includes gate, verifier,
    refusal/disposal and invocation overhead; outer owner pays entry/prepay
    failure path. Callback must authenticate *all* bytes before returning a
    bounded payload. No caller-supplied verifier or self-issued authorization.
    Return existing V26 digest; caller must use existing phase lifecycle.
    """
    # Reject foreign/used counters outside this attempt's disposal lifecycle.
    # Freshness is necessary, not proof of the caller's exclusive ownership.
    if type(counter) is not BudgetCounter: raise TypeError('EXISTING_V26_REQUIRED')
    if not counter.is_fresh_for_admission(): raise ValueError('COUNTER_NOT_FRESH')
    bound=False
    try:
        boot=_vector(bootstrap)
        if not boot[0] or not boot[3]: raise ValueError('BOOTSTRAP_REQUIRED')
        s=counter.snapshot()
        if s['live_bytes']+boot[3]>LIVE_CAP or s['output_bytes']+boot[4]>WIRE_CAP:
            raise BudgetExceeded('BOOTSTRAP_CAP')
        counter.prepay_phase('other',**dict(zip(KEYS,boot)))
        # No quote retrieval, parsing or verification before the above debit.
        raw=authenticated_quote(FORMAT.size)
        if type(raw) is not bytes or len(raw)!=FORMAT.size: raise ValueError('QUOTE_SIZE')
        magic,src,att,plan,ctx,*values=FORMAT.unpack(raw)
        if magic!=MAGIC or (src,att,ctx)!=(source,attempt,owner_context): raise ValueError('OWNER_IDENTITY')
        if tuple(values[:5])!=boot: raise ValueError('BOOTSTRAP_BINDING')
        phases=[]
        for i in range(10):
            at=5+i*(5+len(DOMAINS)); row=_vector(tuple(values[at:at+5])); parts=values[at+5:at+5+len(DOMAINS)]
            if any(x>MAX for x in parts) or sum(parts)!=row[3] or not row[0]: raise ValueError('LIVE_BREAKDOWN')
            phases.append(row)
        phases=tuple(phases)
        total=counter.preflight_p0_p9(phases); s=counter.snapshot()
        if total[3]+s['live_bytes']>LIVE_CAP or total[4]+s['output_bytes']>WIRE_CAP: raise BudgetExceeded('FULL_OPERATION_CAP')
        d=counter.bind_p0_p9(phases,source_digest=src.hex(),attempt_digest=att.hex(),expected_plan_digest=plan.hex(),constituent_phases=(4,),constituent_kinds=KINDS)
        bound=True
        counter.reserve_bound_emergency(d); counter.prepay_bound_phase(0,d)
        return d
    except (Exception, CancelledError) as primary:
        if bound:
            try: counter.abort_bound_plan()
            except (Exception, CancelledError) as abort_error:
                primary.add_note('BOUND_ABORT_FAILED: '+type(abort_error).__name__)
        # Owner must invalidate this attempt and discard counter, including
        # unbound rejection. A callback error is not proof of disposal.
        try: dispose_rejected(attempt,counter)
        except (Exception, CancelledError) as secondary:
            primary.add_note('REJECTED_ATTEMPT_DISPOSAL_FAILED: '+type(secondary).__name__)
            raise primary from secondary
        raise
