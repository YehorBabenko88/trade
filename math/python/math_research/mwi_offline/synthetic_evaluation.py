"""Pure synthetic compute: no snapshot trust, database, jobs, or trading authority."""
from .synthetic import generate
from .features import build_examples
from .evaluation import run_evaluation


def evaluate_synthetic(seed=20261112, n=6000):
    """Return exploratory three-class metrics for artificial OHLCV in memory."""
    bars = generate(seed=seed, n=n)
    built = build_examples(bars)
    return {
        "scope": "SYNTHETIC_ONLY_NO_MARKET_EDGE_OR_RUNTIME_ADMISSION",
        "real_trading": False,
        "execution_authority": False,
        "counts": built["counts"],
        "feature_names": built["feature_names"],
        "evaluation": run_evaluation(
            built["examples"], embargo=12*60000,
            evaluation_as_of=max(bar["available_ms"] for bar in bars)),
    }
