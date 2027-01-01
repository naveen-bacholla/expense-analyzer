"""One-at-a-time review queue for newly saved payments.

New expenses are enqueued. At most one review card is "shown" at a time.
Bulk arrivals (CSV upload, or more than one new payment at once) send a heads-up
with a Start review button instead of a card; the cards then go one by one.
Skipped cards stay pending on the transaction and can be re-reviewed later.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any

from app.services.expense_app import DEFAULT_STATE_DB


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class ReviewQueueStore:
    def __init__(self, db_path: Path | str = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS review_queue (
                    queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_id INTEGER NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'queued',
                    source_channel TEXT,
                    created_at TEXT NOT NULL,
                    shown_at TEXT,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS review_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_tx_id INTEGER,
                    awaiting_start INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                );
                INSERT OR IGNORE INTO review_state(id, active_tx_id, awaiting_start) VALUES (1, NULL, 0);
                """
            )
            cols = {r[1] for r in c.execute("PRAGMA table_info(review_state)")}
            for col in ("last_action", "last_tx_id", "last_waiting", "last_at"):
                if col not in cols:
                    c.execute(f"ALTER TABLE review_state ADD COLUMN {col} " + ("TEXT" if col in ("last_action", "last_at") else "INTEGER"))
            c.executescript(
                """
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10)
        c.row_factory = sqlite3.Row
        c.isolation_level = None
        return c

    def _state(self, c: sqlite3.Connection) -> sqlite3.Row:
        return c.execute("SELECT active_tx_id, awaiting_start FROM review_state WHERE id=1").fetchone()

    def _counts(self, c: sqlite3.Connection) -> dict[str, int]:
        rows = c.execute("SELECT status, COUNT(*) AS n FROM review_queue GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def _waiting(self, c: sqlite3.Connection) -> int:
        return c.execute("SELECT COUNT(*) FROM review_queue WHERE status='queued'").fetchone()[0]

    def status(self) -> dict[str, Any]:
        with self._conn() as c:
            st = self._state(c)
            last = c.execute("SELECT last_action, last_tx_id, last_waiting, last_at FROM review_state WHERE id=1").fetchone()
            return {"active_tx_id": st["active_tx_id"], "awaiting_start": bool(st["awaiting_start"]),
                    "waiting": self._waiting(c), "counts": self._counts(c),
                    "last_action": last["last_action"], "last_tx_id": last["last_tx_id"], "last_waiting": last["last_waiting"]}

    def enqueue(self, items: list[dict[str, Any]], bulk: bool = False) -> dict[str, Any]:
        now = _now()
        added = 0
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            for it in items:
                tx_id = int(it.get("transaction_id"))
                cur = c.execute(
                    "INSERT OR IGNORE INTO review_queue(transaction_id, status, source_channel, created_at) VALUES (?, 'queued', ?, ?)",
                    (tx_id, it.get("source_channel"), now),
                )
                added += cur.rowcount
            st = self._state(c)
            waiting = self._waiting(c)
            action = "none"
            tx_id = None
            if added and st["active_tx_id"] is None:
                if bulk or added > 1:
                    if not st["awaiting_start"]:
                        c.execute("UPDATE review_state SET awaiting_start=1, updated_at=? WHERE id=1", (now,))
                        action = "heads_up"
                    # already waiting for Start review: stay quiet, the heads-up covers it
                elif not st["awaiting_start"]:
                    row = c.execute("SELECT transaction_id FROM review_queue WHERE status='queued' ORDER BY queue_id LIMIT 1").fetchone()
                    if row:
                        tx_id = row["transaction_id"]
                        c.execute("UPDATE review_queue SET status='shown', shown_at=? WHERE transaction_id=?", (now, tx_id))
                        c.execute("UPDATE review_state SET active_tx_id=?, updated_at=? WHERE id=1", (tx_id, now))
                        action = "card"
            c.execute("UPDATE review_state SET last_action=?, last_tx_id=?, last_waiting=?, last_at=? WHERE id=1", (action, tx_id, waiting, now))
            c.execute("COMMIT")
            return {"action": action, "transaction_id": tx_id, "added": added, "waiting": waiting,
                    "active_tx_id": tx_id if action == "card" else st["active_tx_id"]}

    def _advance(self, c: sqlite3.Connection) -> dict[str, Any]:
        now = _now()
        row = c.execute("SELECT transaction_id FROM review_queue WHERE status='queued' ORDER BY queue_id LIMIT 1").fetchone()
        if row:
            tx_id = row["transaction_id"]
            c.execute("UPDATE review_queue SET status='shown', shown_at=? WHERE transaction_id=?", (now, tx_id))
            c.execute("UPDATE review_state SET active_tx_id=?, awaiting_start=0, updated_at=? WHERE id=1", (tx_id, now))
            return {"action": "card", "transaction_id": tx_id, "waiting": self._waiting(c)}
        c.execute("UPDATE review_state SET active_tx_id=NULL, awaiting_start=0, updated_at=? WHERE id=1", (now,))
        return {"action": "caught_up", "transaction_id": None, "waiting": 0}

    def start(self) -> dict[str, Any]:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            st = self._state(c)
            if st["active_tx_id"] is not None:
                res = {"action": "busy", "transaction_id": st["active_tx_id"], "waiting": self._waiting(c)}
            else:
                res = self._advance(c)
            c.execute("COMMIT")
            return res

    def resolve(self, transaction_id: int | None, outcome: str = "done") -> dict[str, Any]:
        """Mark the shown card done/skipped and return the next card (or caught_up).

        If transaction_id is not the card currently shown, nothing advances.
        """
        outcome = "skipped" if outcome == "skipped" else "done"
        now = _now()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            st = self._state(c)
            active = st["active_tx_id"]
            if active is None or (transaction_id is not None and int(transaction_id) != int(active)):
                c.execute("COMMIT")
                return {"action": "none", "transaction_id": None, "waiting": self._waiting(c), "active_tx_id": active}
            c.execute("UPDATE review_queue SET status=?, resolved_at=? WHERE transaction_id=?", (outcome, now, active))
            res = self._advance(c)
            c.execute("COMMIT")
            return res

    def requeue_skipped(self, transaction_ids: list[int] | None = None) -> dict[str, Any]:
        """Put skipped items back in the queue (optionally only those still pending)."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if transaction_ids is None:
                n = c.execute("UPDATE review_queue SET status='queued', resolved_at=NULL WHERE status='skipped'").rowcount
            else:
                n = 0
                for tx in transaction_ids:
                    n += c.execute("UPDATE review_queue SET status='queued', resolved_at=NULL WHERE transaction_id=? AND status IN ('skipped','done')", (int(tx),)).rowcount
                    n += c.execute("INSERT OR IGNORE INTO review_queue(transaction_id, status, created_at) VALUES (?, 'queued', ?)", (int(tx), _now())).rowcount
            c.execute("COMMIT")
        return {"requeued": n, **self.status()}

    def release_active(self) -> None:
        """Put the currently shown card back to queued (used when sending it failed)."""
        with self._conn() as c:
            st = self._state(c)
            if st["active_tx_id"] is not None:
                c.execute("UPDATE review_queue SET status='queued' WHERE transaction_id=?", (st["active_tx_id"],))
                c.execute("UPDATE review_state SET active_tx_id=NULL WHERE id=1")
