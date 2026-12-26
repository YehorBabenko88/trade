"""``python -m math_backtest``: single Grid-scheduled backtest job entry point.

``run-job`` (contract ``math.backtest.job.v1`` -> ``math.backtest.result.v1``,
see ``math_backtest.contract``)::

    python -m math_backtest run-job --request R --history-dir D --result OUT

``run-experiment`` (``math.experiment.job.v1`` -> ``math.experiment.job.result.v1``,
see ``math_backtest.research.experiment_job``) has the same arguments, files
and exit codes; it runs one experiment-protocol evaluation (Grid job
``math.experiment.v1``).

``journal-step`` and ``journal-patterns`` (see ``math_backtest.journal``) and
``journal-density-day`` (see ``math_backtest.density_bounce``) read their input
files from ``--dir`` and write their results there, with the same exit codes; a
refused request writes no ``result.json``.

Reads ``R`` and ``D/<SYMBOL>.json`` (regular files, symlinks refused) and writes
only ``OUT``. Exit codes:

* 0: ``OUT`` written with ``status="COMPLETED"``.
* 2: input refused; ``OUT`` written with ``status="FAILED"`` and an error code.
  Also 2 with nothing written when ``OUT`` itself is unusable (inside the
  history dir, the request path, a symlink, a directory, or its parent is
  missing) or on command-line usage errors (argparse).
* anything else: crash; the caller may retry.
"""
import argparse
import os
import stat
import sys
import tempfile
from pathlib import Path

MAX_REQUEST_BYTES = 1 << 20
MAX_HISTORY_BYTES = 1 << 30


# On Windows the path-based os.lstat can report a different st_ctime_ns than
# os.fstat on the open handle for an unchanged file (observed by CODEX-F on
# hosted Windows: 8 of 40 and 12 of 100 fresh files). ctime is therefore not
# compared across the path/descriptor boundary there; identity (samestat),
# size and mtime still are, and descriptor-to-descriptor checks before and
# after the read keep ctime on every platform.
_PATH_CTIME_COMPARABLE = os.name != 'nt'


def _input_metadata(st):
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _path_metadata(st):
    return _input_metadata(st) if _PATH_CTIME_COMPARABLE else (st.st_size, st.st_mtime_ns)


