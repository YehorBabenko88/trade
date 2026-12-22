"""Bounded dimensionless formula discovery; internal research kernel only.

No routing, I/O, promotion or trading authority. The future public owner must
price and admit this operation with the existing shared resource budget.
Rows are caller-supplied (not authenticated) tuples:
(decision_ms, feature_known_ms, label_known_ms, x, y).
"""
from math import fsum, isfinite
from typing import NamedTuple

MAX_ROWS = 1024
MAX_CLOCK = (1 << 53) - 1
COMPLEXITY_PENALTY = 0.0001
# Closed grammar, canonical identifiers, complexity in increasing order.
_FORMS = (("constant", 0), ("x", 1), ("abs(x)", 2), ("x^2", 2), ("x^3", 3))


class DiscoveryWorkload(NamedTuple):
    rows: int
    train_rows: int
    holdout_rows: int
    candidate_forms: int
    max_basis_evaluations: int
    max_loss_terms: int
    max_development_prediction_values: int


def discovery_workload(row_count, *, train_size):
    """Return immutable structural bounds before reading any observation.

    This is not a second resource counter, a priced BudgetCounter quote,
    or permission to run. The enclosing L/M/V owner must map these bounds
    (including input admission and serialization) to the shared budget.
    Counts describe this fixed grammar, not CPU instructions or RSS.
    """
    if type(row_count) is not int or not 6 <= row_count <= MAX_ROWS:
        raise ValueError("DISCOVERY_ROW_LIMIT")
    if type(train_size) is not int or not 4 <= train_size <= row_count - 2:
        raise ValueError("DISCOVERY_SPLIT")
    forms = len(_FORMS)
    holdout = row_count - train_size
    return DiscoveryWorkload(
        rows=row_count, train_rows=train_size, holdout_rows=holdout,
        candidate_forms=forms,
        max_basis_evaluations=forms * train_size + holdout,
        max_loss_terms=forms * train_size + 2 * holdout,
        max_development_prediction_values=forms * train_size,
    )


def _clock(value):
    if type(value) is not int or not 0 <= value <= MAX_CLOCK:
        raise ValueError("DISCOVERY_CLOCK")
    return value


def _number(value):
    # The normalized domain bounds arithmetic, including squared errors.
    if type(value) not in (int, float) or not -1 <= value <= 1 or not isfinite(value):
        raise ValueError("DISCOVERY_NORMALIZED_VALUE")
    return float(value)


def _basis(name, x):
    if name == "constant":
        return 0.0
    if name == "x":
        return x
    if name == "abs(x)":
        return abs(x)
    if name == "x^2":
        return x * x
    if name == "x^3":
        return x * x * x
    raise ValueError("DISCOVERY_FORM")


def _mse(actual, predicted):
    return fsum((y - p) ** 2 for y, p in zip(actual, predicted)) / len(actual)


def discover_patterns(rows, *, train_size, as_of_ms, input_unit, target_unit):
    """Fit each grammar form on development data; score only winner on holdout.

    This is a fixed small grammar, not unrestricted symbolic regression.
    The split and normalization must be chosen by the caller before discovery;
    their provenance and resource admission belong to the enclosing job.
    """
    if type(input_unit) is not str or type(target_unit) is not str or (
        input_unit != "dimensionless" or target_unit != "dimensionless"
    ):
        raise ValueError("DISCOVERY_UNITS")
    if type(rows) is not tuple:
        raise ValueError("DISCOVERY_ROW_LIMIT")
    discovery_workload(len(rows), train_size=train_size)
    as_of_ms = _clock(as_of_ms)
    clean = []
    previous = -1
    for row in rows:
        if type(row) is not tuple or len(row) != 5:
            raise ValueError("DISCOVERY_ROW")
        decision, feature, label = map(_clock, row[:3])
        if not previous < decision or not feature < decision < label <= as_of_ms:
            raise ValueError("DISCOVERY_CAUSALITY")
        clean.append((decision, label, _number(row[3]), _number(row[4])))
        previous = decision
    cutoff = clean[train_size][0]
    if any(row[1] >= cutoff for row in clean[:train_size]):
        raise ValueError("DISCOVERY_LABEL_LEAKAGE")
    train, holdout = clean[:train_size], clean[train_size:]
    y = tuple(row[3] for row in train)
    mean_y = fsum(y) / train_size
    candidates = []
    seen_predictions = set()
    duplicates = 0
    for name, complexity in _FORMS:
        x = tuple(_basis(name, row[2]) for row in train)
        mean_x = fsum(x) / train_size
        variance = fsum((v - mean_x) ** 2 for v in x)
        if name == "constant":
            slope = 0.0
        elif variance <= 1e-12:
            continue
        else:
            slope = fsum((v - mean_x) * (t - mean_y) for v, t in zip(x, y)) / variance
        intercept = mean_y - slope * mean_x
        predictions = tuple(intercept + slope * v for v in x)
        if predictions in seen_predictions:
            duplicates += 1
            continue
        seen_predictions.add(predictions)
        mse = _mse(y, predictions)
        candidates.append((mse + COMPLEXITY_PENALTY * complexity, complexity, name,
                           intercept, slope, mse))
    _, complexity, name, intercept, slope, train_mse = min(candidates)
    actual = tuple(row[3] for row in holdout)
    predicted = tuple(intercept + slope * _basis(name, row[2]) for row in holdout)
    return {
        "formula": name, "intercept": intercept, "slope": slope,
        "complexity": complexity, "train_mse": train_mse,
        "holdout_mse": _mse(actual, predicted),
        "holdout_baseline_mse": _mse(actual, (mean_y,) * len(actual)),
        "train_count": train_size, "holdout_count": len(holdout),
        "candidate_count": len(candidates), "development_duplicates": duplicates,
        "status": "RESEARCH_ONLY", "execution_authority": False,
        "trading_authorized": False,
    }
