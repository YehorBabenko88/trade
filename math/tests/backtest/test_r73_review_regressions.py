import copy
import json
import os
from decimal import localcontext
import pytest
from math_backtest.contract import run_backtest, canonical_result_bytes
from math_backtest.__main__ import run_job
from math_backtest.market_store import load_market_history, MarketHistoryError
from .test_job_contract import request, history, histories, START


def test_result_is_independent_of_ambient_decimal_context():
    with localcontext() as ctx:
        ctx.prec=28
        expected=canonical_result_bytes(run_backtest(request(),histories()))
    with localcontext() as ctx:
        ctx.prec=3
        assert canonical_result_bytes(run_backtest(request(),histories()))==expected


def test_cli_result_hardlink_cannot_modify_request(tmp_path):
    source=tmp_path/'request.json'; output=tmp_path/'result.json'; hd=tmp_path/'history';hd.mkdir()
    source.write_text(json.dumps(request()))
    (hd/'BTCUSDT.json').write_text(json.dumps(history()))
    original=source.read_bytes()
    try:
        os.link(source,output)
    except PermissionError:
        pytest.skip("hardlinks unavailable in Windows sandbox")
    code=run_job(source,hd,output)
    assert source.read_bytes()==original
    assert code in (0,2)


def test_narrowed_history_validates_excluded_rows():
    doc=history();doc['candles_1m'][-1]['close']='NaN'
    result=run_backtest(request(end_ms=START+119*60000),{'BTCUSDT':doc})
    assert result['status']=='FAILED' and result['error']=='HISTORY_INVALID'


@pytest.mark.parametrize('changes',[{'volume':-1},{'low':999},{'close':0}, {'high':-1}])
def test_impossible_candles_are_refused(changes):
    doc=history();doc['candles_1m'][0].update(changes)
    with pytest.raises(MarketHistoryError):
        load_market_history(doc)


def test_false_sell_ratio_is_not_silently_zero():
    doc=history();doc['derivatives']=[{'open_time':START,'long_short_buy_ratio':1,'long_short_sell_ratio':False}]
    with pytest.raises(MarketHistoryError):
        load_market_history(doc)


def test_output_write_failure_preserves_previous_result(tmp_path, monkeypatch):
    from math_backtest.__main__ import _write_result
    target=tmp_path/'result.json';target.write_bytes(b'prior evidence')
    def fail(_):raise OSError('injected sync failure')
    monkeypatch.setattr(os,'fsync',fail)
    with pytest.raises(OSError):
        _write_result(target,b'new evidence')
    assert target.read_bytes()==b'prior evidence'


@pytest.mark.parametrize('field,value',[('open_interest',-1),('mark_price',0),('index_price',-1),
                                        ('long_short_sell_ratio',False),('long_short_buy_ratio',-1)])
def test_derivative_fields_are_validated_even_when_unused(field,value):
    doc=history();doc['derivatives']=[{'open_time':START,field:value}]
    with pytest.raises(MarketHistoryError):
        load_market_history(doc)
