"""Research-only geometry of market series (Takens embedding, implicit
algebraic fits, SSA rank, price shapes, Rips persistence).

Pure Python on the standard library; bounded inputs; causal windows.
Results are diagnostics: no execution, trading, readiness or acceptance use.
"""
from .analysis import (DEFAULTS, LABELS, REQUEST_SCHEMA, RESULT_SCHEMA, analyze, analyze_window,
                       params_of, prepare, window_input)
from .errors import GeometryError

__all__ = ["DEFAULTS", "LABELS", "REQUEST_SCHEMA", "RESULT_SCHEMA", "GeometryError", "analyze",
           "analyze_window", "params_of", "prepare", "window_input"]
