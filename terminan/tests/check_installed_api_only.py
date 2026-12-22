"""Explicit r83 gate: clean installed Terminan, peer wheels as files only.

python -I tests/check_installed_api_only.py WebIsolationTests
python -I tests/check_installed_api_only.py CompanionIsolationTests
Set MATH_S_PEER_WHEELS to a JSON object keyed by math-sdk and market-data,
with path and sha256 for each independently admitted wheel. Do not install them.
Run PinnedWheelTests to check the actual wheel inventory before isolation tests.
The latter requires installed companion extras. No provider fixture or fallback.
An admitted remote Math API needs a separate exact-provider acceptance test.
"""
import ast
import csv
from email.parser import Parser
import hashlib
import io
import http.client
from importlib import import_module, metadata, util
import json
import os
from pathlib import Path
import sys
import sysconfig
import threading
import tempfile
import unittest
import zipfile
from unittest.mock import patch

# Legacy peer roots that need not occur in the current peer wheels.
LEGACY_FOREIGN = frozenset({"grid", "unified_system", "strattester", "meta_analyse"})


def _import_roots(paths):
    roots = set()
    for path in paths:
        parts = path.split("/")
        if parts[0].endswith(".dist-info"):
            continue
        if parts[0].endswith(".data"):
            if len(parts) < 3 or parts[1] not in {"purelib", "platlib"}:
                continue
            parts = parts[2:]
        if parts[-1].endswith(".pth"):
            raise AssertionError(f"Unsupported import-path hook: {path}")
        if not parts[-1].endswith((".py", ".pyc", ".so", ".pyd")):
            continue
        root = parts[0] if len(parts) > 1 else parts[0].split(".")[0]
        if root.isidentifier():
            roots.add(root)
    return frozenset(roots)


def wheel_roots(path, digest, distribution):
    # The caller supplies the independently admitted wheel-byte lock, not a
    # digest computed on the fly from an untrusted replacement wheel.
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise AssertionError(f"Wheel SHA256 mismatch: {distribution}")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        paths = [p for p in archive.namelist() if not p.endswith("/")]
        if len(paths) != len(set(paths)) or any(
            "\\" in p or any(part in {"", ".", ".."} for part in p.split("/"))
            for p in paths
        ):
            raise AssertionError("Invalid or duplicate wheel path")
        records = [p for p in paths if p.endswith(".dist-info/RECORD") and p.count("/") == 1]
        if len(records) != 1:
            raise AssertionError("Expected exactly one wheel RECORD")
        prefix = records[0].rsplit("/", 1)[0] + "/"
        name = Parser().parsestr(archive.read(prefix + "METADATA").decode("utf-8"))["Name"]
        if not name or name.lower().replace("_", "-") != distribution:
            raise AssertionError(f"Unexpected wheel distribution: {name}")
        rows = list(csv.reader(io.StringIO(archive.read(records[0]).decode("utf-8"))))
        if any(len(row) != 3 for row in rows):
            raise AssertionError("Malformed wheel RECORD")
        listed = [row[0] for row in rows]
        if len(listed) != len(set(listed)) or set(listed) != set(paths):
            raise AssertionError("Wheel RECORD does not match archive files")
        roots = _import_roots(listed)
        if not roots or roots != _import_roots(paths):
            raise AssertionError("Wheel import inventory mismatch")
        top = prefix + "top_level.txt"
        if top in paths:
            declared = frozenset(archive.read(top).decode("utf-8").split())
            if declared != roots:
                raise AssertionError("Wheel top_level does not match RECORD import roots")
        return roots


def foreign_inventory(wheels):
    if set(wheels) != {"math-sdk", "market-data"}:
        raise AssertionError("Require both pinned Math and Grid wheels")
    roots = set(LEGACY_FOREIGN)
    for distribution, pin in wheels.items():
        roots.update(wheel_roots(pin["path"], pin["sha256"], distribution))
    return frozenset(roots)


def pinned_foreign():
    lock = os.environ.get("MATH_S_PEER_WHEELS")
    if not lock:
        raise AssertionError("MATH_S_PEER_WHEELS is required; no static fallback")
    return foreign_inventory(json.loads(lock))


def foreign_imports(source, foreign):
    found = []
    for node in ast.walk(ast.parse(source)):
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module] if isinstance(node, ast.ImportFrom)
                 and node.level == 0 and node.module else [])
        found.extend((node.lineno, name) for name in names
                     if name.split(".")[0] in foreign)
    return sorted(found)


