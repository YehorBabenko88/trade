"""The line parser of the order book replays.

``loads`` is ``orjson.loads`` when that optional package is installed and
``json.loads`` otherwise; both return the same objects for the archive. It has
its own module because ``book_stream`` imports the strategies that need it.
"""
import json

try:  # optional: pure Python fallback below
    import orjson as _orjson
except ImportError:  # pragma: no cover - depends on the installation
    _orjson = None

PARSER = 'orjson' if _orjson is not None else 'json'
loads = _orjson.loads if _orjson is not None else json.loads
