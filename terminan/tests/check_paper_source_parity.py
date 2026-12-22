"""Pinned original Meta PaperEngine vs the Math-executed Terminan engine.

Run only with exact source checkouts, Math installed from upstream/math
(the original Meta engine imports Math; Terminan's engine uses the service):
  upstream/meta @ 9d0fb5c79a5da13b23f8daa066035b09f676a6fc
  upstream/math @ MATH_SHA (a Math candidate that ships math_service)
Terminan's PaperEngine sends every event to the real Math service (started
by tests/math_service_peer.py); fills must equal the original Meta engine.
Trade sizing/ruin accounting moved to Math with the engine and is no longer
in Terminan, so its historic parity is not checked here.
This is offline source parity, NOT live exchange qualification.
"""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import os
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
META_SHA = "9d0fb5c79a5da13b23f8daa066035b09f676a6fc"
MATH_SHA = os.environ.get("PARITY_MATH_SHA", "")
META_ROOT = ROOT / "upstream" / "meta"
# In the trade monorepo Math is the sibling math/ folder of the same commit
# (PARITY_MATH_ROOT=../math, PARITY_MATH_SHA = that commit).
MATH_ROOT = (ROOT / os.environ["PARITY_MATH_ROOT"]).resolve() if os.environ.get("PARITY_MATH_ROOT") else ROOT / "upstream" / "math"


def pinned_head(path, expected):
    value = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()
    if value != expected:
        raise RuntimeError("SOURCE_PIN_MISMATCH")
    return value


pinned_head(META_ROOT, META_SHA)
if len(MATH_SHA) != 40:
    raise RuntimeError("PARITY_MATH_SHA must name the exact Math commit")
pinned_head(MATH_ROOT, MATH_SHA)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(META_ROOT / "src"))

from meta_analyse.core import (  # noqa: E402
    PaperEngine as OriginalEngine, Trade as OriginalTrade, new_minute,
)
from terminan.paper import (  # noqa: E402
    ClosedMinute, ExecutionTrade, PaperEngine,
)
import math_service_peer  # noqa: E402

math_service_peer.ensure()

T = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
SYMBOL = "BTCUSDT"


def original_event(offset, value, symbol=SYMBOL):
    return OriginalTrade(symbol, T + timedelta(seconds=offset), D(value),
                         D("1"), "Buy")


def terminan_event(offset, value, symbol=SYMBOL):
    return ExecutionTrade(symbol, T + timedelta(seconds=offset), D(value))


def equivalent_state(first, second):
    # Math holds position prices; Terminan sees each open position's side.
    return {
        "positions": {k: v.side for k, v in first.positions.items()},
        "fills": [asdict(v) for v in first.fills],
    } == {
        "positions": {k: v.side for k, v in second.positions.items()},
        "fills": [asdict(v) for v in second.fills],
    }


class PinnedSourcePaperParity(unittest.TestCase):
    def make_pair(self, *, complete=True):
        original, new = OriginalEngine(), PaperEngine()
        original.enabled = new.enabled = True
        candle = new_minute(original_event(0, "100"), D("1"),
                            complete=complete)
        original.on_closed_minute(SYMBOL, candle)
        new.on_closed_minute(
            SYMBOL, ClosedMinute(candle.start, candle.poc, candle.complete))
        self.assertTrue(equivalent_state(original, new))
        return original, new

    def assert_next(self, original, new, seconds, price):
        old_fill = original.on_trade(original_event(seconds, price))
        new_fill = new.on_trade(terminan_event(seconds, price))
        self.assertEqual(
            asdict(old_fill) if old_fill else None,
            asdict(new_fill) if new_fill else None,
        )
        self.assertTrue(equivalent_state(original, new))

    def test_same_short_target_and_fees(self):
        old, new = self.make_pair()
        self.assert_next(old, new, 61, "102")
        self.assert_next(old, new, 62, "100")

    def test_same_long_stop_gap_and_fees(self):
        old, new = self.make_pair()
        self.assert_next(old, new, 60, "98")
        self.assert_next(old, new, 62, "95")

    def test_same_no_next_minute_entry(self):
        old, new = self.make_pair()
        self.assert_next(old, new, 121, "103")
        self.assertEqual(new.positions, {})

    def test_same_unclosed_minute_refusal(self):
        old, new = self.make_pair(complete=False)
        self.assert_next(old, new, 61, "103")
        self.assertEqual(new.positions, {})

    def test_math_service_executes_every_fill(self):
        old, new = self.make_pair()
        self.assertTrue(new.math_session_open)
        self.assert_next(old, new, 61, "102")
        self.assert_next(old, new, 62, "100")
        self.assertEqual(len(new.fills), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
