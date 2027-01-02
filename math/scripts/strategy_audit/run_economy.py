"""The economy (``economy``, ``economy_methods``) through the same runs, checks and journal as ``run_known`` (``economy_trading 1.0``).

    python -m strategy_audit.run_economy assess <directory> [FRAME ...]
    python -m strategy_audit.run_economy patterns|report|publish <directory>
"""
import sys

from . import economy_methods as em, run_known as rk

if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("assess", "patterns", "report", "publish"):
        raise SystemExit(__doc__)
    if sys.argv[1] in ("assess", "patterns") and em.use(sys.argv[2]) is None:
        raise SystemExit("economy.npz is missing or incomplete")
    {"assess": rk.assess, "patterns": rk.patterns, "report": rk.report, "publish": rk.publish}[sys.argv[1]](*sys.argv[2:], suite=rk.ECONOMY)