def _read_regular(path, limit, *, budget=None):
    """Bytes of a regular, non-symlink file no larger than ``limit``; ``None`` if absent."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
        raise OSError(f'not a regular file within size limit: {path}')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > limit
                or not os.path.samestat(st, opened)
                or _path_metadata(st) != _path_metadata(opened)):
            raise OSError(f'input changed or is not a regular file within size limit: {path}')
        # Debit the exact opened-file size before allocating or decoding bytes.
        # Read no more than the admitted size; the existing final fstat detects
        # observable mutation. No second remaining-byte ledger is needed.
        if budget is not None:
            budget.charge('serialization', read_bytes=opened.st_size)
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            data = handle.read(opened.st_size)
        finished = os.fstat(fd)
        if (_input_metadata(opened) != _input_metadata(finished)
                or len(data) != finished.st_size):
            raise OSError(f'input changed while reading: {path}')
    finally:
        os.close(fd)
    if len(data) > limit:
        raise OSError(f'file exceeds size limit: {path}')
    return data


def _result_path_problem(result, request, history_dir):
    result_abs = Path(os.path.abspath(result))
    if os.path.islink(result_abs):
        return 'result path is a symlink'
    if result_abs.exists() and not result_abs.is_file():
        return 'result path is not a regular file'
    if not result_abs.parent.is_dir():
        return 'result directory does not exist'
    resolved = result_abs.parent.resolve() / result_abs.name
    history = Path(history_dir).resolve()
    if resolved == history or history in resolved.parents:
        return 'result path is inside the history directory'
    if resolved == Path(request).resolve():
        return 'result path is the request path'
    return None


def _write_result(path, data):
    # Replace the directory entry only after a complete durable write. Truncating
    # an existing inode can corrupt input hardlinks and destroy prior evidence
    # when a write/fsync fails halfway through.
    target = os.path.abspath(path)
    fd, temporary = tempfile.mkstemp(prefix='.math-result-', suffix='.tmp', dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def run_job(request_path, history_dir, result_path):
    """Implements ``run-job``; returns the process exit code."""
    from math_resource_budget import BudgetExceeded
    from .contract import (ContractError, canonical_result_bytes, failed_result, parse_json_strict,
                           sha256_hex, validate_request, new_job_budget,
                           _admit_history_rows, _execute_admitted_backtest, _request_digest)
    problem = _result_path_problem(result_path, request_path, history_dir)
    if problem:
        print(f'run-job: refused --result: {problem}', file=sys.stderr)
        return 2

    def refuse(request, code, **kw):
        _write_result(result_path, canonical_result_bytes(failed_result(request, code, **kw)))
        print(f'run-job: FAILED {code}', file=sys.stderr)
        return 2

    budget = new_job_budget()
    try:
        raw = _read_regular(request_path, MAX_REQUEST_BYTES, budget=budget)
    except (OSError, BudgetExceeded):
        raw = None
    if raw is None:
        return refuse(None, 'REQUEST_UNREADABLE', request_sha256=sha256_hex(b''))
    try:
        request = parse_json_strict(raw)
    except ContractError as exc:
        return refuse(None, exc.code, request_sha256=sha256_hex(raw))
    try:
        definition = validate_request(request)
    except ContractError as exc:
        return refuse(request, exc.code)
    histories, digests = {}, {}
    for symbol in sorted(request['symbols']):
        path = os.path.join(history_dir, f'{symbol}.json')
        try:
            data = _read_regular(path, MAX_HISTORY_BYTES, budget=budget)
        except (OSError, BudgetExceeded):
            return refuse(request, 'HISTORY_UNREADABLE')
        if data is None:
            return refuse(request, 'HISTORY_MISSING')
        try:
            doc = parse_json_strict(data)
            del data
            # Admit rows on the SAME ledger used for raw file bytes. Stop
            # immediately on exhaustion, before retaining another document
            # or reading/decoding a later symbol. No store is expanded yet.
            _admit_history_rows(doc, budget)
        except (ContractError, BudgetExceeded):
            return refuse(request, 'HISTORY_INVALID')
        histories[symbol] = doc
    result = _execute_admitted_backtest(request, histories, definition, _request_digest(request))
    _write_result(result_path, canonical_result_bytes(result))
    if result['status'] != 'COMPLETED':
        print(f"run-job: FAILED {result['error']}", file=sys.stderr)
        return 2
    return 0


def run_experiment(request_path, history_dir, result_path):
    """Implements ``run-experiment``; returns the process exit code."""
    from math_resource_budget import BudgetExceeded
    from .contract import ContractError, canonical_result_bytes, parse_json_strict, sha256_hex, new_job_budget, \
        _admit_history_rows
    from .research.experiment_job import envelope, run_experiment_job, validate_job
    from .research.experiment_protocol import ProtocolError
    problem = _result_path_problem(result_path, request_path, history_dir)
    if problem:
        print(f'run-experiment: refused --result: {problem}', file=sys.stderr)
        return 2

    def refuse(request, code, **kw):
        result = envelope(request if type(request) is dict else {}, 'FAILED', code, **kw)
        if 'request_sha256' in kw:
            result['request_sha256'] = kw['request_sha256']
        _write_result(result_path, canonical_result_bytes(result))
        print(f'run-experiment: FAILED {code}', file=sys.stderr)
        return 2

    budget = new_job_budget()
    try:
        raw = _read_regular(request_path, MAX_REQUEST_BYTES, budget=budget)
    except (OSError, BudgetExceeded):
        raw = None
    if raw is None:
        return refuse(None, 'REQUEST_UNREADABLE')
    try:
        request = parse_json_strict(raw)
        validate_job(request)
    except (ContractError, ProtocolError) as exc:
        return refuse(request if 'request' in locals() else None, getattr(exc, 'code', 'INVALID_REQUEST'))
    histories, digests = {}, {}
    for symbol in sorted(request['symbols']):
        path = os.path.join(history_dir, f'{symbol}.json')
        try:
            data = _read_regular(path, MAX_HISTORY_BYTES, budget=budget)
        except (OSError, BudgetExceeded):
            return refuse(request, 'HISTORY_UNREADABLE')
        if data is None:
            return refuse(request, 'HISTORY_MISSING')
        digests[symbol] = sha256_hex(data)
        try:
            doc = parse_json_strict(data)
            del data
            _admit_history_rows(doc, budget)
        except (ContractError, BudgetExceeded):
            return refuse(request, 'HISTORY_INVALID')
        histories[symbol] = doc
    result = run_experiment_job(request, histories, digests)
    _write_result(result_path, canonical_result_bytes(result))
    if result['status'] != 'COMPLETED':
        print(f"run-experiment: FAILED {result['error']}", file=sys.stderr)
        return 2
    return 0


def run_journal(command, directory):
    """Implements the ``journal-*`` commands; returns the exit code."""
    from .density_bounce import day_files
    from .tape_scalp import day_files as scalp_day_files
    from .rule_replay import run_files as rule_files
    from .journal import JournalError, pattern_files, step_files
    try:
        {'journal-step': step_files, 'journal-patterns': pattern_files, 'journal-density-day': day_files,
         'journal-scalp-day': scalp_day_files, 'journal-rule-replay': rule_files}[command](
            directory)
    except (OSError, ValueError, JournalError) as exc:
        print(f'{command}: refused: {exc}', file=sys.stderr)
        return 2
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m math_backtest")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run-job", help="run one math.backtest.job.v1 request (Grid job math.backtest.v1)")
    r.add_argument("--request", required=True)
    r.add_argument("--history-dir", required=True)
    r.add_argument("--result", required=True)
    e = sub.add_parser("run-experiment",
                       help="run one math.experiment.job.v1 request (Grid job math.experiment.v1)")
    e.add_argument("--request", required=True)
    e.add_argument("--history-dir", required=True)
    e.add_argument("--result", required=True)
    for name, module in (("journal-step", "journal"), ("journal-patterns", "journal"),
                         ("journal-density-day", "density_bounce"), ("journal-scalp-day", "tape_scalp"),
                         ("journal-rule-replay", "rule_replay")):
        j = sub.add_parser(name, help=f"strategy trade journal, see math_backtest.{module}")
        j.add_argument("--dir", required=True, help="private directory with the input files; outputs go there")
    args = parser.parse_args(argv)
    if args.command.startswith("journal-"):
        return run_journal(args.command, args.dir)
    if args.command == "run-experiment":
        return run_experiment(args.request, args.history_dir, args.result)
    return run_job(args.request, args.history_dir, args.result)


if __name__ == "__main__":
    raise SystemExit(main())
