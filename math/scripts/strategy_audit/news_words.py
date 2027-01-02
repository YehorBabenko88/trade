"""The news as words of the engine's language (field ``NEWS``): how much and how the world wrote, in the windows of the other fields.

Numbers are those of ``news_methods.Table``: bursts in standard errors against the thirty days before, tones against their usual value. At a moment only files
that were known by then count. Empty without ``news.npz``.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from . import gdelt, hypothesis_language as hl
from .data import MIN
from .news_methods import FEW, Table
from .outside import LATE, SCALES, WHOLE

SUMS = {"policy": ("FED", "INFLATION", "MARKETS", "TRADE"), "conflict": ("WAR", "CONFLICT"), "rules": ("RULES",), "crypto": ("CRYPTO",)}


def words(table, when):
    """{word: value at each moment}."""
    out = {}
    with np.errstate(invalid="ignore", divide="ignore"):
        for width in SCALES:
            for part, bars in (("late", LATE), ("whole", WHOLE)):
                k = max(4, width * bars * MIN // gdelt.QUARTER)
                x = {name: sum(table.at(line, when, k)[0] for line in lines) / np.sqrt(len(lines)) for name, lines in SUMS.items()}
                x["crypto_tone"], x["world_tone"] = table.at("CRYPTO", when, k)[1], table.at("WORLD", when, k)[1]
                b = table.last(when)
                rise, fall = (table.span(f"{q}_n", b, k) for q in ("RISE", "FALL"))
                x["headlines"] = np.where(np.isfinite(x["crypto"]) & (rise + fall >= FEW), (rise - fall) / np.sqrt(rise + fall), np.nan)
                out.update({f"NEWS.{name}_{part}@{width}": v for name, v in x.items()})
    return out


def atoms(directory, m, fill):
    """{word: places}, computed again only when the news or the moments changed."""
    from .run_hypotheses import save
    source, target = Path(directory) / "news.npz", Path(directory) / "news-atoms.npz"
    if not source.exists():
        return {}
    now = str(source.stat().st_mtime_ns)
    if target.exists():
        with np.load(target) as f:
            if str(f["signature"]) == now and np.array_equal(f["fill"], fill):
                return dict(zip(f["words"].tolist(), f["atoms"]))
    with np.load(source) as z:
        table = Table(z["t"], z["x"].astype("f8"), z["columns"].tolist())
    out = {w: hl.places(v) for w, v in words(table, m["t"][fill]).items()}
    save(target, lambda p: np.savez(p, signature=now, fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
    return out
