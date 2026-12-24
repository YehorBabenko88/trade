"""Typed, versioned research methods for causal market research (Math).

Pure Python, bounded inputs, no trading authority. See docs/MATH-METHODS.md.

Public API:
  default_registry() -> Registry       built-in methods, qualified on first use
  Registry.register(spec)              qualification gate, then registration
  Registry.plan / evaluate / enumerate_chains / describe
  MethodSpec, Port, Output, Param      declarations (spec.py)
  build_sources(...)                   typed inputs from a market-history document (inputs.py)
  incremental_contribution(...)        ablation of chain links on the same folds (contribution.py)
"""
from .qualification import NotAvailable, Qualification, QualificationError, qualify
from .registry import Registry, default_registry
from .spec import MethodSpec, Output, Param, Port, port

__all__ = ["MethodSpec", "NotAvailable", "Output", "Param", "Port", "Qualification", "QualificationError",
           "Registry", "default_registry", "port", "qualify"]
