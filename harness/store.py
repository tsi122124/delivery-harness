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
CREATE TABLE IF NOT EXISTS live_versions (
    product_id  TEXT PRIMARY KEY,
    version     TEXT NOT NULL,
    app         TEXT NOT NULL DEFAULT 'refund_desk',
    policy      TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id  TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    stage       TEXT NOT NULL,
    harness     TEXT NOT NULL,
    model       TEXT NOT NULL,
    tokens      INTEGER NOT NULL DEFAULT 0,
    cost_usd    REAL NOT NULL DEFAULT 0,
    seconds     REAL NOT NULL,
    outcome     TEXT NOT NULL,
    commit_sha  TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    at          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id  TEXT PRIMARY KEY,
    body_hash   TEXT NOT NULL,
    state       TEXT NOT NULL,
    result      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    ticket_id   TEXT NOT NULL,
    plan        TEXT NOT NULL,
    state       TEXT NOT NULL,
    summary     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    ticket_id   TEXT PRIMARY KEY,
    text_hash   TEXT NOT NULL,
    answer      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""

PENDING = "pending"
EXECUTING = "executing"

IN_PROGRESS = "in_progress"
DONE = "done"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ApprovalClaim:
    """The outcome of claiming an approval decision.

    outcome is one of:
      new      this caller must carry out the plan, then call finish_approval
      done     already carried out; summary holds what was done
      busy     another caller is carrying it out right now
      unknown  this desk never asked for that approval
    """

    outcome: str
    ticket_id: str = ""
    plan: dict[str, Any] | None = None
    summary: str = ""


@dataclass(frozen=True)
class Claim:
    """The outcome of claiming a request_id.

    outcome is one of:
      new   this caller owns the request and must do the work, then call finish_delivery
      done  the request was already answered; result holds the stored answer
      busy  another caller is working on it right now; wait and claim again

    body_matches is False when a repeat's body differs from the first copy's. Sim Hours
    marks its own repeats this way (payload.repeat_of), so it is logged, not refused.
    """

    outcome: str
    result: dict[str, Any] | None = None
    body_matches: bool = True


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

    def orders_for_product(self, product_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE product_id = ? ORDER BY created_at", (product_id,)
            ).fetchall()
        return [self._order_dict(row) for row in rows]

    def update_order(self, order_id: str, *, state: str, stage: str, note: str, release: str | None = None) -> None:
        """Move an order to a new state. release is the live version string, such as "1.0.0"."""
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

    # --- ledger -------------------------------------------------------------

    def add_ledger_row(self, *, product_id: str, order_id: str, stage: str, seconds: float, outcome: str,
                       harness: str = "tsion-harness", model: str = "none", tokens: int = 0,
                       cost_usd: float = 0.0, commit_sha: str = "", note: str = "") -> None:
        """Record one stage run: what ran, on which harness and model, what it cost and how it ended."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO ledger (product_id, order_id, stage, harness, model, tokens, cost_usd, seconds, outcome, "
                "commit_sha, note, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (product_id, order_id, stage, harness, model, tokens, cost_usd, round(seconds, 3), outcome,
                 commit_sha, note, _now()),
            )

    def ledger_rows(self, product_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ledger WHERE product_id = ? ORDER BY id", (product_id,)).fetchall()
        return [dict(row) for row in rows]

    # --- live versions ----------------------------------------------------

    def set_live(self, product_id: str, version: str, policy: str, order_id: str, app: str = "refund_desk") -> None:
        """Point the product's traffic at a version. One atomic write, so every delivery
        sees either the old version or the new one, never something in between."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO live_versions (product_id, version, app, policy, order_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(product_id) DO UPDATE SET version = excluded.version, "
                "app = excluded.app, policy = excluded.policy, order_id = excluded.order_id, "
                "updated_at = excluded.updated_at",
                (product_id, version, app, policy, order_id, _now()),
            )

    def live_products(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._conn.execute("SELECT * FROM live_versions ORDER BY product_id")]

    def get_live(self, product_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM live_versions WHERE product_id = ?", (product_id,)).fetchone()
        return dict(row) if row else None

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
        body_matches = row["body_hash"] == body_hash
        if row["state"] == DONE:
            return Claim("done", json.loads(row["result"]), body_matches)
        return Claim("busy", body_matches=body_matches)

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

    def save_approval(self, approval_id: str, ticket_id: str, plan: dict[str, Any]) -> None:
        """Remember the decision that waits for approval. A repeat request keeps the first plan."""
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO approvals (approval_id, ticket_id, plan, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(approval_id) DO NOTHING",
                (approval_id, ticket_id, json.dumps(plan), PENDING, now, now),
            )

    def claim_approval(self, approval_id: str) -> ApprovalClaim:
        """Only one caller can ever move an approval from pending to executing."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE approvals SET state = ?, updated_at = ? WHERE approval_id = ? AND state = ?",
                (EXECUTING, _now(), approval_id, PENDING),
            )
            row = self._conn.execute(
                "SELECT ticket_id, plan, state, summary FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            return ApprovalClaim("unknown")
        if cursor.rowcount == 1:
            return ApprovalClaim("new", row["ticket_id"], json.loads(row["plan"]))
        if row["state"] == DONE:
            return ApprovalClaim("done", row["ticket_id"], summary=row["summary"])
        return ApprovalClaim("busy", row["ticket_id"])

    def finish_approval(self, approval_id: str, summary: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE approvals SET state = ?, summary = ?, updated_at = ? WHERE approval_id = ?",
                               (DONE, summary, _now(), approval_id))

    def decision_for(self, ticket_id: str, text_hash: str) -> dict[str, Any] | None:
        """The answer already given for this ticket with this text, if any."""
        with self._lock:
            row = self._conn.execute("SELECT text_hash, answer FROM decisions WHERE ticket_id = ?",
                                     (ticket_id,)).fetchone()
        if row is None or row["text_hash"] != text_hash:
            return None
        return json.loads(row["answer"])

    def save_decision(self, ticket_id: str, text_hash: str, answer: dict[str, Any]) -> None:
        """One ticket, one decision: a ticket delivered again with the same text gets this answer."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO decisions (ticket_id, text_hash, answer, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ticket_id) DO UPDATE SET text_hash = excluded.text_hash, answer = excluded.answer",
                (ticket_id, text_hash, json.dumps(answer), _now()),
            )

    def release_approval(self, approval_id: str) -> None:
        """After a crash mid-way, let the next copy of the event carry the plan out (keys stop double pay)."""
        with self._lock, self._conn:
            self._conn.execute("UPDATE approvals SET state = ?, updated_at = ? WHERE approval_id = ? AND state = ?",
                               (PENDING, _now(), approval_id, EXECUTING))

