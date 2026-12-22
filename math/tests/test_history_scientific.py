"""Real stdio integration: installed bundle when present, explicit source otherwise."""
import copy
import importlib.metadata
import importlib.util
import json
import io
import time
from types import SimpleNamespace
import os
import pathlib
import shutil
import subprocess
import sys
import unittest
import tempfile
from unittest.mock import Mock, patch
from test_history_timed import request

ROOT = pathlib.Path(__file__).resolve().parents[1]


def joint_request():
    def edge(a, b, port='x'):
        return {'from': {'node': a, 'port': 'value'}, 'to': {'node': b, 'port': port}}
    return {'schema': 'math.history.scientific.request.v1', 'history': request(),
            'graph': {'nodes': [
                {'id': 'formula', 'kind': 'formula', 'expression': 'x*2', 'outputUnit': 'USDT/BTC'},
                {'id': 'model_a', 'kind': 'model', 'model': 'affine', 'parameters': {'gain': 2, 'offset': 0}},
                {'id': 'model_b', 'kind': 'model', 'model': 'affine', 'parameters': {'gain': 3, 'offset': 0}},
                {'id': 'combination', 'kind': 'sum'}, {'id': 'comparison', 'kind': 'compare'}],
                'edges': [edge('history', 'formula'), edge('history', 'model_a'), edge('history', 'model_b'),
                          edge('model_a', 'combination', 'a'), edge('model_b', 'combination', 'b'),
                          edge('formula', 'comparison', 'a'), edge('model_a', 'comparison', 'b')],
                'outputs': [{'node': 'formula', 'port': 'value'}, {'node': 'combination', 'port': 'value'},
                            {'node': 'comparison', 'port': 'mae'}]}}


def run(q, *, source=False, env=None):
    node = shutil.which('node')
    if not node:
        raise AssertionError("Node executable is required for joint Math tests")
    spec = importlib.util.find_spec("history_scientific_worker")
    checkout_worker = ROOT / 'python/history_scientific_worker.py'
    if not source and sys.flags.isolated:
        dist = importlib.metadata.distribution('math-sdk')
        expected = pathlib.Path(dist.locate_file('history_scientific_worker.py')).resolve()
        if (spec is None or spec.origin is None or
                pathlib.Path(spec.origin).resolve() != expected or
                not any(str(entry) == 'history_scientific_worker.py' for entry in dist.files or ())):
            raise AssertionError('installed joint worker origin/RECORD mismatch')
        # Reuse M's installed boundary witness: the JS closure and the actual
        # worker-selected runner must come from the same distribution RECORD.
        from test_market_compute_operation_route_fence import require_installed_provenance
        require_installed_provenance()
    if source or spec is None or pathlib.Path(spec.origin).resolve() == checkout_worker.resolve():
        command = [sys.executable, '-I', '-S', '-B', str(checkout_worker), node]
    else:
        command = [sys.executable, '-I', '-B', '-m', 'history_scientific_worker', node]
    with tempfile.TemporaryDirectory() as cwd:
        return subprocess.run(command, input=json.dumps(q).encode(), capture_output=True,
                              timeout=15, cwd=cwd, env=env)


