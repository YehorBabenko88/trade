"""Cross-checks against the optional research extra (numpy, scipy, statsmodels,
arch, ruptures). Skipped when the extra is not installed; the pure-Python
nodes never need it. Install: pip install "math-sdk[research]"."""
import math
import random

import pytest

from math_research_methods import default_registry
from math_research_methods import typesys as T
from math_research_methods.nodes.cross import adf_no_constant, critical_values
from math_research_methods.nodes.volatility import fit_garch11

from .helpers import ar1, method_at, method_series
from .test_nodes import coint_pair, shifted, simulate_garch, sine


def test_yule_walker_matches_statsmodels():
    sm = pytest.importorskip("statsmodels.regression.linear_model")
    xs = ar1(512, 0.55, seed=21)
    rho, _ = sm.yule_walker(xs, order=2, method="mle")
    from math_research_methods.nodes.timeseries import _yule_walker
    phi = _yule_walker(xs, 2)[0]
    assert phi == pytest.approx(list(rho), abs=1e-9)
    from statsmodels.tsa.stattools import pacf
    assert method_at("ts.pacf", [xs], window=512, lag=2) == pytest.approx(pacf(xs, nlags=2, method="ldb")[2], abs=1e-9)


def test_adf_and_critical_values_match_statsmodels():
    pytest.importorskip("statsmodels")
    from statsmodels.tsa.adfvalues import mackinnoncrit
    from statsmodels.tsa.stattools import adfuller, coint
    pair = coint_pair(300, 5)
    y = [math.log(a) for a, _ in pair]
    x = [math.log(b) for _, b in pair]
    from math_research_methods._num import ols
    res = ols(x, y)[2]
    ours = adf_no_constant(res, lags=1)[0]
    theirs = adfuller(res, maxlag=1, autolag=None, regression="n")[0]
    assert ours == pytest.approx(theirs, rel=1e-8)
    crit = mackinnoncrit(N=2, regression="c", nobs=300)
    assert [critical_values(300)[k] for k in ("1%", "5%", "10%")] == pytest.approx(list(crit), abs=1e-6)
    stat = coint(y, x, trend="c", maxlag=1, autolag=None)[0]
    assert method_at("cross.eg_adf", [pair], window=300, lags=1) == pytest.approx(stat, rel=1e-6)


def test_garch_matches_arch_roughly():
    arch = pytest.importorskip("arch")
    xs = simulate_garch(3000, 2.0, 0.1, 0.85, seed=31)
    res = arch.arch_model(xs, mean="Zero", vol="GARCH", p=1, q=1, rescale=False).fit(disp="off")
    ours = fit_garch11(xs, max_evals=800)
    assert ours[1] == pytest.approx(res.params["alpha[1]"], abs=0.03)
    assert ours[2] == pytest.approx(res.params["beta[1]"], abs=0.05)


def test_welch_peak_matches_scipy():
    signal = pytest.importorskip("scipy.signal")
    np = pytest.importorskip("numpy")
    xs = sine(64, 16, noise=0.2, seed=4)
    from math_research_methods.nodes.spectral import detrend
    f, pxx = signal.welch(np.asarray(detrend(xs)), nperseg=32, noverlap=16, window="hann", detrend="constant")
    peak = 1 / f[1:][max(range(len(pxx) - 1), key=lambda i: pxx[1:][i])]
    assert method_at("spec.welch_peak", [xs], window=64, segment=32) == pytest.approx(peak)


def test_ruptures_prefix_never_uses_future_boundaries():
    pytest.importorskip("ruptures")
    reg = default_registry()
    assert reg.status("regime.ruptures_prefix") == "QUALIFIED"
    xs = shifted(n=400, at=250, size=2.5, seed=8)
    full = method_series("regime.ruptures_prefix", [xs])
    for t in range(127, 400, 9):
        assert method_series("regime.ruptures_prefix", [xs[:t + 1]]) == full[:t + 1]
    for i in range(127, 258):
        assert full[i] is None or abs((i - full[i]) - 250) > 3
    later = [i - full[i] for i in range(300, 380) if full[i] is not None]
    assert later and all(abs(b - 250) <= 3 for b in later)
