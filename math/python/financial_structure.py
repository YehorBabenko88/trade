"""Offline financial research helpers; no fit orchestration or execution authority."""
import math
from fractions import Fraction
from dataclasses import dataclass, fields
import hashlib, json, re
from history_statistics import _screen_values


def _distribution(mu, scale, targets):
    mu, scale, targets = (_screen_values(v) for v in (mu, scale, targets))
    if not mu or not len(mu) == len(scale) == len(targets):
        raise ValueError('CALIBRATION_SHAPE')
    if any(s <= 0 for s in scale):
        raise ValueError('CALIBRATION_POSITIVE_SCALE_REQUIRED')
    return mu, scale, targets


def _checked_standardized_residual(error, scale):
    """A07: check represented binary64 square before RMS or clipping."""
    z = error / scale
    if not math.isfinite(z):
        raise ValueError('CALIBRATION_NONFINITE_RESIDUAL')
    if not math.isfinite(z*z):
        raise ValueError('CALIBRATION_NONFINITE_SQUARED_RESIDUAL')
    return z


def gaussian_scale_calibration_review(mu, scale, targets, *, fit_partition, split_rows=None, split_cutoffs=None, validation_indices=None, dataset_sha256=None, model_sha256=None, embargo_ms=None, bar_ms=None):
    if type(fit_partition) is not str or fit_partition != 'VALIDATION_ONLY':
        raise ValueError('CALIBRATION_VALIDATION_PARTITION_REQUIRED')
    # Check sequence shape before partition selection, but validate numerical
    # values only on the chosen validation rows. Test targets must not affect fit.
    if (any(type(v) not in (tuple,list) for v in (mu,scale,targets))
        or not 1<=len(mu)==len(scale)==len(targets)<=4096):
        raise ValueError('CALIBRATION_SHAPE')
    import re
    if (dataset_sha256 is None) != (model_sha256 is None) or any(type(v) is not str or re.fullmatch('[0-9a-f]{64}',v) is None for v in (dataset_sha256,model_sha256) if v is not None):
        raise ValueError('CALIBRATION_LINEAGE_DECLARATION')
    membership = 'NOT_ATTESTED'
    supplied = (split_rows is not None, split_cutoffs is not None, validation_indices is not None, embargo_ms is not None, bar_ms is not None)
    if any(supplied):
        if (not all(supplied) or type(split_rows) is not tuple or len(split_rows) != len(targets)
            or type(split_cutoffs) is not tuple or len(split_cutoffs) != 3
            or type(validation_indices) is not tuple or any(type(i) is not int for i in validation_indices)):
            raise ValueError('CALIBRATION_VALIDATION_MEMBERSHIP')
        split = _forward_calibration_split(split_rows, split_cutoffs, embargo_ms, bar_ms)
        if not validation_indices or validation_indices != split['validation']:
            raise ValueError('CALIBRATION_VALIDATION_MEMBERSHIP')
        mu, scale, targets = (tuple(v[i] for i in validation_indices) for v in (mu, scale, targets))
        membership = 'STRUCTURAL_MATCH_NOT_ATTESTED'
    mu, scale, targets = _distribution(mu,scale,targets)
    residuals = [_checked_standardized_residual(y-m,s) for m,s,y in zip(mu,scale,targets)]
    magnitude = max(map(abs,residuals))
    rms = magnitude * math.sqrt(math.fsum((z/magnitude)**2 for z in residuals)/len(residuals)) if magnitude else 0.0
    if not math.isfinite(rms): raise ValueError('CALIBRATION_NONFINITE_ESTIMATE')
    return {'version':1,'method':'BOUNDED_GAUSSIAN_SCALE_MLE','scale_multiplier':min(20.,max(.05,rms)),
            'fit_count':len(targets),'fit_partition':fit_partition,'bounds':[.05,20.],
            'raw_estimate':rms,'clipping':'LOW' if rms<.05 else 'HIGH' if rms>20 else 'NONE',
            'validation_membership':membership,'validation_indices':validation_indices,'split_cutoffs':split_cutoffs,
            'embargo_mode':'FORWARD_GAP' if all(supplied) else 'UNBOUND_UNQUALIFIED_DIAGNOSTIC',
            'embargo_ms':embargo_ms,'bar_ms':bar_ms,
            'dataset_sha256':dataset_sha256,'model_sha256':model_sha256,'numeric_policy':'A07_FINITE_REPRESENTED_SQUARE','qualified':False,'lineage':'NOT_ATTESTED','source_authentication':'NOT_EVALUATED','execution_authority':False,'trading_authorized':False}


