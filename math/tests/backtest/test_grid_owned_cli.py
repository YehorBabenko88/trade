"""Grid is the only public scheduler; Math exposes one-job computation."""
import os
import subprocess
import sys
from pathlib import Path

import math_backtest
import pytest


def cli(*args, root):
    package_root = str(Path(math_backtest.__file__).resolve().parent.parent)
    env = dict(os.environ, MATH_BACKTEST_ROOT=str(root), PYTHONPATH=package_root)
    return subprocess.run(
        [sys.executable, '-B', '-m', 'math_backtest', *args],
        cwd=root.parent, env=env, capture_output=True, text=True, timeout=10,
    )


def test_public_help_lists_only_run_job(tmp_path):
    # Only one-job computations are public: run-job (math.backtest.v1) and
    # run-experiment (math.experiment.v1, one experiment-protocol fold). Both
    # are scheduled by Grid; Math has no scheduler entry point.
    root = tmp_path / 'legacy-state'
    result = cli('--help', root=root)
    assert result.returncode == 0
    # The journal commands are one computation each, too.
    assert '{run-job,run-experiment,journal-step,journal-patterns,journal-density-day,journal-scalp-day,journal-rule-replay}' in result.stdout
    assert 'worker' not in result.stdout and 'enqueue' not in result.stdout
    assert not root.exists()


@pytest.mark.parametrize('command', ['worker', 'enqueue'])
def test_retired_commands_not_even_help_entrypoints(tmp_path, command):
    root = tmp_path / 'legacy-state'
    result = cli(command, '--help', root=root)
    assert result.returncode == 2
    assert 'invalid choice' in result.stderr and 'run-job' in result.stderr
    assert not root.exists()


@pytest.mark.parametrize('args', [('worker',), ('enqueue', 'BTCUSDT', 'legacy_grid', '1.0')])
def test_retired_commands_preserve_legacy_state(tmp_path, args):
    root = tmp_path / 'legacy-state'
    root.mkdir()
    state = root / 'state.sqlite3'
    state.write_bytes(b'legacy-job-state-must-not-be-opened')
    result = cli(*args, root=root)
    assert result.returncode == 2
    assert 'invalid choice' in result.stderr and 'run-job' in result.stderr
    assert list(root.iterdir()) == [state]
    assert state.read_bytes() == b'legacy-job-state-must-not-be-opened'


def test_run_job_help_preserves_grid_contract(tmp_path):
    root = tmp_path / 'legacy-state'
    result = cli('run-job', '--help', root=root)
    assert result.returncode == 0
    assert all(flag in result.stdout for flag in ('--request', '--history-dir', '--result'))
    assert not root.exists()
