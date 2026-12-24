"""Read-only acceptance probe, run on the selected Terminan host over SSH."""

import concurrent.futures
import http.client
import json
import pathlib
import time
import urllib.parse


def fetch(host, port, path, headers=None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        payload = response.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            raise ValueError("response too large")
        return json.loads(payload)
    finally:
        conn.close()


def check(params, request=fetch):
    deadline = time.monotonic() + params.get("budget_seconds", 50)

    def bounded_request(*args):
        if time.monotonic() >= deadline:
            raise ValueError("acceptance probe time budget expired")
        return request(*args)

    def terminal(path):
        return bounded_request("127.0.0.1", params["terminan_port"], path)

    def grid(path):
        return bounded_request(params["grid_host"], params["grid_port"], path, {"X-Grid-Token": token})

    def env_value(file, key):
        prefix = key + "="
        if not file.is_file():
            return ""
        with file.open(encoding="utf-8") as contents:
            for line in contents:
                if line.startswith(prefix):
                    return line.split("=", 1)[1].strip()
        return ""

    def require(condition, reason):
        if not condition:
            raise ValueError(reason)

    try:
        folder = pathlib.Path(params["repo"])
        token = env_value(folder / "terminan" / ".env", "TERMINAN_GRID_TOKEN")
        require(token, "Terminan Grid token is missing")
        status = terminal("/api/status")
        require(status.get("grid_source", {}).get("connection") == "CONNECTED", "Terminan Grid is disconnected")
        state = grid("/fleet/state")
        require(state.get("state") == "ACTIVE", "fleet is not ACTIVE")
        body = grid("/cluster/summary")
        online = {node.get("node_id") for node in body.get("nodes", []) if node.get("online")}
        missing = sorted(set(params["workers"]) - online)
        require(not missing, "missing worker heartbeats: " + ", ".join(missing))
        require(any(node.get("node_id") in params["workers"] and node.get("online") and node.get("math_ready")
                    for node in body.get("nodes", [])), "no expected worker has the Math runtime")
        instruments = grid("/market/v1/instruments")
        require(instruments.get("api") == "grid.market.v1", "unexpected Grid instruments API")
        listed = {row["symbol"] for row in instruments["instruments"] if row["status"] == "Trading"}
        visible = set(terminal("/api/instruments"))
        require(set(params["symbols"]) <= listed, "configured instruments are not active in Grid")
        require(set(params["symbols"]) <= visible, "configured instruments are missing in Terminan")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
        return {"ok": False, "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}

    def instrument(symbol):
        query = urllib.parse.urlencode({"symbol": symbol})
        checks = {}
        errors = {}
        for label, path in (
            ("history", "/market/v1/history?minutes=60&"),
            ("chart", "/api/candles?timeframe=1m&"),
            ("book", "/api/observations?"),
            ("math", "/api/strategy-readiness?"),
        ):
            try:
                value = (grid if label == "history" else terminal)(path + query)
                if label == "history":
                    require(value.get("schema") in ("math.backtest.market-history.v1", "math.backtest.market-history.v2")
                            and value.get("symbol") == symbol, "unexpected history document")
                    checks[label] = len(value["candles_1m"])
                    require(checks[label] > 0, "no persisted OHLCV in the last 60 closed minutes")
                elif label == "chart":
                    require(isinstance(value, list), "unexpected candle response")
                    checks[label] = len(value)
                    require(checks[label] > 0, "no candles displayed")
                elif label == "book":
                    book = value.get("book") or {}
                    stamp = book.get("t")
                    require(value.get("symbol") == symbol and type(stamp) is int
                            and book.get("bids") and book.get("asks"), "missing order book")
                    age = int(time.time() * 1000) - stamp
                    require(-1000 <= age <= 15000, "order book timestamp is outside the freshness window")
                    checks[label] = {"age_ms": max(0, age)}
                else:
                    require(value.get("schema") == "math.data.readiness.result.v1"
                            and value.get("symbol") == symbol and value.get("execution_authority") is False,
                            "unexpected Math report")
                    ready = sum(strategy.get("ready") is True for strategy in value["strategies"])
                    require(ready > 0, "Math reports incomplete data for every strategy")
                    checks[label] = ready
            except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
                errors[label] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return {"symbol": symbol, "ok": not errors, "checks": checks, "errors": errors}

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(instrument, params["symbols"]))
    return {"ok": all(row["ok"] for row in results), "instruments": results}


if __name__ == "__main__":
    print(json.dumps(check(P), allow_nan=False))
