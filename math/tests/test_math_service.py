"""math_service over real loopback HTTP: auth, limits, codec and parity with direct calls."""
import http.client
import json
import threading
import unittest
from decimal import Decimal as D

import math_service
import market_compute_api
import market_profile_math

TOKEN = "t" * 40


class _Server:
    def __enter__(self):
        self.server = math_service.make_server(TOKEN, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, method, path, body=None, token=TOKEN, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json", **(headers or {})}
        if token is not None:
            h["x-math-token"] = token
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        conn.request(method, path, body=data, headers=h)
        response = conn.getresponse()
        payload = json.loads(response.read() or b"null")
        conn.close()
        return response.status, payload


def kernel(name, *args, **kwargs):
    return {"schema": math_service.KERNEL_CALL, "kernel": name,
            "args": [math_service.encode(a) for a in args],
            "kwargs": {k: math_service.encode(v) for k, v in kwargs.items()}}


class CodecTests(unittest.TestCase):
    def test_composition_route_is_authenticated_and_bounded(self):
        history={'schema':'math.backtest.market-history.v1','symbol':'BTCUSDT','start_ms':0,'end_ms':0,
                 'candles_1m':[],'trade_aggregates_1m':[],'derivatives':[]}
        request={'schema':'math.series.composition.v1','histories':[history]}
        with _Server() as server:
            self.assertEqual(server.request('POST','/math/v1/research/compose',request,token=None)[0],401)
            status,result=server.request('POST','/math/v1/research/compose',request)
            self.assertEqual(status,200)
            self.assertEqual(result['schema'],'math.series.composition.result.v1')
            self.assertFalse(result['qualified'])
            self.assertTrue(all(r['status']=='INSUFFICIENT_DATA' for r in result['runs']))

    def test_strategy_readiness_over_http(self):
        history={'schema':'math.backtest.market-history.v1','symbol':'BTCUSDT','start_ms':0,'end_ms':0,
                 'candles_1m':[],'trade_aggregates_1m':[],'derivatives':[]}
        with _Server() as server:
            code,report=server.request('POST','/math/v1/data/readiness',{'schema':'math.data.readiness.v1','history':history})
            self.assertEqual(code,200)
            self.assertFalse(report['execution_authority'])
            self.assertTrue(report['strategies'])
            self.assertTrue(all(not s['ready'] for s in report['strategies']))
            history['candles_1m']=[{'open_time':0,'open':'100','high':'101','low':'99','close':'100','volume':'1'}]
            code,report=server.request('POST','/math/v1/data/readiness',{'schema':'math.data.readiness.v1','history':history})
            self.assertEqual(code,200)
            self.assertTrue(all(s['ready'] for s in report['strategies']))
            # diagnostics: expected/count/missing per requirement row
            history.update(end_ms=180000, candles_1m=[
                {'open_time':t,'open':'100','high':'101','low':'99','close':'100','volume':'1'} for t in (0, 120000)])
            code,report=server.request('POST','/math/v1/data/readiness',{'schema':'math.data.readiness.v1','history':history})
            self.assertEqual(code,200)
            self.assertTrue(all(not s['ready'] for s in report['strategies']))
            rows=[r for s in report['strategies'] for r in s['requirements'] if r['dataset']=='candles']
            self.assertTrue(rows)
            for row in rows:
                self.assertEqual((row['expected'],row['count'],row['missing'],row['missing_count']),
                                 (4,2,[60000,180000],2))

    def test_round_trip_keeps_decimal_tuple_and_map_keys(self):
        value = {D("100.10"): (D("1"), 2, "buy", None, [True, 1.5]), 60: {"x": D("-0")}}
        again = math_service.decode(json.loads(json.dumps(math_service.encode(value))))
        self.assertEqual(again, value)
        self.assertEqual(str(next(iter(again))), "100.10")
        self.assertIsInstance(again[D("100.10")], tuple)

    def test_refuses_unknown_tags_nonfinite_and_depth(self):
        for bad in ({"$x": 1}, {"$d": 1}, {"$m": [[1]]}, {"$m": [[1, 2], [1, 3]]}, {"a": 1, "b": 2}):
            with self.assertRaises(ValueError):
                math_service.decode(bad)
        with self.assertRaises(ValueError):
            math_service.encode(float("nan"))
        deep = []
        for _ in range(40):
            deep = [deep]
        with self.assertRaises(ValueError):
            math_service.decode(deep)
        with self.assertRaises(ValueError):
            math_service.encode(object())


class ServiceTests(unittest.TestCase):
    def test_health_is_public_and_declares_no_authority(self):
        with _Server() as s:
            status, body = s.request("GET", "/math/v1/health", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["api"], "math.service.v1")
        self.assertFalse(body["execution_authority"])
        self.assertFalse(body["trading_authorized"])
        self.assertIn("volume_profile_poc", body["kernels"])

    def test_token_required_and_compared_exactly(self):
        call = kernel("price_bucket", D("100.37"), D("0.1"))
        with _Server() as s:
            for token in (None, "", TOKEN + "x", TOKEN[:-1]):
                self.assertEqual(s.request("POST", "/math/v1/kernel", call, token=token)[0], 401)
            self.assertEqual(s.request("POST", "/math/v1/kernel", call)[0], 200)

    def test_kernel_results_equal_direct_calls(self):
        trades = [(1000, D("100"), D("2"), "buy"), (2000, D("101"), D("1"), "sell"),
                  (2500, D("100.5"), D("3"), "buy")]
        cases = [
            ("price_bucket", (D("100.37"), D("0.1")), {}),
            ("volume_profile_poc", ({D("100"): D("5"), D("101"): D("5"), D("99"): D("1")},), {"close": D("101")}),
            ("executed_volume_delta", (D("3"), D("1.5")), {}),
            ("wall_notional", (D("100"), D("2.5")), {}),
            ("untouched_decimal_levels", ([(0, D("10"), D("9")), (60000, D("11"), D("9.5")),
                                           (120000, D("10.5"), D("9.7"))],), {}),
            ("flow_window_metrics", ([(t, q, side) for t, _, q, side in trades], 3000, 60), {}),
            ("orderflow_volume_metrics", ([(p, q, side) for _, p, q, side in trades], D("0")), {}),
            ("untouched_timeframe_levels", ([{"t": 0, "h": 10.0, "l": 9.0},
                                             {"t": 3600000, "h": 11.0, "l": 9.5}], "1h", 10_000_000), {}),
            ("aggregate_orderflow_stream", (trades,), {"mode": "time", "interval_ms": 1000}),
        ]
        with _Server() as s:
            for name, args, kwargs in cases:
                status, body = s.request("POST", "/math/v1/kernel", kernel(name, *args, **kwargs))
                self.assertEqual(status, 200, (name, body))
                direct = math_service.KERNELS[name](*args, **kwargs)
                if not isinstance(direct, (list, tuple, dict, D, int, str, type(None))):
                    direct = tuple(direct)
                remote = math_service.decode(body["value"])
                self.assertEqual(remote, direct if not isinstance(direct, list) or isinstance(remote, list)
                                 else tuple(direct), name)
                self.assertFalse(body["execution_authority"])

    def test_compute_batch_route_matches_library(self):
        request = {"schema": "math.market.compute.v1", "execution_authority": False,
                   "source": {"snapshot_sha256": "a" * 64, "as_of_ms": 1,
                              "units": {"price": "quote/base", "volume": "base"}},
                   "operations": [{"operation": "volume_profile_poc",
                                   "input": {"profile": [{"price": "100", "volume": "3"},
                                                         {"price": "101", "volume": "1"}],
                                             "close": None}}]}
        with _Server() as s:
            status, body = s.request("POST", "/math/v1/compute", request)
        self.assertEqual(status, 200)
        self.assertEqual(body, market_compute_api.compute_batch(request))

    def test_paper_replay_route_runs_math_engine(self):
        start = 1_800_000_000_000 - 1_800_000_000_000 % 60000
        request = {"schema": "terminan.paper.replay.v2", "run_id": "svc-001",
                   "source": {"snapshot_sha256": "b" * 64, "as_of_ms": start + 62000,
                              "units": {"price": "quote/base", "volume": "base"}},
                   "parameters": {},
                   "events": [
                       {"kind": "closed_minute", "event_ms": start + 60000, "symbol": "BTCUSDT",
                        "profile": [{"price": "100", "volume": "1"}], "close": "100"},
                       {"kind": "trade", "event_ms": start + 61000, "symbol": "BTCUSDT", "price": "102"},
                       {"kind": "trade", "event_ms": start + 62000, "symbol": "BTCUSDT", "price": "100"}]}
        with _Server() as s:
            status, body = s.request("POST", "/math/v1/paper/replay", request)
        self.assertEqual(status, 200, body)
        self.assertFalse(body["trading_authorized"])
        self.assertFalse(body["execution_authority"])
        self.assertEqual([f["reason"] for f in body["fills"]], ["target"])

    def test_live_paper_session_matches_local_math_engine(self):
        from datetime import datetime, timezone
        from math_paper.paper import ClosedMinute, ExecutionTrade, PaperEngine
        start = 1_800_000_000_000 - 1_800_000_000_000 % 60000
        events = [{"kind": "closed_minute", "symbol": "BTCUSDT", "start_ms": start, "poc": "100", "complete": True},
                  {"kind": "trade", "symbol": "BTCUSDT", "time_ms": start + 61000, "price": "102"},
                  {"kind": "trade", "symbol": "BTCUSDT", "time_ms": start + 62000, "price": "100"}]
        local = PaperEngine()
        local.enabled = True
        at = lambda ms: datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        local.on_closed_minute("BTCUSDT", ClosedMinute(at(start), D("100"), True))
        expected = [f for f in (local.on_trade(ExecutionTrade("BTCUSDT", at(e["time_ms"]), D(e["price"])))
                                for e in events[1:]) if f is not None]
        session = {"schema": math_service.SESSION_SCHEMA}
        with _Server() as s:
            status, created = s.request("POST", "/math/v1/paper/session",
                                        {**session, "action": "create", "parameters": {}})
            self.assertEqual(status, 200)
            sid = created["session_id"]
            fills, sides = [], []
            for event in events:  # one event per call, as the companion sends them
                status, body = s.request("POST", "/math/v1/paper/session",
                                         {**session, "action": "events", "session_id": sid,
                                          "enabled": True, "events": [event]})
                self.assertEqual(status, 200, body)
                fills += body["fills"]
                sides.append(body["position_sides"])
            self.assertEqual(sides, [{}, {"BTCUSDT": "short"}, {}])
            self.assertEqual([(f["side"], f["entry"], f["exit"], f["reason"], f["net"]) for f in fills],
                             [(f.side, str(f.entry), str(f.exit), f.reason, str(f.net)) for f in expected])
            self.assertEqual(fills[0]["exit_time_ms"], start + 62000)
            # disabled sessions never open positions
            status, body = s.request("POST", "/math/v1/paper/session",
                                     {**session, "action": "events", "session_id": sid, "enabled": False,
                                      "events": [{"kind": "gap", "symbol": "BTCUSDT"}]})
            self.assertEqual((status, body["open_positions"]), (200, 0))
            self.assertEqual(s.request("POST", "/math/v1/paper/session",
                                       {**session, "action": "close", "session_id": sid})[0], 200)
            self.assertEqual(s.request("POST", "/math/v1/paper/session",
                                       {**session, "action": "events", "session_id": sid, "enabled": True,
                                        "events": []})[0], 400)

    def test_paper_session_refusals_and_limit(self):
        session = {"schema": math_service.SESSION_SCHEMA}
        with _Server() as s:
            for bad in ({**session, "action": "create", "parameters": {"leverage": "10"}},
                        {**session, "action": "create", "parameters": {"notional": 100}},
                        {**session, "action": "order"},
                        {"schema": "x", "action": "create", "parameters": {}}):
                self.assertEqual(s.request("POST", "/math/v1/paper/session", bad)[0], 400, bad)
            sid = s.request("POST", "/math/v1/paper/session",
                            {**session, "action": "create", "parameters": {}})[1]["session_id"]
            for event in ({"kind": "order", "symbol": "BTCUSDT"},
                          {"kind": "trade", "symbol": "BTCUSDT", "time_ms": 1.5, "price": "1"},
                          {"kind": "trade", "symbol": "BTCUSDT", "time_ms": 1, "price": "NaN"}):
                self.assertEqual(s.request("POST", "/math/v1/paper/session",
                                           {**session, "action": "events", "session_id": sid,
                                            "enabled": True, "events": [event]})[0], 400, event)
            for params in ({"notional": "5"}, {}, {"threshold": "-1"}, {"fee_rate": "1"},
                           {"threshold": "NaN"}, {"stop_pct": 1}):
                self.assertEqual(s.request("POST", "/math/v1/paper/session",
                                           {**session, "action": "configure", "session_id": sid,
                                            "parameters": params})[0], 400, params)
            status, body = s.request("POST", "/math/v1/paper/session",
                                     {**session, "action": "configure", "session_id": sid,
                                      "parameters": {"threshold": "0.02", "fee_rate": "0.001"}})
            self.assertEqual((status, body["configured"]), (200, ["fee_rate", "threshold"]))
            with math_service._SESSIONS_LOCK:
                engine = math_service._SESSIONS[sid]["engine"]
            self.assertEqual((engine.threshold, engine.fee_rate), (D("0.02"), D("0.001")))
            with math_service._SESSIONS_LOCK:
                math_service._SESSIONS.clear()
            for _ in range(math_service.MAX_SESSIONS):
                self.assertEqual(s.request("POST", "/math/v1/paper/session",
                                           {**session, "action": "create", "parameters": {}})[0], 200)
            status, body = s.request("POST", "/math/v1/paper/session",
                                     {**session, "action": "create", "parameters": {}})
            self.assertEqual((status, body["reason"]), (400, "SESSION_LIMIT"))
            with math_service._SESSIONS_LOCK:
                math_service._SESSIONS.clear()

    def test_paper_session_event_batch_is_atomic(self):
        session = {"schema": math_service.SESSION_SCHEMA}
        start = 1_700_000_040_000 // 60000 * 60000
        good = [{"kind": "closed_minute", "symbol": "X", "start_ms": start, "poc": "100", "complete": True},
                {"kind": "trade", "symbol": "X", "time_ms": start + 60000, "price": "99"},
                {"kind": "trade", "symbol": "X", "time_ms": start + 61000, "price": "100.5"}]
        with _Server() as s:
            sid = s.request("POST", "/math/v1/paper/session",
                            {**session, "action": "create", "parameters": {"threshold": "0.001"}})[1]["session_id"]
            with math_service._SESSIONS_LOCK:
                before = math_service._SESSIONS[sid]["engine"]
            # an out-of-order trade after a fill, and a malformed event after a fill
            for tail in ({"kind": "trade", "symbol": "X", "time_ms": start + 1000, "price": "100"},
                         {"kind": "trade", "symbol": "X", "time_ms": start + 62000, "price": "NaN"},
                         {"kind": "order", "symbol": "X"}):
                status, body = s.request("POST", "/math/v1/paper/session",
                                         {**session, "action": "events", "session_id": sid,
                                          "enabled": True, "events": good + [tail]})
                self.assertEqual(status, 400, body)
                with math_service._SESSIONS_LOCK:
                    engine = math_service._SESSIONS[sid]["engine"]
                self.assertIs(engine, before)
                self.assertEqual((engine.enabled, engine.fills, engine.positions, engine.reference,
                                  engine.last_trade_time), (False, [], {}, {}, {}))
            status, body = s.request("POST", "/math/v1/paper/session",
                                     {**session, "action": "events", "session_id": sid,
                                      "enabled": True, "events": good})
            self.assertEqual(status, 200, body)
            self.assertEqual([(f["side"], f["reason"]) for f in body["fills"]], [("long", "target")])
            with math_service._SESSIONS_LOCK:
                engine = math_service._SESSIONS[sid]["engine"]
                del math_service._SESSIONS[sid]
            self.assertEqual((engine.enabled, len(engine.fills), engine.positions), (True, 1, {}))

    def test_paper_session_configure_requires_stop_below_one(self):
        session = {"schema": math_service.SESSION_SCHEMA}
        with _Server() as s:
            sid = s.request("POST", "/math/v1/paper/session",
                            {**session, "action": "create", "parameters": {}})[1]["session_id"]
            with math_service._SESSIONS_LOCK:
                engine = math_service._SESSIONS[sid]["engine"]
            stop = engine.stop_pct
            for value in ("1", "1.5", "-0.1"):
                status, body = s.request("POST", "/math/v1/paper/session",
                                         {**session, "action": "configure", "session_id": sid,
                                          "parameters": {"stop_pct": value, "threshold": "0.5"}})
                self.assertEqual(status, 400, (value, body))
            self.assertEqual(engine.stop_pct, stop)
            status, body = s.request("POST", "/math/v1/paper/session",
                                     {**session, "action": "configure", "session_id": sid,
                                      "parameters": {"stop_pct": "0.5"}})
            self.assertEqual((status, engine.stop_pct), (200, D("0.5")))
            with math_service._SESSIONS_LOCK:
                del math_service._SESSIONS[sid]

    def test_heavy_routes_are_bounded(self):
        slots, wait = math_service._HEAVY_SLOTS, math_service.HEAVY_WAIT_SECONDS
        math_service._HEAVY_SLOTS = threading.BoundedSemaphore(1)
        math_service.HEAVY_WAIT_SECONDS = 0.05
        try:
            with _Server() as s:
                self.assertTrue(math_service._HEAVY_SLOTS.acquire(timeout=1))
                status, body = s.request("POST", "/math/v1/kernel", kernel("price_bucket", D("10.4"), D("1")))
                self.assertEqual((status, body["reason"]), (503, "MATH_BUSY"))
                # light routes are not gated
                self.assertEqual(s.request("GET", "/math/v1/health")[0], 200)
                math_service._HEAVY_SLOTS.release()
                self.assertEqual(s.request("POST", "/math/v1/kernel",
                                           kernel("price_bucket", D("10.4"), D("1")))[0], 200)
        finally:
            math_service._HEAVY_SLOTS, math_service.HEAVY_WAIT_SECONDS = slots, wait

    def test_refusals(self):
        with _Server() as s:
            self.assertEqual(s.request("POST", "/math/v1/kernel",
                                       {**kernel("price_bucket"), "kernel": "eval"})[0], 400)
            self.assertEqual(s.request("POST", "/math/v1/kernel", kernel("price_bucket", "x", "y"))[0], 400)
            self.assertEqual(s.request("POST", "/math/v1/kernel",
                                       raw=b'{"schema":1,"schema":2}')[0], 400)
            self.assertEqual(s.request("POST", "/math/v1/kernel", raw=b'{"a":NaN}')[0], 400)
            self.assertEqual(s.request("POST", "/math/v1/kernel", kernel("price_bucket", D(1), D(1)),
                                       headers={"Content-Type": "text/plain"})[0], 400)
            self.assertEqual(s.request("POST", "/math/v1/compute", raw=b"{" + b" " * 262144 + b"}")[0], 413)
            self.assertEqual(s.request("POST", "/math/v1/orders", {"x": 1})[0], 404)
            self.assertEqual(s.request("GET", "/math/v1/kernel")[0], 404)
            # still serving after refusals
            self.assertEqual(s.request("GET", "/math/v1/health")[0], 200)

    def test_configuration_refusals(self):
        with self.assertRaises(ValueError):
            math_service.make_server(TOKEN, "0.0.0.0", 0)
        for token in ("", "short", "x" * 257, "ä" * 40, "\n" * 40):
            with self.assertRaises(ValueError):
                math_service.make_server(token, "127.0.0.1", 0)


if __name__ == "__main__":
    unittest.main()