class ScannerTests(unittest.TestCase):
    def test_lazy_and_aliased_imports_detected(self):
        self.assertEqual(foreign_imports("import grid.api as g\ndef f():\n    from market_compute_api import compute_batch\n",
                                         LEGACY_FOREIGN | {"market_compute_api"}),
                         [(1, "grid.api"), (3, "market_compute_api")])

    def test_stdlib_and_relative_imports_allowed(self):
        self.assertEqual(foreign_imports("import math\nfrom . import grid\nfrom .math_backtest import view\n",
                                         LEGACY_FOREIGN | {"math_backtest"}), [])


    def test_pinned_peer_roots_detected(self):
        source = ("import market_data.cli as md\n"
                  "from market_math import price_bucket\n"
                  "from history_scientific_worker import main\n"
                  "import numerical_sdk, research_ml_market_features\n"
                  "from math_resource_budget import BudgetCounter\n")
        self.assertEqual(foreign_imports(source, {
            "market_data", "market_math", "history_scientific_worker",
            "numerical_sdk", "research_ml_market_features", "math_resource_budget",
        }), [
            (1, "market_data.cli"), (2, "market_math"), (3, "history_scientific_worker"),
            (4, "numerical_sdk"), (4, "research_ml_market_features"),
            (5, "math_resource_budget"),
        ])

    def test_relative_peer_named_modules_still_allowed(self):
        self.assertEqual(foreign_imports("from .market_data import view\nfrom . import numerical_sdk\n",
                                         {"market_data", "numerical_sdk"}), [])


    def test_inventory_from_wheel_bytes_and_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            wheels = {}
            for distribution, module in (("math-sdk", "new_math_root"),
                                         ("market-data", "new_grid_root")):
                path = Path(tmp) / (distribution + ".whl")
                prefix = distribution.replace("-", "_") + "-1.dist-info/"
                files = {module + "/__init__.py": "", prefix + "METADATA":
                         "Name: " + distribution + "\n", prefix + "top_level.txt": module + "\n"}
                record = prefix + "RECORD"
                files[record] = "".join(p + ",,\n" for p in (*files, record))
                with zipfile.ZipFile(path, "w") as archive:
                    for p, content in files.items():
                        archive.writestr(p, content)
                wheels[distribution] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            inventory = foreign_inventory(wheels)
            self.assertEqual(inventory, LEGACY_FOREIGN | {"new_math_root", "new_grid_root"})
            self.assertEqual(foreign_imports("import new_grid_root\nfrom new_math_root import x\n", inventory),
                             [(1, "new_grid_root"), (2, "new_math_root")])
            with self.assertRaisesRegex(AssertionError, "SHA256 mismatch"):
                wheel_roots(path, "0" * 64, distribution)
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("unlisted.py", "")
            with self.assertRaisesRegex(AssertionError, "RECORD does not match"):
                wheel_roots(path, hashlib.sha256(path.read_bytes()).hexdigest(), distribution)

    def test_missing_peer_lock_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(AssertionError, "MATH_S_PEER_WHEELS"):
                pinned_foreign()
        with self.assertRaisesRegex(AssertionError, "both pinned"):
            foreign_inventory({})


class PinnedWheelTests(unittest.TestCase):
    def test_actual_peer_wheels(self):
        inventory = pinned_foreign()
        wheels = json.loads(os.environ["MATH_S_PEER_WHEELS"])
        math_roots = wheel_roots(wheels["math-sdk"]["path"], wheels["math-sdk"]["sha256"], "math-sdk")
        grid_roots = wheel_roots(wheels["market-data"]["path"], wheels["market-data"]["sha256"], "market-data")
        self.assertTrue({"math_backtest", "math_paper", "math_research", "market_compute_api",
                         "market_math", "history_scientific_worker", "numerical_sdk",
                         "research_ml_market_features", "math_resource_budget"} <= math_roots)
        self.assertIn("market_data", grid_roots)
        self.assertEqual(inventory, LEGACY_FOREIGN | math_roots | grid_roots)
        print("FOREIGN inventory:", json.dumps(sorted(inventory)))


class InstalledOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not sys.flags.isolated:
            raise AssertionError("Use python -I in a clean installed environment")
        cls.foreign = pinned_foreign()
        cls.dist = metadata.distribution("unified-terminan")
        roots = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
        cls.sources = [Path(cls.dist.locate_file(p)).resolve() for p in cls.dist.files or ()
                       if str(p).startswith("terminan/") and p.suffix == ".py"]
        if not cls.sources or not all(any(p.is_relative_to(r) for r in roots) for p in cls.sources):
            raise AssertionError("Terminan must resolve from installed distribution RECORD")
        spec = util.find_spec("terminan")
        if not spec or Path(spec.origin).resolve() not in cls.sources:
            raise AssertionError("Terminan import is not from its installed distribution")
        leaked = sorted(name for name in cls.foreign if util.find_spec(name) is not None)
        if leaked:
            raise AssertionError(f"Foreign runtime modules installed: {leaked}")


class WebIsolationTests(InstalledOnly):
    def test_no_static_foreign_imports_in_installed_runtime(self):
        found = [(str(p), line, name) for p in self.sources
                 for line, name in foreign_imports(p.read_text(encoding="utf-8"), self.foreign)]
        self.assertEqual(found, [], "Direct imports must move to the admitted service boundary")

    def test_peerless_http_handler_remains_read_only(self):
        from http.server import ThreadingHTTPServer
        from terminan.server import Handler
        env = {k: v for k, v in os.environ.items() if not k.startswith("TERMINAN_")}
        with patch.dict(os.environ, env, clear=True), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def get(path):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request("GET", path)
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()
                for path in ("/", "/monitor"):
                    status, body = get(path)
                    self.assertEqual(status, 200)
                    self.assertTrue(body)
                status, raw = get("/api/status")
                self.assertEqual(status, 200)
                body = json.loads(raw)
                self.assertIs(body["control_enabled"], False)
                self.assertEqual(body["mode"], "READ_ONLY")
                self.assertEqual(body["grid_source"]["connection"], "NOT_CONFIGURED")
                self.assertIs(body["grid_source"]["execution_authority"], False)
                for path in ("/api/compute/jobs", "/api/grid/health"):
                    status, raw = get(path)
                    self.assertEqual(status, 200)
                    body = json.loads(raw)
                    self.assertEqual(body["state"], "NOT_CONFIGURED")
                    self.assertIsNone(body["data"])
            finally:
                server.shutdown()
                thread.join(timeout=5)


