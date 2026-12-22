"""Math I exact-source regression vectors; installed successor execution pending."""
import math
import pytest
from math_backtest.research.timescale_memory import MultiTimescaleMemory

@pytest.mark.parametrize("bad",[float("nan"),float("inf"),float("-inf")])
def test_i_cp08_nonfinite_consolidation(bad):
    m=MultiTimescaleMemory()
    for _ in range(16):
        try:
            m.add("c",bad,"R")
        except ValueError:
            return
    try:
        result=m.consolidation_candidate("c","R")
    except ValueError:
        return
    assert result is None

@pytest.mark.parametrize("good",[0.,1e308,-1e308])
def test_i_cp08_finite_control(good):
    m=MultiTimescaleMemory()
    for _ in range(16):m.add("c",good,"R")
    assert math.isfinite(m.reactive_modifier("c","R"))
    assert m.consolidation_candidate("c","R")==good
