"""NumPy independent matrix oracles; optional dependency and never GPU."""
import numpy as np

def masked_attention_reference(q, k, v, mask):
    q, k, v = (np.asarray(x, dtype=np.float64) for x in (q, k, v))
    mask = np.asarray(mask)
    if q.ndim != 2 or k.ndim != 2 or v.ndim != 2 or q.shape[1] == 0 or k.shape[0] == 0 or q.shape[1] != k.shape[1] or k.shape[0] != v.shape[0] or mask.shape != (q.shape[0], k.shape[0]) or mask.dtype != np.bool_:
        raise ValueError("invalid attention shape or mask")
    if q.shape[0] * k.shape[0] > 1_000_000:
        raise ValueError("attention pair budget exceeded")
    if not all(np.isfinite(x).all() for x in (q, k, v)):
        raise ValueError("nonfinite attention inputs")
    try:
        with np.errstate(over='raise', invalid='raise', divide='raise'):
            logits = q @ k.T / np.sqrt(q.shape[1])
    except FloatingPointError as error:
        raise ValueError("unrepresentable attention logits") from error
    out = np.zeros((q.shape[0], v.shape[1]), dtype=np.float64)
    for i in range(q.shape[0]):
        allowed = mask[i]
        if not allowed.any():
            continue
        z = logits[i, allowed]
        # Softmax underflow to zero is valid, overflow and NaN are not.
        with np.errstate(over='ignore', invalid='ignore'):
            shifted = z - z.max()
        weights = np.exp(shifted)
        weights /= weights.sum()
        with np.errstate(over='ignore', invalid='ignore'):
            out[i] = weights @ v[allowed]
        if not np.isfinite(out[i]).all():
            raise ValueError("nonfinite attention output")
    return out

def triangle_outgoing_reference(pair, mask):
    pair = np.asarray(pair, dtype=np.float64)
    mask = np.asarray(mask)
    if pair.ndim != 3 or pair.shape[0] == 0 or pair.shape[2] == 0 or pair.shape[0] != pair.shape[1] or mask.shape != pair.shape[:2] or mask.dtype != np.bool_:
        raise ValueError("invalid triangle dimensions")
    if pair.shape[0] ** 3 * pair.shape[2] > 1_000_000:
        raise ValueError("triangle compute budget exceeded")
    if not np.isfinite(pair).all():
        raise ValueError("nonfinite triangle")
    n, _, channels = pair.shape
    out = np.zeros_like(pair)
    for i in range(n):
        for j in range(n):
            if not mask[i, j]:
                continue
            for k in range(n):
                if mask[i, k] and mask[j, k]:
                    try:
                        with np.errstate(over='raise', invalid='raise'):
                            out[i, j] += pair[i, k] * pair[j, k]
                    except FloatingPointError as error:
                        raise ValueError("unrepresentable triangle output") from error
    return out
