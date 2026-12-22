"""Deterministic checkpointing for scientific-organism adaptive state."""
from __future__ import annotations
import hashlib,json,math,copy,os,tempfile
from dataclasses import dataclass
from pathlib import Path
from .homeostasis import ChannelLifecycle
from .credit_assignment import CreditAssigner,CreditNumericRefusal
from .decision_memory import DecisionTrace,ObservedOutcome,CounterfactualEstimate
from .structural_memory import StructuralObservation

SCHEMA_VERSION=7

def _canonical(x):return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=True)

def export_state(org):
    _validate_live_keys(org)
    return {
      "schema_version":SCHEMA_VERSION,
      "brain":{"potential":org.brain.potential,
               "channels":{k:{"conductance":v.conductance,"adaptation":v.adaptation,"last_drive":v.last_drive}
                           for k,v in sorted(org.brain.channels.items())}},
      "health":{k:{"lifecycle":v.lifecycle.value,"age":v.age,"autonomous_drive":v.autonomous_drive,
                    "failures":v.failures,"successes":v.successes,"mutations":v.mutations,
                    "anomaly_score":v.anomaly_score} for k,v in sorted(org.homeostasis.health.items())},
      "plasticity":{"pending":dict(sorted(org.plasticity_gate.pending.items()))},
      "decision_memory":{
        "traces":[vars(v) for _,v in sorted(org.decision_memory.traces.items())],
        "outcomes":[vars(v) for _,v in sorted(org.decision_memory.outcomes.items())],
        "counterfactuals":[vars(v) for _,v in sorted(org.decision_memory.counterfactuals.items())]},
      "structural_memory":{
        "observations":[vars(o) for sig in sorted(org.structural_memory._obs) for o in org.structural_memory._obs[sig]],
        "transitions":[[a,b,n] for (a,b),n in sorted(org.structural_memory._transitions.items())],
        "last":org.structural_memory._last,"last_sequence":org.structural_memory._last_sequence,
        "outcome_ids":sorted(org.structural_memory._outcome_ids)},
      "structural_graph_policy":_graph_policy(org.structural_state_graph),
      "structural_graph":{
        "visits":dict(sorted(org.structural_state_graph._visits.items())),
        "utility":{k:list(v) for k,v in sorted(org.structural_state_graph._utility.items())},
        "regimes":{k:sorted(v) for k,v in sorted(org.structural_state_graph._regimes.items())},
        "edges":[[a,b,n] for (a,b),n in sorted(org.structural_state_graph._edges.items())],
        "last":org.structural_state_graph._last,"last_sequence":org.structural_state_graph._last_sequence,
        "outcome_ids":sorted(org.structural_state_graph._outcome_ids)},
      "timescale_memory_policy":_memory_policy(org.timescale_memory),
      "credit_policy":_credit_policy(org.credit_assigner),
      "learning":{"applied_events":sorted(org.applied_learning_events),
                  "last_applied_sequence":int(org.last_applied_learning_sequence),
                  "credit_scores":{str(k):list(v) for k,v in sorted(org.credit_assigner._scores.items(),key=lambda x:str(x[0]))},
                  "short_memory":{str(k):list(v) for k,v in sorted(org.timescale_memory._short.items(),key=lambda x:str(x[0]))},
                  "regime_memory":[[str(k[0]),str(k[1]),list(v)] for k,v in sorted(org.timescale_memory._regime.items(),key=lambda x:str(x[0]))],
                  "long_memory":{str(k):list(v) for k,v in sorted(org.timescale_memory._long.items(),key=lambda x:str(x[0]))}},
    }

