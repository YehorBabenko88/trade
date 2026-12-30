"""A hypothesis looked at from other fields of mathematics: is the same law seen when its words are said in another language?

Every word of a sentence is exchanged, one at a time, with the words most like it from fields the sentence does not
speak (rank correlation ``CLOSE`` in the search period). The new sentence is traded in the same way: same side, hold,
shape and tail; only the bounds are its own. All of it happens in 2020-2023, so nothing is learned about the test.

    support    mean t of the views over the t of the sentence itself: about 1, the law does not depend on the words;
               about 0, it lives in the very numbers it was found with, as luck does
"""
from __future__ import annotations

import numpy as np

from . import hypothesis_language as hl

CLOSE, PER_WORD, EVERY = (.3, .95), 3, 37


class Likeness:
    """Which words of other fields go with a word, in the search period."""

    def __init__(self, world):
        self.words = list(world.lang.atoms)
        x = np.stack([world.lang.atoms[w][:world.search:EVERY] for w in self.words]).astype("f8")
        self.known = np.isfinite(x)
        self.x = np.where(self.known, x, 0)
        self.at = {w: k for k, w in enumerate(self.words)}
        self.field = np.array([hl.field(w) for w in self.words])

    def of(self, word, without, most=PER_WORD):
        """[(word of another field, correlation)], one per field, the closest first; only those that go the same way."""
        k = self.at[word]
        n = (self.known & self.known[k]).sum(1)
        a, b = self.x[k] * self.known, self.x * self.known[k]
        n = np.maximum(n, 1)
        ma, mb = a.sum(1) / n, b.sum(1) / n
        spread = np.sqrt(np.maximum((a ** 2).sum(1) / n - ma ** 2, 1e-12) * np.maximum((b ** 2).sum(1) / n - mb ** 2, 1e-12))
        r = np.where(n >= 300, ((a * b).sum(1) / n - ma * mb) / spread, 0)
        out, seen = [], set(without)
        for i in np.argsort(-r):
            if r[i] < CLOSE[0] or len(out) == most:
                break
            if r[i] <= CLOSE[1] and self.field[i] not in seen:
                seen.add(self.field[i])
                out.append((self.words[i], round(float(r[i]), 3)))
        return out


def places_of_words(s):
    return [at for at in hl.places_in(s) if isinstance(hl.part(s, at), str)]


def views(world, like, s, how):
    """[(sentence, t of the same trade in the search period)]."""
    from . import run_hypotheses as rh
    out, spoken = [], hl.fields(s)
    for at in places_of_words(s):
        for word, _ in like.of(hl.part(s, at), spoken):
            v = hl.canonical(hl.replace(s, at, word))
            if hl.fair(v):
                world.wait()
                t = rh.as_told(world, v, how)
                if t is not None:
                    out.append((v, t))
    return out


def support(own, seen):
    return round(float(np.mean([t for _, t in seen])) / own, 3) if seen and own > 0 else None
