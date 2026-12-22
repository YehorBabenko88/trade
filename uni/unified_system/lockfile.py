"""Offline release lock validation. Hashes do not authenticate publishers."""
import json
from .contracts import ContractError
from .registry import negotiate
from .module_catalog import MODULE_IDS

def validate_lock(lock, *, require_complete=False):
    if type(require_complete) is not bool:
        raise ContractError("invalid roster policy")
    if not isinstance(lock, dict) or set(lock) != {"lock_version", "modules"} or type(lock["lock_version"]) is not int or lock["lock_version"] != 2:
        raise ContractError("invalid lock")
    modules=lock["modules"]
    if not isinstance(modules, list) or len(modules)>len(MODULE_IDS):
        raise ContractError("invalid module roster")
    seen=set()
    for item in modules:
        if not isinstance(item,dict) or set(item)!={"descriptor","artifact_sha256"}:
            raise ContractError("invalid locked module")
        desc=item["descriptor"]
        if not isinstance(desc,dict):
            raise ContractError("invalid descriptor")
        name=desc.get("module_id")
        if type(name) is not str or name in seen:
            raise ContractError("duplicate or invalid module")
        seen.add(name)
        negotiate(desc,expected_id=name)
        digest=item["artifact_sha256"]
        if type(digest) is not str or len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
            raise ContractError("invalid artifact digest")
    if require_complete and seen != MODULE_IDS:
        raise ContractError("complete four-owner roster required")
    return tuple(sorted(seen))

def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("duplicate lock key")
        result[key] = value
    return result

def parse_lock(raw, *, require_complete=False):
    if not isinstance(raw,(bytes,str)) or len(raw)>65536:
        raise ContractError("lock too large")
    try:
        lock=json.loads(raw,object_pairs_hook=_unique_pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (ValueError,TypeError,UnicodeDecodeError,RecursionError) as exc:
        raise ContractError("malformed lock") from exc
    validate_lock(lock, require_complete=require_complete)
    return lock
