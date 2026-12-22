"""CI-only executable negative witness for the installed scientific wheel verifier."""

import argparse
import importlib.util
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("expected_head")
    args = parser.parse_args()
    command = [sys.executable, str(Path(__file__).with_name("verify-scientific-wheel.py")),
               str(args.source.resolve()), args.expected_head]
    subprocess.run(command, check=True)
    spec = importlib.util.find_spec("history_scientific_worker")
    if spec is None or spec.origin is None:
        raise RuntimeError("installed worker missing")
    worker = Path(spec.origin).resolve()
    original = worker.read_bytes()
    try:
        worker.write_bytes(original + b"\n# CI inverse witness\n")
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if result.returncode == 0 or "ValueError: RECORD_MISMATCH:python/history_scientific_worker.py" not in result.stderr:
            raise RuntimeError(f"unexpected inverse result: {result.returncode}\n{result.stdout}\n{result.stderr}")
        print("INVERSE_REJECTED RECORD_MISMATCH:python/history_scientific_worker.py", flush=True)
    finally:
        worker.write_bytes(original)
    subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
