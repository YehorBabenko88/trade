"""Trading on chance, uncertainty and chaos (``chaos``): twenty-seven rules and a coin, each with its opposite ``_FADE``.

A number of ``chaos`` says what kind of moment it is, the price (or the forecast of that kind of mathematics) gives the side. TREND is the sign of the last
quarter of the window, LAST that of the last move, TOLD that of the forecast by like moments. HIGH and LOW: ``FAR`` deviations from the ``USUAL`` bars before.
A rule speaks on the first bar of its state. Without ``_FADE``:

    RUNS_CLUSTER     signs come in runs (2 errors): with TREND            RUNS_ALTERNATE  they alternate: against LAST
    RATIO_RUNS       variance ratio 2 errors above one: with TREND        RATIO_TURNS     2 below: against TREND
    ARCSINE          95 % of the time on one side: with it                RECORDS         records of one side: with it
    DRIFT            mean move beyond 2 errors: with it                   WILD_TAIL       tails HIGH: against LAST
    PACKET           time-frequency spread LOW: with LAST                 KNOWN           sum of entropies LOW: with TREND
    UNKNOWN_RISK     volatility of volatility HIGH: with TREND            AGREE           four forecasts agree: with them
    DISAGREE         they cancel each other: against TREND                REGULAR         0-1 test LOW: with TOLD
    CHAOTIC          0-1 test HIGH: against TREND                         FEW_DIMENSIONS  correlation dimension LOW: with TOLD
    ORDERLY          sample entropy LOW: with TREND                       DISORDERLY      HIGH: against TREND
    COMPLEX          statistical complexity HIGH: with TREND              FORBIDDEN       patterns missing HIGH: with TOLD
    PERSISTENT       fluctuation exponent from .65: with TREND            ANTIPERSISTENT  to .35: against TREND
    BUTTERFLY        Lyapunov HIGH: with LAST                             CURVED          like moments know more than a line, HIGH: with TOLD
    LOGISTIC         the map expects a far move: with it                  SLOWING         critical slowing down HIGH: against TREND
    BUBBLE           log-periodic growth: against it
    COIN             one bar in 24, side by a fixed pseudo-random number: what every rule must beat

Thresholds are those of textbooks (two errors, 95 %) or ``FAR``; all was written before any price was asked. A window with a hole in its bars is used as it is.
"""
from __future__ import annotations

import numpy as np

from . import chaos
from .known import once, zscore
from .known_classic import with_nan

FAR, USUAL = 1.5, 250
RULES = ("RUNS_CLUSTER", "RUNS_ALTERNATE", "RATIO_RUNS", "RATIO_TURNS", "ARCSINE", "RECORDS", "DRIFT", "WILD_TAIL", "PACKET", "KNOWN", "UNKNOWN_RISK", "AGREE", "DISAGREE", "REGULAR",
         "CHAOTIC", "FEW_DIMENSIONS", "ORDERLY", "DISORDERLY", "COMPLEX", "FORBIDDEN", "PERSISTENT", "ANTIPERSISTENT", "BUTTERFLY", "CURVED", "LOGISTIC", "SLOWING", "BUBBLE", "COIN")
CHANCE = ("RUNS_CLUSTER", "RUNS_ALTERNATE", "RATIO_RUNS", "RATIO_TURNS", "ARCSINE", "RECORDS", "DRIFT", "WILD_TAIL", "COIN")
UNCERTAIN = ("PACKET", "KNOWN", "UNKNOWN_RISK", "AGREE", "DISAGREE")


def coin(t):
    """(speaks, side) of each bar from its time alone: splitmix64."""
    z = t.astype("u8") + np.uint64(0x9E3779B97F4A7C15)
    for shift, by in ((30, 0xBF58476D1CE4E5B9), (27, 0x94D049BB133111EB)):
        z = (z ^ (z >> np.uint64(shift))) * np.uint64(by)
    z = z ^ (z >> np.uint64(31))
    return z % np.uint64(24) == 0, np.where((z >> np.uint64(40)) % np.uint64(2) == 0, 1, -1)


def read(x, _kept={}):                                                            # noqa: B006 - on purpose: the numbers of the frame asked last
    if _kept.get("of") is not x:
        _kept.update(of=x, value=chaos.measures(x.c))
    return _kept["value"]


def state(x, rule):
    """(mask, side) of a rule at every close."""
    if rule == "COIN":
        return coin(x.t)
    v = read(x)
    quarter = chaos.LENGTH // 4
    trend, last = np.zeros(x.n), np.zeros(x.n)
    trend[quarter:], last[1:] = np.sign(x.c[quarter:] - x.c[:-quarter]), np.sign(np.diff(x.c))
    told = np.sign(np.nan_to_num(v["analog"]))
    high, low = lambda k: zscore(v[k], USUAL) >= FAR, lambda k: zscore(v[k], USUAL) <= -FAR          # noqa: E731
    sign = lambda k: np.sign(np.nan_to_num(v[k]))                                                      # noqa: E731
    with with_nan():
        return {"RUNS_CLUSTER": lambda: (v["runs"] <= -2, trend), "RUNS_ALTERNATE": lambda: (v["runs"] >= 2, -last),
                "RATIO_RUNS": lambda: (v["vratio"] >= 2, trend), "RATIO_TURNS": lambda: (v["vratio"] <= -2, -trend),
                "ARCSINE": lambda: (np.abs(v["arcsine"]) >= .9, sign("arcsine")), "RECORDS": lambda: (np.abs(v["records"]) >= 1.5, sign("records")),
                "DRIFT": lambda: (np.abs(v["drift"]) >= 2, sign("drift")), "WILD_TAIL": lambda: (high("tail"), -last),
                "PACKET": lambda: (low("gabor"), last), "KNOWN": lambda: (low("entropic"), trend), "UNKNOWN_RISK": lambda: (high("volvol"), trend),
                "AGREE": lambda: (np.abs(v["consensus"]) >= 2, sign("consensus")), "DISAGREE": lambda: (np.abs(v["consensus"]) <= .05, -trend),
                "REGULAR": lambda: (low("zero_one"), told), "CHAOTIC": lambda: (high("zero_one"), -trend), "FEW_DIMENSIONS": lambda: (low("dimension"), told),
                "ORDERLY": lambda: (low("sample"), trend), "DISORDERLY": lambda: (high("sample"), -trend), "COMPLEX": lambda: (high("complexity"), trend),
                "FORBIDDEN": lambda: (high("forbidden"), told), "PERSISTENT": lambda: (v["dfa"] >= .65, trend), "ANTIPERSISTENT": lambda: (v["dfa"] <= .35, -trend),
                "BUTTERFLY": lambda: (high("lyapunov"), last), "CURVED": lambda: (high("nonlinear"), told),
                "LOGISTIC": lambda: (np.abs(zscore(v["logistic"], USUAL)) >= FAR, np.sign(np.nan_to_num(zscore(v["logistic"], USUAL)))),
                "SLOWING": lambda: (high("slowing"), -trend), "BUBBLE": lambda: (np.abs(v["bubble"]) >= .1, -sign("bubble"))}[rule]()


def rule(name, way):
    def f(x):
        mask, side = state(x, name)
        mask = once(mask) if name != "COIN" else mask
        return x.both(mask & (side * way > 0), mask & (side * way < 0))
    return f


METHODS = {f"{name}{tail}": rule(name, way) for name in RULES for tail, way in (("", 1), ("_FADE", -1))}
