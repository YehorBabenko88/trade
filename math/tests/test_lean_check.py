"""math_formal.lean_check: never PROVED without Lean; real checks when Lean is installed."""
import os
import shutil
from pathlib import Path

import pytest

from math_formal import lean_check

GOOD = """import TradeLean.Transforms
open TradeLean.Transforms

theorem proposed_two_step_return (x : Nat → Int) (a : Nat) :
    sumL (diffs x a 2) = x (a + 2) - x a := sum_diffs x a 2
"""
WRONG = """theorem proposed_false : (2 : Int) + 2 = 5 := by decide
"""
SORRY = """theorem proposed_gap : ∀ n : Nat, n + 0 = n := by sorry
"""


def test_unavailable_without_lean(monkeypatch):
    monkeypatch.setattr(lean_check, "find_lake", lambda: None)
    out = lean_check.check_lemma("TwoStep", GOOD)
    assert out["status"] == lean_check.UNAVAILABLE
    assert out["reason"] == "LEAN_NOT_INSTALLED"


def test_unavailable_when_lake_is_missing_on_disk(tmp_path):
    out = lean_check.check_lemma("TwoStep", GOOD, lake=str(tmp_path / "no-lake"))
    assert out["status"] == lean_check.UNAVAILABLE


@pytest.mark.parametrize("source,reason", [
    (SORRY, "FORBIDDEN_CONSTRUCT:sorry"),
    ("axiom cheat : False\ntheorem t : False := cheat\n", "FORBIDDEN_CONSTRUCT:axiom"),
    ("theorem t : 2 + 2 = 4 := by native_decide\n", "FORBIDDEN_CONSTRUCT:native_decide"),
    ("#exit\n", "FORBIDDEN_CONSTRUCT:#exit"),
])
def test_forbidden_constructs_fail_without_running_lean(monkeypatch, source, reason):
    monkeypatch.setattr(lean_check, "find_lake", lambda: None)
    out = lean_check.check_lemma("Bad", source)
    assert out["status"] == lean_check.FAILED and out["reason"] == reason


def test_invalid_name():
    assert lean_check.check_lemma("../x", GOOD)["status"] == lean_check.FAILED


def test_composed_file_runs_the_axiom_check():
    text = lean_check.compose("TwoStep", GOOD)
    assert text.startswith("import TradeLean.Transforms\nimport TradeLean.AxiomCheck\n")
    assert text.rstrip().endswith("#assert_trade_axioms")


LAKE = lean_check.find_lake()
needs_lean = pytest.mark.skipif(LAKE is None or not (lean_check.lean_root() / "lakefile.toml").is_file(),
                                reason="Lean (lake) not installed")


@needs_lean
def test_proved_with_lean():
    out = lean_check.check_lemma("TwoStep", GOOD, timeout=900)
    assert out["status"] == lean_check.PROVED, out
    assert out["path"] is None


@needs_lean
def test_false_statement_fails_with_lean():
    out = lean_check.check_lemma("FalseClaim", WRONG, timeout=900)
    assert out["status"] == lean_check.FAILED and out["reason"] == "LEAN_REJECTED"


@needs_lean
def test_accept_records_the_lemma(tmp_path):
    root = lean_check.lean_root()
    copy = tmp_path / "lean"
    shutil.copytree(root, copy, ignore=shutil.ignore_patterns("vectors"), symlinks=True)
    out = lean_check.check_lemma("TwoStep", GOOD, timeout=900, accept=True, root=copy)
    assert out["status"] == lean_check.PROVED, out
    assert (copy / "TradeLean" / "Proposed" / "TwoStep.lean").is_file()
    assert "import TradeLean.Proposed.TwoStep" in (copy / "TradeLean" / "Proposed.lean").read_text()
