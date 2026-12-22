"""Draft immutable research job input, not a registered public job handler.

The manifest binds declared artifact/history digests; it does not attest or load
those artifacts, establish history completeness, or grant execution authority.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import re

from .validation import _positive_sizes

SCHEMA = 'math.research.v1'
_MAX_INT = 2**53 - 1
_SHA = re.compile(r'[0-9a-f]{64}')
_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_SYMBOL = re.compile(r'[A-Za-z0-9]{1,64}')
_FIELDS = frozenset(('schema', 'job_id', 'operation', 'seed', 'math_artifact_sha256',
                     'history_sha256', 'fold', 'parameters'))
_FOLD = frozenset(('train_size', 'validation_size', 'test_size', 'step'))


def _json_value(value, depth=0):
    # Draft representation guard only; V owns aggregate resource admission.
    if depth > 32:
        raise ValueError('parameter nesting exceeds 32')
    if value is None or type(value) in (str, bool):
        return
    if type(value) is int and -_MAX_INT <= value <= _MAX_INT:
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _json_value(item, depth + 1)
        return
    raise ValueError('parameters must be finite JSON values with string keys')


def _digest(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class ResearchManifest:
    canonical_bytes: bytes

    def __post_init__(self):
        if type(self.canonical_bytes) is not bytes:
            raise ValueError('manifest requires immutable bytes')

    @property
    def sha256(self):
        return hashlib.sha256(self.canonical_bytes).hexdigest()

    def document(self):
        """Return a fresh mutable view; it cannot change the manifest."""
        return json.loads(self.canonical_bytes)


    def bind_history_bytes(self, histories):
        """Return the exact immutable, digest-matched history bytes in symbol order.

        Internal seam only: the owning handler must first admit the complete
        byte/row/hash work on the shared budget and supply exclusively owned,
        schema-validated canonical JSON bytes (not reread mutable paths). This
        checks identity, not source authenticity, coverage or execution authority.
        The handler must consume these returned bytes, not the original mapping.
        """
        expected = self.document()['history_sha256']
        if type(histories) is not dict or set(histories) != set(expected):
            raise ValueError('research history symbol mismatch')
        bound = tuple((symbol, histories[symbol]) for symbol in sorted(expected))
        for symbol, data in bound:
            if type(data) is not bytes:
                raise ValueError('research history requires immutable bytes')
            if hashlib.sha256(data).hexdigest() != expected[symbol]:
                raise ValueError('research history digest mismatch')
        return bound


def freeze_research_manifest(request):
    """Freeze a closed, decoded draft request before research computation.

    Caller must provide an admitted, exclusively owned decoded JSON object.
    The eventual wire parser must reject duplicate keys; the handler must
    independently verify artifacts, history, coverage and operation admission.
    """
    if type(request) is not dict or set(request) != _FIELDS or request['schema'] != SCHEMA:
        raise ValueError('invalid research manifest fields or schema')
    for key in ('job_id', 'operation'):
        if type(request[key]) is not str or not _TOKEN.fullmatch(request[key]):
            raise ValueError('invalid job or operation identity')
    seed = request['seed']
    if type(seed) is not int or not 0 <= seed <= _MAX_INT:
        raise ValueError('invalid seed')
    if not _digest(request['math_artifact_sha256']):
        raise ValueError('invalid math artifact digest')
    histories = request['history_sha256']
    if (type(histories) is not dict or not 1 <= len(histories) <= 256 or
            any(type(symbol) is not str or not _SYMBOL.fullmatch(symbol) or not _digest(digest)
                for symbol, digest in histories.items())):
        raise ValueError('invalid history digest manifest')
    fold = request['fold']
    if type(fold) is not dict or set(fold) != _FOLD:
        raise ValueError('invalid fold fields')
    _positive_sizes(*fold.values())
    if any(size > _MAX_INT for size in fold.values()):
        raise ValueError('invalid fold size range')
    if type(request['parameters']) is not dict:
        raise ValueError('parameters must be an object')
    _json_value(request['parameters'])
    # Same representation as backtest canonical_json; draft internal bytes,
    # not a second wire parser or an independently activated job protocol.
    frozen = json.dumps(request, sort_keys=True, separators=(',', ':'),
                        ensure_ascii=True, allow_nan=False).encode('ascii')
    return ResearchManifest(frozen)
