"""Housekeeping does what is due, one step after another; the words of the footprint know only hours that are over."""
import subprocess

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import footprint_words as W, hypothesis_language as hl, upkeep  # noqa: E402

HOUR = 3_600_000


def test_steps_are_done_when_due_and_a_failure_waits(tmp_path):
    called, told = [], []

    def call(command, **_):
        called.append(command[2].split(".")[1])
        if called[-1] == "books":
            raise subprocess.CalledProcessError(1, command)
    go = lambda at: upkeep.run(tmp_path, now=lambda: at, call=call, tell=lambda *a: told.append(a[1]))                # noqa: E731
    assert go(1e9) == ["history", "channels", "learning", "news", "economy", "observer", "traders", "copying", "sources", "conductor", "winners"]
    assert called == ["data", "footprint_bars", "run_channel_sweep", "run_learning", "books", "gdelt", "gdelt", "economy", "observer", "traders", "run_traders"] \
        + ["run_news"] * 5 + ["run_economy"] * 4 + ["journal_export", "winners_losers"] + ["conductor"] * 4 + ["winners_losers"] * 3
    assert told == ["обслуживание: book"]
    called.clear()
    assert go(1e9 + 3600) == [] and called == []
    assert go(1e9 + 5 * 3600) == [] and called == ["books"]                       # only what failed
    called.clear()
    assert go(1e9 + 90_000) == ["learning", "news", "economy", "observer", "traders"]


def bars(n, seed=1):
    """Hours with ten levels each."""
    rng = np.random.default_rng(seed)
    buys, sells = rng.gamma(1., 5, n * 10), rng.gamma(1., 5, n * 10)
    t = np.arange(n) * HOUR
    first = 1000 + rng.integers(0, 50, n)
    rows = np.column_stack([t, t + HOUR, first, first + 9, first, first, np.zeros(n), np.zeros(n), np.zeros(n), first, np.ones(n)]).astype("f8")
    return {"rows": rows, "ends": np.arange(1, n + 1) * 10, "buys": buys.astype("f4"), "sells": sells.astype("f4")}


def test_the_words_of_a_bar():
    z = bars(60)
    z["buys"][-10:], z["sells"][-10:] = [0, 0, 0, 0, 0, 1, 0, 0, 9, 4], [6, 2, 1, 1, 1, 1, 1, 1, 1, 0]
    x = {k: v[-1] for k, v in W.hours(z)[1].items()}
    assert np.isclose(x["poc"], 8 / 9 - .5) and np.isclose(x["edges"], (8 - (9 + 4 - 1)) / 29) and x["finish"] == 0
    assert np.isclose(x["stacks"], (2 - 6) / 10) and np.isclose(x["dense"], np.log(10 / 29 * 10))


def test_no_word_knows_an_hour_that_is_not_over():
    z, moments = bars(2000), np.arange(1700, 1990) * HOUR + 1_800_000
    a = W.words(z, moments)
    later = {k: v.copy() for k, v in z.items()}
    cut = 1800
    later["buys"][cut * 10:] *= 7
    b = W.words(later, moments)
    early = moments < (cut + 1) * HOUR
    assert set(a) == {f"LADDER.{n}_{p}@{w}" for n in W.NAMES for p in ("late", "whole") for w in W.SCALES}
    assert all(np.array_equal(a[w][early], b[w][early], equal_nan=True) for w in a) and any((a[w][~early] != b[w][~early]).any() for w in a)
    assert all(np.isfinite(v).all() for v in a.values()) and all(hl.words(w) for w in a)


def test_a_hint_enters_a_sentence_and_no_hint_changes_nothing():
    lang, rng = hl.Language({f"{f}@{w}": np.zeros(3, "f4") for f in ("ROUGH.price_delta", "TAILS.skewness") for w in (5, 60, 240)}, (5, 60, 240)), np.random.default_rng(1)
    assert hl.hinted(rng, lang) is None
    lang.hints = {"ROUGH.price_delta@60": .2, "TABLE.gone": .9}
    assert all("ROUGH.price_delta@60" in hl.leaves(hl.hinted(rng, lang)) for _ in range(20))
