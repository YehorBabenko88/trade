"""Parts from which translators of market history into new fields of mathematics are assembled (``adapter_maker``).

A PROGRAM is a chain ``source|part|...|number`` in which each part takes the kind of object the one before gives:

    S  a sequence of numbers     (windows, n)            P  a path of several numbers   (windows, n, k)
    D  a sequence of symbols     (windows, n)            V  a spectrum, no order in time (windows, k)
    Q  a square matrix           (windows, k, k)         T  one of transitions, G one of payoffs, M one of distances: also Q
    R  the number that comes out (windows,)

All parts work on many windows at once, use nothing but the window, and forget its units where a unit would mean nothing.
``of``: the fields whose own object the part builds; a program belongs to a field only when such a part is in it.
"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np
from numba import njit

from . import hypothesis_spaces as hs

TINY, THIN = 1e-9, 24
PAIRS = {"price_delta": (hs.MOVE, hs.DELTA), "price_volume": (hs.MOVE, hs.VOLUME), "price_book": (hs.MOVE, hs.BOOK), "price_oi": (hs.MOVE, hs.OI), "delta_volume": (hs.DELTA, hs.VOLUME),
         "tape": hs.TAPE}
PAIR_NAMES = {"price_delta": "цена и дельта", "price_volume": "цена и объём", "price_book": "цена и стакан", "price_oi": "цена и открытый интерес", "delta_volume": "дельта и объём", "tape": "вся лента"}


def standard(x, axis=1):
    x = x - x.mean(axis, keepdims=True)
    s = x.std(axis, keepdims=True)
    return np.where(s > 1e-7, x / np.maximum(s, 1e-7), 0.0)


def thin(x):
    """Means of equal blocks, ``THIN`` of them."""
    step = max(1, x.shape[1] // THIN)
    n = x.shape[1] // step
    return x[:, -n * step:].reshape(len(x), n, step, *x.shape[2:]).mean(2)


def shares(v):
    v = np.maximum(v, 0)
    return v / np.maximum(v.sum(1, keepdims=True), TINY)


def symmetric(q):
    return (q + q.transpose(0, 2, 1)) / 2


# ---- sequences

def path(x):
    return np.cumsum(x, 1)


def heat(x):
    for _ in range(8):
        y = np.concatenate([x[:, :1], x, x[:, -1:]], 1)
        x = (y[:, :-2] + 2 * y[:, 1:-1] + y[:, 2:]) / 4
    return x


def blocks(x):
    n = x.shape[1] // 4
    return x[:, -4 * n:].reshape(len(x), n, 4).sum(2) / 2


def malliavin(x):
    """x where the greatest value of its path still depends on it: the derivative of the maximum by the step is 1 there, 0 after."""
    return x * (np.arange(x.shape[1]) <= np.cumsum(x, 1).argmax(1)[:, None])


def regret(x):
    """How much is lost by not having stopped at the best moment so far."""
    p = np.cumsum(x, 1)
    return np.maximum.accumulate(p, 1) - p


# ---- paths

def delay(x):
    return np.stack([x[:, 8:], x[:, 4:-4], x[:, :-8]], 2)


def action(p):
    q, k = standard(np.cumsum(p, 1)), p.shape[2]
    a, b = q[:, :, 0], q[:, :, k - 1]
    return np.cumsum((a[:, :-1] * np.diff(b, axis=1) - b[:, :-1] * np.diff(a, axis=1)) / 2, 1)


def hamiltonian(p):
    """Energy in the plane of place and momentum: the path of the first flow, the steps of the last."""
    return (standard(np.cumsum(p[:, :, 0], 1)) ** 2 + standard(p[:, :, -1]) ** 2) / 2


def sheaf(p, long=16):
    """Local laws "first flow = slope * last" on overlapping stretches; how much neighbours disagree where they overlap."""
    a, b = standard(p[:, :, 0]), standard(p[:, :, -1])
    slope = np.stack([(a[:, i:i + long] * b[:, i:i + long]).mean(1) / ((b[:, i:i + long] ** 2).mean(1) + .1) for i in range(0, p.shape[1] - long + 1, long // 2)], 1)
    return np.diff(slope, axis=1)


def field_of_others(p):
    z = standard(p)
    return z[:, :, 0] * z[:, :, 1:].mean(2)


# ---- symbols

def signs(x):
    s = np.maximum(x.std(1, keepdims=True), 1e-7)
    return ((x > .5 * s).astype("i8") - (x < -.5 * s) + 1)


def fifths(x):
    r = x.argsort(1, kind="stable").argsort(1, kind="stable")
    return r * 5 // x.shape[1]


def transitions(d):
    k = int(d.max()) + 1 if d.size else 3
    k = 3 if k <= 3 else 5
    out = np.full((len(d), k, k), .5)
    row = np.repeat(np.arange(len(d)), d.shape[1] - 1)
    np.add.at(out, (row, d[:, :-1].ravel(), d[:, 1:].ravel()), 1.0)
    return out / out.sum(2, keepdims=True)


@njit(cache=True)
def lempel_ziv(d):
    """Number of new words in the sequence (Lempel and Ziv 1976) over what a random one would have."""
    out = np.empty(len(d))
    for w in range(len(d)):
        s, n = d[w], d.shape[1]
        i, words = 0, 0
        while i < n:
            longest = 0
            for j in range(i):
                k = 0
                while i + k < n and s[j + k] == s[i + k]:
                    k += 1
                longest = max(longest, k)
            i += longest + 1
            words += 1
        out[w] = words * math.log(n) / n / math.log(3.0)
    return out


@njit(cache=True)
def automaton(d):
    """The local rule (two symbols -> next) that explains the sequence best; what it says comes next, by its certainty."""
    out = np.empty(len(d))
    for w in range(len(d)):
        s = d[w]
        top = s.max() + 1
        count = np.full((top, top, top), .5)
        for i in range(len(s) - 2):
            count[s[i], s[i + 1], s[i + 2]] += 1
        row = count[s[-2], s[-1]]
        out[w] = (row * np.arange(top)).sum() / row.sum() - (top - 1) / 2
    return out


@njit(cache=True)
def clusters(d):
    """Mean size of the stretch a random bar lies in, over the whole length (susceptibility of percolation)."""
    out = np.empty(len(d))
    for w in range(len(d)):
        run, total = 1, 0.0
        for i in range(1, d.shape[1] + 1):
            if i < d.shape[1] and d[w, i] == d[w, i - 1]:
                run += 1
            else:
                total += run * run
                run = 1
        out[w] = total / d.shape[1] ** 2
    return out


# ---- matrices

def hankel(x, k=8):
    z = standard(x)
    y = np.stack([z[:, i:x.shape[1] - k + 1 + i] for i in range(k)], 2)
    return y.transpose(0, 2, 1) @ y / y.shape[1]


def correlations(p):
    z = standard(p)
    return z.transpose(0, 2, 1) @ z / z.shape[1]


def density(p):
    """Density matrix of the states of the bars: each is a unit vector, the recent ones weigh more."""
    z = standard(p)
    z = z / np.maximum(np.sqrt((z ** 2).sum(2, keepdims=True)), TINY)
    w = np.exp(np.linspace(-2, 0, z.shape[1]))[None, :, None]
    return z.transpose(0, 2, 1) @ (z * w) / w.sum()


def schrodinger(x):
    """Discrete Schroedinger operator with the (thinned) sequence as a well."""
    v = -2 * standard(thin(x))
    n = v.shape[1]
    out = np.zeros((len(v), n, n))
    i = np.arange(n)
    out[:, i, i] = 2 + v
    out[:, i[:-1], i[1:]] = out[:, i[1:], i[:-1]] = -1
    return out


def toda(p):
    """Lax matrix of the Toda lattice: places from the first flow, momenta from the last. Its spectrum is conserved by the flow."""
    q, k = standard(np.cumsum(thin(p[:, :, 0]), 1)), standard(thin(p[:, :, -1]))
    n = q.shape[1]
    out = np.zeros((len(q), n, n))
    i = np.arange(n)
    out[:, i, i] = -k / 2
    out[:, i[:-1], i[1:]] = out[:, i[1:], i[:-1]] = np.exp(-np.diff(q, axis=1) / 2) / 2
    return out


def distances(p):
    z = standard(np.cumsum(thin(p), 1))
    return np.sqrt(np.maximum(((z[:, :, None] - z[:, None]) ** 2).sum(3), 0))


def kernel(p):
    z = standard(thin(p))
    return np.exp(-((z[:, :, None] - z[:, None]) ** 2).sum(3) / 2 / z.shape[2])


def holonomy(p):
    """Product of small rotations of space, one per bar, in the order of time (an element of SO(3))."""
    z = standard(thin(p))
    w = np.zeros((len(z), z.shape[1], 3))
    w[:, :, :min(3, z.shape[2])] = z[:, :, :3] * .4
    out = np.broadcast_to(np.eye(3), (len(z), 3, 3)).copy()
    for i in range(z.shape[1]):
        a = np.sqrt((w[:, i] ** 2).sum(1))
        k = w[:, i] / np.maximum(a, TINY)[:, None]
        K = np.zeros((len(z), 3, 3))
        K[:, 0, 1], K[:, 0, 2], K[:, 1, 2] = -k[:, 2], k[:, 1], -k[:, 0]
        K -= K.transpose(0, 2, 1).copy()
        out = (np.eye(3) + np.sin(a)[:, None, None] * K + (1 - np.cos(a))[:, None, None] * (K @ K)) @ out
    return out


def payoffs(p):
    """Mean next step of the first flow when it was in one of three states (rows) and the last flow in one of three (columns)."""
    a, b, z = signs(p[:, :, 0])[:, :-1], signs(p[:, :, -1])[:, :-1], standard(p[:, :, 0])[:, 1:]
    total, count = np.zeros((len(p), 3, 3)), np.full((len(p), 3, 3), 2.0)
    row = np.repeat(np.arange(len(p)), a.shape[1])
    np.add.at(total, (row, a.ravel(), b.ravel()), z.ravel())
    np.add.at(count, (row, a.ravel(), b.ravel()), 1.0)
    return total / count


def unfolded(p):
    """The box time-of-block x bar-in-block x flow, cut between blocks and the rest: how the two sides are entangled."""
    z = standard(p)
    n = z.shape[1] // 12
    y = z[:, -12 * n:].reshape(len(z), n, -1)
    return y @ y.transpose(0, 2, 1) / y.shape[2]


def commutator(q):
    t = q.transpose(0, 2, 1)
    return q @ t - t @ q


# ---- spectra

def spectrum(q):
    return np.linalg.svd(q, compute_uv=False)


def levels(x):
    """Energy of the changes by the 2-adic size of the time between: ultrametric Haar tree, finest first."""
    if x.shape[1] < 32:
        raise ValueError("too short for five scales")
    x, out = x[:, -(x.shape[1] // 32) * 32:], []
    for _ in range(5):
        a, b = x[:, ::2], x[:, 1::2]
        out.append(((a - b) ** 2).sum(1) / 2)
        x = (a + b) / math.sqrt(2)
    return np.stack(out, 1)


def entropy(v):
    q = shares(v)
    return -(q * np.log(np.maximum(q, 1e-12))).sum(1) / math.log(v.shape[1])


def leading(v):
    return shares(v).max(1)


def slope(v):
    k = np.arange(v.shape[1]) - (v.shape[1] - 1) / 2
    return (np.log(shares(v) + 1e-6) * k).sum(1) / (k ** 2).sum()


# ---- numbers

def last(x):
    return standard(x)[:, -1]


def late(x):
    z = standard(x)
    k = max(1, z.shape[1] // 4)
    return z[:, -k:].mean(1)


def skewness(x):
    return (standard(x) ** 3).mean(1)


def steepening(x):
    """Third moment of the steps: slow rises and fast falls, or the other way round (shocks of Burgers' equation)."""
    return skewness(np.diff(x, axis=1))


def persistence(x):
    z = standard(x)
    return (z[:, 1:] * z[:, :-1]).mean(1)


def mean_size(x):
    return np.log(np.sqrt((x ** 2).mean(1)) + 1e-6)


def sobolev(x):
    """Entropy of the squares: how far energy is from being spread evenly (the left side of the logarithmic Sobolev inequality)."""
    f = x ** 2 + 1e-12
    f = f / f.mean(1, keepdims=True)
    return (f * np.log(f)).mean(1)


def hoeffding(x):
    """The sum over the greatest one that bounded independent steps should give."""
    return x.sum(1) / np.maximum(np.sqrt(x.shape[1] / 2) * (x.max(1) - x.min(1)), 1e-7)


def causes(p):
    """What the past of the last flow adds to the forecast of the first, less the other way round."""
    z = standard(p)
    a, b = z[:, :, 0], z[:, :, -1]

    def gain(x, y):
        now, own, other = y[:, 1:], y[:, :-1], x[:, :-1]
        r = (own * other).mean(1)
        c1, c2 = (now * own).mean(1), (now * other).mean(1)
        both = (c1 ** 2 + c2 ** 2 - 2 * r * c1 * c2) / np.maximum(1 - r ** 2, .05)
        return both - c1 ** 2
    return gain(b, a) - gain(a, b)


def mean_field(p):
    """Coupling at which the flows would hold their common mean by themselves: its variance over that of independent ones."""
    z = standard(p)
    return np.log(z.mean(2).var(1) * z.shape[2] + 1e-6)


def forecast(p):
    """Kernel regression: the mean next step of the first flow after the states most like the present one."""
    z = standard(p)
    w = np.exp(-((z[:, :-1] - z[:, -1:]) ** 2).sum(2) / z.shape[2])
    return (w * z[:, 1:, 0]).sum(1) / (w.sum(1) + .5)


STATES = {k: np.linspace(-1, 1, k) for k in (3, 5)}


def snell(t):
    """Optimal stopping in a chain with these transitions: what the right to wait 12 steps is worth, mean over the states."""
    g = STATES[t.shape[1]]
    v = np.broadcast_to(g, t.shape[:2])
    for _ in range(12):
        v = np.maximum(g, (t @ v[:, :, None])[:, :, 0] - .02)
    return (v - g).mean(1)


def backward(t):
    """Backward equation with a driver that charges uncertainty: the price now of the place in 12 steps, mean over the states."""
    g = STATES[t.shape[1]]
    y = np.broadcast_to(g, t.shape[:2])
    for _ in range(12):
        m = (t @ y[:, :, None])[:, :, 0]
        z = np.sqrt(np.maximum((t @ (y ** 2)[:, :, None])[:, :, 0] - m ** 2, 0))
        y = m - .1 * z
    return y.mean(1)


def game(g):
    """Value of the zero-sum game with these payoffs (fictitious play)."""
    n, k = len(g), g.shape[1]
    rows, cols, w = np.zeros((n, k)), np.zeros((n, k)), np.arange(n)
    i = np.zeros(n, "i8")
    for _ in range(200):
        cols += g[w, i]
        rows += g[w, :, cols.argmin(1)]
        i = rows.argmax(1)
    return (rows.max(1) + cols.min(1)) / 400


QUADS = np.random.default_rng(7).permuted(np.tile(np.arange(THIN), (250, 1)), axis=1)[:, :4]


def hyperbolic(m):
    """Gromov's four point constant over the diameter: 0 for a tree."""
    a, b, c, d = QUADS.T
    s = np.sort(np.stack([m[:, a, b] + m[:, c, d], m[:, a, c] + m[:, b, d], m[:, a, d] + m[:, b, c]], 2), 2)
    return (s[:, :, 2] - s[:, :, 1]).mean(1) / np.maximum(m.max((1, 2)), TINY)


def antisymmetric(q):
    return np.sqrt(((q - q.transpose(0, 2, 1)) ** 2).sum((1, 2)) / np.maximum((q ** 2).sum((1, 2)), TINY)) / 2


def corner(q):
    return q[:, 0, -1] / np.maximum(np.sqrt((q ** 2).mean((1, 2))), TINY)


def ground(q):
    return np.linalg.eigvalsh(symmetric(q))[:, 0]


# ---- machines that learn: each starts from nothing in every window, so that it knows only the window

NODES = 6
_net = np.random.default_rng(23)
WIRES = _net.standard_normal((NODES, NODES))
WIRES *= .9 / np.abs(np.linalg.eigvals(WIRES)).max()                 # below one: the state forgets its beginning
INLETS = _net.uniform(-1, 1, NODES)


def reservoir(x):
    """States of a fixed random recurrent network that the sequence is fed into (the same network for every window)."""
    z, out = standard(x), np.zeros((*x.shape, NODES))
    state = np.zeros((len(x), NODES))
    for i in range(x.shape[1]):
        state = .5 * state + .5 * np.tanh(state @ WIRES.T + z[:, i, None] * INLETS)
        out[:, i] = state
    return out


def echo(x):
    """An echo state network that learns the next step in the first two thirds of the window: how well it tells the last third."""
    z, h = standard(x), reservoir(x)
    n = x.shape[1] * 2 // 3
    a, b = h[:, :n - 1], z[:, 1:n, None]
    w = np.linalg.solve(a.transpose(0, 2, 1) @ a + .01 * n * np.eye(NODES), a.transpose(0, 2, 1) @ b)
    said, was = (h[:, n - 1:-1] @ w)[:, :, 0], z[:, n:]
    return (standard(said) * standard(was)).mean(1)


def neuron(x, lags=4, rate=.2):
    """Errors of a neuron that learns the next step from the last four by gradient descent while the window goes by."""
    z = standard(x)
    w, out = np.zeros((len(x), lags)), np.zeros((len(x), x.shape[1] - lags))
    for i in range(lags, x.shape[1]):
        past = z[:, i - lags:i]
        out[:, i - lags] = e = z[:, i] - (w * past).sum(1)
        w += rate * e[:, None] * past / (1 + (past ** 2).sum(1, keepdims=True))
    return out


def attention(p):
    """Attention of the present states to the past ones: softmax of their products, each row sums to one."""
    z = standard(thin(p))
    a = z @ z.transpose(0, 2, 1) / math.sqrt(z.shape[2])
    a = np.exp(a - a.max(2, keepdims=True))
    return a / a.sum(2, keepdims=True)


def _agent(x, rate=.1):
    z = standard(x)
    w, q, gains = np.arange(len(x)), np.zeros((len(x), 2)), np.zeros((len(x), x.shape[1] - 1))
    for i in range(1, x.shape[1]):
        s = (z[:, i - 1] > 0).astype("i8")
        gains[:, i - 1] = np.tanh(4 * q[w, s]) * z[:, i]
        q[w, s] += rate * (z[:, i] - q[w, s])
    return gains, q[w, (z[:, -1] > 0).astype("i8")]


def agent(x):
    """Rewards of an agent that learns by its own trades whether to go with the last step or against it."""
    return _agent(x)[0]


def policy(x):
    """What that agent would do now: above zero it would buy."""
    return _agent(x)[1]


# ---- time series

def residual(x):
    """What an autoregression of order two leaves unexplained (Yule and Walker)."""
    z = standard(x)
    r1, r2 = (z[:, 1:] * z[:, :-1]).mean(1), (z[:, 2:] * z[:, :-2]).mean(1)
    d = np.maximum(1 - r1 ** 2, .05)
    a, b = r1 * (1 - r2) / d, (r2 - r1 ** 2) / d
    return z[:, 2:] - a[:, None] * z[:, 1:-1] - b[:, None] * z[:, :-2]


def calm(x):
    """Steps in units of the volatility that was known before each of them (exponential weights)."""
    z = standard(x)
    v, out = np.ones(len(x)), np.zeros_like(z)
    for i in range(x.shape[1]):
        out[:, i] = z[:, i] / np.sqrt(np.maximum(v, .05))
        v = .9 * v + .1 * z[:, i] ** 2
    return out


def arch(x):
    """Does a large step follow a large one? Mean correlation of the sizes at five lags."""
    z = standard(np.abs(standard(x)))
    return np.mean([(z[:, k:] * z[:, :-k]).mean(1) for k in range(1, 6)], 0)


class Part(NamedTuple):
    takes: str
    gives: str
    words: str
    run: object
    of: tuple = ()
    phrase: str = ""


PARTS = {
    "path": Part("S", "S", "путь", path), "size": Part("S", "S", "величина без знака", np.abs, (), "volatility|absolute value"),
    "heat": Part("S", "S", "сглаживание уравнением теплопроводности", heat, ("SPDE",), "heat (?:equation|flow|kernel)|parabolic"),
    "blocks": Part("S", "S", "укрупнение масштаба", blocks, ("CRITICAL",), "renormali[sz]ation|coarse[- ]grain|scaling limit"),
    "malliavin": Part("S", "S", "производная максимума по шагам", malliavin, ("MALLIAVIN",), "malliavin|skorokhod"),
    "regret": Part("S", "S", "потеря от опоздания с остановкой", regret, ("STOPPING",), "drawdown|running maximum|optimal stopping"),
    "delay": Part("S", "P", "вложение с запаздыванием", delay, (), "time[- ]delay|embedding"), "paths": Part("P", "P", "пути потоков", path),
    "action": Part("P", "S", "действие на фазовой плоскости", action, ("SYMPLECTIC",), "symplectic|phase space|action"),
    "energy": Part("P", "S", "энергия Гамильтона", hamiltonian, ("SYMPLECTIC",), "hamiltonian|energy"),
    "sheaf": Part("P", "S", "несогласие соседних участков", sheaf, ("SHEAF",), "sheaf|sheaves|cohomolog|gluing"),
    "field": Part("P", "S", "отклик на среднее поле", field_of_others, ("MEANFIELD",), "mean[- ]field|mckean"),
    "signs": Part("S", "D", "падение, покой, рост", signs, (), "symbolic|markov chain"), "fifths": Part("S", "D", "пять уровней", fifths, (), "quantile|rank"),
    "transitions": Part("D", "T", "вероятности переходов", transitions, (), "markov|transition"),
    "lempel": Part("D", "R", "сложность Лемпеля — Зива", lempel_ziv, ("COMPLEXITY",), "kolmogorov|lempel|compress|algorithmic"),
    "automaton": Part("D", "R", "что дальше по правилу клеточного автомата", automaton, ("COMPLEXITY",), "cellular automat|local rule"),
    "clusters": Part("D", "R", "размер скоплений (перколяция)", clusters, ("CRITICAL",), "percolation|cluster|phase transition|critical"),
    "hankel": Part("S", "Q", "связи во времени", hankel, (), "hankel|autocorrelation"), "correlations": Part("P", "Q", "связи потоков", correlations, (), "correlation|covariance"),
    "density": Part("P", "Q", "матрица плотности состояний", density, ("QUANTUM",), "density (?:matri|operator)|quantum"),
    "schrodinger": Part("S", "Q", "оператор Шрёдингера", schrodinger, ("SOLITON",), "schr[oö]dinger|inverse scattering|soliton"),
    "toda": Part("P", "Q", "матрица Лакса цепочки Тоды", toda, ("SOLITON",), "toda|lax pair|integrable"),
    "distances": Part("P", "M", "расстояния между состояниями", distances, ("METRIC",), "metric space|gromov|hausdorff"),
    "kernel": Part("P", "Q", "ядро сходства состояний", kernel, ("KERNEL",), "kernel|reproducing"),
    "holonomy": Part("P", "Q", "произведение поворотов по порядку", holonomy, ("LIE",), "lie group|holonomy|rotation|equivarian"),
    "payoffs": Part("P", "G", "матрица выигрышей двух потоков", payoffs, ("GAME",), "game|payoff|equilibri"),
    "unfolded": Part("P", "Q", "развёртка тензора", unfolded, ("TENSOR",), "tensor|entangle"),
    "commutator": Part("Q", "Q", "коммутатор", commutator, ("LIE",), "commutator|lie algebra|non[- ]?commutative"),
    "spectrum": Part("Q", "V", "спектр", spectrum, (), "spectr|eigenvalue|singular value"), "levels": Part("S", "V", "энергия по 2-адическим масштабам", levels, ("PADIC",), "p-adic|ultrametric"),
    "entropy": Part("V", "R", "энтропия", entropy, (), "entrop"), "leading": Part("V", "R", "доля главной составляющей", leading, (), "leading|largest"), "slope": Part("V", "R", "скорость убывания", slope, (), "decay|power[- ]law"),
    "last": Part("S", "R", "нынешнее значение", last), "late": Part("S", "R", "последняя четверть против остального", late), "skewness": Part("S", "R", "асимметрия", skewness, (), "skew|asymmetr"),
    "steepening": Part("S", "R", "крутизна фронтов", steepening, ("SPDE",), "burgers|shock|kpz"), "persistence": Part("S", "R", "похожесть на предыдущее", persistence, (), "autocorrelation|memory"),
    "strength": Part("S", "R", "сила", mean_size), "sobolev": Part("S", "R", "неравномерность (лог. Соболев)", sobolev, ("CONCENTRATION",), "sobolev|concentration"),
    "hoeffding": Part("S", "R", "итог к границе Хёфдинга", hoeffding, ("CONCENTRATION",), "hoeffding|concentration|deviation inequalit"),
    "causes": Part("P", "R", "второй поток — причина первого", causes, ("CAUSAL",), "causal|granger"), "together": Part("P", "R", "сила общего поля", mean_field, ("MEANFIELD",), "mean[- ]field|interacting particle"),
    "forecast": Part("P", "R", "прогноз по похожим состояниям", forecast, ("KERNEL",), "gaussian process|kernel regression|nonparametric"),
    "snell": Part("T", "R", "ценность права подождать", snell, ("STOPPING",), "optimal stopping|snell|free boundary"), "backward": Part("T", "R", "цена по обратному уравнению", backward, ("BSDE",), "backward stochastic|bsde"),
    "reservoir": Part("S", "P", "состояния случайной нейросети-резервуара", reservoir, ("RESERVOIR",), "reservoir|echo state|recurrent"),
    "echo": Part("S", "R", "предсказуемость для эхо-сети", echo, ("RESERVOIR",), "reservoir|echo state|readout"),
    "neuron": Part("S", "S", "ошибки нейрона, который учится на ходу", neuron, ("NETWORK",), "neural|gradient descent|perceptron|online learning"),
    "attention": Part("P", "Q", "внимание к прошлым состояниям", attention, ("NETWORK",), "attention|transformer|softmax"),
    "agent": Part("S", "S", "награды агента, который учится на своих сделках", agent, ("REINFORCE",), "reward|bandit|agent|regret"),
    "policy": Part("S", "R", "решение обучившегося агента", policy, ("REINFORCE",), "polic|q-learning|value function"),
    "residual": Part("S", "S", "остаток авторегрессии", residual, ("SERIES",), "autoregress|arma|residual|innovation"),
    "calm": Part("S", "S", "шаги в единицах ожидаемой волатильности", calm, ("SERIES",), "garch|heteroske|conditional variance"),
    "arch": Part("S", "R", "крупный шаг после крупного", arch, ("SERIES",), "garch|volatility cluster|arch effect"),
    "game": Part("G", "R", "цена игры", game, ("GAME",), "zero[- ]sum|nash|minimax"), "hyperbolic": Part("M", "R", "близость к дереву (Громов)", hyperbolic, ("METRIC",), "hyperbolic|gromov"),
    "antisymmetric": Part("Q", "R", "несимметричность", antisymmetric, (), "antisymmetr|irreversib"), "corner": Part("Q", "R", "связь первого с последним", corner), "ground": Part("Q", "R", "нижний уровень энергии", ground, (), "ground state|spectral gap|lowest eigenvalue")}
MATRICES = "QTGM"


def fits(gives, part):
    return part.takes == gives or part.takes == "Q" and gives in MATRICES


def source(name):
    """(kind, columns) of the beginning of a program."""
    if name in PAIRS:
        return "P", PAIRS[name]
    if name in hs.STREAMS:
        return "S", (hs.STREAMS.index(name),)
    raise ValueError(f"unknown source {name}")


def parse(text):
    """(columns, parts) of a program; anything but known parts that fit each other is refused."""
    first, *rest = text.split("|")
    kind, columns = source(first)
    if not 1 <= len(rest) <= 5 or any(p not in PARTS for p in rest):
        raise ValueError(f"not a program: {text[:80]}")
    for name in rest:
        if not fits(kind, PARTS[name]):
            raise ValueError(f"{name} does not take {kind}")
        kind = PARTS[name].gives
    if kind != "R":
        raise ValueError("a program ends with a number")
    return columns, [PARTS[p] for p in rest]


def run(text, windows):
    """The number of each window (windows, LENGTH, 9)."""
    columns, parts = parse(text)
    x = windows[:, :, columns[0]] if len(columns) == 1 else windows[:, :, list(columns)]
    if columns[0] in (hs.VOLUME, hs.SIZE, hs.BOOK, hs.DEPTH, hs.EATEN, hs.RANGE) and len(columns) == 1:
        x = x - x.mean(1, keepdims=True)                          # levels, not steps: without this their path is a straight line
    elif len(columns) > 1:
        x = x - np.where(np.isin(columns, (hs.MOVE, hs.DELTA, hs.OI)), 0, x.mean(1, keepdims=True))
    for p in parts:
        x = p.run(x)
        if p.gives in "SP" and x.shape[1] < 8:
            raise ValueError(f"nothing is left of the window: {text[:80]}")
    return np.where(np.isfinite(x), x, np.nan)


def words(text):
    first, *rest = text.split("|")
    from .hypothesis_language import STREAM_WORDS
    return " → ".join([PAIR_NAMES.get(first) or STREAM_WORDS[first], *(PARTS[p].words for p in rest)])


def fields_of(text):
    return tuple(dict.fromkeys(f for p in text.split("|")[1:] for f in PARTS[p].of))


def every(longest=4):
    """All programs with at most ``longest`` parts in which a field is recognised and no part follows itself."""
    out = []

    def grow(text, kind, n):
        for name, part in PARTS.items():
            if not fits(kind, part) or text[-1] == name:
                continue
            now = (*text, name)
            if part.gives == "R":
                if fields_of("|".join(now)):
                    out.append("|".join(now))
            elif n > 1:
                grow(now, part.gives, n - 1)
    for first in (*hs.STREAMS, *PAIRS):
        grow((first,), source(first)[0], longest)
    return out
