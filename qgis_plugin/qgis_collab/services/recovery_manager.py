"""Durable local recovery store (SQLite).

* ``pending_ops`` - every mutation is written here *before* it is sent to
  the server and deleted only after the server confirms it.  After a crash,
  network loss or timeout the operation is replayed with the same
  operation ID, which the server deduplicates (no duplicate polygons).
* ``drafts`` - the vertices of an unfinished drawing, so it can be restored
  after a QGIS crash.

The database lives in the QGIS user profile directory; it contains
geometry and attributes but never keys or tokens.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..utils import logging as log

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_ops (
    op_id       TEXT PRIMARY KEY,
    server      TEXT NOT NULL,
    room_code   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    feature_id  TEXT,
    payload     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_pending_room ON pending_ops(server, room_code, created_at);
CREATE TABLE IF NOT EXISTS drafts (
    server      TEXT NOT NULL,
    room_code   TEXT NOT NULL,
    drawing_id  TEXT NOT NULL,
    class_id    TEXT,
    vertices    TEXT NOT NULL,
    updated_at  REAL NOT NULL,
    PRIMARY KEY (server, room_code)
);
"""

STATUS_PENDING = "pending"     # waiting to be sent / retried automatically
STATUS_FAILED = "failed"       # transient failure, will retry
STATUS_REJECTED = "rejected"   # server refused (validation/conflict): needs the user


@dataclass
class PendingOp:
    op_id: str
    server: str
    room_code: str
    kind: str  # create | update | delete | restore
    feature_id: Optional[str]
    payload: Dict[str, Any]
    status: str
    attempts: int
    last_error: Optional[str]
    created_at: float


class RecoveryManager:
    def __init__(self, path: Optional[str] = None) -> None:
        if path is None:
            from qgis.core import QgsApplication

            base = os.path.join(QgsApplication.qgisSettingsDirPath(), "qgis_collab")
            os.makedirs(base, exist_ok=True)
            path = os.path.join(base, "recovery.sqlite")
        self.path = path
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        try:
            self._db.close()
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------ operations
    def add(self, server: str, room_code: str, kind: str, op_id: str, payload: Dict[str, Any],
            feature_id: Optional[str] = None) -> None:
        now = time.time()
        self._db.execute(
            "INSERT OR REPLACE INTO pending_ops (op_id, server, room_code, kind, feature_id, payload, status, "
            "attempts, last_error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (op_id, server, room_code, kind, feature_id, json.dumps(payload), STATUS_PENDING, 0, None, now, now),
        )

    def mark(self, op_id: str, status: str, error: Optional[str] = None, bump: bool = True) -> None:
        self._db.execute(
            "UPDATE pending_ops SET status=?, last_error=?, attempts=attempts+?, updated_at=? WHERE op_id=?",
            (status, error, 1 if bump else 0, time.time(), op_id),
        )

    def update_payload(self, op_id: str, payload: Dict[str, Any]) -> None:
        self._db.execute("UPDATE pending_ops SET payload=?, updated_at=? WHERE op_id=?",
                         (json.dumps(payload), time.time(), op_id))

    def remove(self, op_id: str) -> None:
        self._db.execute("DELETE FROM pending_ops WHERE op_id=?", (op_id,))

    def get(self, op_id: str) -> Optional[PendingOp]:
        row = self._db.execute(
            "SELECT op_id, server, room_code, kind, feature_id, payload, status, attempts, last_error, created_at "
            "FROM pending_ops WHERE op_id=?", (op_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, server: str, room_code: str, statuses: Optional[List[str]] = None) -> List[PendingOp]:
        sql = ("SELECT op_id, server, room_code, kind, feature_id, payload, status, attempts, last_error, created_at "
               "FROM pending_ops WHERE server=? AND room_code=?")
        args: List[Any] = [server, room_code]
        if statuses:
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            args += statuses
        sql += " ORDER BY created_at"
        return [self._row(r) for r in self._db.execute(sql, args).fetchall()]

    def count(self, server: str, room_code: str) -> int:
        return self._db.execute("SELECT count(*) FROM pending_ops WHERE server=? AND room_code=?",
                                (server, room_code)).fetchone()[0]

    @staticmethod
    def _row(r) -> PendingOp:
        try:
            payload = json.loads(r[5])
        except ValueError:
            log.error(f"Corrupt pending operation {r[0]} in recovery store")
            payload = {}
        return PendingOp(r[0], r[1], r[2], r[3], r[4], payload, r[6], r[7], r[8], r[9])

    # ---------------------------------------------------------------- drafts
    def save_draft(self, server: str, room_code: str, drawing_id: str, class_id: Optional[str],
                   vertices: List[List[float]]) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO drafts (server, room_code, drawing_id, class_id, vertices, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (server, room_code, drawing_id, class_id, json.dumps(vertices), time.time()),
        )

    def load_draft(self, server: str, room_code: str) -> Optional[Dict[str, Any]]:
        row = self._db.execute("SELECT drawing_id, class_id, vertices, updated_at FROM drafts "
                               "WHERE server=? AND room_code=?", (server, room_code)).fetchone()
        if not row:
            return None
        return {"drawing_id": row[0], "class_id": row[1], "vertices": json.loads(row[2]), "updated_at": row[3]}

    def clear_draft(self, server: str, room_code: str) -> None:
        self._db.execute("DELETE FROM drafts WHERE server=? AND room_code=?", (server, room_code))