def save_checkpoint(org,path:Path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    payload=export_state(org);_validate_payload(payload);_validate_live_memory(org.timescale_memory);raw=_canonical(payload)
    envelope={"payload":payload,"sha256":hashlib.sha256(raw.encode()).hexdigest()}
    raw_envelope=_canonical(envelope)
    tmp=None
    try:
        # Each writer owns its staging file. Atomic replace publishes that
        # writer's bytes (last successful replace wins); the returned digest
        # identifies that publication, not a promise of future path contents.
        # Callers must snapshot a quiescent organism and order live restores.
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",
                dir=path.parent,prefix=".checkpoint-",suffix=".tmp",delete=False) as fh:
            tmp=Path(fh.name)
            fh.write(raw_envelope);fh.flush();os.fsync(fh.fileno())
        os.replace(tmp,path)
        # Persist the directory entry where supported so power loss cannot
        # expose a renamed checkpoint whose metadata never reached storage.
        try:
            fd=os.open(str(path.parent),os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)
        except OSError:
            pass
    except BaseException:
        if tmp is not None:
            try:tmp.unlink(missing_ok=True)
            except OSError:pass
        raise
    return envelope["sha256"]

def _validate_graph(sg):
    # Reject lossy coercion before reconstruction.
    fields={"visits","utility","regimes","edges","last","last_sequence","outcome_ids"}
    def require(ok):
        if not ok:raise ValueError("invalid structural graph checkpoint")
    def text_list(xs):
        return type(xs) is list and all(type(x) is str for x in xs) and len(set(xs))==len(xs)
    def number(x):
        if type(x) not in (int,float):return False
        try:return math.isfinite(x)
        except OverflowError:return False
    require(type(sg) is dict and set(sg)==fields)
    visits=sg["visits"];utility=sg["utility"];regimes=sg["regimes"]
    require(type(visits) is dict and all(type(k) is str and type(v) is int and v>=0 for k,v in visits.items()))
    require(type(utility) is dict and all(type(k) is str and type(v) is list and all(number(x) for x in v) for k,v in utility.items()))
    require(type(regimes) is dict and all(type(k) is str and text_list(v) for k,v in regimes.items()))
    require(type(sg["edges"]) is list)
    seen=set()
    for row in sg["edges"]:
        require(type(row) is list and len(row)==3)
        a,b,n=row
        require(type(a) is str and type(b) is str and type(n) is int and n>0)
        require((a,b) not in seen)
        seen.add((a,b))
    last=sg["last"];seq=sg["last_sequence"]
    require((last is None and seq is None) or (type(last) is str and type(seq) is int))
    require(text_list(sg["outcome_ids"]))

class CheckpointRefusal(ValueError):
    def __init__(self,code):
        self.code=code
        super().__init__(code)


def _graph_policy(g):
    return {"algorithm":"structural-state-graph.v1",
            "min_transition_samples":g.min_transition_samples,
            "min_confidence":g.min_confidence,"prior_strength":g.prior_strength}


def _validate_policy(policy):
    keys={"algorithm","min_transition_samples","min_confidence","prior_strength"}
    if type(policy) is not dict or set(policy)!=keys:
        raise CheckpointRefusal("INVALID_GRAPH_POLICY")
    n=policy["min_transition_samples"];c=policy["min_confidence"];p=policy["prior_strength"]
    if (policy["algorithm"]!="structural-state-graph.v1" or type(n) is not int or n<1
            or type(c) is not float or not math.isfinite(c) or not 0<=c<=1
            or type(p) is not float or not math.isfinite(p) or p<=0):
        raise CheckpointRefusal("INVALID_GRAPH_POLICY")


def _memory_policy(memory):
    return {"algorithm":"multi-timescale-memory.v1",
            "windows":list(memory.windows),"decays":list(memory.decays)}


def _credit_policy(credit):
    return {"algorithm":"credit-assignment.v1","min_samples":credit.min_samples,
            "z":credit.z,"max_modulation":credit.max_modulation}


