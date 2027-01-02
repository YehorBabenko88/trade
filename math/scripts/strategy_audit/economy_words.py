"""The economy as words of the engine's language (field ``ECON``): the translator between the numbers of ``economy`` and the sentences of the hypotheses.

``place``   how far the line stands from its mean of a year (only as ``whole``)
``turn``    its change over the window in usual changes: at least one value, so that on bars of five minutes it is the last one
Only what was known at the moment counts. Empty without ``economy.npz``.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from . import economy, hypothesis_language as hl
from .data import DAY, MIN
from .outside import LATE, SCALES, WHOLE


def words(eco, when):
    """{word: value at each moment}."""
    out = {}
    for name, line in eco.lines.items():
        k = line.last(when)
        q = np.maximum(k, 0)
        usual = np.full(len(line.v), np.nan)
        usual[1:] = economy.rolling(np.diff(line.v), economy.USUAL)[1] if len(line.v) > 1 else np.nan
        for width in SCALES:
            for part, bars in (("late", LATE), ("whole", WHOLE)):
                n = max(1, round(width * bars * MIN / DAY * 5 / 7))                        # values come on working days
                with np.errstate(invalid="ignore", divide="ignore"):
                    z = np.where(q >= n, (line.v[q] - line.v[np.maximum(q - n, 0)]) / (usual[q] * n ** .5), np.nan)
                out[f"ECON.{name.lower()}_turn_{part}@{width}"] = np.where((k >= 0) & np.isfinite(z), z, np.nan)
            out[f"ECON.{name.lower()}_place_whole@{width}"] = line.at("place", when)
    return out


def atoms(directory, m, fill):
    """{word: places}, computed again only when the numbers or the moments changed."""
    from .run_hypotheses import save
    source, target = Path(directory) / "economy.npz", Path(directory) / "economy-atoms.npz"
    eco = economy.load(directory)
    if eco is None:
        return {}
    now = str(source.stat().st_mtime_ns)
    if target.exists():
        with np.load(target) as f:
            if str(f["signature"]) == now and np.array_equal(f["fill"], fill):
                return dict(zip(f["words"].tolist(), f["atoms"]))
    out = {w: hl.places(v) for w, v in words(eco, m["t"][fill]).items()}
    save(target, lambda p: np.savez(p, signature=now, fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
    return out