class JointContract(unittest.TestCase):
    @unittest.skipUnless(sys.flags.isolated, "requires installed python -I")
    def test_installed_joint_refuses_foreign_or_unrecorded_js_runner(self):
        import history_scientific_worker as worker

        q = joint_request()
        baseline = run(q)
        self.assertEqual(baseline.returncode, 0, baseline.stderr.decode())
        runner = worker._runner().resolve()
        checkout_runner = ROOT / "scripts/history/scientific-stdio.mjs"
        self.assertNotEqual(runner, checkout_runner.resolve())
        with patch.object(worker, "_runner", return_value=checkout_runner):
            with self.assertRaisesRegex(RuntimeError, "installed scientific worker selected a foreign bundle"):
                run(q)

        dist = importlib.metadata.distribution("math-sdk")
        records = list(dist.files or ())
        filtered = [entry for entry in records
                    if pathlib.Path(dist.locate_file(entry)).resolve() != runner]
        self.assertEqual(len(records) - len(filtered), 1)
        # Use the actual installed RECORD minus exactly its runner entry.
        # No writes to the wheel, site-packages, or source checkout.
        unrecorded = Mock(wraps=dist)
        unrecorded.files = filtered
        with patch.object(importlib.metadata, "distribution", return_value=unrecorded):
            with self.assertRaisesRegex(RuntimeError, "module absent from installed distribution RECORD"):
                run(q)
        restored = run(q)
        self.assertEqual(restored.returncode, 0, restored.stderr.decode())
        self.assertEqual(restored.stdout, baseline.stdout)

    def test_actual_child_does_not_generate_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            staged = pathlib.Path(directory)
            shutil.copytree(ROOT / 'python', staged / 'python',
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            with patch(__name__ + '.ROOT', staged):
                result = run({}, source=True)
            self.assertEqual(result.returncode, 1, result.stderr.decode())
            self.assertEqual(result.stdout, b'')
            self.assertEqual(result.stderr, b'JOINT_REQUEST_REJECTED' + os.linesep.encode('ascii'))
            self.assertEqual(list(staged.rglob('*.pyc')), [])
            self.assertEqual(list(staged.rglob('*.pyo')), [])

    def test_real_composition_preserves_clocks_and_forecast_parity(self):
        q = joint_request()
        q['history']['rows'][-1]['available_at_ms'] += 500
        q['history']['decision_ms'] += 500
        r = run(q)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        out = json.loads(r.stdout)
        self.assertEqual(out['schema'], 'math.history.scientific.result.v1')
        self.assertEqual(out['scientific']['outputs'][0]['values'][:3], [202, 202.2, 202.4])
        for actual, expected in zip(out['scientific']['outputs'][1]['values'][:3], [505, 505.5, 506]):
            self.assertAlmostEqual(actual, expected, places=12)
        self.assertEqual(out['scientific']['outputs'][2]['values'], [0])
        self.assertEqual(out['scientific']['outputs'][0]['timestamps'][-1], 2400000)
        self.assertEqual(out['scientific']['outputs'][0]['availableAt'][-1], 2400500)
        self.assertEqual(out['history']['forecast_target_event_end_ms'], 2460000)
        self.assertEqual(out['history']['dataset_id'], 'c' * 64)
        self.assertEqual(out['provenance']['rows'], q['history']['rows'])
        self.assertFalse(out['trading_authorized'])

    def test_selected_entrypoint_matches_explicit_source(self):
        q = joint_request()
        source = run(q, source=True)
        selected = run(q)
        self.assertEqual(source.returncode, 0, source.stderr.decode())
        self.assertEqual(selected.returncode, 0, selected.stderr.decode())
        self.assertEqual(selected.stdout, source.stdout)

    def test_inherited_node_preload_cannot_replace_engine(self):
        q = joint_request()
        def measured(label, **kwargs):
            start = time.perf_counter()
            try:
                result = run(q, **kwargs)
            except subprocess.TimeoutExpired:
                print(f"JOINT_TIMING platform={sys.platform} case={label} outer_timeout elapsed_s={time.perf_counter()-start:.6f}", flush=True)
                raise
            print(f"JOINT_TIMING platform={sys.platform} case={label} rc={result.returncode} elapsed_s={time.perf_counter()-start:.6f}", flush=True)
            return result
        baseline = measured("baseline")
        self.assertEqual(baseline.returncode, 0, baseline.stderr.decode())
        with tempfile.TemporaryDirectory() as directory:
            missing = pathlib.Path(directory) / "missing-preload.cjs"
            actual = measured("preload_negative", env={**os.environ, "NODE_OPTIONS": f'--require "{missing}"'})
            path_control = measured("node_path_negative", env={**os.environ, "NODE_PATH": str(missing.parent)})
        self.assertEqual(actual.returncode, 0, actual.stderr.decode())
        self.assertEqual(actual.stdout, baseline.stdout)
        self.assertEqual(path_control.returncode, 0, path_control.stderr.decode())
        self.assertEqual(path_control.stdout, baseline.stdout)

    def test_joint_timeout_is_typed_and_does_not_leak_child_output(self):
        import history_scientific_worker as worker

        q = joint_request()
        for case, effect, expected_code, expected_error in [
            ("timeout", subprocess.TimeoutExpired(["private-command"], 8,
                output=b"private partial stdout", stderr=b"private child stderr"),
             2, "JOINT_SCIENTIFIC_TIMEOUT"),
            ("engine_rejection", subprocess.CompletedProcess(["private-command"], 1,
                stdout=b"private partial stdout", stderr=b"private child stderr"),
             1, "JOINT_REQUEST_REJECTED"),
            ("os_error", OSError("private path"), 1, "JOINT_REQUEST_REJECTED"),
        ]:
            with self.subTest(case=case):
                inp = SimpleNamespace(buffer=io.BytesIO(json.dumps(q).encode()))
                out = SimpleNamespace(buffer=io.BytesIO())
                err = io.StringIO()
                with patch.object(sys, "stdin", inp), patch.object(sys, "stdout", out), \
                     patch.object(sys, "stderr", err), patch.object(sys, "argv", ["worker", sys.executable]), \
                     patch.dict(os.environ, {"NODE_OPTIONS": "private-preload", "NODE_PATH": "private-path"}), \
                     patch.object(worker, "_runner", return_value=pathlib.Path(__file__)), \
                     patch.object(worker.subprocess, "run") as child:
                    # Error mapping is under test, not bundle discovery: source and
                    # installed layouts must reach the mocked child identically.
                    if isinstance(effect, Exception):
                        child.side_effect = effect
                    else:
                        child.return_value = effect
                    code = worker.main()
                self.assertEqual(code, expected_code)
                self.assertEqual(out.buffer.getvalue(), b"")
                self.assertEqual(err.getvalue(), expected_error + "\n")
                child.assert_called_once()
                self.assertEqual(child.call_args.kwargs["timeout"], 8)
                self.assertFalse({"NODE_OPTIONS", "NODE_PATH"} &
                                 {key.upper() for key in child.call_args.kwargs["env"]})

    @unittest.skipUnless(sys.flags.isolated, "requires installed python -I")
    def test_native_joint_timeout_reaps_node_and_keeps_malformed_distinct(self):
        import history_scientific_worker as worker
        from test_market_compute_operation_route_fence import require_installed_provenance

        require_installed_provenance()
        node = shutil.which("node")
        self.assertIsNotNone(node)
        clean = {k: v for k, v in os.environ.items()
                 if k.upper() not in {"NODE_OPTIONS", "NODE_PATH"}}
        version = subprocess.run([node, "--version"], env=clean, capture_output=True,
                                 timeout=8, check=True).stdout.decode().strip()
        print(f"JOINT_NATIVE platform={sys.platform} node={version}", flush=True)

        # Deliberately substitute ONLY a controlled synthetic runner after verifying
        # installed provenance. The actual Node executable, subprocess deadline,
        # worker request validation and stdio refusal path are exercised.
        with tempfile.TemporaryDirectory() as directory:
            directory = pathlib.Path(directory)
            runner = directory / "hang.mjs"
            marker = directory / "started.txt"
            runner.write_text(
                'import {writeFileSync} from "node:fs";\n'
                'if (process.env.NODE_OPTIONS || process.env.NODE_PATH) process.exit(91);\n'
                'writeFileSync(new URL("started.txt", import.meta.url), String(process.pid));\n'
                'process.stdout.write("private partial stdout");\n'
                'process.stderr.write("private partial stderr");\n'
                'setInterval(() => {}, 1000);\n', encoding="utf-8")
            children = []
            real_popen = subprocess.Popen

            def record(*args, **kwargs):
                child = real_popen(*args, **kwargs)
                children.append(child)
                return child

            def invoke(q):
                inp = SimpleNamespace(buffer=io.BytesIO(json.dumps(q).encode()))
                out = SimpleNamespace(buffer=io.BytesIO())
                err = io.StringIO()
                start = time.perf_counter()
                with patch.object(sys, "stdin", inp), patch.object(sys, "stdout", out), \
                     patch.object(sys, "stderr", err), patch.object(sys, "argv", ["worker", node]), \
                     patch.object(worker, "_runner", return_value=runner), \
                     patch.dict(os.environ, {"NODE_OPTIONS": '--require missing-preload.cjs',
                                             "NODE_PATH": str(directory)}), \
                     patch.object(subprocess, "Popen", side_effect=record):
                    code = worker.main()
                return code, out.buffer.getvalue(), err.getvalue(), time.perf_counter() - start

            timeout = invoke(joint_request())
            print(f"JOINT_NATIVE case=forced_timeout elapsed_s={timeout[3]:.6f} rc={timeout[0]} stdout_bytes={len(timeout[1])}", flush=True)
            self.assertEqual(len(children), 1)
            self.assertEqual(int(marker.read_text(encoding="utf-8")), children[0].pid)
            self.assertIsNotNone(children[0].poll(), "Node child must have terminated")
            self.assertEqual(timeout[:3], (2, b"", "JOINT_SCIENTIFIC_TIMEOUT\n"))
            malformed = invoke({})
            print(f"JOINT_NATIVE case=malformed elapsed_s={malformed[3]:.6f} rc={malformed[0]} stdout_bytes={len(malformed[1])}", flush=True)
            self.assertEqual(malformed[:3], (1, b"", "JOINT_REQUEST_REJECTED\n"))
            self.assertEqual(len(children), 1, "invalid request must not spawn Node")

    def test_injected_source_stale_incomplete_future_train_and_model_reject(self):
        changes = [lambda q: q['graph']['nodes'].append({'id': 'evil', 'kind': 'source'}),
                   lambda q: q['history']['rows'][0].update(available_at_ms=999999999),
                   lambda q: q['history']['rows'][0].update(watermark_ms=0),
                   lambda q: q['history'].update(decision_ms=2460001),
                   lambda q: q['history'].update(train_end_ms=60000),
                   lambda q: q['history'].update(model_version='forged'),
                   lambda q: q['history']['source'].update(source_revision='wrong'),
                   lambda q: q['history']['rows'][0].update(source_receipt_hash='wrong')]
        for change in changes:
            q = joint_request(); change(q)
            with self.subTest(change=change):
                r = run(q)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, b'')

    def test_prefix_result_unchanged_when_unseen_suffix_changes(self):
        q = joint_request()
        q['history']['rows'] = q['history']['rows'][:30]
        q['history']['decision_ms'] = 1800000
        r = run(q)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        # Different later dataset snapshots share the same independently bound prefix.
        other = copy.deepcopy(q); other['history']['dataset_fingerprint'] = 'e' * 64
        r2 = run(other)
        self.assertEqual(r2.returncode, 0, r2.stderr.decode())
        a, b = json.loads(r.stdout), json.loads(r2.stdout)
        self.assertEqual(a['scientific'], b['scientific'])
        self.assertEqual(a['history']['forecast'], b['history']['forecast'])
