"""What the calculations live on, kept fresh without a hand: called by the service of the hypotheses between two rounds.

    python -m strategy_audit.upkeep run <directory>        (whatever is due; POSTGRES_DSN)

``book``      once a day: the minutes and seconds of the days whose archives have arrived since, and the table of the order book
``history``   every ``HISTORY`` days: the export of the minutes and of the hourly footprint, on which all calculations stand
``news``      once a day: the files of GDELT that are missing, and all days as one table (``gdelt``); the chart is fed by the service ``news``
``economy``   once a day: yields, dollar, VIX, liquidity from their offices (``economy``)
``observer``  once a day: ``observer.look``
``traders``   once a day, ten minutes: public positions of other traders (``traders``)
``winners``   every ``WINNERS`` days, twenty minutes: winners laid over losers for every strategy again (``winners_losers``)
``learning``  every ``LESSON`` days, hours: the model of all trades (``run_learning``); each round of the engine changes a journal, and a lesson a day left no time for rounds
``sources``   every ``WINNERS`` days, a quarter of an hour: news at the turning points, the strategies on news and on economics (``run_news``, ``run_economy``)
``conductor`` every ``WINNERS`` days, some hours: the choice among all strategies and its lessons again (``conductor``); a lesson cut off goes on where it was
``copying``   once a week: ``run_traders.assess`` again; only the days after a trader was first seen are an honest test, and they accumulate

Each step is a process of its own at low priority, one after another. A step that fails is told to the board and tried again after
``AGAIN`` hours; it does not keep the others from their turn. ``upkeep.json`` remembers when each was done.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

DAY, HISTORY, AGAIN, WINNERS, LESSON = 86_400, 6, 4, 30, 3


def archive_of(directory):
    return Path(directory).resolve().parent / "archive"


def steps(directory):
    """{name: (seconds between two times, [(module, arguments)])}."""
    d, archive = str(directory), archive_of(directory)
    return {"history": (HISTORY * DAY, [("data", "export", d), ("footprint_bars", "export", d, "1H")]),
            "channels": (HISTORY * DAY, [("run_channel_sweep", "publish", d)]),
            "learning": (LESSON * DAY, [("run_learning", "refresh", d)]),
            "book": (DAY, [("books", str(archive / "orderbook-history/BTCUSDT"), d, "1"), ("store_book", d), ("seconds", str(archive), d, "1")]),
            "news": (DAY, [("gdelt", "fetch", d), ("gdelt", "join", d)]),
            "economy": (DAY, [("economy", "fetch", d)]),
            "observer": (DAY, [("observer", "look", d)]),
            "traders": (DAY, [("traders", "collect", d, "10")]),
            "copying": (7 * DAY, [("run_traders", "assess", d)]),
            "sources": (WINNERS * DAY, [("run_news", "study", d), *((module, what, d) for module in ("run_news", "run_economy") for what in ("assess", "patterns", "report", "publish"))]),
            "conductor": (WINNERS * DAY, [("journal_export", d), ("winners_losers", "inputs", d), *(("conductor", what, d) for what in ("offers", "choose", "teach", "publish"))]),
            "winners": (WINNERS * DAY, [("winners_losers", "inputs", d), ("winners_losers", "assess", d), ("winners_losers", "publish", d)])}


def state_of(directory):
    f = Path(directory) / "upkeep.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def run(directory, now=time.time, call=subprocess.run, tell=None):
    """Does what is due. Returns the names of the steps that were done."""
    from . import needs
    done = []
    for name, (every, commands) in steps(directory).items():
        state = state_of(directory)
        last = state.get(name) or {}
        if now() - last.get("done", 0) < every or now() - last.get("failed", 0) < AGAIN * 3600:
            continue
        try:
            for module, *args in commands:
                call([sys.executable, "-m", f"strategy_audit.{module}", *args], check=True, timeout=(24 if name == "learning" else 3) * 3600)
            state[name] = {"done": now()}
            done.append(name)
        except (subprocess.SubprocessError, OSError) as exc:
            state[name] = {**last, "failed": now()}
            print("upkeep:", name, repr(exc)[:300], file=sys.stderr, flush=True)
            (tell or needs.fail)(directory, f"обслуживание: {name}", RuntimeError(type(exc).__name__))          # the command has local paths in it
        part = Path(directory) / "upkeep.json.part"
        part.write_text(json.dumps(state), encoding="utf-8")
        from . import data
        data.replace(part, Path(directory) / "upkeep.json")
    return done


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "run":
        raise SystemExit(__doc__)
    print("done:", *run(sys.argv[2]))
