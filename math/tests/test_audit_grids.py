"""Grids and baskets against a slow account that keeps every order in plain dictionaries."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import run_grids as rg  # noqa: E402

M, T = .0002, .00075


def market(n=30 * 1440, seed=2, vol=.0012):
    g = np.random.default_rng(seed)
    c = 20_000 * np.exp(np.cumsum(g.normal(0, vol, n)))
    o = np.r_[20_000, c[:-1]]
    h, l = np.maximum(o, c) * (1 + g.exponential(vol / 3, n)), np.minimum(o, c) * (1 - g.exponential(vol / 3, n))
    f = np.full(n, np.nan)
    f[480::480] = g.normal(.0001, .0003, len(f[480::480]))
    return {"t": 1_600_041_600_000 + np.arange(n) * 60_000, "o": o, "h": h, "l": l, "c": c, "funding": f}


class Account:
    """Cash and a list of open lots; every rule of the docstring written out for one side."""

    def __init__(self, m, s):
        self.m, self.s, self.cash, self.lots, self.closed, self.low = m, s, 0.0, [], [], {}

    def value(self, price):
        return self.cash + sum(self.s * (price - x["p"]) * x["w"] / x["p"] for x in self.lots)

    def buy(self, j, p, w, fee):
        self.cash -= w * fee
        self.lots.append({"j": j, "p": p, "w": w})

    def sell(self, lot, j, p, fee):
        self.lots.remove(lot)
        self.cash += self.s * (p - lot["p"]) * lot["w"] / lot["p"] - fee * p * lot["w"] / lot["p"]
        self.closed.append((lot["j"], j, lot["p"], p))

    def funding(self, j):
        f = self.m["funding"][j]
        if f == f:
            self.cash -= self.s * f * sum(x["w"] / x["p"] for x in self.lots) * self.m["o"][j]

    def mark(self, j, price):
        d = j // 1440
        self.low[d] = min(self.low.get(d, 1e9), self.value(price))


def slow_grid(m, s, step, n, growth, end, begin):
    a, w = Account(m, s), np.array([growth ** k for k in range(n)])
    w, anchor, closes = w / w.sum(), None, []
    for j in range(len(m["c"])):
        a.funding(j)
        bad, good = (m["l"][j], m["h"][j]) if s > 0 else (m["h"][j], m["l"][j])
        if anchor:
            line = lambda k: anchor - s * step * base * k                                                  # noqa: E731
            new = False
            while len(a.lots) < n and s * (line(len(a.lots) + 1) - bad) > 0:
                a.buy(j, line(len(a.lots) + 1), w[len(a.lots)], M)
                new = True
            stopped = False
            if len(a.lots) == n and end == "STOP" and s * (bad - line(n + 1)) <= 0:
                out = line(n + 1) if s * (m["o"][j] - line(n + 1)) > 0 or a.lots[-1]["j"] == j else m["o"][j]
                a.mark(j, out)
                for x in list(a.lots):
                    a.sell(x, j, out, T)
                stopped = True
            while end == "SHIFT" and len(a.lots) == n and s * (line(n + 1) - bad) > 0:
                out = line(n + 1)
                a.sell(a.lots[0], j, out, T)
                a.buy(j, out, w[0], M)
                anchor -= s * step * base
                new = True
            a.mark(j, bad)
            while a.lots and not new and s * (good - line(len(a.lots) - 1)) > 0:
                a.sell(a.lots[-1], j, line(len(a.lots) - 1), M)
            if stopped:
                anchor = None
        if not a.lots:
            if not begin[j]:
                anchor = None
            elif anchor is None or s * (m["c"][j] - anchor) > step * base:
                anchor = base = m["c"][j]
        a.mark(j, m["c"][j])
        if j % 1440 == 1439:
            closes.append(a.value(m["c"][j]))
    return a, np.array(closes)


@pytest.mark.parametrize("s", (1, -1))
@pytest.mark.parametrize("end", rg.ENDS)
def test_grid_agrees_with_a_slow_account(s, end):
    m = market()
    k = rg.Market(m)
    begin = np.random.default_rng(1).random(len(m["t"])) < .7
    k.begin[s]["ALL"] = begin
    for step, n, growth in ((.01, 5, 1.0), (.0025, 4, 1.0 if end == "SHIFT" else 1.5)):
        value, worst, held, trades = k.run("GRID", "L" if s > 0 else "S", end, "ALL", (step, n, growth), True)
        a, closes = slow_grid(m, s, step, n, growth, end, begin)
        assert value == pytest.approx(closes, abs=1e-9)
        assert worst == pytest.approx(np.array([a.low[d] for d in range(len(closes))]), abs=1e-9)
        done = trades[trades[:, 7] != 4]
        assert len(done) == len(a.closed) >= 5
        assert np.sort(done[:, 1]) == pytest.approx(np.sort([x[1] for x in a.closed]))
        assert held[-1] == pytest.approx(s * sum(x["w"] / x["p"] for x in a.lots) * m["c"][-1], abs=1e-9)


def slow_basket(m, side, step, n, growth, spread, goal, end):
    w = np.array([growth ** k for k in range(n)])
    w, closes, a, cash, lows, first = w / w.sum(), [], None, 0.0, {}, 0
    for j in range(len(m["c"])):
        fresh = False
        if a is None or not a.lots:
            cash, s = (a.cash if a else 0.0), int(side[j - 1]) if j else 0
            if s:
                a, first, fresh = Account(m, s), m["o"][j], True
                a.cash, a.low = cash, lows
                a.buy(j, first, w[0], T)
        else:
            a.funding(j)
        if a is not None and a.lots:
            s = a.s
            bad, good = (m["l"][j], m["h"][j]) if s > 0 else (m["h"][j], m["l"][j])
            line = [first * (1 - s * step * sum(spread ** q for q in range(k))) for k in range(n + 1)]
            while len(a.lots) < n and s * (line[len(a.lots)] - bad) > 0:
                a.buy(j, line[len(a.lots)], w[len(a.lots)], M)
                fresh = True
            mean = sum(x["w"] for x in a.lots) / sum(x["w"] / x["p"] for x in a.lots)
            if end == "STOP" and len(a.lots) == n and s * (bad - line[n]) <= 0:
                out = line[n] if s * (m["o"][j] - line[n]) > 0 or a.lots[-1]["j"] == j else m["o"][j]
                a.mark(j, out)
                for x in list(a.lots):
                    a.sell(x, j, out, T)
            else:
                a.mark(j, bad)
                if not fresh and s * (good - mean * (1 + s * goal)) > 0:
                    for x in list(a.lots):
                        a.sell(x, j, mean * (1 + s * goal), M)
            a.mark(j, m["c"][j])
        if j % 1440 == 1439:
            closes.append(a.value(m["c"][j]) if a else 0.0)
    return np.array(closes)


@pytest.mark.parametrize("side,end", (("L", "HOLD"), ("S", "STOP"), ("C", "HOLD"), ("C", "STOP")))
def test_basket_agrees_with_a_slow_account(side, end):
    m = market(seed=4)
    k = rg.Market(m)
    want = {"L": np.ones(len(m["t"])), "S": -np.ones(len(m["t"])), "C": np.where(np.abs(k.back) >= .02, -np.sign(k.back), 0)}[side]
    for x in ((.005, 4, 1.5, 1.0, .0115), (.01, 4, 2.0, 1.5, .005)):
        value, _, _, trades = k.run("DCA", side, end, "ALL", x, True)
        assert value == pytest.approx(slow_basket(m, want, *x, end), abs=1e-9)
        assert len(trades) > 5


def test_without_costs_no_setting_wins_on_a_fair_coin(monkeypatch):
    """Of a price without drift no arrangement of orders earns anything: the mean over many paths is about zero."""
    total = []
    for seed in range(60):
        m = market(10 * 1440, seed=100 + seed)
        m["c"] = m["c"] * np.exp(-.0012 ** 2 / 2 * np.arange(len(m["c"])))
        m["o"] = np.r_[20_000, m["c"][:-1]]
        m["h"], m["l"] = np.maximum(m["o"], m["c"]), np.minimum(m["o"], m["c"])
        m["funding"][:] = np.nan
        k = rg.Market(m)
        total.append([k.run("GRID", side, end, "ALL", (.01, 5, 1.0))[0][-1] for side in "LSN" for end in rg.ENDS]
                     + [k.run("DCA", side, end, "ALL", (.01, 4, 2.0, 1.0, .0115))[0][-1] for side in "LS" for end in rg.DCA_ENDS])
    x = np.array(total)
    assert (x.mean(0) < 2 * x.std(0) / np.sqrt(len(x))).all()          # never a gain beyond chance (costs are still paid)


def test_record_has_all_settings():
    m = market(400 * 1440, vol=.0006)
    k = rg.Market(m)
    rg.evaluate.HOLDOUT, old = "2021-08-01", rg.evaluate.HOLDOUT
    first, rg.evaluate.FIRST_TEST = rg.evaluate.FIRST_TEST, "2021-01-01"
    try:
        spec = ("GRID", "N", "WAIT", "ALL", rg.grid_settings("WAIT"))
        record, rows, keep = rg.one(k, "X", spec, 100)
    finally:
        rg.evaluate.HOLDOUT, rg.evaluate.FIRST_TEST = old, first
    assert len(rows) == 30 and set(keep) == {"BASE", "BEST"}
    assert record["walk_forward"]["days"] == 212 and record["holdout"]["days"] > 20
