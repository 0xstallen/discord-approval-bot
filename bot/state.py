"""SQLite-backed workflow state machine for the Discord approval bot.

Every transition runs inside one IMMEDIATE transaction, bumps the item version
and writes an audit event, so duplicate clicks or stale approvals can never
apply twice.
"""
from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

VALID_STATES = (
    "ASSIGNED",
    "SUBMITTED",
    "IN_REVIEW",
    "CHANGES_REQUESTED",
    "MANAGER_APPROVED",
    "OWNER_APPROVED",
    "DELIVERED",
)

ACTIVE_STATES = ("ASSIGNED", "SUBMITTED", "IN_REVIEW", "CHANGES_REQUESTED", "MANAGER_APPROVED")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class WorkflowError(Exception):
    """Domain error with a stable code so adapters can map it to a reply."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Item:
    id: int
    title: str
    state: str
    assignee_id: str | None
    version: int
    due_at: str | None
    approval_token: str | None
    token_expires_at: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Item":
        return cls(
            id=row["id"],
            title=row["title"],
            state=row["state"],
            assignee_id=row["assignee_id"],
            version=row["version"],
            due_at=row["due_at"],
            approval_token=row["approval_token"],
            token_expires_at=row["token_expires_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    assignee_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    due_at TEXT,
    approval_token TEXT,
    token_expires_at TEXT,
    reminder_sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    actor TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS processed_actions (
    action_key TEXT PRIMARY KEY,
    item_id INTEGER,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_state ON items(state);
CREATE INDEX IF NOT EXISTS idx_items_due ON items(due_at);
CREATE INDEX IF NOT EXISTS idx_events_item ON events(item_id);
"""