def _validate_credit_policy(policy):
    if (type(policy) is not dict or set(policy)!={"algorithm","min_samples","z","max_modulation"}
            or policy["algorithm"]!="credit-assignment.v1"):
        raise CheckpointRefusal("INVALID_CREDIT_POLICY")
    n=policy["min_samples"];z=policy["z"];m=policy["max_modulation"]
    if (type(n) is not int or n<1 or type(z) is not float or not math.isfinite(z) or z<0
            or type(m) is not float or not math.isfinite(m) or m<0):
        raise CheckpointRefusal("INVALID_CREDIT_POLICY")


def _validate_live_keys(org):
    memory=org.timescale_memory
    for mapping in (memory._short,memory._long,org.credit_assigner._scores):
        if any(type(k) is not str for k in mapping):
            raise CheckpointRefusal("INVALID_MEMORY_IDENTITY")
    if any(type(k) is not tuple or len(k)!=2 or any(type(v) is not str for v in k)
           for k in memory._regime):
        raise CheckpointRefusal("INVALID_MEMORY_IDENTITY")


def _validate_memory_policy(policy):
    if (type(policy) is not dict or set(policy)!={"algorithm","windows","decays"}
            or policy["algorithm"]!="multi-timescale-memory.v1"):
        raise CheckpointRefusal("INVALID_MEMORY_POLICY")
    w=policy["windows"];d=policy["decays"]
    if (type(w) is not list or len(w)!=3 or any(type(x) is not int or x<1 for x in w)
            or type(d) is not list or len(d)!=3
            or any(type(x) is not float or not math.isfinite(x) or not 0<=x<1 for x in d)):
        raise CheckpointRefusal("INVALID_MEMORY_POLICY")


def _validate_live_memory(memory):
    policy=_memory_policy(memory);_validate_memory_policy(policy)
    for mapping,capacity in zip((memory._short,memory._regime,memory._long),policy["windows"]):
        if mapping.default_factory is None or mapping.default_factory().maxlen!=capacity:
            raise CheckpointRefusal("MEMORY_CAPACITY_MISMATCH")
        if any(v.maxlen!=capacity for v in mapping.values()):
            raise CheckpointRefusal("MEMORY_CAPACITY_MISMATCH")


def _validate_memory_rows(learning,policy):
    def values(xs,cap):
        if type(xs) is not list or len(xs)>cap:
            raise CheckpointRefusal("MEMORY_CAPACITY_MISMATCH")
        for x in xs:
            try:valid=type(x) in (int,float) and math.isfinite(x)
            except OverflowError:valid=False
            if not valid:raise ValueError("non-finite adaptive memory")
    short,regime,long=policy["windows"]
    for section,cap in (("short_memory",short),("long_memory",long)):
        rows=learning.get(section)
        if type(rows) is not dict:raise CheckpointRefusal("INVALID_MEMORY_ROWS")
        for k,v in rows.items():
            if type(k) is not str:raise CheckpointRefusal("INVALID_MEMORY_ROWS")
            values(v,cap)
    rows=learning.get("regime_memory")
    if type(rows) is not list:raise CheckpointRefusal("INVALID_MEMORY_ROWS")
    seen=set()
    for row in rows:
        if type(row) is not list or len(row)!=3:raise CheckpointRefusal("INVALID_MEMORY_ROWS")
        k,r,v=row
        if type(k) is not str or type(r) is not str or (k,r) in seen:
            raise CheckpointRefusal("INVALID_MEMORY_ROWS")
        seen.add((k,r));values(v,regime)


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise CheckpointRefusal("DUPLICATE_CHECKPOINT_KEY")
        result[key]=value
    return result

