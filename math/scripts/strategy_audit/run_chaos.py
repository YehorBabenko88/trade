"""Chance, uncertainty and chaos (``chaos``, ``chaos_methods``) through the same runs, checks and journal as ``run_known`` (``chaos_trading 1.0``).

    python -m strategy_audit.run_chaos assess <directory> [FRAME ...]
    python -m strategy_audit.run_chaos patterns|report|publish <directory>
"""
import sys

from . import run_known as rk

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish"):
        raise SystemExit(__doc__)
    {"assess": rk.assess, "patterns": rk.patterns, "report": rk.report, "publish": rk.publish}[sys.argv[1]](*sys.argv[2:], suite=rk.CHAOS)
