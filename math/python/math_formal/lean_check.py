"""Check a lemma proposed by a research agent with Lean 4.

``check_lemma(name, source)`` writes the proposal as a Lean file next to the
``TradeLean`` library (``lean/``), compiles it with ``lake env lean`` under a timeout
and runs the axiom check ``#assert_trade_axioms`` on it. The result status is:

* ``PROVED``      - Lean accepted the file, no ``sorry``, and every declaration uses
  only ``propext``, ``Classical.choice`` and ``Quot.sound``;
* ``FAILED``      - Lean rejected it, the axiom check failed, it timed out, or the
  source uses a forbidden construct (``sorry``, ``axiom``, ``native_decide``,
  metaprogramming, ...);
* ``UNAVAILABLE`` - Lean (``lake``) is not installed. Never ``PROVED`` without Lean.

With ``accept=True`` a PROVED lemma is copied to ``lean/TradeLean/Proposed/<Name>.lean``
and imported from ``lean/TradeLean/Proposed.lean`` so that ``lake build`` and the CI
axiom check keep re-checking it.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PROVED, FAILED, UNAVAILABLE = "PROVED", "FAILED", "UNAVAILABLE"
SENTINEL = "AXIOMS_OK"
NAME = re.compile(r"[A-Z][A-Za-z0-9_]{0,63}\Z")
# Constructs that bypass the kernel, add axioms or run code at elaboration time.
FORBIDDEN = re.compile(
    r"\b(sorry|admit|axiom|native_decide|implemented_by|extern|unsafe|opaque|elab|macro|"
    r"macro_rules|syntax|initialize|builtin_initialize|run_cmd|run_tac|run_elab)\b|"
    r"#eval|#exit|set_option\s+debug|Lean\.Elab|Lean\.Meta|ofReduceBool")
DEFAULT_TIMEOUT = 300


def lean_root():
    """``lean/`` of this repository (``math/python/math_formal`` -> repo root)."""
    env = os.environ.get("TRADE_LEAN_ROOT")
    return Path(env) if env else Path(__file__).resolve().parents[3] / "lean"


def find_lake():
    """Path of ``lake`` (``TRADE_LEAN_BIN`` dir, PATH, then ``~/.elan/bin``) or None."""
    candidates = []
    if os.environ.get("TRADE_LEAN_BIN"):
        candidates.append(Path(os.environ["TRADE_LEAN_BIN"]) / "lake")
    found = shutil.which("lake")
    if found:
        candidates.append(Path(found))
    candidates.append(Path.home() / ".elan" / "bin" / "lake")
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def _strip_comments(source):
    source = re.sub(r"/-.*?-/", " ", source, flags=re.S)
    return re.sub(r"--[^\n]*", " ", source)


def compose(name, source):
    """The checked file: the proposal's imports, then ``TradeLean.AxiomCheck``, the
    body, and the axiom check of everything the file declares."""
    lines = source.strip("\n").splitlines()
    imports = []
    while lines and (lines[0].startswith("import ") or not lines[0].strip()):
        line = lines.pop(0)
        if line.strip():
            imports.append(line.strip())
    if "import TradeLean.AxiomCheck" not in imports:
        imports.append("import TradeLean.AxiomCheck")
    body = "\n".join(lines)
    return ("\n".join(imports) + f"\n/-! Proposed lemma `{name}` (research agent). -/\n\n"
            + body + "\n\n#assert_trade_axioms\n")


def _result(status, name, reason, output="", path=None):
    return {"status": status, "name": name, "reason": reason, "output": output[-4000:],
            "path": str(path) if path else None}


def check_lemma(name, source, *, timeout=DEFAULT_TIMEOUT, accept=False, lake=None, root=None):
    """Check one proposed lemma. Returns ``{"status", "name", "reason", "output", "path"}``."""
    if not isinstance(name, str) or not NAME.match(name):
        return _result(FAILED, name, "INVALID_NAME")
    if not isinstance(source, str) or not source.strip() or len(source) > 200_000:
        return _result(FAILED, name, "INVALID_SOURCE")
    hit = FORBIDDEN.search(_strip_comments(source))
    if hit:
        return _result(FAILED, name, f"FORBIDDEN_CONSTRUCT:{hit.group(0).strip()}")
    root = Path(root) if root else lean_root()
    lake = lake if lake is not None else find_lake()
    if not lake or not (root / "lakefile.toml").is_file():
        return _result(UNAVAILABLE, name, "LEAN_NOT_INSTALLED" if not lake else "LEAN_PROJECT_MISSING")
    text = compose(name, source)
    try:
        build = subprocess.run([lake, "build"], cwd=root, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _result(UNAVAILABLE, name, f"LAKE_BUILD_UNAVAILABLE:{type(exc).__name__}")
    if build.returncode != 0:
        return _result(UNAVAILABLE, name, "LIBRARY_BUILD_FAILED", build.stdout + build.stderr)
    with tempfile.TemporaryDirectory(prefix="proposed-") as tmp:
        path = Path(tmp) / f"{name}.lean"
        path.write_text(text, encoding="utf-8")
        try:
            run = subprocess.run([lake, "env", "lean", str(path)], cwd=root, capture_output=True,
                                 text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return _result(FAILED, name, "TIMEOUT")
        except OSError as exc:
            return _result(UNAVAILABLE, name, f"LEAN_NOT_RUNNABLE:{type(exc).__name__}")
        output = run.stdout + run.stderr
        if run.returncode != 0:
            errors = [l for l in output.splitlines() if "error" in l]
            only_axioms = errors and all("AXIOMS_FORBIDDEN" in l for l in errors)
            reason = "AXIOMS_FORBIDDEN" if only_axioms else "LEAN_REJECTED"
            return _result(FAILED, name, reason, output)
        if "declaration uses 'sorry'" in output or SENTINEL not in output:
            return _result(FAILED, name, "AXIOM_CHECK_MISSING", output)
    target = None
    if accept:
        target = root / "TradeLean" / "Proposed" / f"{name}.lean"
        target.write_text(text, encoding="utf-8")
        index = root / "TradeLean" / "Proposed.lean"
        line = f"import TradeLean.Proposed.{name}"
        current = index.read_text(encoding="utf-8") if index.exists() else ""
        if line not in current.splitlines():
            imports = [l for l in current.splitlines() if l.startswith("import ")]
            rest = [l for l in current.splitlines() if not l.startswith("import ")]
            index.write_text("\n".join([*imports, line, *rest]) + "\n", encoding="utf-8")
    return _result(PROVED, name, "OK", output, target)
