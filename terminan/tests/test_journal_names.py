"""Grid answers only for the strategies it knows: a name that Terminan offers and Grid does not would be an error on the page."""
import re
from pathlib import Path

from terminan import data

GRID = Path(__file__).resolve().parents[2] / "grid" / "grid" / "strategy_journal.py"


def test_grid_knows_every_strategy_that_terminan_offers():
    known = set(re.findall(r'\("(\w+)", "\d+\.\d+"\)', GRID.read_text(encoding="utf-8")))
    assert set(data.JOURNAL_STRATEGIES) - known == set()
