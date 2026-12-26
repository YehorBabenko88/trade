"""Every retained order book ZIP once -> one local file of minute rows per day.

    python -m strategy_audit.books <zip directory> <directory> [processes]

Below normal priority; a day is not started while the CPU is busy, because the
same machine may be collecting live data. Days already done are skipped, so the
command can be stopped and repeated. Days are taken spread over the whole range:
an unfinished run is a sample of all years, not the first of them.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
from math_research_methods import book_minutes  # noqa: E402

CPU_LIMIT = 75


def low_priority():
    if os.name != "nt":
        os.nice(10)
        return
    import psutil
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)


def one(source, target):
    import psutil
    while psutil.cpu_percent(1) > CPU_LIMIT:
        time.sleep(5)
    began = time.time()
    day = dt.datetime.fromisoformat(Path(source).stem).replace(tzinfo=dt.timezone.utc)
    rows = book_minutes.archive_minutes(source, int(day.timestamp() * 1000))
    part = f"{target}.{os.getpid()}.npz"
    np.savez_compressed(part, rows=np.array(rows, "f8"), columns=np.array(book_minutes.COLUMNS))
    os.replace(part, target)
    return Path(source).stem, len(rows), round(time.time() - began, 1)


def main(archive, directory, processes=3):
    target = Path(directory) / "book-minutes"
    target.mkdir(parents=True, exist_ok=True)
    low_priority()
    todo = [z for z in sorted(Path(archive).glob("????-??-??.zip")) if not (target / f"{z.stem}.npz").exists()]
    todo.sort(key=lambda z: (dt.date.fromisoformat(z.stem).toordinal() * 5 % 16, z.stem))
    with ProcessPoolExecutor(processes, initializer=low_priority) as pool:
        jobs = {pool.submit(one, str(z), str(target / f"{z.stem}.npz")): z.stem for z in todo}
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:  # one unreadable day must not end the others; it stays undone
                print("FAILED", jobs[f], repr(exc)[:200], flush=True)


def load(directory):
    """All days in one: {column: array}, in order of time."""
    files = sorted((Path(directory) / "book-minutes").glob("????-??-??.npz"))
    parts = []
    for f in files:
        with np.load(f) as z:
            if tuple(z["columns"]) != book_minutes.COLUMNS:
                raise ValueError(f"{f.name}: other columns")
            parts.append(z["rows"])
    rows = np.concatenate(parts)
    return dict(zip(book_minutes.COLUMNS, rows.T))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], *(int(x) for x in sys.argv[3:4]))