def _validate_payload(payload):
    version=payload.get("schema_version")
    if type(version) is int and version==4:raise CheckpointRefusal("LEGACY_GRAPH_POLICY_UNBOUND")
    if type(version) is int and version==5:raise CheckpointRefusal("LEGACY_MEMORY_POLICY_UNBOUND")
    if type(version) is int and version==6:raise CheckpointRefusal("LEGACY_CREDIT_POLICY_UNBOUND")
    if type(version) is not int or version!=SCHEMA_VERSION:raise ValueError("unsupported brain checkpoint schema")
    _validate_graph(payload.get("structural_graph"))
    _validate_policy(payload.get("structural_graph_policy"))
    _validate_memory_policy(payload.get("timescale_memory_policy"))
    _validate_credit_policy(payload.get("credit_policy"))
    _validate_memory_rows(payload.get("learning",{}),payload["timescale_memory_policy"])
    brain=payload.get("brain",{});potential=float(brain["potential"])
    if not math.isfinite(potential):raise ValueError("non-finite brain potential")
    for v in brain.get("channels",{}).values():
        vals=(float(v["conductance"]),float(v["adaptation"]),float(v["last_drive"]))
        if not all(math.isfinite(x) for x in vals):raise ValueError("non-finite channel state")
        if not .25<=vals[0]<=2.0:raise ValueError("unsafe conductance")
        if not 0<=vals[1]<=1.0:raise ValueError("unsafe adaptation")
    for v in payload.get("health",{}).values():
        ChannelLifecycle(v["lifecycle"])
        if any(int(v[k])<0 for k in ("age","autonomous_drive","failures","successes","mutations")):
            raise ValueError("negative health counter")
        if not math.isfinite(float(v["anomaly_score"])):raise ValueError("non-finite anomaly score")
    learning=payload.get("learning",{})
    if int(learning.get("last_applied_sequence",0))<0:raise ValueError("negative learning boundary")
    scores=learning.get("credit_scores")
    if type(scores) is not dict:raise CheckpointRefusal("INVALID_CREDIT_ROWS")
    for key,values in scores.items():
        if type(key) is not str or type(values) is not list:raise CheckpointRefusal("INVALID_CREDIT_ROWS")
        for x in values:
            try:valid=type(x) in (int,float) and math.isfinite(x)
            except OverflowError:valid=False
            if not valid:raise ValueError("non-finite adaptive memory")
    # Historical rows must be usable by the same kernel that admits new rows.
    # Validate before save publication or replacement of any destination state.
    policy=payload["credit_policy"]
    credit=CreditAssigner(min_samples=policy["min_samples"],z=policy["z"],
                          max_modulation=policy["max_modulation"])
    for key,values in scores.items():
        try:credit._assess(key,values)
        except CreditNumericRefusal as exc:
            raise CheckpointRefusal("CREDIT_NUMERIC_DOMAIN") from exc
    return True