def calibrated_scores_review(mu, scale, targets, *, scale_multiplier):
    """Score supplied frozen multiplier; does not fit on evaluation labels."""
    mu, scale, targets = _distribution(mu,scale,targets)
    c, = _screen_values([scale_multiplier])
    if not .05 <= c <= 20.: raise ValueError('CALIBRATION_MULTIPLIER_BOUND')
    nll=[]; mae=[]; covered=0
    for m,s,y in zip(mu,scale,targets):
        # A08 additionally refuses an inadmissible raw standardized residual;
        # calibration cannot launder it by widening the scale.
        _checked_standardized_residual(y-m,s)
        s *= c
        if not math.isfinite(s) or s<=0: raise ValueError('CALIBRATION_SCALE_DOMAIN')
        e=abs(y-m); z=_checked_standardized_residual(e,s)
        square=z*z
        loss=math.log(s)+.5*square+.5*math.log(2*math.pi)
        if not math.isfinite(e) or not math.isfinite(loss): raise ValueError('CALIBRATION_SCORE_DOMAIN')
        nll.append(loss); mae.append(e); covered += Fraction(e) <= Fraction(1.959963984540054)*Fraction(s)
    n=len(mu)
    return {'nll':math.fsum(v/n for v in nll),'mae':math.fsum(v/n for v in mae),'coverage_95':covered/n,
            'numeric_policy':'A07_FINITE_REPRESENTED_SQUARE','qualified':False,'source_authentication':'NOT_EVALUATED','execution_authority':False,'trading_authorized':False}


@dataclass(frozen=True, slots=True)
class CalibrationRow:
    row_id: str
    clock: object
    prediction_available_ms: int
    model_sha256: str
    mu: float
    scale: float
    target: float

@dataclass(frozen=True, slots=True)
class FrozenCalibration:
    """Immutable review value. Cutoffs are declared; no external timestamp or source attestation.

    lineage_digests is (input, feature, label, configuration) SHA256 declarations.
    The separately provided model artifact bytes are actually hashed at fit/score.
    """
    roster_sha256: str
    validation_sha256: str
    model_sha256: str
    lineage_digests: tuple
    cutoffs: tuple
    embargo_ms: int
    bar_ms: int
    validation_ids: tuple
    test_ids: tuple
    scale_multiplier: float
    raw_estimate: float
    clipping: str
    snapshot_sha256: str


def _cal_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode('ascii')).hexdigest()


def _forward_calibration_split(clocks, cutoffs, embargo_ms, bar_ms):
    from research_ml import forward_gap_membership
    if (type(bar_ms) is not int or bar_ms <= 0 or type(embargo_ms) is not int or embargo_ms < bar_ms
        or type(cutoffs) is not tuple or len(cutoffs) != 3):
        raise ValueError('CALIBRATION_FORWARD_GAP_REQUIRED')
    split = forward_gap_membership(clocks, cutoffs=cutoffs, embargo_ms=embargo_ms, bar_width_ms=bar_ms)
    if split['embargo_mode'] != 'FORWARD_GAP' or max(c.decision_ms for c in clocks) >= cutoffs[2]:
        raise ValueError('CALIBRATION_ROSTER_WINDOW')
    return split