# r85 debt inventory: exact installed source path, line, module, statement.
# This is NOT an isolation allowlist. Retired in r104: every site below now
# calls the Math service through terminan.math_client, so the installed
# inventory must be empty; the list is kept as provenance of what was removed.
KNOWN_R85_IMPORTS = (
    ("terminan/levels.py", 153, "market_compute_api", "from market_compute_api import TIMEFRAME_LEVELS_ABI, untouched_timeframe_levels"),
    ("terminan/contracts.py", 80, "market_profile_math", "from market_profile_math import volume_profile_poc"),
    ("terminan/paper.py", 127, "market_compute_api", "from market_compute_api import compute_batch"),
    ("terminan/companion/liquidity.py", 5, "market_profile_math", "from market_profile_math import large_liquidity_levels"),
    ("terminan/companion/core.py", 5, "market_profile_math", "from market_profile_math import price_bucket, volume_profile_poc, untouched_decimal_levels, flow_window_metrics, wall_turnover_ratios"),
    ("terminan/companion/wall_tracker.py", 6, "market_profile_math", "from market_profile_math import wall_notional"),
    ("terminan/companion/tape_velocity.py", 6, "market_profile_math", "from market_profile_math import tape_velocity_metrics"),
    ("terminan/companion/orderflow_metrics.py", 7, "market_profile_math", "from market_profile_math import orderflow_volume_metrics"),
    ("terminan/companion/footprint.py", 5, "market_profile_math", "from market_profile_math import price_bucket, volume_profile_poc, executed_volume_delta"),
    ("terminan/companion/orderflow_aggregation.py", 6, "market_compute_api", "from market_compute_api import STREAM_ABI, aggregate_orderflow_stream"),
)


def diagnostic_inventory(root, sources, foreign):
    found = []
    for path in sources:
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for line, name in foreign_imports(source, foreign):
            found.append((path.relative_to(root).as_posix(), line, name, lines[line - 1].strip()))
    return found


def require_known_debt(found):
    if sorted(found) != sorted(KNOWN_R85_IMPORTS):
        raise AssertionError("r85 SDK import inventory changed; review new, changed or retired sites: "
                             + repr(sorted(found)))


class DiagnosticInventoryTests(unittest.TestCase):
    def test_exact_inventory_only(self):
        require_known_debt(list(reversed(KNOWN_R85_IMPORTS)))
        for found in (KNOWN_R85_IMPORTS[:-1],
                      (*KNOWN_R85_IMPORTS, KNOWN_R85_IMPORTS[0]),
                      (*KNOWN_R85_IMPORTS[:-1], ("terminan/new.py", 1, "market_data", "import market_data")),
                      (*KNOWN_R85_IMPORTS[:-1], (*KNOWN_R85_IMPORTS[-1][:3], "from market_compute_api import other"))):
            with self.subTest(found=found[-1]), self.assertRaisesRegex(AssertionError, "inventory changed"):
                require_known_debt(found)

    def test_inventory_detects_extra_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "test.py"
            path.write_text("import market_data\nfrom market_compute_api import compute_batch\n", encoding="utf-8")
            self.assertEqual(diagnostic_inventory(root, [path], {"market_data", "market_compute_api"}),
                             [("test.py", 1, "market_data", "import market_data"),
                              ("test.py", 2, "market_compute_api", "from market_compute_api import compute_batch")])


class WebIsolationDiagnosticTests(WebIsolationTests):
    def test_no_static_foreign_imports_in_installed_runtime(self):
        root = Path(self.dist.locate_file("")).resolve()
        found = diagnostic_inventory(root, self.sources, self.foreign)
        self.assertEqual(found, [], "retired r85 import sites reappeared")
        retired = {(path, module) for path, _line, module, _statement in KNOWN_R85_IMPORTS}
        self.assertEqual(len(retired), len(KNOWN_R85_IMPORTS))
        print("API_ISOLATION=PASS; R85_KNOWN_IMPORTS=0 (10 retired)")


class CompanionIsolationTests(InstalledOnly):
    def test_companion_imports_without_math_wheel(self):
        # Import actual installed native entrypoint; not a native GUI launch.
        for name in ("terminan.companion.desktop", "terminan.companion.runtime"):
            with self.subTest(module=name):
                module = import_module(name)
                self.assertIn(Path(module.__file__).resolve(), self.sources)


if __name__ == "__main__":
    unittest.main()