def load_checkpoint(org,path:Path):
    live=org
    envelope=json.loads(Path(path).read_text(encoding="utf-8"),object_pairs_hook=_unique_object)
    payload=envelope.get("payload");expected=envelope.get("sha256")
    if not isinstance(payload,dict) or not expected:raise ValueError("invalid brain checkpoint")
    actual=hashlib.sha256(_canonical(payload).encode()).hexdigest()
    if actual!=expected:raise ValueError("brain checkpoint checksum mismatch")
    _validate_payload(payload)
    destination_graph_policy=_graph_policy(org.structural_state_graph)
    _validate_policy(destination_graph_policy)
    if payload["structural_graph_policy"]!=destination_graph_policy:
        raise CheckpointRefusal("GRAPH_POLICY_MISMATCH")
    _validate_live_memory(org.timescale_memory)
    if payload["timescale_memory_policy"]!=_memory_policy(org.timescale_memory):
        raise CheckpointRefusal("MEMORY_POLICY_MISMATCH")
    destination_credit_policy=_credit_policy(org.credit_assigner)
    _validate_credit_policy(destination_credit_policy)
    if payload["credit_policy"]!=destination_credit_policy:
        raise CheckpointRefusal("CREDIT_POLICY_MISMATCH")
    # Apply to a deep copy first: malformed nested provenance can never leave
    # the live organism half-restored.
    target=copy.deepcopy(org)
    channels=payload.get("brain",{}).get("channels",{})
    org=target
    org.brain.potential=float(payload["brain"]["potential"])
    org.brain.channels.clear()
    org.homeostasis.health.clear()
    for key,v in channels.items():
        ch=org.brain._channel(key);ch.conductance=float(v["conductance"])
        ch.adaptation=float(v["adaptation"]);ch.last_drive=float(v["last_drive"])
    for key,v in payload.get("health",{}).items():
        h=org.homeostasis._h(key);h.lifecycle=ChannelLifecycle(v["lifecycle"]);h.age=int(v["age"])
        h.autonomous_drive=int(v["autonomous_drive"]);h.failures=int(v["failures"])
        h.successes=int(v["successes"]);h.mutations=int(v["mutations"]);h.anomaly_score=float(v["anomaly_score"])
    org.plasticity_gate.pending={str(k):int(v) for k,v in payload.get("plasticity",{}).get("pending",{}).items()}
    learning=payload.get("learning",{})
    dm=payload.get("decision_memory",{})
    org.decision_memory.traces={x["decision_id"]:DecisionTrace(**{**x,"reasons":tuple(x["reasons"])}) for x in dm.get("traces",[])}
    org.decision_memory.outcomes={(x["decision_id"],x["horizon"]):ObservedOutcome(**x) for x in dm.get("outcomes",[])}
    org.decision_memory.counterfactuals={(x["decision_id"],x["horizon"],x["alternative_action"]):
        CounterfactualEstimate(**{**x,"assumptions":tuple(x.get("assumptions",()))}) for x in dm.get("counterfactuals",[])}
    sm=payload.get("structural_memory",{});org.structural_memory._obs.clear()
    for x in sm.get("observations",[]):org.structural_memory._obs[x["signature"]].append(StructuralObservation(**x))
    org.structural_memory._transitions.clear()
    for a,b,n in sm.get("transitions",[]):org.structural_memory._transitions[(a,b)]=int(n)
    org.structural_memory._last=sm.get("last");org.structural_memory._last_sequence=sm.get("last_sequence")
    org.structural_memory._outcome_ids=set(map(str,sm.get("outcome_ids",[])))
    sg=payload.get("structural_graph",{});g=org.structural_state_graph
    g._visits.clear();g._visits.update({str(k):int(v) for k,v in sg.get("visits",{}).items()})
    g._utility.clear()
    for k,v in sg.get("utility",{}).items():g._utility[str(k)].extend(map(float,v))
    g._regimes.clear()
    for k,v in sg.get("regimes",{}).items():g._regimes[str(k)].update(map(str,v))
    g._edges.clear()
    for a,b,n in sg.get("edges",[]):g._edges[(a,b)]=int(n)
    g._last=sg.get("last");g._last_sequence=sg.get("last_sequence");g._outcome_ids=set(map(str,sg.get("outcome_ids",[])))
    org.applied_learning_events=set(map(str,learning.get("applied_events",[])))
    org.last_applied_learning_sequence=int(learning.get("last_applied_sequence",0))
    org.credit_assigner._scores.clear()
    for k,v in learning.get("credit_scores",{}).items():org.credit_assigner._scores[str(k)].extend(map(float,v))
    org.timescale_memory._short.clear();org.timescale_memory._regime.clear();org.timescale_memory._long.clear()
    for k,v in learning.get("short_memory",{}).items():org.timescale_memory._short[str(k)].extend(map(float,v))
    for k,r,v in learning.get("regime_memory",[]):org.timescale_memory._regime[(str(k),str(r))].extend(map(float,v))
    for k,v in learning.get("long_memory",{}).items():org.timescale_memory._long[str(k)].extend(map(float,v))
    # Commit the fully decoded state only after every reconstruction succeeded.
    live.__dict__.clear();live.__dict__.update(org.__dict__)
    return actual