def _cal_model_binding(model_artifact, lineage_digests):
    # Bounded immutable model bytes, not a signature or proof of model execution.
    # Other lineage digests are ordered declarations, not authenticated payloads.
    if type(model_artifact) is not bytes or not 1 <= len(model_artifact) <= 2**20:
        raise ValueError('CALIBRATION_MODEL_ARTIFACT')
    if (type(lineage_digests) is not tuple or len(lineage_digests) != 4 or
        any(type(v) is not str or re.fullmatch('[0-9a-f]{64}',v) is None for v in lineage_digests)):
        raise ValueError('CALIBRATION_LINEAGE_DECLARATION')
    return hashlib.sha256(model_artifact).hexdigest()


def _cal_membership(rows, cutoffs, embargo_ms, bar_ms, model_sha256):
    from research_ml import ResearchSplitClock
    if (type(rows) is not tuple or not 1 <= len(rows) <= 1000 or
        type(bar_ms) is not int or bar_ms <= 0 or type(embargo_ms) is not int or
        embargo_ms < bar_ms or type(model_sha256) is not str or
        re.fullmatch('[0-9a-f]{64}', model_sha256) is None):
        raise ValueError('CALIBRATION_BOUND_INPUT')
    ids=set(); clocks=[]; metadata=[]
    for r in rows:
        if (type(r) is not CalibrationRow or type(r.clock) is not ResearchSplitClock or
            type(r.row_id) is not str or not 1 <= len(r.row_id) <= 128 or
            r.row_id in ids or r.model_sha256 != model_sha256 or
            type(r.prediction_available_ms) is not int or
            not max(r.clock.feature_available_hi_ms, r.clock.feature_maturity_ms) <= r.prediction_available_ms < r.clock.decision_ms):
            raise ValueError('CALIBRATION_ROW_BINDING')
        ids.add(r.row_id); clocks.append(r.clock)
        metadata.append((r.row_id, tuple(getattr(r.clock,f.name) for f in fields(r.clock)), r.prediction_available_ms, model_sha256))
    split = _forward_calibration_split(tuple(clocks), cutoffs, embargo_ms, bar_ms)
    if any(rows[i].prediction_available_ms < cutoffs[0] for i in (*split['validation'], *split['test'])):
        raise ValueError('CALIBRATION_MODEL_CLOCK')
    return split, _cal_digest((metadata, cutoffs, embargo_ms, bar_ms))


def _cal_values(rows, indices):
    chosen=tuple(rows[i] for i in indices)
    mu,scale,target=_distribution(tuple(r.mu for r in chosen),tuple(r.scale for r in chosen),tuple(r.target for r in chosen))
    digest=_cal_digest(tuple((r.row_id,m.hex(),s.hex(),y.hex()) for r,m,s,y in zip(chosen,mu,scale,target)))
    return mu,scale,target,digest


def _cal_snapshot_fields(f):
    return ('A07_FINITE_REPRESENTED_SQUARE',f.roster_sha256,f.validation_sha256,f.model_sha256,f.lineage_digests,f.cutoffs,f.embargo_ms,f.bar_ms,
            f.validation_ids,f.test_ids,f.scale_multiplier.hex(),f.raw_estimate.hex(),f.clipping)


def fit_bound_calibration_review(rows, *, cutoffs, embargo_ms, bar_ms, model_artifact, lineage_digests):
    """Fit only recomputed validation membership; no caller partition assertion."""
    model_sha256=_cal_model_binding(model_artifact,lineage_digests)
    split, roster=_cal_membership(rows,cutoffs,embargo_ms,bar_ms,model_sha256)
    va,te=split['validation'],split['test']
    mu,s,y,digest=_cal_values(rows,va)
    fitted=gaussian_scale_calibration_review(mu,s,y,fit_partition='VALIDATION_ONLY')
    args=(roster,digest,model_sha256,lineage_digests,cutoffs,embargo_ms,bar_ms,
          tuple(rows[i].row_id for i in va),tuple(rows[i].row_id for i in te),fitted['scale_multiplier'],fitted['raw_estimate'],fitted['clipping'])
    provisional=FrozenCalibration(*args,'')
    return FrozenCalibration(*args,_cal_digest(_cal_snapshot_fields(provisional)))


