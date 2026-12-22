import pytest
from grid.live_feed import LiveHub
S='BTCUSDT'
@pytest.mark.parametrize('bad',[True,1.0])
@pytest.mark.parametrize('operation',['publish','invalidate'])
def test_epoch_requires_strict_integer(bad,operation):
    h=LiveHub(); assert h.activate(S,1)
    if operation=='publish':
        args=(S,bad,{'symbol':S,'type':'trade','id':'bad'})
    else:
        args=(S,bad)
    try:
        result=getattr(h,operation)(*args)
    except ValueError:
        return
    assert result is False, f'NONINTEGER_EPOCH_ACCEPTED {operation} {type(bad).__name__}'
