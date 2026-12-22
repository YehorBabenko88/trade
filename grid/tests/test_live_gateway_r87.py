import asyncio
import json
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from market_data.live_feed import LiveHub
from market_data.live_gateway import live_listener


def test_actual_local_gateway_auth_and_relay():
    async def scenario():
        hub=LiveHub()
        symbol='BTCUSDT'
        token='a'*64
        async with live_listener(hub,symbol,token,0) as listener:
            port=listener.sockets[0].getsockname()[1]
            base=f'ws://127.0.0.1:{port}/market/v1/live?symbols='
            async with connect(base+symbol,proxy=None) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await asyncio.wait_for(ws.recv(),2)
                assert exc.value.rcvd.code==4401
            assert not hub.subscribers
            headers={'x-grid-token':token}
            async with connect(base+'ETHUSDT',additional_headers=headers,proxy=None) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await asyncio.wait_for(ws.recv(),2)
                assert exc.value.rcvd.code==4400
            assert not hub.subscribers
            async with connect(base+symbol,additional_headers=headers,proxy=None) as a:
                async def get(ws):return json.loads(await asyncio.wait_for(ws.recv(),2))
                assert (await get(a))['reason']=='collector_unavailable'
                assert (await get(a))['reason']=='collector_unavailable'
                assert hub.activate(symbol,1)
                assert (await get(a))['type']=='ready'
                async with connect(base+symbol,additional_headers=headers,proxy=None) as b:
                    assert (await get(b))['type']=='ready'
                    event={'type':'trade','symbol':symbol,'id':'demo'}
                    assert hub.publish(symbol,1,event)
                    assert await get(a)==await get(b)==event
            # Listener shutdown joins the handlers; no retained subscriptions.
        assert not hub.subscribers
        assert not hub.tasks
    asyncio.run(scenario())
