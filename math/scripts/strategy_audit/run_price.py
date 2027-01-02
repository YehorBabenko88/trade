"""Price action (``price_action``) through the same runs, checks and journal as ``run_known`` (``price_action 1.0``).

    python -m strategy_audit.run_price assess <directory> [FRAME ...]
    python -m strategy_audit.run_price patterns|report|publish <directory>

Entries, stops, targets, the choice by the past, the sealed 2026 and the second reading of every trade are those described in
``run_known``; the looks of all three suites are counted together. What a context adds, and the neighbours of the best, are
asked in ``price_check``.
"""
import sys

from . import run_known as rk

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish"):
        raise SystemExit(__doc__)
    {"assess": rk.assess, "patterns": rk.patterns, "report": rk.report, "publish": rk.publish}[sys.argv[1]](*sys.argv[2:], suite=rk.PRICE)
