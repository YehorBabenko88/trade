# C41-CLOSE-16 proposed bounded structural diagnostics; REVIEW only.
# Identifiers are literal strings; no arbitrary object repr, hashing, or callbacks.
# The caller must independently qualify and prepay the entire operation via V26.
def _structural_ids_v1(values):
    if type(values) not in (tuple, list) or len(values) > 128:
        raise ValueError('STRUCTURAL_BOUNDED_SEQUENCE_REQUIRED')
    for value in values:
        if type(value) is not str or len(value) > 64 or not value.isascii():
            raise ValueError('STRUCTURAL_LITERAL_ASCII_ID_REQUIRED')
    return values


def _structural_blocks_v1(blocks):
    if type(blocks) not in (tuple, list) or len(blocks) > 128:
        raise ValueError('STRUCTURAL_BOUNDED_BLOCKS_REQUIRED')
    for block in blocks:
        _structural_ids_v1(block)
    return blocks


def balanced_pair_coverage_v1(blocks):
    """Observed pair coverage times balance; bounded literal ID domain only."""
    from collections import Counter
    counts = Counter()
    universe = set()
    for block in _structural_blocks_v1(blocks):
        ids = sorted(set(block))
        universe.update(ids)
        if len(universe) > 128:
            raise ValueError('STRUCTURAL_UNIVERSE_LIMIT')
        for i, first in enumerate(ids):
            for j in range(i + 1, len(ids)):
                counts[first, ids[j]] += 1
    if not counts:
        return 0.0
    possible = len(universe) * (len(universe) - 1) // 2
    return (len(counts) / possible) * (min(counts.values()) / max(counts.values()))


def temporal_tiling_score_v1(slots, required):
    """Coverage exactly once, penalized for repeated required IDs."""
    from collections import Counter
    _structural_blocks_v1(slots)
    required = set(_structural_ids_v1(required))
    if not required:
        return 1.0
    seen = Counter(x for slot in slots for x in slot if x in required)
    exact = sum(seen[x] == 1 for x in required) / len(required)
    extras = sum(max(0, n - 1) for n in seen.values())
    return max(0.0, exact - extras / len(required))


def normalized_word_complexity_v1(word):
    """Legacy periodicity/subword-diversity proxy, not entropy."""
    _structural_ids_v1(word)
    n = len(word)
    if n < 2:
        return 0.0
    primitive = not any(n % p == 0 and all(word[i] == word[i % p] for i in range(p, n))
                        for p in range(1, n // 2 + 1))
    k = min(4, n)
    distinct = len({tuple(word[i:i + k]) for i in range(n - k + 1)})
    return min(1.0, (.5 if primitive else 0.0) + .5 * (distinct / (n - k + 1)))
