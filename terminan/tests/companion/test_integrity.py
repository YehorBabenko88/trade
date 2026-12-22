from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
import pytest
from terminan.companion.core import Candle
from terminan.companion.history import validate_fixed_interval, yearly_from_daily

T = datetime(2026, 1, 1, tzinfo=timezone.utc)

def test_coverage_reports_missing_bar():
    candles = [Candle(T,D(2),D(1),D(1),D(2))]
    c = validate_fixed_interval(candles,T,T+timedelta(hours=2),timedelta(hours=1))
    assert not c.complete and c.expected == 2 and c.received == 1
    assert c.missing_starts == (T+timedelta(hours=1),)

def test_yearly_rejects_incomplete_history():
    assert yearly_from_daily([Candle(T,D(2),D(1),D(1),D(2))],
                             datetime(2027,1,1,tzinfo=timezone.utc)) == []