def score_bound_calibration_review(rows, frozen, *, model_artifact, lineage_digests, expected_snapshot_sha256=None):
    """Verify same roster and validation bytes; score only test, never refit."""
    if (type(frozen) is not FrozenCalibration or type(frozen.raw_estimate) is not float or
        not math.isfinite(frozen.raw_estimate) or not math.isfinite(frozen.raw_estimate*frozen.raw_estimate) or frozen.raw_estimate < 0 or
        type(frozen.scale_multiplier) is not float or
        frozen.scale_multiplier != min(20., max(.05, frozen.raw_estimate)) or
        frozen.clipping != ('LOW' if frozen.raw_estimate < .05 else 'HIGH' if frozen.raw_estimate > 20 else 'NONE')):
        raise ValueError('CALIBRATION_SNAPSHOT_BINDING')
    if (_cal_digest(_cal_snapshot_fields(frozen)) != frozen.snapshot_sha256 or
        (expected_snapshot_sha256 is not None and expected_snapshot_sha256 != frozen.snapshot_sha256)):
        raise ValueError('CALIBRATION_SNAPSHOT_BINDING')
    if (_cal_model_binding(model_artifact,lineage_digests) != frozen.model_sha256 or lineage_digests != frozen.lineage_digests):
        raise ValueError('CALIBRATION_MODEL_BINDING')
    split,roster=_cal_membership(rows,frozen.cutoffs,frozen.embargo_ms,frozen.bar_ms,frozen.model_sha256)
    va,te=split['validation'],split['test']
    vm,vs,vy,vdigest=_cal_values(rows,va)
    if (roster != frozen.roster_sha256 or tuple(rows[i].row_id for i in va)!=frozen.validation_ids or
        tuple(rows[i].row_id for i in te)!=frozen.test_ids or vdigest!=frozen.validation_sha256):
        raise ValueError('CALIBRATION_SNAPSHOT_BINDING')
    # A08 recheck validation admission under A07, without estimating or refitting.
    for m,s,y in zip(vm,vs,vy):
        _checked_standardized_residual(y-m,s)
    mu,s,y,_=_cal_values(rows,te)
    result=calibrated_scores_review(mu,s,y,scale_multiplier=frozen.scale_multiplier)
    return {**result,'snapshot_sha256':frozen.snapshot_sha256,'validation_membership':'STRUCTURAL_MATCH_NOT_ATTESTED',
            'test_ids':frozen.test_ids,'raw_estimate':frozen.raw_estimate,'clipping':frozen.clipping,
            'snapshot_binding':'CALLER_EXPECTED_MATCH_NOT_ATTESTED' if expected_snapshot_sha256 is not None else 'SELF_CONSISTENCY_ONLY',
            'model_artifact_binding':'BYTES_MATCH_NOT_ATTESTED','lineage_digests':frozen.lineage_digests,'snapshot_timing':'NOT_ATTESTED',
            'model_lineage':'NOT_ATTESTED','prediction_lineage':'NOT_ATTESTED','source_authentication':'NOT_ATTESTED',
            'qualified':False,'execution_authority':False,'trading_authorized':False}