class WorkflowDB:
    def __init__(self, path: str = ":memory:", token_ttl_hours: int = 48):
        self.path = path
        self.token_ttl = timedelta(hours=token_ttl_hours)
        self.conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- transactions -----------------------------------------------------
    def _tx(self):
        return _Transaction(self.conn)

    def _insert_event(self, item_id: int, actor: str, role: str, action: str,
                      from_state: str | None, to_state: str | None, detail: str | None) -> None:
        self.conn.execute(
            "INSERT INTO events (item_id, actor, actor_role, action, from_state, to_state, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (item_id, actor, role, action, from_state, to_state, detail, iso(utcnow())),
        )

    # -- queries ----------------------------------------------------------
    def get_item(self, item_id: int) -> Item:
        row = self.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise WorkflowError("not_found", f"Item {item_id} not found")
        return Item.from_row(row)

    def list_items(self, state: str | None = None) -> list[Item]:
        if state:
            rows = self.conn.execute("SELECT * FROM items WHERE state = ? ORDER BY id", (state,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM items ORDER BY id").fetchall()
        return [Item.from_row(r) for r in rows]

    def history(self, item_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT actor, actor_role, action, from_state, to_state, detail, created_at"
            " FROM events WHERE item_id = ? ORDER BY id", (item_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def due_reminders(self, now: datetime | None = None) -> list[Item]:
        now_iso = iso(now or utcnow())
        rows = self.conn.execute(
            "SELECT * FROM items WHERE state IN (%s) AND due_at IS NOT NULL AND due_at <= ?"
            " AND reminder_sent_at IS NULL ORDER BY due_at"
            % ",".join("?" for _ in ACTIVE_STATES),
            (*ACTIVE_STATES, now_iso),
        ).fetchall()
        return [Item.from_row(r) for r in rows]

    def mark_reminder_sent(self, item_id: int) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE items SET reminder_sent_at = ? WHERE id = ?", (iso(utcnow()), item_id)
            )

    def known_result(self, action_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT result FROM processed_actions WHERE action_key = ?", (action_key,)
        ).fetchone()
        return row["result"] if row else None

    # -- commands ---------------------------------------------------------
    def create_item(self, title: str, assignee_id: str, actor: str = "system",
                    actor_role: str = "manager", due_at: datetime | None = None,
                    action_key: str | None = None) -> tuple[Item, bool]:
        """Create an item already assigned to a clip finder. Returns (item, created)."""
        title = title.strip()
        if not title:
            raise WorkflowError("invalid_title", "Title cannot be empty")
        if actor_role not in ("manager", "owner"):
            raise WorkflowError("forbidden", f"Role '{actor_role}' cannot create items")
        with self._tx():
            if action_key:
                prior = self.conn.execute(
                    "SELECT item_id, result FROM processed_actions WHERE action_key = ?", (action_key,)
                ).fetchone()
                if prior:
                    return self.get_item(prior["item_id"]), False
            now = iso(utcnow())
            cur = self.conn.execute(
                "INSERT INTO items (title, state, assignee_id, version, due_at, created_at, updated_at)"
                " VALUES (?, 'ASSIGNED', ?, 1, ?, ?, ?)",
                (title, assignee_id, iso(due_at) if due_at else None, now, now),
            )
            item_id = cur.lastrowid
            self._insert_event(item_id, actor, actor_role, "create", None, "ASSIGNED", title)
            result = f"created:{item_id}"
            if action_key:
                self.conn.execute(
                    "INSERT INTO processed_actions (action_key, item_id, result, created_at) VALUES (?, ?, ?, ?)",
                    (action_key, item_id, result, now),
                )
            return self.get_item(item_id), True

    def _transition(self, item_id: int, allowed_from: tuple[str, ...], to_state: str,
                    actor: str, role: str, allowed_roles: tuple[str, ...], action: str,
                    detail: str | None = None, action_key: str | None = None,
                    expected_version: int | None = None,
                    approval_token: str | None = None) -> tuple[Item, bool]:
        with self._tx():
            if action_key:
                prior = self.conn.execute(
                    "SELECT item_id, result FROM processed_actions WHERE action_key = ?", (action_key,)
                ).fetchone()
                if prior:
                    item_id = prior["item_id"]
                    return self.get_item(item_id), False
            item = self.get_item(item_id)
            if role not in allowed_roles:
                raise WorkflowError("forbidden", f"Role '{role}' cannot perform '{action}'")
            if item.state not in allowed_from:
                raise WorkflowError(
                    "invalid_state", f"Item is {item.state}; expected one of {', '.join(allowed_from)}"
                )
            if expected_version is not None and item.version != expected_version:
                raise WorkflowError(
                    "stale", "This handoff changed after the buttons were rendered; refresh and review again"
                )
            if approval_token is not None and not hmac.compare_digest(item.approval_token or "", approval_token):
                raise WorkflowError("stale", "Approval token is no longer valid")
            if approval_token is not None:
                if not item.token_expires_at or item.token_expires_at <= iso(utcnow()):
                    raise WorkflowError("stale", "Approval request expired; ask the manager to re-approve")

            now = iso(utcnow())
            new_token = None
            new_expiry = None
            if to_state == "MANAGER_APPROVED":
                new_token = secrets.token_urlsafe(12)
                new_expiry = iso(utcnow() + self.token_ttl)
            self.conn.execute(
                "UPDATE items SET state = ?, version = version + 1, approval_token = ?,"
                " token_expires_at = ?, updated_at = ? WHERE id = ?",
                (to_state, new_token, new_expiry, now, item.id),
            )
            self._insert_event(item.id, actor, role, action, item.state, to_state, detail)
            if action_key:
                self.conn.execute(
                    "INSERT INTO processed_actions (action_key, item_id, result, created_at) VALUES (?, ?, ?, ?)",
                    (action_key, item.id, f"{action}:{to_state}", now),
                )
            return self.get_item(item.id), True

    def assign(self, item_id: int, assignee_id: str, actor: str, role: str,
               action_key: str | None = None) -> tuple[Item, bool]:
        with self._tx():
            if action_key:
                prior = self.conn.execute(
                    "SELECT item_id FROM processed_actions WHERE action_key = ?", (action_key,)
                ).fetchone()
                if prior:
                    return self.get_item(prior["item_id"]), False
            item = self.get_item(item_id)
            if role not in ("manager", "owner"):
                raise WorkflowError("forbidden", "Only manager or owner can assign")
            if item.state != "ASSIGNED":
                raise WorkflowError("invalid_state", "Item can only be reassigned before submission")
            now = iso(utcnow())
            self.conn.execute(
                "UPDATE items SET assignee_id = ?, version = version + 1, updated_at = ? WHERE id = ?",
                (assignee_id, now, item_id),
            )
            self._insert_event(item_id, actor, role, "assign", item.state, item.state,
                               f"assignee={assignee_id}")
            if action_key:
                self.conn.execute(
                    "INSERT INTO processed_actions (action_key, item_id, result, created_at) VALUES (?, ?, ?, ?)",
                    (action_key, item_id, f"assign:{assignee_id}", now),
                )
            return self.get_item(item_id), True

    def submit(self, item_id: int, actor: str, role: str, note: str | None = None,
               action_key: str | None = None) -> tuple[Item, bool]:
        item = self.get_item(item_id)
        if role == "assignee" and item.assignee_id != actor:
            raise WorkflowError("forbidden", "Only the assigned clip finder can submit this item")
        return self._transition(
            item_id, ("ASSIGNED", "CHANGES_REQUESTED"), "SUBMITTED", actor, role,
            ("assignee", "manager", "owner"), "submit", note, action_key,
        )

    def start_review(self, item_id: int, actor: str, role: str,
                     action_key: str | None = None) -> tuple[Item, bool]:
        return self._transition(
            item_id, ("SUBMITTED",), "IN_REVIEW", actor, role,
            ("manager", "owner"), "start_review", None, action_key,
        )

    def manager_review(self, item_id: int, actor: str, role: str, approved: bool,
                       note: str | None = None, action_key: str | None = None) -> tuple[Item, bool]:
        target = "MANAGER_APPROVED" if approved else "CHANGES_REQUESTED"
        action = "manager_approve" if approved else "manager_request_changes"
        return self._transition(
            item_id, ("SUBMITTED", "IN_REVIEW", "CHANGES_REQUESTED"), target, actor, role,
            ("manager", "owner"), action, note, action_key,
        )

    def owner_review(self, item_id: int, actor: str, role: str, approved: bool,
                     expected_version: int, approval_token: str, note: str | None = None,
                     action_key: str | None = None) -> tuple[Item, bool]:
        if not approved:
            return self._transition(
                item_id, ("MANAGER_APPROVED",), "CHANGES_REQUESTED", actor, role,
                ("owner",), "owner_request_changes", note, action_key,
                expected_version=expected_version, approval_token=approval_token,
            )
        return self._transition(
            item_id, ("MANAGER_APPROVED",), "OWNER_APPROVED", actor, role,
            ("owner",), "owner_approve", note, action_key,
            expected_version=expected_version, approval_token=approval_token,
        )

    def deliver(self, item_id: int, actor: str, role: str, note: str | None = None,
                action_key: str | None = None) -> tuple[Item, bool]:
        return self._transition(
            item_id, ("OWNER_APPROVED",), "DELIVERED", actor, role,
            ("manager", "owner"), "deliver", note, action_key,
        )


class _Transaction:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
