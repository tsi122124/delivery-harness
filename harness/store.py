"""SQLite store: the harness's memory of orders and deliveries.

It is what makes repeats safe. An order_id is recorded once, and a request_id is
claimed before any work starts, so a retry, a duplicate relay message or a call
arriving during a version switch can never act twice.
"""

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id    TEXT PRIMARY KEY,
    run_id      TEXT,
    kind        TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    args        TEXT NOT NULL,
    state       TEXT NOT NULL,
    stage       TEXT NOT NULL,
    note        TEXT NOT NULL,
    release     TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id  TEXT PRIMARY KEY,
    body_hash   TEXT NOT NULL,
    state       TEXT NOT NULL,
    result      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""

IN_PROGRESS = "in_progress"
DONE = "done"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Claim:
    """The outcome of claiming a request_id.

    outcome is one of:
      new       this caller owns the request and must do the work, then call finish_delivery
      done      the request was already answered; result holds the stored answer
      busy      another caller is working on it right now; wait and claim again
      conflict  the same request_id arrived with a different body, which must never be answered
    """

    outcome: str
    result: dict[str, Any] | None = None


class Store:
    def __init__(self, path: Path | str) -> None:
        # One connection shared by the relay's tasks. The lock keeps each
        # read-then-write step atomic, and every step here takes milliseconds.
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    # --- orders ---------------------------------------------------------

    def record_order(self, order_id: str, run_id: str, kind: str, product_id: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert the order if it is new. Returns (order, created). A repeat returns the first order unchanged."""
        now = _now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT INTO orders (order_id, run_id, kind, product_id, args, state, stage, note, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', 'received', 'Order received', ?, ?) "
                "ON CONFLICT(order_id) DO NOTHING",
                (order_id, run_id, kind, product_id, json.dumps(args), now, now),
            )
            created = cursor.rowcount == 1
            row = self._conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return self._order_dict(row), created

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return self._order_dict(row) if row else None

    def update_order(self, order_id: str, *, state: str, stage: str, note: str, release: dict[str, Any] | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE orders SET state = ?, stage = ?, note = ?, release = COALESCE(?, release), updated_at = ? WHERE order_id = ?",
                (state, stage, note, json.dumps(release) if release is not None else None, _now(), order_id),
            )

    @staticmethod
    def _order_dict(row: sqlite3.Row) -> dict[str, Any]:
        order = dict(row)
        order["args"] = json.loads(order["args"])
        order["release"] = json.loads(order["release"]) if order["release"] else None
        return order

    # --- deliveries -----------------------------------------------------

    def claim_delivery(self, request_id: str, body_hash: str) -> Claim:
        """Claim a request_id before doing any work. Only one caller can ever get outcome 'new'."""
        now = _now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT INTO deliveries (request_id, body_hash, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING",
                (request_id, body_hash, IN_PROGRESS, now, now),
            )
            if cursor.rowcount == 1:
                return Claim("new")
            row = self._conn.execute(
                "SELECT body_hash, state, result FROM deliveries WHERE request_id = ?", (request_id,)
            ).fetchone()
        if row["body_hash"] != body_hash:
            return Claim("conflict")
        if row["state"] == DONE:
            return Claim("done", json.loads(row["result"]))
        return Claim("busy")

    def finish_delivery(self, request_id: str, result: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE deliveries SET state = ?, result = ?, updated_at = ? WHERE request_id = ?",
                (DONE, json.dumps(result), _now(), request_id),
            )

    def release_delivery(self, request_id: str) -> None:
        """Drop an unfinished claim after a crash in the handler, so the retry can do the work."""
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM deliveries WHERE request_id = ? AND state = ?", (request_id, IN_PROGRESS)
            )
