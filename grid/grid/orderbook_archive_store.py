"""Immutable, lossless storage for exchange-compressed order book archives."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re


def archive_path(root, symbol, day):
    if not re.fullmatch(r"[A-Z0-9]{2,30}", symbol):
        raise ValueError("invalid archive symbol")
    return Path(root) / "orderbook-history" / symbol / f"{day.isoformat()}.zip"


def inspect(path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = os.fstat(stream.fileno()).st_size
    return {"path": str(path), "bytes": size, "sha256": digest}


def publish(source, destination, expected):
    """Publish a complete file without replacing an earlier copy."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except FileExistsError:
        comparison = ("bytes", "sha256")
        found = inspect(destination)
        if any(found[key] != expected[key] for key in comparison):
            raise ValueError("retained order book differs from replay input")
