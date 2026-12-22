"""Independent numerical finite-difference oracle, no autograd required."""
import math

def central_difference(function, values, index, *, step=1e-5):
    if (type(index) is not int or type(step) not in (int, float)
            or any(type(x) not in (int, float) for x in values)):
        raise ValueError("invalid derivative types")
    values = tuple(float(x) for x in values)
    if not values or not 0 <= index < len(values) or not math.isfinite(step) or step <= 0 or any(not math.isfinite(x) for x in values):
        raise ValueError("invalid derivative request")
    plus = list(values)
    minus = list(values)
    plus[index] += step
    minus[index] -= step
    a = float(function(tuple(plus)))
    b = float(function(tuple(minus)))
    if not math.isfinite(a) or not math.isfinite(b):
        raise ValueError("nonfinite function value")
    try:
        result = (a - b) / (2 * step)
    except (OverflowError, ZeroDivisionError) as error:
        raise ValueError("unrepresentable derivative") from error
    if not math.isfinite(result):
        raise ValueError("nonfinite derivative")
    return result

def gaussian_nll_gradient(mu, sigma, target):
    if any(type(x) not in (int, float) for x in (mu, sigma, target)) or not all(math.isfinite(x) for x in (mu, sigma, target)) or sigma <= 0:
        raise ValueError("invalid distribution")
    try:
        result = ((mu - target) / sigma**2, 1 / sigma - (target - mu)**2 / sigma**3)
    except (OverflowError, ZeroDivisionError) as error:
        raise ValueError("unrepresentable distribution gradient") from error
    if not all(math.isfinite(x) for x in result):
        raise ValueError("nonfinite distribution gradient")
    return result
