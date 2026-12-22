"""Level-sync reconciliation journal in a local SQLite file (companion app state).

Formerly a table in Meta's own PostgreSQL schema. The journal only records
intent and outcome per (connection, symbol); it never stores market data.
Default path: ``%LOCALAPPDATA%/Terminan/companion/level_sync.sqlite3`` or
``~/.terminan/companion/level_sync.sqlite3``; override with
``TERMINAN_COMPANION_STATE``.
"""
from __future__ import annotations
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

DDL = """
CREATE TABLE IF NOT EXISTS level_sync_journal (
    connection_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    generation TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','verified','failed')),
    detail TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(connection_id,symbol)
);
"""

@dataclass(frozen=True)
class SyncRecord:
    connection_id: int
    symbol: str
    generation: str
    state: str
    detail: str


def default_path():
    root = os.environ.get("TERMINAN_COMPANION_STATE")
    if root:
        return Path(root) / "level_sync.sqlite3"
    base = os.environ.get("LOCALAPPDATA")
    base = Path(base) / "Terminan" if base else Path.home() / ".terminan"
    return base / "companion" / "level_sync.sqlite3"


class SyncJournal:
    def __init__(self, path=None):
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=FULL")
        return con

    def initialize(self):
        with self._lock:
            con = self._connect()
            try:
                con.executescript(DDL)
            finally:
                con.close()

    def mark(self, connection_id, symbol, generation, state, detail=""):
        if state not in ("pending", "verified", "failed"):
            raise ValueError("invalid journal state")
        with self._lock:
            con = self._connect()
            try:
                with con:
                    con.executescript(DDL)
                    con.execute("""
                        INSERT INTO level_sync_journal(connection_id,symbol,generation,state,detail)
                        VALUES (?,?,?,?,?)
                        ON CONFLICT(connection_id,symbol) DO UPDATE SET
                        generation=excluded.generation,state=excluded.state,
                        detail=excluded.detail,updated_at=CURRENT_TIMESTAMP
                    """, (connection_id, symbol, generation, state, detail))
            finally:
                con.close()

    def get(self, connection_id, symbol):
        with self._lock:
            con = self._connect()
            try:
                con.executescript(DDL)
                row = con.execute("""SELECT generation,state,detail FROM level_sync_journal
                                     WHERE connection_id=? AND symbol=?""", (connection_id, symbol)).fetchone()
            finally:
                con.close()
        return SyncRecord(connection_id, symbol, *row) if row else None
