"""Links between Math's Python implementations and the Lean 4 proofs in ``lean/``.

* :mod:`math_formal.causality` mirrors ``TradeLean.Causality.isCausal`` exactly;
* :mod:`math_formal.lean_check` checks research-agent lemmas with Lean when it is
  installed and never reports PROVED without it.
"""
