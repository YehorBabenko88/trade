"""Pure receipt encoding relocated from the original ledger; no storage."""
import json
from .bounded_json import ascii_json_string_size


def canonical_json(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid JSON replay request") from exc


EVIDENCE_PROFILE = "math.paper.ascii-safe-int.v1"


def canonical_evidence(value):
    """New cross-language subset only. Never recanonicalize a historical receipt.

    Closed JSON primitives, ASCII strings/keys, safe integers, no floats. Decimal
    monetary values are explicit text. This is a profile gate on the existing
    encoder, not a second JSON encoder or evidence authority.
    """
    nodes = 0
    remaining = 1048576
    def charge(size):
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise ValueError('EVIDENCE_BYTE_BOUND')
    def check(item, depth):
        nonlocal nodes
        nodes += 1
        if nodes > 65536 or depth > 16:
            raise ValueError('EVIDENCE_STRUCTURE_BOUND')
        kind = type(item)
        if item is None or kind is bool:
            charge(5); return
        if kind is int and abs(item) <= 2**53-1:
            charge(len(str(item))); return
        if kind is str and len(item) <= 4096 and all(32 <= ord(ch) <= 126 for ch in item):
            charge(ascii_json_string_size(item,max_bytes=1048576)); return
        if kind in (list, tuple) and len(item) <= 4096:
            charge(2 + max(0,len(item)-1))
            for child in item:
                check(child, depth + 1)
            return
        if kind is dict and len(item) <= 4096:
            charge(2 + max(0,len(item)-1) + len(item))
            for key, child in item.items():
                if type(key) is not str or not 1 <= len(key) <= 128 or not all(32 <= ord(ch) <= 126 for ch in key):
                    raise ValueError('EVIDENCE_KEY_PROFILE')
                charge(ascii_json_string_size(key,max_bytes=1048576))
                check(child, depth + 1)
            return
        raise ValueError('EVIDENCE_SCALAR_PROFILE')
    check(value, 0)
    raw = canonical_json(value)
    if len(raw) > 1048576:
        raise ValueError('EVIDENCE_BYTE_BOUND')
    return raw