def evaluate_frozen_signal_review(signal, bars, *, selection_cutoff_ms, model_sha256, bar_ms, as_of_ms, horizon_end_ms=None, execution_policy=None):
    """One caller-declared frozen signal, existing offline engine only.

    No model fitting, selection, checkpoint authentication or funding imputation.
    """
    from math_paper.paper import PaperEngine
    from math_paper.research_signals import ResearchSignal, SignalNotFilled
    import re
    if (type(signal) is not ResearchSignal or type(selection_cutoff_ms) is not int
        or not 0<=selection_cutoff_ms<signal.decision_ms or type(model_sha256) is not str
        or re.fullmatch('[0-9a-f]{64}',model_sha256) is None):
        raise ValueError('FROZEN_SELECTION_DECLARATION_REQUIRED')
    from decimal import Decimal
    # An explicit policy/horizon is still caller-declared, never an attestation.
    if (horizon_end_ms is None) != (execution_policy is None):
        raise ValueError('FROZEN_EVALUATION_POLICY_AND_HORIZON_REQUIRED')
    if execution_policy is not None:
        if (type(execution_policy) is not dict or set(execution_policy) != {'notional','fee_rate','slippage_bps'}
            or any(type(v) is not Decimal or not v.is_finite() for v in execution_policy.values())):
            raise ValueError('FROZEN_EXECUTION_POLICY')
        if (type(bar_ms) is not int or bar_ms <= 0 or type(as_of_ms) is not int
            or type(horizon_end_ms) is not int or not signal.decision_ms < horizon_end_ms <= as_of_ms
            or horizon_end_ms % bar_ms or type(bars) not in (tuple,list) or not 1<=len(bars)<=20000):
            raise ValueError('FROZEN_HORIZON')
        from math_paper.research_signals import ResearchBar
        if (any(type(b) is not ResearchBar or type(b.start_ms) is not int for b in bars)
            or bars[-1].start_ms + bar_ms != horizon_end_ms):
            raise ValueError('FROZEN_HORIZON_ROSTER')
        engine=PaperEngine(**execution_policy)
    else:
        engine=PaperEngine()
    engine.enabled=True  # isolated offline model, never live service
    try:
        result=engine.execute_signal(signal,bars,bar_ms=bar_ms,as_of_ms=as_of_ms,
                                     ambiguity_policy='SL_FIRST')
    except SignalNotFilled:
        result=None
    return {'result':result,'status':'MODELED' if result is not None else 'NOT_FILLED',
            'model_sha256':model_sha256,'selection_cutoff_ms':selection_cutoff_ms,
            'funding_status':'NOT_EVALUATED','source_authentication':'NOT_EVALUATED',
            'model_lineage':'NOT_ATTESTED','pipeline_qualification':'NOT_ATTESTED',
            'horizon_end_ms':horizon_end_ms,'policy_source':'CALLER_DECLARED' if execution_policy is not None else 'ENGINE_DEFAULTS',
            'execution_policy':{'notional':engine.notional,'fee_rate':engine.fee_rate,'slippage_bps':engine.slippage_bps},
            'execution_authority':False,'trading_authorized':False}


def evaluate_frozen_pipeline_review(cases, *, selection_cutoff_ms, model_sha256, execution_policy):
    """Independent bounded signal evaluations, not portfolio or training.

    All cases use the one existing PaperEngine through the single-signal adapter.
    Caller declarations do not authenticate model, signal or funding lineage.
    """
    if type(cases) is not tuple or not 1<=len(cases)<=128:
        raise ValueError('FROZEN_PIPELINE_ROSTER')
    required={'signal','bars','bar_ms','as_of_ms','horizon_end_ms'}
    if any(type(c) is not dict or set(c)!=required or type(c['bars']) not in (list,tuple) for c in cases):
        raise ValueError('FROZEN_PIPELINE_CASE')
    if sum(len(c['bars']) for c in cases)>20000:
        raise ValueError('FROZEN_PIPELINE_BAR_BOUND')
    if execution_policy is None or any(c['horizon_end_ms'] is None for c in cases):
        raise ValueError('FROZEN_PIPELINE_EXPLICIT_POLICY')
    results=tuple(evaluate_frozen_signal_review(**c,selection_cutoff_ms=selection_cutoff_ms,
                  model_sha256=model_sha256,execution_policy=execution_policy) for c in cases)
    return {'results':results,'accounting':'INDEPENDENT_SIGNAL_REVIEW_NOT_PORTFOLIO',
            'model_lineage':'NOT_ATTESTED','pipeline_qualification':'NOT_ATTESTED',
            'funding_status':'NOT_EVALUATED','execution_authority':False,'trading_authorized':False}
