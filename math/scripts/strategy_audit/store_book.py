"""Minutes of the archived order book from ``book-minutes`` into the database.

    python -m strategy_audit.books <orderbook-history/SYMBOL> <directory>     (ZIP days -> minutes)
    python -m strategy_audit.store_book <directory> [SYMBOL]                  (POSTGRES_DSN)

Both skip the days that are done, so running them again adds only new days; a day whose file has another number
of minutes than the table is stored again as a whole.
Table ``orderbook_history_1m`` (Grid migration 82): depth near the price, walls,
and what was eaten or withdrawn in each minute. Unknown values are NULL.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

import numpy as np

MIN = 60_000


def rows(path, columns):
    """Tuples (minute start, values) of one day; the stored time is the minute's last snapshot."""
    with np.load(path) as z:
        names, x = [str(c) for c in z["columns"]], z["rows"]
    start = x[:, 0].astype("i8") // MIN * MIN
    values = x[:, [names.index(c) for c in columns]].tolist()
    return [(dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc), *(None if v != v else v for v in r)) for t, r in zip(start.tolist(), values)]


def minutes(path):
    with np.load(path) as z:
        return len(z["rows"])


def main(directory, symbol="BTCUSDT"):
    import psycopg
    with psycopg.connect(os.environ["POSTGRES_DSN"], autocommit=True) as con:
        columns = [r[0] for r in con.execute("""SELECT column_name FROM information_schema.columns
          WHERE table_schema=current_schema() AND table_name='orderbook_history_1m' ORDER BY ordinal_position""")][2:]
        done = dict(con.execute("SELECT (ts AT TIME ZONE 'UTC')::date,count(*) FROM orderbook_history_1m WHERE symbol=%s GROUP BY 1", (symbol,)).fetchall())
        files = [f for f in sorted((Path(directory) / "book-minutes").glob("????-??-??.npz")) if done.get(dt.date.fromisoformat(f.stem)) != minutes(f)]
        for k, f in enumerate(files, 1):
            day = dt.datetime.fromisoformat(f.stem).replace(tzinfo=dt.timezone.utc)
            with con.transaction():
                con.execute("DELETE FROM orderbook_history_1m WHERE symbol=%s AND ts>=%s AND ts<%s", (symbol, day, day + dt.timedelta(1)))
                with con.cursor().copy(f"COPY orderbook_history_1m(symbol,ts,{','.join(columns)}) FROM STDIN") as copy:
                    for r in rows(f, columns):
                        copy.write_row((symbol, *r))
            if k % 100 == 0 or k == len(files):
                print(f"{k}/{len(files)} days, last {f.stem}", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:3])
