"""Disposable four-module smoke run for one real test computer (Windows or Linux).

Everything this script creates lives below one fresh ``--root`` directory:
per-module virtual environments, an exported Grid source tree, a private
PostgreSQL cluster on a random loopback port, process logs and a JSON summary.
It never installs services, edits firewall/ACL/PATH, touches an existing
database or cluster, or uses exchange credentials. Market data, when enabled,
is public Bybit REST history only. No order or account endpoint is called.

Stages (``plan`` prints them)::

  preflight  python, PostgreSQL binaries, free disk, fresh root
  install    venvs: grid (requirements + Math wheel + market-data), terminan
             (Terminan wheel only, no Math), math (Math wheel only); pip check
  infra      private PostgreSQL: initdb, start on 127.0.0.1:<random>, own DB
  grid       Grid coordinator (uvicorn, loopback, random token): /health,
             runtime gate INFRA_ONLY, /market/v1 with and without token
  data       optional: public REST backfill of BTCUSDT 1m candles into the
             private DB, then Grid /market/v1/overview must show a last price
  synthetic  optional: labelled synthetic rows for ZZSMOKEUSDT so the
             candles -> Terminan -> Math levels chain can be checked offline
  mathsvc    Math service (math-service, own venv, loopback, random token):
             public health, token refusal, one kernel call
  terminan   Terminan on its own loopback port, wired to Grid and to the Math
             service: Grid connection, health, compute jobs, offline paper
             replay executed by Math, instruments/candles/levels/footprint
  math       Math wheel imports in its own venv (no Grid/Terminan import);
             Terminan's venv cannot import any Math module
  logs       logs exist, Grid and Math log lines are JSON, no token in any log
  stop       stop Terminan, coordinator and PostgreSQL; ports closed
  uninstall  optional (--uninstall): delete --root (only with our marker)

Usage::

  python real_machine_smoke.py plan
  python real_machine_smoke.py run --root D:\\smoke\\run1 --grid-src D:\\src\\grid \\
      --math-wheel math_sdk-....whl --terminan-wheel terminan-....whl \\
      --pg-bin "C:\\Program Files\\PostgreSQL\\16\\bin" [--collect-public-data]
      [--synthetic] [--keep-running SECONDS] [--uninstall]
  python real_machine_smoke.py uninstall --root D:\\smoke\\run1

Exit code 0 only when every executed stage passed. The summary is written to
``<root>/logs/summary.json`` (or printed when the root was removed).
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

MARKER = ".real-machine-smoke-root"
SYNTHETIC_SYMBOL = "ZZSMOKEUSDT"
STAGES = ("preflight", "install", "infra", "grid", "data", "synthetic", "mathsvc", "terminan",
          "math", "logs", "stop", "uninstall")
MATH_MODULES = ("math_service", "market_profile_math", "market_compute_api", "market_math",
                "math_paper", "math_backtest", "math_research")
NOT_AUTHORIZED = (
    "Windows service/SCM installation or autostart",
    "firewall, ACL, PATH, Tailscale, Consul or ESET changes",
    "any existing PostgreSQL cluster, database or office service",
    "exchange API keys, account endpoints or any order (real or test)",
    "ADMINIT or office computers without a separate owner grant",
    "deleting anything outside --root",
)
WINDOWS = os.name == "nt"


class StageFailed(Exception):
    pass


def _bin(venv, name):
    return Path(venv) / ("Scripts" if WINDOWS else "bin") / (name + (".exe" if WINDOWS else ""))


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _http(url, headers=None, timeout=10):
    """(status, parsed JSON or None). Never raises for HTTP errors."""
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read(4 << 20)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(1 << 16)
    except (OSError, urllib.error.URLError):
        return None, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def _post(url, payload, headers=None, timeout=30):
    """(status, parsed JSON or None) for a JSON POST. Never raises for HTTP errors."""
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read(4 << 20)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(1 << 16)
    except (OSError, urllib.error.URLError):
        return None, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def paper_sample(start_ms=1_800_000_000_000 - 1_800_000_000_000 % 60_000):
    """Synthetic offline replay (not market data): one short target fill."""
    return {"schema": "terminan.paper.replay.v1", "run_id": "smoke-paper",
            "source": {"snapshot_sha256": "a" * 64, "as_of_ms": start_ms + 62_000,
                       "units": {"price": "quote/base", "volume": "base"}},
            "parameters": {},
            "events": [{"kind": "closed_minute", "event_ms": start_ms + 60_000, "symbol": SYNTHETIC_SYMBOL,
                        "profile": [{"price": "100", "volume": "1"}], "close": "100"},
                       {"kind": "trade", "event_ms": start_ms + 61_000, "symbol": SYNTHETIC_SYMBOL,
                        "price": "102"},
                       {"kind": "trade", "event_ms": start_ms + 62_000, "symbol": SYNTHETIC_SYMBOL,
                        "price": "100"}]}


class Run:
    def __init__(self, args):
        self.args = args
        self.root = Path(args.root).resolve()
        self.logs = self.root / "logs"
        self.processes = {}
        self.results = []
        self.state = {}
        self.secrets = []

    # -- bookkeeping -------------------------------------------------
    def event(self, stage, status, **detail):
        record = {"ts": round(time.time(), 3), "stage": stage, "status": status, **detail}
        self.results.append(record)
        if self.logs.is_dir():
            with open(self.logs / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        print(f"[{status}] {stage}" + (f": {json.dumps(detail, default=str)}" if detail else ""), flush=True)

    def check(self, stage, condition, message, **detail):
        if not condition:
            raise StageFailed(f"{message} {json.dumps(detail, default=str)}" if detail else message)

    def command(self, name, argv, env=None, cwd=None, timeout=1800):
        log = self.logs / f"{name}.log"
        with open(log, "ab") as out:
            out.write(f"$ {' '.join(map(str, argv))}\n".encode())
            out.flush()
            completed = subprocess.run([str(a) for a in argv], stdout=out, stderr=subprocess.STDOUT,
                                       env=env, cwd=cwd, timeout=timeout)
        if completed.returncode != 0:
            raise StageFailed(f"{name} exited {completed.returncode}; see {log}")

    def start(self, name, argv, env, cwd=None):
        out = open(self.logs / f"{name}.log", "ab")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
        process = subprocess.Popen([str(a) for a in argv], stdout=out, stderr=subprocess.STDOUT,
                                   env=env, cwd=cwd, creationflags=flags)
        self.processes[name] = (process, out)
        return process

    def wait_http(self, url, headers=None, seconds=60, expect=200):
        deadline = time.monotonic() + seconds
        status = body = None
        while time.monotonic() < deadline:
            status, body = _http(url, headers)
            if status == expect:
                return body
            time.sleep(1)
        raise StageFailed(f"{url} did not answer {expect} within {seconds}s (last {status})")

    def env(self, **extra):
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("PG", "PYTHON", "GRID_", "TERMINAN_", "MARKET_DATA_", "UNIFIED_",
                                     "MATH_"))}
        base["PYTHONDONTWRITEBYTECODE"] = "1"
        base.update({k: str(v) for k, v in extra.items()})
        return base

    # -- stages ------------------------------------------------------
    def preflight(self):
        a = self.args
        self.check("preflight", sys.version_info[:2] == (3, 13), "Python 3.13 required (Grid/Math pin)",
                   found=sys.version.split()[0])
        for name in ("initdb", "pg_ctl"):
            self.check("preflight", _bin_pg(a.pg_bin, name).is_file(), f"{name} not found in --pg-bin")
        for wheel in (a.math_wheel, a.terminan_wheel):
            self.check("preflight", Path(wheel).is_file(), f"wheel missing: {wheel}")
        self.check("preflight", (Path(a.grid_src) / "grid" / "coordinator.py").is_file(),
                   "--grid-src is not a Grid checkout")
        if self.root.exists():
            self.check("preflight", not any(self.root.iterdir()), "--root must be absent or empty")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / MARKER).write_text("created by real_machine_smoke.py\n", encoding="ascii")
        self.logs.mkdir()
        free_gb = shutil.disk_usage(self.root).free / 1e9
        self.check("preflight", free_gb >= 5, "less than 5 GB free under --root", free_gb=round(free_gb, 1))
        head = subprocess.run(["git", "-C", a.grid_src, "rev-parse", "HEAD"], capture_output=True, text=True)
        self.check("preflight", head.returncode == 0, "cannot read Grid commit")
        self.state["grid_commit"] = head.stdout.strip()
        dirty = subprocess.run(["git", "-C", a.grid_src, "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True).stdout.strip()
        self.check("preflight", not dirty, "Grid checkout has uncommitted changes")
        return {"python": sys.version.split()[0], "platform": sys.platform, "free_gb": round(free_gb, 1),
                "grid_commit": self.state["grid_commit"],
                "math_wheel_sha256": _sha256(a.math_wheel), "terminan_wheel_sha256": _sha256(a.terminan_wheel)}

    def install(self):
        a = self.args
        # Grid runs from an exported tree of the exact commit, not the checkout.
        archive = self.root / "grid-source.zip"
        # --grid-src may be a Grid checkout or the grid/ folder of the trade
        # monorepo; then the archive holds only that folder's tree.
        prefix = subprocess.run(["git", "-C", a.grid_src, "rev-parse", "--show-prefix"],
                                capture_output=True, text=True, check=True).stdout.strip().rstrip("/")
        treeish = self.state["grid_commit"] + (":" + prefix if prefix else "")
        subprocess.run(["git", "-C", a.grid_src, "archive", "--format=zip", "-o", str(archive),
                        treeish], check=True)
        app = self.root / "app" / "grid"
        with zipfile.ZipFile(archive) as z:
            z.extractall(app)
        self.state["grid_app"] = app
        venvs = {}
        for module in ("grid", "terminan", "math"):
            venv = self.root / "venv" / module
            self.command(f"install-{module}", [sys.executable, "-m", "venv", venv])
            py = _bin(venv, "python")
            self.command(f"install-{module}", [py, "-m", "pip", "install", "--disable-pip-version-check",
                                               "-q", "--upgrade", "pip"])
            venvs[module] = py
        pip = lambda module, *rest: self.command(f"install-{module}", [
            venvs[module], "-m", "pip", "install", "--disable-pip-version-check", "-q", *rest])
        pip("math", a.math_wheel)
        # One resolver run, so requirements.txt and market-data's own pins must agree.
        pip("grid", "-r", app / "requirements.txt", a.math_wheel, app)
        # Terminan reaches Math only through the Math service; no Math wheel here.
        pip("terminan", a.terminan_wheel)
        for module, py in venvs.items():
            self.command(f"install-{module}", [py, "-m", "pip", "check"])
            self.command(f"install-{module}", [py, "-m", "pip", "freeze", "--all"])
        self.state["venvs"] = venvs
        return {"venvs": {m: str(p) for m, p in venvs.items()}}

    def infra(self):
        a = self.args
        data = self.root / "pg" / "data"
        pwfile = self.root / "pg" / "pw"
        password = secrets.token_hex(16)
        self.secrets.append(password)
        pwfile.parent.mkdir(parents=True)
        pwfile.write_text(password, encoding="ascii")
        self.command("postgres-init", [_bin_pg(a.pg_bin, "initdb"), "-D", data, "-U", "smoke",
                                       "-A", "scram-sha-256", "--pwfile", pwfile, "-E", "UTF8",
                                       "--no-locale"])
        pwfile.unlink()
        port = _free_port()
        options = f"-p {port} -c listen_addresses=127.0.0.1"
        if not WINDOWS:
            options += f" -k {data}"
        self.command("postgres-ctl", [_bin_pg(a.pg_bin, "pg_ctl"), "-D", data, "-o", options,
                                      "-l", self.logs / "postgres-server.log", "-w", "-t", "60", "start"])
        self.state.update(pg_data=data, pg_port=port, pg_password=password)
        self.state["pg_started"] = True
        dsn = f"postgresql://smoke:{password}@127.0.0.1:{port}/postgres"
        script = ("import os,psycopg\n"
                  "with psycopg.connect(os.environ['SMOKE_DSN'], autocommit=True) as c:\n"
                  "    c.execute('CREATE DATABASE grid_smoke')\n"
                  "    print(c.execute('SHOW server_version').fetchone()[0])\n")
        # Connection strings carry the password: environment only, never argv/logs.
        self.command("postgres-ctl", [self.state["venvs"]["grid"], "-c", script], env=self.env(SMOKE_DSN=dsn))
        self.state["dsn"] = f"postgresql://smoke:{password}@127.0.0.1:{port}/grid_smoke"
        return {"port": port, "database": "grid_smoke", "data_dir": str(data)}

    def grid(self):
        port, token = _free_port(), secrets.token_hex(24)
        self.secrets.append(token)
        self.state.update(grid_port=port, grid_token=token)
        env = self.env(ROLE="coordinator", NODE_ROLE="COORDINATOR", POSTGRES_DSN=self.state["dsn"],
                       GRID_SHARED_TOKEN=token, ML_ARTIFACT_ROOT=self.root / "grid-data" / "ml",
                       ARCHIVE_ROOT=self.root / "grid-data" / "archive",
                       STRATEGY_CACHE_DIR=self.root / "grid-data" / "strategies")
        self.start("grid-coordinator", [self.state["venvs"]["grid"], "-m", "uvicorn", "grid.coordinator:app",
                                        "--host", "127.0.0.1", "--port", port], env, cwd=self.state["grid_app"])
        base = f"http://127.0.0.1:{port}"
        health = self.wait_http(base + "/health", seconds=120)
        self.check("grid", health.get("runtime_state") == "INFRA_ONLY",
                   "coordinator must start in INFRA_ONLY (no market work)", health=health)
        denied, _ = _http(base + "/market/v1/instruments")
        self.check("grid", denied == 401, "market API must refuse a missing token", status=denied)
        status, body = _http(base + "/market/v1/instruments", {"x-grid-token": token})
        self.check("grid", status == 200 and body.get("api") == "grid.market.v1", "market API unavailable",
                   status=status)
        status, jobs = _http(base + "/compute/jobs", {"x-grid-token": token})
        self.check("grid", status == 200, "compute jobs route unavailable", status=status)
        return {"port": port, "runtime_state": health["runtime_state"], "instruments": len(body["instruments"])}

    def data(self):
        # Backfill only claims instruments registered as Trading. The coordinator's
        # discovery runs only after an operator START (runtime gate ACTIVE), so the
        # smoke registers BTCUSDT with Grid's own public discovery and lifecycle
        # code instead of opening the market gate.
        register = ("import asyncio,json,os,asyncpg\n"
                    "from grid.bybit import linear_symbols\n"
                    "from grid.instrument_lifecycle import reconcile_instruments\n"
                    "async def main():\n"
                    "    xs=[x for x in await linear_symbols('https://api.bybit.com', max_attempts=3)"
                    " if x['symbol']=='BTCUSDT']\n"
                    "    assert len(xs)==1, 'BTCUSDT not in public linear universe'\n"
                    "    pool=await asyncpg.create_pool(os.environ['SMOKE_DSN'],min_size=1,max_size=1)\n"
                    "    try: print(json.dumps(await reconcile_instruments(pool,xs),default=str))\n"
                    "    finally: await pool.close()\n"
                    "asyncio.run(main())\n")
        self.command("data-register", [self.state["venvs"]["grid"], "-c", register],
                     env=self.env(SMOKE_DSN=self.state["dsn"]), cwd=self.state["grid_app"], timeout=300)
        env = self.env(MARKET_DATA_INGEST_DSN=self.state["dsn"])
        self.command("data-backfill", [_bin(self.root / "venv" / "grid", "market-data"), "backfill",
                                       "--symbols", "BTCUSDT", "--database", "grid_smoke",
                                       "--max-pages", self.args.max_pages], env=env, timeout=600)
        lines = (self.logs / "data-backfill.log").read_text(encoding="utf-8", errors="replace").splitlines()
        result = json.loads(lines[-1]) if lines and _is_json(lines[-1]) else {}
        self.check("data", result.get("chunks", 0) >= 1 and result.get("failed") == 0,
                   "backfill fetched nothing or failed", result=result)
        base = f"http://127.0.0.1:{self.state['grid_port']}"
        status, body = _http(base + "/market/v1/overview?symbols=BTCUSDT", {"x-grid-token": self.state["grid_token"]})
        row = (body or {}).get("symbols", [{}])[0]
        self.check("data", status == 200 and row.get("last") is not None,
                   "public BTCUSDT history did not reach Grid's read API", status=status, row=row)
        return {"symbol": "BTCUSDT", "last": row["last"], "last_ts_ms": row["t"], "source": "PUBLIC_REST"}

    def synthetic(self):
        script = ("import os,psycopg,sys\n"
                  "s=sys.argv[1]\n"
                  "with psycopg.connect(os.environ['SMOKE_DSN'], autocommit=True) as c:\n"
                  "    c.execute(\"INSERT INTO instruments(symbol,status,tick_size) VALUES(%s,'Trading',0.1)"
                  " ON CONFLICT DO NOTHING\",(s,))\n"
                  "    c.execute(\"INSERT INTO candles_1m SELECT %s, now()-interval '1 day'+i*interval '1 minute',"
                  " 100+i,101+i,99+i,100.5+i,1,2,-1,3,100+i FROM generate_series(0,179) i ON CONFLICT DO NOTHING\",(s,))\n"
                  "    c.execute(\"INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume,delta,volume,"
                  "buy_count,sell_count) SELECT %s, now()-interval '1 day'+i*interval '1 minute', 100+i,1,2,-1,3,1,1"
                  " FROM generate_series(0,179) i ON CONFLICT DO NOTHING\",(s,))\n")
        self.command("synthetic", [self.state["venvs"]["grid"], "-c", script, SYNTHETIC_SYMBOL],
                     env=self.env(SMOKE_DSN=self.state["dsn"]))
        self.state["synthetic"] = True
        return {"symbol": SYNTHETIC_SYMBOL, "label": "SYNTHETIC_NOT_MARKET_DATA", "minutes": 180}

    def mathsvc(self):
        port, token = _free_port(), secrets.token_hex(24)
        self.secrets.append(token)
        env = self.env(MATH_SERVICE_PORT=port, MATH_SERVICE_TOKEN=token)
        self.start("math-service", [_bin(self.root / "venv" / "math", "math-service")], env, cwd=self.root)
        self.state.update(math_port=port, math_token=token)
        base = f"http://127.0.0.1:{port}"
        health = self.wait_http(base + "/math/v1/health", seconds=60)
        self.check("mathsvc", health.get("api") == "math.service.v1" and health.get("ready") is True,
                   "Math service not ready", health=health)
        self.check("mathsvc", health.get("execution_authority") is False and
                   health.get("trading_authorized") is False, "Math service must not hold authority")
        call = {"schema": "math.kernel.call.v1", "kernel": "price_bucket",
                "args": [{"$d": "100.005"}, {"$d": "0.01"}], "kwargs": {}}
        status, _ = _post(base + "/math/v1/kernel", call)
        self.check("mathsvc", status == 401, "Math service accepted a call without its token", status=status)
        status, result = _post(base + "/math/v1/kernel", call, {"x-math-token": token})
        self.check("mathsvc", status == 200 and (result or {}).get("value") == {"$d": "100.01"},
                   "Math kernel call failed", status=status, result=result)
        return {"port": port, "version": health.get("version"), "kernels": len(health.get("kernels", []))}

    def terminan(self):
        port = _free_port()
        env = self.env(TERMINAN_PORT=port, TERMINAN_GRID_URL=f"http://127.0.0.1:{self.state['grid_port']}",
                       TERMINAN_GRID_TOKEN=self.state["grid_token"],
                       TERMINAN_MATH_URL=f"http://127.0.0.1:{self.state['math_port']}",
                       TERMINAN_MATH_TOKEN=self.state["math_token"])
        self.start("terminan", [_bin(self.root / "venv" / "terminan", "terminan")], env, cwd=self.root)
        self.state["terminan_port"] = port
        base = f"http://127.0.0.1:{port}"
        source = self.wait_http(base + "/api/grid/source", seconds=60)
        self.check("terminan", source.get("connection") == "CONNECTED", "Terminan cannot read Grid", source=source)
        self.check("terminan", source.get("execution_authority") is False, "Terminan must not hold execution authority")
        status, health = _http(base + "/api/grid/health")
        self.check("terminan", status == 200 and health.get("state") == "OK", "Grid health not visible", status=status)
        status, jobs = _http(base + "/api/compute/jobs")
        self.check("terminan", status == 200 and jobs.get("state") == "OK", "compute jobs not visible", status=status)
        out = {"port": port, "instruments": source.get("instruments")}
        status, replay = _post(base + "/api/paper/replay", paper_sample())
        fills = (replay or {}).get("fills") or []
        self.check("terminan", status == 200 and len(fills) == 1 and fills[0].get("reason") == "target"
                   and (replay or {}).get("executed_by", {}).get("api") == "math.service.v1"
                   and replay.get("trading_authorized") is False,
                   "offline paper replay was not executed by Math", status=status, replay=replay)
        out["paper_replay"] = {"fills": len(fills), "executed_by": replay["executed_by"]["api"]}
        if self.state.get("synthetic"):
            q = f"?symbol={SYNTHETIC_SYMBOL}"
            status, candles = _http(base + "/api/candles" + q + "&timeframe=1h")
            self.check("terminan", status == 200 and len(candles or []) >= 2, "candles did not reach Terminan",
                       status=status)
            status, levels = _http(base + "/api/levels" + q)
            self.check("terminan", status == 200 and isinstance(levels, list), "Math levels unavailable",
                       status=status)
            status, footprint = _http(base + "/api/grid/footprint" + q)
            self.check("terminan", status == 200 and footprint, "footprint did not reach Terminan", status=status)
            out.update(candles_1h=len(candles), levels=len(levels), footprint_levels=len(footprint))
        return out

    def math(self):
        script = ("import importlib,json\n"
                  "mods=['market_compute_api','market_profile_math','math_backtest','math_paper']\n"
                  "for m in mods: importlib.import_module(m)\n"
                  "import sys\n"
                  "bad=[m for m in sys.modules if m.split('.')[0] in ('grid','market_data','terminan')]\n"
                  "assert not bad, bad\n"
                  "from importlib.metadata import version\n"
                  "print(json.dumps({'math_sdk':version('math-sdk'),'modules':mods}))\n")
        self.command("math", [self.state["venvs"]["math"], "-c", script])
        isolated = ("import importlib.util as u,sys\n"
                    f"found=[m for m in {MATH_MODULES!r} if u.find_spec(m)]\n"
                    "assert not found, found\n")
        self.command("math", [self.state["venvs"]["terminan"], "-c", isolated])
        return {"imports": "OK", "terminan_venv_math_modules": 0}

    def check_logs(self):
        expected = ["grid-coordinator.log", "math-service.log", "terminan.log", "postgres-server.log",
                    "events.jsonl"]
        missing = [n for n in expected if not (self.logs / n).is_file()]
        self.check("logs", not missing, "missing logs", missing=missing)
        leaked = []
        for path in self.logs.iterdir():
            text = path.read_text(encoding="utf-8", errors="replace")
            leaked += [path.name for s in self.secrets if s and s in text]
        self.check("logs", not leaked, "a token or password was written to a log", files=sorted(set(leaked)))
        json_lines = sum(1 for line in (self.logs / "grid-coordinator.log").read_text(
            encoding="utf-8", errors="replace").splitlines() if line.startswith("{") and _is_json(line))
        self.check("logs", json_lines > 0, "Grid wrote no structured JSON log lines")
        math_lines = [line for line in (self.logs / "math-service.log").read_text(
            encoding="utf-8", errors="replace").splitlines() if line.strip()]
        self.check("logs", math_lines and all(_is_json(line) for line in math_lines),
                   "Math service log lines are not all JSON")
        return {"dir": str(self.logs), "grid_json_lines": json_lines, "math_json_lines": len(math_lines),
                "files": sorted(p.name for p in self.logs.iterdir())}

    def stop(self):
        for name, (process, out) in reversed(list(self.processes.items())):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(10)
            out.close()
        self.processes.clear()
        if self.state.pop("pg_started", False):
            self.command("postgres-ctl", [_bin_pg(self.args.pg_bin, "pg_ctl"), "-D", self.state["pg_data"],
                                          "-m", "fast", "-w", "-t", "60", "stop"])
        still_open = [p for k, p in self.state.items() if k.endswith("_port") and _port_open(p)]
        self.check("stop", not still_open, "ports still open after stop", ports=still_open)
        return {"stopped": True}

    def execute(self):
        a = self.args
        plan = ["preflight", "install", "infra", "grid"]
        plan += ["data"] if a.collect_public_data else []
        plan += ["synthetic"] if a.synthetic else []
        plan += ["mathsvc", "terminan", "math", "logs"]
        ok = True
        try:
            for stage in plan:
                try:
                    detail = (self.check_logs() if stage == "logs" else getattr(self, stage)())
                    self.event(stage, "PASS", **(detail or {}))
                except (StageFailed, subprocess.SubprocessError, OSError) as exc:
                    ok = False
                    self.event(stage, "FAIL", error=str(exc))
                    break
            if ok and a.keep_running:
                self.event("hold", "INFO", seconds=a.keep_running,
                           terminan=f"http://127.0.0.1:{self.state.get('terminan_port')}")
                time.sleep(a.keep_running)
        finally:
            try:
                self.event("stop", "PASS", **self.stop())
            except (StageFailed, subprocess.SubprocessError, OSError) as exc:
                ok = False
                self.event("stop", "FAIL", error=str(exc))
        summary = {"result": "PASS" if ok else "FAIL", "scope": "DISPOSABLE_SINGLE_COMPUTER_SMOKE",
                   "release_status": "NO_GO", "execution_authority": False, "trading_authorized": False,
                   "not_authorized": NOT_AUTHORIZED, "stages": self.results}
        if self.logs.is_dir():
            (self.logs / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        if ok and a.uninstall:
            summary["uninstall"] = uninstall(self.root)
            print(json.dumps(summary, indent=2, default=str))
        return 0 if ok else 1


def _bin_pg(pg_bin, name):
    return Path(pg_bin) / (name + (".exe" if WINDOWS else ""))


def _is_json(line):
    try:
        json.loads(line)
        return True
    except ValueError:
        return False


def uninstall(root):
    """Remove a smoke root created by this script; refuse anything else."""
    root = Path(root).resolve()
    if not (root / MARKER).is_file():
        raise SystemExit(f"refusing to delete {root}: marker {MARKER} missing")
    pid = root / "pg" / "data" / "postmaster.pid"
    if pid.exists():
        raise SystemExit("refusing to delete: private PostgreSQL still running (postmaster.pid present)")
    shutil.rmtree(root)
    return {"removed": str(root), "exists_after": root.exists()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    run = sub.add_parser("run")
    run.add_argument("--root", required=True)
    run.add_argument("--grid-src", required=True)
    run.add_argument("--math-wheel", required=True)
    run.add_argument("--terminan-wheel", required=True)
    run.add_argument("--pg-bin", required=True)
    run.add_argument("--collect-public-data", action="store_true")
    run.add_argument("--max-pages", type=int, choices=range(1, 11), default=2)
    run.add_argument("--synthetic", action="store_true")
    run.add_argument("--keep-running", type=int, default=0, help="seconds to keep services up for manual checks")
    run.add_argument("--uninstall", action="store_true", help="delete --root after a passing run")
    rm = sub.add_parser("uninstall")
    rm.add_argument("--root", required=True)
    args = parser.parse_args(argv)
    if args.command == "plan":
        print(json.dumps({"stages": STAGES, "not_authorized": NOT_AUTHORIZED}, indent=2))
        return 0
    if args.command == "uninstall":
        print(json.dumps(uninstall(args.root)))
        return 0
    return Run(args).execute()


if __name__ == "__main__":
    sys.exit(main())
