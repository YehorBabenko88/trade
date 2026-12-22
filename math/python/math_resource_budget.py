"""DEV_CANDIDATE logical budget; not a native resource or authority grant."""
from dataclasses import dataclass, fields

MAX = (1 << 53) - 1
MAX_KINDS = 256
KINDS = frozenset(('coordinate', 'enumeration', 'pair_lookup', 'comparison', 'face', 'pivot', 'dsu_read', 'dsu_write', 'xor_word', 'serialization', 'sample', 'other'))

class BudgetExceeded(ValueError):
    pass

def _uint(value):
    if type(value) is not int or not 0 <= value <= MAX:
        raise ValueError('expected bounded unsigned integer')
    return value

def _validate_kind(kind):
    if type(kind) is not str or not kind or len(kind)>64 or not kind.isascii() or not all(ch.isalnum() or ch in "_.-" for ch in kind):
        raise ValueError('unknown operation kind')

@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_ops: int
    max_read_bytes: int
    max_write_bytes: int
    max_live_bytes: int
    max_output_bytes: int
    def __post_init__(self):
        for f in fields(self):
            _uint(getattr(self, f.name))

class BudgetCounter:
    """Single-thread-owned counter; share across nested kernels, not threads."""
    __slots__ = ('_limits', '_ops', '_read', '_write', '_live', '_peak', '_output', '_failed', '_kinds', '_bound_plan', '_bound_digest', '_bound_next', '_bound_open',
                 '_allowance_mode', '_phase_remaining', '_phase_live', '_phase_peak',
                 '_emergency_paid', '_emergency_used', '_retained_effect_live',
                 '_constituent_mode', '_constituent_phases', '_constituent_kinds', '_constituent_start',
                 '_emergency_active', '_emergency_blocked')
    def __init__(self, limits):
        if type(limits) is not BudgetLimits:
            raise TypeError('BudgetLimits required')
        self._limits = limits
        self._ops = self._read = self._write = self._live = self._peak = self._output = 0
        self._failed = False
        self._kinds = dict.fromkeys(sorted(KINDS), 0)
        self._bound_plan = self._bound_digest = None
        self._bound_next = 0
        self._bound_open = False
        self._allowance_mode = False
        self._phase_remaining = None
        self._phase_live = self._phase_peak = 0
        self._emergency_paid = False
        self._emergency_used = 0
        self._retained_effect_live = 0
        self._constituent_mode = False
        self._constituent_phases = ()
        self._constituent_kinds = ()
        self._constituent_start = None
        self._emergency_active = None
        self._emergency_blocked = False
    def is_fresh_for_admission(self):
        """Read-only local eligibility, not authenticated owner identity.

        The single-thread owner must supply an exclusively owned counter.
        A previously charged, failed or bound counter is never reusable here.
        No snapshot allocation, lifecycle transition or new spendable balance.
        """
        return (not self._failed and self._bound_plan is None
                and self._ops == self._read == self._write == self._live == 0
                and self._peak == self._output == 0
                and len(self._kinds) == len(KINDS))

    def _check(self, checks):
        if self._failed:
            raise BudgetExceeded('BUDGET_EXCEEDED')
        if any(cost > limit - used for cost, limit, used in checks):
            self._failed = True
            raise BudgetExceeded('BUDGET_EXCEEDED')
    def preflight(self, *, ops=0, read_bytes=0, write_bytes=0, live_bytes=0, output_bytes=0, kinds=()):
        """Nondebit check. In V25, only the opened prepaid phase is checked."""
        if self._constituent_start is not None:
            self._check_constituent((ops, read_bytes, write_bytes, live_bytes, output_bytes), kinds)
            return
        if self._allowance_mode:
            self._check_allowance((ops, read_bytes, write_bytes, live_bytes, output_bytes), kinds)
            return
        self._global_preflight(ops=ops, read_bytes=read_bytes, write_bytes=write_bytes,
                               live_bytes=live_bytes, output_bytes=output_bytes, kinds=kinds)

    def _global_preflight(self, *, ops=0, read_bytes=0, write_bytes=0, live_bytes=0, output_bytes=0, kinds=()):
        """Check remaining resources and the trusted plan's exact kind union.

        No debit or slot reservation on success; capacity failure is terminal.
        Invalid schema is nonterminal. The single owner must include bounded
        admission overhead in its enclosing plan's own resource quote.
        At most 256 literal names of at most 64 ASCII characters are examined;
        no caller iteration/coercion or copy of the current registry is needed.
        """
        if type(kinds) is not tuple or len(kinds)>MAX_KINDS:
            raise ValueError('invalid operation kind roster')
        missing_count = 0
        if kinds:
            missing = set()
            for kind in kinds:
                _validate_kind(kind)
                if kind not in self._kinds:
                    missing.add(kind)
            missing_count = len(missing)
        costs = tuple(map(_uint, (ops, read_bytes, write_bytes, live_bytes, output_bytes)))
        l = self._limits
        self._check(zip(costs, (l.max_ops,l.max_read_bytes,l.max_write_bytes,l.max_live_bytes,l.max_output_bytes), (self._ops,self._read,self._write,self._live,self._output)))
        if missing_count > MAX_KINDS - len(self._kinds):
            self._failed = True
            raise BudgetExceeded('BUDGET_EXCEEDED')
    def _reject_bound(self):
        if self._bound_plan is not None:
            self._failed = True
            raise BudgetExceeded('BOUND_PLAN_LEGACY_DEBIT')

    def prepay_phase(self, kind, *, ops=0, read_bytes=0, write_bytes=0,
                     live_bytes=0, output_bytes=0):
        if self._constituent_start is not None:
            self._allowance_fail('BOUND_CONSTITUENT_AGGREGATE_FORBIDDEN')
        if self._allowance_mode:
            if type(kind) is not str or kind not in KINDS:
                self._allowance_fail('PHASE_KIND')
            self._use_allowance((ops, read_bytes, write_bytes, live_bytes, output_bytes), kind)
            return
        self._reject_bound()
        self._prepay_phase(kind, ops=ops, read_bytes=read_bytes,
                           write_bytes=write_bytes, live_bytes=live_bytes,
                           output_bytes=output_bytes)

    def _prepay_phase(self, kind, *, ops=0, read_bytes=0, write_bytes=0,
                     live_bytes=0, output_bytes=0):
        """Atomic logical admission/debit of one already bounded phase.

        Only an existing literal kind is allowed: the snapshot roster does not
        grow. The single trusted owner supplies a source-bound upper quote and
        includes this method's own admission work in an enclosing reservation.
        Preflight is not prepayment. Cumulative axes are never refunded;
        live_bytes is a retained reservation, not authority to release it.
        Physical acquisition/terminal authentication remain external duties.
        On modeled capacity failure no axis is debited and failure is sticky.
        """
        if type(kind) is not str or kind not in KINDS:
            raise ValueError('phase kind must already exist')
        self._global_preflight(ops=ops, read_bytes=read_bytes,
                               write_bytes=write_bytes, live_bytes=live_bytes,
                               output_bytes=output_bytes, kinds=(kind,))
        # Compute bounded replacements before mutating existing slots. No
        # additional ledger, dynamic kind, budget limit, or refund is created.
        new_ops = self._ops + ops
        new_read = self._read + read_bytes
        new_write = self._write + write_bytes
        new_live = self._live + live_bytes
        new_peak = max(self._peak, new_live)
        new_output = self._output + output_bytes
        new_kind = self._kinds[kind] + ops
        self._kinds[kind] = new_kind
        self._ops, self._read, self._write = new_ops, new_read, new_write
        self._live, self._peak, self._output = new_live, new_peak, new_output

    def preflight_p0_p9(self, phases):
        """REVIEW: check an enclosing owner-priced plan without a second ledger.

        Exactly ten ordered phase vectors, each containing five bounded integer
        costs (ops/read/write/additional live/output). None or absent costs are
        not free. Live additions are conservatively retained across all phases;
        tighter reuse requires a separate proven owner lifetime contract.
        Include this check itself, errors and recovery in the enclosing plan.
        This is NOT a reservation, signature verifier or execution authority.
        The same owner must prepay each actual phase on this same counter;
        never debit this aggregate AND its constituents. No effect is invoked.
        """
        if self._failed:
            raise BudgetExceeded('BUDGET_EXCEEDED')
        if type(phases) is not tuple or len(phases) != 10:
            raise ValueError('INCOMPLETE_P0_P9')
        total = [0, 0, 0, 0, 0]
        for row in phases:
            if type(row) is not tuple or len(row) != 5:
                raise ValueError('INCOMPLETE_P0_P9')
            for i, value in enumerate(row):
                total[i] += _uint(value)
        # Summation overflow also exceeds the maximum legal BudgetLimits.
        l = self._limits
        self._check(zip(total, (l.max_ops, l.max_read_bytes, l.max_write_bytes,
                                l.max_live_bytes, l.max_output_bytes),
                        (self._ops, self._read, self._write, self._live, self._output)))
        return tuple(total)

    def bind_p0_p9(self, phases, *, source_digest, attempt_digest,
                   expected_plan_digest, constituent_phases=(), constituent_kinds=()):
        """V24 historical exclusive mode, or V26 explicit F-compatible P4.

        V26 plan is a nondebit binding, NOT a protected reservation. Existing
        owner must independently authenticate the full quote, reserve it and
        price this validation itself before any effects. V26 P4 uses actual
        constituent debits, not an aggregate debit; P7/P9 are prepaid once.
        """
        if type(constituent_phases) is not tuple or type(constituent_kinds) is not tuple:
            self._allowance_fail('BOUND_CONSTITUENT_MODE')
        if constituent_phases or constituent_kinds:
            try:
                if (len(constituent_phases)>1 or (constituent_phases and
                        (type(constituent_phases[0]) is not int or constituent_phases[0]!=4))
                        or not 1<=len(constituent_kinds)<=MAX_KINDS):
                    raise ValueError('BOUND_CONSTITUENT_MODE')
                for kind in constituent_kinds:
                    _validate_kind(kind)
                if tuple(sorted(set(constituent_kinds)))!=constituent_kinds or 'other' not in constituent_kinds:
                    raise ValueError('BOUND_CONSTITUENT_KINDS')
                self._global_preflight(kinds=constituent_kinds)
                return self._bind_p0_p9(phases, source_digest=source_digest,
                                        attempt_digest=attempt_digest,
                                        expected_plan_digest=expected_plan_digest,
                                        allowance=True, constituent_kinds=constituent_kinds,
                                        constituent_phases=constituent_phases)
            except (ValueError,TypeError,OverflowError):
                self._failed=True
                raise
        return self._bind_p0_p9(phases, source_digest=source_digest,
                               attempt_digest=attempt_digest,
                               expected_plan_digest=expected_plan_digest, allowance=False)

    def bind_p0_p9_allowance(self, phases, *, source_digest, attempt_digest,
                             expected_plan_digest):
        """V25 opt-in; digest domain differs from V24. Nondebit, NOT authority.

        Only a single trusted owner may use these methods, with independently
        authenticated original attempt/source/plan. Emergency P7/P9 envelopes
        must be paid before any ordinary phase opens. Neither caller digest
        nor local state proves a physical reservation or immutable runtime.
        Malformed or foreign V25 plans fail sticky (no legacy fallback).
        """
        try:
            return self._bind_p0_p9(phases, source_digest=source_digest,
                                   attempt_digest=attempt_digest,
                                   expected_plan_digest=expected_plan_digest, allowance=True)
        except (ValueError, TypeError, OverflowError):
            self._failed = True
            raise

    def _bind_p0_p9(self, phases, *, source_digest, attempt_digest,
                     expected_plan_digest, allowance, constituent_kinds=(), constituent_phases=()):
        """REVIEW only. Pin the immutable ten-phase envelope to owner inputs.

        The expected digest, source closure and attempt association MUST come
        from independently authenticated owner admission, NOT the request. This
        method does not verify that authority, reserve physical resources, or
        execute anything. Its own work MUST be prepaid by that outer owner.
        Full-phase prepay is for effects not charging nested counters; legacy
        mutation is disabled on this bound lane to prevent duplicate debit.
        """
        if self._failed or self._bound_plan is not None:
            self._failed = True
            raise BudgetExceeded('BOUND_PLAN_UNAVAILABLE')
        if any(type(d) is not str or len(d) != 64 or
               any(c not in '0123456789abcdef' for c in d)
               for d in (source_digest, attempt_digest, expected_plan_digest)):
            raise ValueError('BOUND_PLAN_DIGEST')
        limits = tuple(getattr(self._limits, f.name) for f in fields(self._limits))
        if any(v > cap for v, cap in zip(limits, (1000000000, 16777216,
                                                  16777216, 67108864, 262144))):
            self._failed = True
            raise BudgetExceeded('BOUND_CAP_EXPANSION')
        self.preflight_p0_p9(phases)
        # Fixed 10x5 literal uints; no unbounded scan, dynamic registry, or JSON.
        # The owner includes hashing, validation, allocation and refusal costs.
        from hashlib import sha256
        domain = (b'V26.p0-p9.constituents.v1\x00' if constituent_kinds else
                  b'V25.p0-p9.allowance.v1\x00' if allowance else b'V24.p0-p9.v1\x00')
        raw = (domain + bytes.fromhex(source_digest) +
               bytes.fromhex(attempt_digest) + b''.join(
                   v.to_bytes(8, 'big') for v in limits +
                   (self._ops, self._read, self._write, self._live, self._output, self._peak)) +
               b''.join(
                   (bytes((i,int(i in constituent_phases))) if constituent_kinds else bytes((i,))) +
                   b''.join(v.to_bytes(8, 'big') for v in row)
                   for i, row in enumerate(phases)))
        if constituent_kinds:
            raw += len(constituent_kinds).to_bytes(2,'big') + b''.join(
                bytes((len(k),))+k.encode('ascii') for k in constituent_kinds)
        actual = sha256(raw).hexdigest()
        if actual != expected_plan_digest:
            self._failed = True
            raise BudgetExceeded('BOUND_PLAN_MISMATCH')
        self._bound_plan = phases
        self._bound_digest = actual
        self._allowance_mode = allowance
        self._constituent_mode = bool(constituent_kinds)
        self._constituent_phases = constituent_phases
        self._constituent_kinds = constituent_kinds
        if allowance:
            self._retained_effect_live = self._live
        return actual  # Non-debit binding, NOT a reservation or grant.

    def _bound_check(self, phase, digest, *, opened):
        if (self._failed or self._bound_plan is None or
                type(phase) is not int or not 0 <= phase < 10 or
                type(digest) is not str or len(digest) != 64 or
                digest != self._bound_digest or phase != self._bound_next or
                self._bound_open is not opened):
            self._allowance_fail('BOUND_PHASE_ORDER_OR_IDENTITY')

    def _pay_vector(self, row):
        ops, read, write, live, output = row
        self._prepay_phase('other', ops=ops, read_bytes=read,
                           write_bytes=write, live_bytes=live,
                           output_bytes=output)

    def reserve_bound_emergency(self, digest):
        """Prepay P7 cleanup + P9 reconciliation once, on THIS ledger.

        This is logical debit, not an issuer grant or durable recovery right.
        Both rows are part of the bound ten-row aggregate (not extra charges).
        No physical effect may precede this step in the V25 mode. The protected
        parent must already pay its own validation/identity/refusal overhead.
        """
        self._bound_check(0, digest, opened=False)
        if not self._allowance_mode or self._emergency_paid:
            self._allowance_fail('EMERGENCY_PREPAY_ORDER')
        self._pay_vector(tuple(a+b for a,b in zip(self._bound_plan[7], self._bound_plan[9])))
        self._emergency_paid = True

    def prepay_bound_phase(self, phase, digest):
        """Pay one exact envelope before an owner effect; no callback/grant.

        In allowance mode P7/P9 were already paid. Mark each as used on
        opening (not after success) so failed work cannot be paid/replayed twice.
        Nested debit methods spend only the current prepaid envelope; global
        cumulative axes are never debited twice or refunded.
        """
        self._bound_check(phase, digest, opened=False)
        row = self._bound_plan[phase]
        if phase in self._constituent_phases:
            self._allowance_fail('BOUND_CONSTITUENT_AGGREGATE_FORBIDDEN')
        if self._allowance_mode:
            if not self._emergency_paid:
                self._allowance_fail('EMERGENCY_NOT_PREPAID')
            if phase in (7, 9):
                bit = 1 << phase
                if self._emergency_used & bit:
                    self._allowance_fail('EMERGENCY_ALREADY_USED')
                self._emergency_used |= bit
            else:
                self._pay_vector(row)
            self._phase_remaining = row
            self._phase_live = self._phase_peak = 0
        else:
            self._pay_vector(row)
        self._bound_open = True

    def begin_bound_constituent_phase(self, phase, digest):
        """F-compatible P4: no aggregate debit; nested calls pay actual costs.

        Check complete row against remaining GLOBAL cap (including emergency
        prepaid rows). Exact owner-approved kind roster, same ledger, same
        single-thread owner. No protected grant or second spendable balance.
        """
        self._bound_check(phase,digest,opened=False)
        if not self._constituent_mode or phase not in self._constituent_phases or not self._emergency_paid:
            self._allowance_fail('BOUND_CONSTITUENT_MODE_OR_EMERGENCY')
        row=self._bound_plan[phase]
        self._global_preflight(ops=row[0],read_bytes=row[1],write_bytes=row[2],
                               live_bytes=row[3],output_bytes=row[4],kinds=self._constituent_kinds)
        self._constituent_start=(self._ops,self._read,self._write,self._live,self._output)
        self._phase_peak=0
        self._bound_open=True

    def _constituent_usage(self):
        return tuple(v-u for v,u in zip((self._ops,self._read,self._write,self._live,self._output),
                                        self._constituent_start))

    def _check_constituent(self,costs,kinds=()):
        if self._failed or not self._bound_open or self._bound_next!=4:
            self._allowance_fail('BOUND_CONSTITUENT_NOT_OPEN')
        try:
            if type(kinds) is not tuple or len(kinds)>MAX_KINDS:
                raise ValueError('BOUND_CONSTITUENT_KIND')
            for k in kinds:
                _validate_kind(k)
                if k not in self._constituent_kinds:
                    raise ValueError('BOUND_CONSTITUENT_KIND')
            checked=tuple(map(_uint,costs))
        except (ValueError,TypeError):
            self._allowance_fail('BOUND_CONSTITUENT_INVALID_COST_OR_KIND')
        self._check(zip(checked,self._bound_plan[4],self._constituent_usage()))
        self._global_preflight(ops=checked[0],read_bytes=checked[1],write_bytes=checked[2],
                               live_bytes=checked[3],output_bytes=checked[4],kinds=kinds)
        return checked

    def _debit_constituent(self,costs,kind=None):
        ops,read,write,live,out=self._check_constituent(costs,() if kind is None else (kind,))
        # Only the existing five global counters change. No aggregate P4
        # debit, no subtraction of reserved emergency credits, no second ledger.
        if kind is not None:
            self._kinds[kind]=self._kinds.get(kind,0)+ops
        self._ops+=ops; self._read+=read; self._write+=write
        self._live+=live; self._output+=out
        self._peak=max(self._peak,self._live)
        self._phase_peak=max(self._phase_peak,self._live-self._constituent_start[3])

    def _allowance_fail(self, reason):
        self._failed = True
        if self._emergency_active is not None:
            self._emergency_blocked=True
        raise BudgetExceeded(reason)

    def _check_allowance(self, costs, kinds=()):
        if ((self._failed and self._emergency_active is None) or self._emergency_blocked
                or not self._bound_open or self._phase_remaining is None):
            self._allowance_fail('PHASE_ALLOWANCE_NOT_OPEN')
        try:
            if type(kinds) is not tuple or len(kinds)>MAX_KINDS:
                raise ValueError('PHASE_KIND_ROSTER')
            missing=set()
            for kind in kinds:
                _validate_kind(kind)
                if self._constituent_mode and kind not in self._constituent_kinds:
                    raise ValueError('PHASE_KIND_ROSTER')
                if kind not in self._kinds:
                    missing.add(kind)
            if len(missing)>MAX_KINDS-len(self._kinds):
                raise ValueError('PHASE_KIND_ROSTER')
            checked=tuple(map(_uint,costs))
        except ValueError:
            self._allowance_fail('PHASE_INVALID_COST_OR_KIND')
        if any(c>r for c,r in zip(checked,self._phase_remaining)):
            self._allowance_fail('PHASE_ALLOWANCE_EXCEEDED')
        return checked

    def _use_allowance(self, costs, kind=None):
        checked=self._check_allowance(costs, () if kind is None else (kind,))
        # This is a phase-local restriction on already prepaid rights, NOT a
        # second spendable ledger. Global debit and cap counters do not grow.
        remaining=tuple(r-c for r,c in zip(self._phase_remaining,checked))
        new_live=self._phase_live+checked[3]
        if kind is not None and kind != 'other':
            # Reclassify prepaid ops instead of adding them again. Unused
            # envelope ops remain attributed to 'other'. Roster stays bounded.
            self._kinds['other']-=checked[0]
            self._kinds[kind]=self._kinds.get(kind,0)+checked[0]
        self._phase_remaining=remaining
        self._phase_live=new_live
        self._phase_peak=max(self._phase_peak,new_live)

    def phase_usage(self):
        """Owner bookkeeping, distinct from paid global snapshot/receipt.

        Current-phase logical live is not process RSS or a retained result
        length. Cross-phase releases are forbidden; global live prepayment is
        conservatively retained, including unused envelopes. F must use its
        exact result custody, not paid snapshot deltas, for serialization size.
        """
        if self._constituent_start is not None:
            used=self._constituent_usage()
            return {'phase':4,'used':used,'remaining':tuple(a-b for a,b in zip(self._bound_plan[4],used)),
                    'live_bytes':used[3],'peak_bytes':self._phase_peak,'failed':self._failed}
        if not self._allowance_mode or not self._bound_open or self._phase_remaining is None:
            raise ValueError('PHASE_ALLOWANCE_NOT_OPEN')
        phase=self._bound_next if self._emergency_active is None else self._emergency_active
        row=self._bound_plan[phase]
        return {'phase':phase,'used':tuple(a-b for a,b in zip(row,self._phase_remaining)),
                'remaining':self._phase_remaining,'live_bytes':self._phase_live,
                'peak_bytes':self._phase_peak,'failed':self._failed}

    def effect_live_bytes(self):
        """Logical live custody, NOT a global paid balance or physical RSS.

        Legacy and V24 return their original live counter. In V25, paid
        emergency/unused envelopes do not count as allocated result bytes.
        Closed-phase retained live stays charged and is not releasable by a
        later phase. Trusted owner tracks actual ownership and lifetimes.
        This read-only accessor also needs prepaid overhead; it is not an
        independent receipt. F can use its before/after delta for retained
        result custody after exact source/phase integration.
        """
        if self._constituent_start is not None:
            return self._retained_effect_live+self._live-self._constituent_start[3]
        if self._allowance_mode:
            return self._retained_effect_live + self._phase_live
        return self._live

    def claim_prepaid_emergency(self, phase, digest):
        """Consume ONE whole already-paid emergency row after sticky abort.

        Owner-only accounting handoff, NOT a grant to perform I/O or publish.
        Recovery must be separately authenticated for original attempt, with
        deadline and durable once-use rights; this local record cannot prove
        restart safety. No ordinary child debit after failure. If a normal
        P7/P9 had opened before failure, its row is unavailable for retry.
        P9 can only follow used/claimed P7. The caller must bound all actual
        recovery effects within that row and never reuse the returned vector.
        """
        if self._constituent_mode:
            self._allowance_fail('V26_EMERGENCY_REQUIRES_METERED_PHASE')
        if (not self._allowance_mode or not self._failed or not self._emergency_paid
                or type(phase) is not int or phase not in (7,9)
                or type(digest) is not str or digest!=self._bound_digest
                or self._emergency_used & (1<<phase)
                or (phase==9 and not self._emergency_used & (1<<7))):
            raise BudgetExceeded('EMERGENCY_RIGHT_UNAVAILABLE')
        self._emergency_used |= 1<<phase
        return self._bound_plan[phase]

    def begin_prepaid_emergency(self,phase,digest):
        """V26 original paid P7/P9 row, bounded after sticky abort.

        No authority, I/O, retry, or inferred physical cleanup. Controller
        must independently authenticate original attempt, recovery deadline,
        durable once-use rights and effect identities. An active/failed row
        can never be reopened. Any residual live custody remains retained.
        """
        if (not self._constituent_mode or not self._failed or not self._emergency_paid
                or self._emergency_active is not None or type(phase) is not int or phase not in (7,9)
                or type(digest) is not str or digest!=self._bound_digest
                or self._emergency_used & (1<<phase)
                or (phase==9 and not self._emergency_used & (1<<7))):
            self._allowance_fail('EMERGENCY_RIGHT_UNAVAILABLE')
        # Finally blocks may have released owned ordinary scratch before this
        # transition. Do not infer release of any outstanding custody.
        if self._constituent_start is not None:
            self._retained_effect_live+=self._live-self._constituent_start[3]
            self._constituent_start=None
        elif self._bound_open:
            self._retained_effect_live+=self._phase_live
        self._emergency_used|=1<<phase
        self._emergency_active=phase
        self._emergency_blocked=False
        self._phase_remaining=self._bound_plan[phase]
        self._phase_live=self._phase_peak=0
        self._bound_open=True

    def close_prepaid_emergency(self,phase,digest):
        """Close accounting only; sticky failure and used bit remain set."""
        if (not self._constituent_mode or self._emergency_active is None
                or type(phase) is not int or phase!=self._emergency_active
                or type(digest) is not str or digest!=self._bound_digest):
            self._allowance_fail('EMERGENCY_PHASE_ORDER_OR_IDENTITY')
        self._retained_effect_live+=self._phase_live
        self._phase_live=self._phase_peak=0
        self._phase_remaining=None
        self._bound_open=False
        self._emergency_active=None
        self._emergency_blocked=False
        # _failed remains True, ordinary route permanently denied.

    def close_bound_phase(self, phase, digest):
        """Owner bookkeeping only; does not prove execution or terminal ACK."""
        self._bound_check(phase, digest, opened=True)
        self._bound_open = False
        self._phase_remaining = None
        if self._constituent_start is not None:
            self._retained_effect_live+=self._live-self._constituent_start[3]
            self._constituent_start=None
        elif self._allowance_mode:
            self._retained_effect_live += self._phase_live
        self._phase_live = self._phase_peak = 0
        self._bound_next += 1

    def abort_bound_plan(self):
        """Sticky refusal; no refunds or inferred release/cleanup authority.

        Error-path cleanup/reconciliation MUST already have independent owner
        prepayment before the effect; this failed counter cannot grant it.
        """
        if self._bound_plan is None:
            raise ValueError('BOUND_PLAN_UNAVAILABLE')
        self._failed = True
        if self._emergency_active is not None:
            self._emergency_blocked=True

    def charge(self, kind, *, ops=0, read_bytes=0, write_bytes=0):
        if self._constituent_start is not None:
            try:
                _validate_kind(kind)
            except ValueError:
                self._allowance_fail('BOUND_CONSTITUENT_KIND')
            self._debit_constituent((ops,read_bytes,write_bytes,0,0),kind)
            return
        if self._allowance_mode:
            try:
                _validate_kind(kind)
            except ValueError:
                self._allowance_fail('PHASE_KIND')
            self._use_allowance((ops,read_bytes,write_bytes,0,0),kind)
            return
        self._reject_bound()
        _validate_kind(kind)
        self.preflight(ops=ops, read_bytes=read_bytes, write_bytes=write_bytes)
        if kind not in self._kinds and len(self._kinds) >= MAX_KINDS:
            self._failed = True
            raise BudgetExceeded("BUDGET_EXCEEDED")
        self._ops += ops
        self._read += read_bytes
        self._write += write_bytes
        self._kinds[kind] = self._kinds.get(kind, 0) + ops
    def reserve_memory(self, size):
        if self._constituent_start is not None:
            self._debit_constituent((0,0,0,size,0))
            return
        if self._allowance_mode:
            self._use_allowance((0,0,0,size,0))
            return
        self._reject_bound()
        self.preflight(live_bytes=size)
        self._live += size
        self._peak = max(self._peak, self._live)
    def release_memory(self, size):
        if self._constituent_start is not None:
            # Permit ONLY relinquishment of this phase's owned actual live
            # even after sticky failure; no new spend, no cumulative refund.
            try:
                _uint(size)
            except ValueError:
                self._allowance_fail('BOUND_CONSTITUENT_INVALID_RELEASE')
            if size>self._live-self._constituent_start[3]:
                self._allowance_fail('BOUND_CONSTITUENT_LIVE_OWNERSHIP')
            self._live-=size
            return
        if self._allowance_mode:
            # Owned scratch may be relinquished in a finally block even on
            # sticky exhaustion. This cannot reopen spending or authorize
            # cleanup I/O; no cumulative/global counter is refunded.
            if not self._bound_open or self._phase_remaining is None:
                self._allowance_fail('PHASE_ALLOWANCE_NOT_OPEN')
            try:
                _uint(size)
            except ValueError:
                self._allowance_fail('PHASE_INVALID_RELEASE')
            if size>self._phase_live:
                self._allowance_fail('PHASE_MEMORY_RELEASE_UNDERFLOW')
            # Reuse only live headroom owned inside this phase; no global
            # refund and no transfer to a later phase or cumulative axis.
            self._phase_live-=size
            a,b,c,d,e=self._phase_remaining
            self._phase_remaining=(a,b,c,d+size,e)
            return
        self._reject_bound()
        _uint(size)
        if size > self._live:
            self._failed = True
            raise ValueError('memory release underflow')
        self._live -= size
    def charge_output(self, size):
        if self._constituent_start is not None:
            self._debit_constituent((0,0,0,0,size))
            return
        if self._allowance_mode:
            self._use_allowance((0,0,0,0,size))
            return
        self._reject_bound()
        self.preflight(output_bytes=size)
        self._output += size
    def snapshot(self):
        return {'ops':self._ops,'read_bytes':self._read,'write_bytes':self._write,'live_bytes':self._live,'peak_bytes':self._peak,'output_bytes':self._output,'failed':self._failed,'by_kind':dict(self._kinds)}
