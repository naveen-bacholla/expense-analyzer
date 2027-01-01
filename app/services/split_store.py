"""Split payments with friends: friends, per-friend shares, and Telegram split-flow sessions.

Stored in the application database (app_state/expense_app.sqlite), never in n8n Data Tables.
Amounts are integer cents. A split replaces any earlier split of the same transaction.
Only the owner's own share counts toward budgets, dashboards, charts, digests and Excel;
settling a share (friend paid back) does not change the owner's share.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from app.services.expense_app import DEFAULT_STATE_DB

MAX_FRIENDS_PER_SPLIT = 12


class SplitError(ValueError):
    pass


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _name_key(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip()).casefold()


def clean_name(name: str) -> str:
    n = re.sub(r"\s+", " ", str(name or "").strip())
    n = re.sub(r"[<>&]", "", n)
    if not n:
        raise SplitError("Friend name is empty.")
    if len(n) > 40:
        raise SplitError("Friend name is too long (max 40 characters).")
    if n.startswith("/"):
        raise SplitError("Friend name cannot start with '/'.")
    return n


def to_cents(amount: Any) -> int:
    return int(round(abs(float(amount or 0)) * 100))


class SplitStore:
    def __init__(self, db_path: Path | str = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS split_friends (
                    friend_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL UNIQUE,
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS splits (
                    split_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_id INTEGER NOT NULL,
                    friend_id INTEGER NOT NULL REFERENCES split_friends(friend_id),
                    share_cents INTEGER NOT NULL,
                    own_share_cents INTEGER NOT NULL,
                    full_amount_cents INTEGER NOT NULL,
                    split_mode TEXT NOT NULL,
                    ways INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    settled_at TEXT,
                    UNIQUE(transaction_id, friend_id)
                );
                CREATE INDEX IF NOT EXISTS idx_splits_tx ON splits(transaction_id);
                CREATE INDEX IF NOT EXISTS idx_splits_friend ON splits(friend_id, status);
                CREATE TABLE IF NOT EXISTS split_sessions (
                    chat_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10)
        c.row_factory = sqlite3.Row
        return c

    # ---------- friends ----------
    def list_friends(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT friend_id, name FROM split_friends WHERE archived=0 ORDER BY name_key").fetchall()
        return [dict(r) for r in rows]

    def add_friend(self, name: str) -> dict[str, Any]:
        n = clean_name(name)
        key = _name_key(n)
        with self._conn() as c:
            row = c.execute("SELECT friend_id, name FROM split_friends WHERE name_key=?", (key,)).fetchone()
            if row:
                c.execute("UPDATE split_friends SET archived=0 WHERE friend_id=?", (row["friend_id"],))
                return {"friend_id": row["friend_id"], "name": row["name"], "created": False}
            cur = c.execute("INSERT INTO split_friends(name, name_key, created_at) VALUES (?,?,?)", (n, key, _now()))
            return {"friend_id": cur.lastrowid, "name": n, "created": True}

    # ---------- splits ----------
    def save_split(self, transaction_id: int, full_amount: Any, mode: str, friend_ids: list[int] | None = None,
                   shares: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        tx_id = int(transaction_id)
        full = to_cents(full_amount)
        if full <= 0:
            raise SplitError("Payment amount must be greater than zero.")
        mode = str(mode or "").lower()
        friends = {f["friend_id"]: f["name"] for f in self.list_friends()}
        result: list[tuple[int, int]] = []
        if mode == "equal":
            ids = []
            for f in friend_ids or []:
                fid = int(f)
                if fid not in friends:
                    raise SplitError(f"Unknown friend id {fid}.")
                if fid not in ids:
                    ids.append(fid)
            if not ids:
                raise SplitError("Choose at least one friend.")
            if len(ids) > MAX_FRIENDS_PER_SPLIT:
                raise SplitError("Too many friends in one split.")
            ways = len(ids) + 1
            base = full // ways
            if base <= 0:
                raise SplitError("Amount is too small to split that many ways.")
            result = [(fid, base) for fid in ids]
            own = full - base * len(ids)
        elif mode == "custom":
            seen = set()
            total = 0
            for s in shares or []:
                fid = int(s.get("friend_id"))
                if fid not in friends:
                    raise SplitError(f"Unknown friend id {fid}.")
                if fid in seen:
                    raise SplitError("Each friend can appear only once.")
                seen.add(fid)
                cents = to_cents(s.get("amount"))
                if cents <= 0:
                    raise SplitError(f"Amount for {friends[fid]} must be greater than zero.")
                total += cents
                result.append((fid, cents))
            if not result:
                raise SplitError("No custom amounts given.")
            if total > full:
                raise SplitError("Friends' amounts add up to more than the payment.")
            own = full - total
            ways = len(result) + 1
        else:
            raise SplitError("Split mode must be 'equal' or 'custom'.")
        now = _now()
        with self._conn() as c:
            c.execute("DELETE FROM splits WHERE transaction_id=?", (tx_id,))
            for fid, cents in result:
                c.execute(
                    "INSERT INTO splits(transaction_id, friend_id, share_cents, own_share_cents, full_amount_cents, split_mode, ways, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?, 'open', ?, ?)",
                    (tx_id, fid, cents, own, full, mode, ways, now, now),
                )
        return self.get_split(tx_id) or {}

    def get_split(self, transaction_id: int) -> dict[str, Any] | None:
        with self._conn() as c:
            rows = c.execute(
                "SELECT s.*, f.name FROM splits s JOIN split_friends f ON f.friend_id=s.friend_id"
                " WHERE s.transaction_id=? AND s.status!='cancelled' ORDER BY f.name_key",
                (int(transaction_id),),
            ).fetchall()
        if not rows:
            return None
        first = rows[0]
        return {
            "transaction_id": int(transaction_id),
            "mode": first["split_mode"],
            "ways": first["ways"],
            "full_amount": first["full_amount_cents"] / 100,
            "own_share": first["own_share_cents"] / 100,
            "shares": [
                {"split_id": r["split_id"], "friend_id": r["friend_id"], "name": r["name"],
                 "amount": r["share_cents"] / 100, "status": r["status"]}
                for r in rows
            ],
        }

    def remove_split(self, transaction_id: int) -> int:
        with self._conn() as c:
            cur = c.execute("DELETE FROM splits WHERE transaction_id=?", (int(transaction_id),))
            return cur.rowcount

    def snapshot(self, chat_id: str | None = None) -> dict[str, Any]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT s.split_id, s.transaction_id, s.friend_id, f.name, s.share_cents, s.own_share_cents, s.full_amount_cents,"
                " s.split_mode, s.ways, s.status, s.created_at FROM splits s JOIN split_friends f ON f.friend_id=s.friend_id"
                " WHERE s.status!='cancelled' ORDER BY s.transaction_id, f.name_key"
            ).fetchall()
            sess = None
            if chat_id:
                r = c.execute("SELECT state_json FROM split_sessions WHERE chat_id=?", (str(chat_id),)).fetchone()
                if r:
                    try:
                        sess = json.loads(r["state_json"])
                    except Exception:
                        sess = None
        shares: dict[str, dict[str, Any]] = {}
        items = []
        for r in rows:
            k = str(r["transaction_id"])
            shares.setdefault(k, {"own_share": r["own_share_cents"] / 100, "full_amount": r["full_amount_cents"] / 100,
                                  "ways": r["ways"], "mode": r["split_mode"]})
            items.append({
                "split_id": r["split_id"], "transaction_id": r["transaction_id"], "friend_id": r["friend_id"],
                "name": r["name"], "amount": r["share_cents"] / 100, "status": r["status"], "ways": r["ways"],
                "mode": r["split_mode"], "full_amount": r["full_amount_cents"] / 100,
            })
        return {"friends": self.list_friends(), "shares": shares, "items": items, "session": sess}

    def settle(self, friend_id: int, split_id: int | None = None, undo: bool = False) -> int:
        now = _now()
        new_status = "open" if undo else "settled"
        old_status = "settled" if undo else "open"
        with self._conn() as c:
            if split_id is None:
                cur = c.execute("UPDATE splits SET status=?, settled_at=?, updated_at=? WHERE friend_id=? AND status=?",
                                (new_status, None if undo else now, now, int(friend_id), old_status))
            else:
                cur = c.execute("UPDATE splits SET status=?, settled_at=?, updated_at=? WHERE friend_id=? AND split_id=? AND status=?",
                                (new_status, None if undo else now, now, int(friend_id), int(split_id), old_status))
            return cur.rowcount

    # ---------- sessions ----------
    def set_session(self, chat_id: str, state: dict[str, Any] | None) -> None:
        with self._conn() as c:
            if state is None:
                c.execute("DELETE FROM split_sessions WHERE chat_id=?", (str(chat_id),))
            else:
                c.execute(
                    "INSERT INTO split_sessions(chat_id, state_json, updated_at) VALUES (?,?,?)"
                    " ON CONFLICT(chat_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                    (str(chat_id), json.dumps(state), _now()),
                )


def apply_own_shares(transactions: list[dict[str, Any]], shares: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return copies where amount/amount_base of split expenses become the owner's share.

    The original values are kept in full_amount / full_amount_base for detail views.
    """
    out = []
    for t in transactions:
        t2 = dict(t)
        s = shares.get(str(t.get("id")))
        if s and t2.get("flow_type") == "expense":
            full = abs(float(t2.get("amount_base") if t2.get("amount_base") is not None else t2.get("amount") or 0))
            own = float(s.get("own_share") or 0)
            t2["full_amount"] = t2.get("amount")
            t2["full_amount_base"] = t2.get("amount_base")
            ratio = (own / float(s["full_amount"])) if s.get("full_amount") else (own / full if full else 0)
            if t2.get("amount") is not None:
                t2["amount"] = round(abs(float(t2["amount"])) * ratio, 2)
            t2["amount_base"] = round(own, 2)
            t2["is_split"] = True
        out.append(t2)
    return out
