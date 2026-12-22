"""Internal historical geometry adapter stage (review candidate, not API).

Historical source: Strattester 072d22214136148b47e82d21fec9e269bd7468ac,
strattester/research/protein_geometry.py, blob 7cf2b4064c487f98343308d47bb7f797ea2fe29c.
The existing owner must admit and account for full immutable source retrieval,
normalization, validation, full-history digest, this work and retained output
before invocation. No budget, source authority, or public route is granted here.
"""
from hashlib import sha256
import json
from math import isfinite, log, sqrt


def _validate_closes(closes: tuple[float, ...]) -> None:
    if type(closes) is not tuple:
        raise ValueError("IMMUTABLE_NORMALIZED_CLOSES_REQUIRED")
    if any(type(p) is not float or not isfinite(p) or p <= 0 for p in closes):
        raise ValueError("closes must be positive finite numbers")


def _backbone_tail(closes: tuple[float, ...], *, window: int,
                   max_points: int) -> list[tuple[float, float, float]]:
    """Compute exactly the selected historical windows on admitted float data.

    This is the unique donor rolling-backbone stage, not a distance kernel.
    Caller performs historically compatible normalization and full-source hash.
    Validate the whole admitted history, even values outside the selected tail.
    Never use a tail digest as the source identity.
    """
    if type(closes) is not tuple:
        raise ValueError("IMMUTABLE_NORMALIZED_CLOSES_REQUIRED")
    if type(window) is not int or window < 2:
        raise ValueError("window must be >= 2")
    if type(max_points) is not int or max_points < 1:
        raise ValueError("max_points out of range")
    if len(closes) < window + 1:
        raise ValueError("insufficient close history")
    _validate_closes(closes)
    count = min(max_points, len(closes) - window)
    # The first selected window needs exactly window+1 prices; adjacent
    # windows overlap. Keep their union, without changing float arithmetic.
    log_prices = [log(p) for p in closes[-(window + count):]]
    returns = [log_prices[i] - log_prices[i - 1] for i in range(1, len(log_prices))]
    points = []
    for end in range(window, len(returns) + 1):
        segment = returns[end - window:end]
        avg = sum(segment) / window
        variance = sum((r - avg) ** 2 for r in segment) / window
        points.append((segment[-1], sqrt(variance), sum(segment)))
    return points


def _full_history_digest(symbol: str, timeframe: str, timestamps: tuple[int, ...],
                         closes: tuple[float, ...]) -> str:
    """Historical encode_market SHA256, streamed from admitted normalized data.

    Preserve original JSON field order, separators, ASCII escaping, integer
    clocks and binary64 prices. Validation covers the complete immutable input.
    This is data identity only, not source authentication or a resource grant.
    """
    if type(symbol) is not str or not symbol or type(timeframe) is not str or not timeframe:
        raise ValueError("symbol and timeframe required")
    if type(timestamps) is not tuple or type(closes) is not tuple:
        raise ValueError("IMMUTABLE_NORMALIZED_SOURCE_REQUIRED")
    if len(timestamps) != len(closes):
        raise ValueError("timestamps/closes mismatch")
    if any(type(t) is not int or t < 0 for t in timestamps):
        raise ValueError("timestamps must increase strictly and be nonnegative integers")
    if any(timestamps[i - 1] >= timestamps[i] for i in range(1, len(timestamps))):
        raise ValueError("timestamps must increase strictly")
    _validate_closes(closes)
    payload = {"symbol": symbol, "timeframe": timeframe,
               "timestamps": timestamps, "closes": closes}
    digest = sha256()
    encoder = json.JSONEncoder(separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    for chunk in encoder.iterencode(payload):
        digest.update(chunk.encode("ascii"))
    return digest.hexdigest()


# Existing C three-dimensional pair upper quote (history_metric_core
# ffe9ebb0). This is aggregation of its logical costs, not a new tariff.
_PAIR_UPPER = (1146880, 48, 48, 114688, 8)


def _pair_matrix(points: tuple[tuple[float, float, float], ...], *, budget,
                 matrix_quote: tuple[int, int, int, int, int],
                 threshold: float | None = None) -> list[list[float | bool]]:
    """Private candidate for the existing owner's already-open P4 phase.

    Return a dense Euclidean matrix, or inclusive rounded-distance contacts.
    Caller must authenticate and admit the complete source/plan BEFORE this
    stage, and supply its approved nonprimitive quote (validation, enumeration,
    allocation, retention, output). No caller request may supply that quote.
    It is not authenticated here. Never use as a public admission boundary.
    Historical export/encoding limits are separate from operational allowance.
    Retain the charged live custody on success; owner reconciles serialization
    and cleanup. No partial result on failure; no refund of cumulative spend.
    """
    from history_metric_core import checked_distance
    from math_resource_budget import BudgetCounter, BudgetExceeded, MAX

    if type(budget) is not BudgetCounter:
        raise ValueError("SHARED_BUDGET_REQUIRED")
    if budget.phase_usage()['phase'] != 4:
        raise ValueError("PAIR_MATRIX_P4_REQUIRED")
    if type(points) is not tuple:
        raise ValueError("IMMUTABLE_NORMALIZED_POINTS_REQUIRED")
    if threshold is not None and (type(threshold) is not float or
                                 not isfinite(threshold) or threshold <= 0):
        raise ValueError("threshold must be positive and finite")
    if (type(matrix_quote) is not tuple or len(matrix_quote) != 5 or
            any(type(v) is not int or not 0 <= v <= MAX for v in matrix_quote)):
        raise ValueError("OWNER_MATRIX_QUOTE_REQUIRED")
    n = len(points)
    # Necessary raw dense payload floor, not Python/JSON allocation or wire cost.
    payload = n * n * (8 if threshold is None else 1)
    ops, read, write, live, output = matrix_quote
    if min(write, live, output) < payload:
        raise ValueError("OWNER_MATRIX_QUOTE_UNDER_DENSE_PAYLOAD")
    pairs = n * (n - 1) // 2
    po, pr, pw, pl, pu = _PAIR_UPPER
    total = (ops + pairs * po, read + pairs * pr, write + pairs * pw,
             live + (pl if pairs else 0), output + pairs * pu)
    if any(v > MAX for v in total):
        raise BudgetExceeded("PAIR_MATRIX_QUOTE_OVERFLOW")
    # Check every axis and roster before coordinate traversal or matrix allocation.
    budget.preflight(ops=total[0], read_bytes=total[1], write_bytes=total[2],
                     live_bytes=total[3], output_bytes=total[4],
                     kinds=('comparison', 'coordinate', 'other'))
    # Debit owner overhead once; C separately debits each actual primitive.
    budget.charge('other', ops=ops, read_bytes=read, write_bytes=write)
    budget.reserve_memory(live)
    result = None
    try:
        budget.charge_output(output)
        for p in points:  # Includes empty/singleton/diagonal validation.
            if (type(p) is not tuple or len(p) != 3 or
                    any(type(v) is not float or not isfinite(v) for v in p)):
                raise ValueError("points must be finite 3D coordinates")
        diagonal = 0.0 if threshold is None else False
        result = [[diagonal] * n for _ in range(n)]
        for i in range(n):
            for j in range(i + 1, n):
                d = checked_distance(points[i], points[j], budget=budget)
                value = d if threshold is None else d <= threshold
                result[i][j] = result[j][i] = value
        return result
    except BaseException:
        result = None
        budget.release_memory(live)
        raise
