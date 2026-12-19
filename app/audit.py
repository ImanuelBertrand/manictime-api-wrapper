"""Append-only audit log for proposed tags (the only source of ownership).

Besides the per-request entries, every upstream write is bracketed by an
``intent`` row (written before the write) and an ``intent_closed`` row
(written once the outcome is known, pointing back via ``intent_id``). An intent
without a closing row means the process died mid-write: the Tags timeline state
is unknown, and the service locks writes until an operator has checked it.
"""

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    key_role TEXT NOT NULL,
    idempotency_key TEXT,
    action TEXT NOT NULL,
    request TEXT NOT NULL,
    activity_id TEXT,
    name TEXT,
    start_wall TEXT,
    end_wall TEXT,
    result TEXT NOT NULL,
    upstream_status INTEGER,
    response TEXT,
    intent_id INTEGER
);
CREATE INDEX IF NOT EXISTS audit_activity ON audit (activity_id);
CREATE INDEX IF NOT EXISTS audit_idempotency ON audit (idempotency_key);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""

# Adding a column is a schema change, not an UPDATE: the triggers allow it.
_MIGRATIONS = {"intent_id": "ALTER TABLE audit ADD COLUMN intent_id INTEGER"}

RESULT_SUCCESS = "success"
ACTION_INTENT = "intent"
ACTION_INTENT_CLOSED = "intent_closed"
# A cleanup writes ACTION_TRIM with the free parts before it deletes a proposal,
# ACTION_TRIM_PART for each part that is settled, and ACTION_TRIM_CLOSED at the end.
ACTION_TRIM = "trim"
ACTION_TRIM_PART = "trim_part"
ACTION_TRIM_CLOSED = "trim_closed"
# A created piece that could not be verified, and a cleanup that could not
# create every part.
ACTION_TRIM_PIECE = "trim_piece"
ACTION_TRIM_FAILED = "trim_failed"


class AuditUnavailableError(Exception):
    """The audit database cannot be opened or written."""


@dataclass(frozen=True)
class AuditEntry:
    audit_id: int
    ts: str
    key_role: str
    idempotency_key: str | None
    action: str
    request: dict
    activity_id: str | None
    name: str | None
    start_wall: datetime | None
    end_wall: datetime | None
    result: str
    upstream_status: int | None
    response: dict | None
    intent_id: int | None = None

    def to_json(self) -> dict:
        return {
            "auditId": self.audit_id,
            "timestamp": self.ts,
            "keyRole": self.key_role,
            "action": self.action,
            "request": self.request,
            "result": self.result,
            "upstreamStatus": self.upstream_status,
        }


@dataclass(frozen=True)
class NewEntry:
    key_role: str
    action: str
    request: dict
    result: str
    idempotency_key: str | None = None
    activity_id: str | None = None
    name: str | None = None
    start_wall: datetime | None = None
    end_wall: datetime | None = None
    upstream_status: int | None = None
    response: dict | None = None
    intent_id: int | None = None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_to_entry(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        audit_id=row["id"],
        ts=row["ts"],
        key_role=row["key_role"],
        idempotency_key=row["idempotency_key"],
        action=row["action"],
        request=json.loads(row["request"]),
        activity_id=row["activity_id"],
        name=row["name"],
        start_wall=_dt(row["start_wall"]),
        end_wall=_dt(row["end_wall"]),
        result=row["result"],
        upstream_status=row["upstream_status"],
        response=json.loads(row["response"]) if row["response"] else None,
        intent_id=row["intent_id"],
    )


class AuditLog:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._initialised = False
        self._init_lock = threading.Lock()

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        try:
            conn = sqlite3.connect(self._path, timeout=10)
        except sqlite3.Error as e:
            msg = f"cannot open audit log: {e}"
            raise AuditUnavailableError(msg) from e
        conn.row_factory = sqlite3.Row
        try:
            with self._init_lock:
                if not self._initialised:
                    self._initialise(conn)
            with conn:
                yield conn
        except sqlite3.OperationalError as e:
            msg = f"audit log unavailable: {e}"
            raise AuditUnavailableError(msg) from e
        finally:
            conn.close()

    def _initialise(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit)")}
        for column, statement in _MIGRATIONS.items():
            if column not in columns:
                conn.execute(statement)
        conn.execute("CREATE INDEX IF NOT EXISTS audit_intent ON audit (intent_id)")
        self._initialised = True

    def append(self, entry: NewEntry) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO audit (ts, key_role, idempotency_key, action, request,"
                " activity_id, name, start_wall, end_wall, result, upstream_status,"
                " response, intent_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(),
                    entry.key_role,
                    entry.idempotency_key,
                    entry.action,
                    json.dumps(entry.request),
                    entry.activity_id,
                    entry.name,
                    entry.start_wall.isoformat() if entry.start_wall else None,
                    entry.end_wall.isoformat() if entry.end_wall else None,
                    entry.result,
                    entry.upstream_status,
                    json.dumps(entry.response) if entry.response is not None else None,
                    entry.intent_id,
                ),
            )
            audit_id = cursor.lastrowid
        if audit_id is None:
            msg = "audit insert returned no id"
            raise RuntimeError(msg)
        return audit_id

    def find_idempotent_create(self, idempotency_key: str) -> AuditEntry | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audit WHERE idempotency_key = ? AND action = 'create'"
                " AND result = ? ORDER BY id LIMIT 1",
                (idempotency_key, RESULT_SUCCESS),
            ).fetchone()
        return _row_to_entry(row) if row else None

    def was_deleted(self, activity_id: str) -> bool:
        """True if this wrapper successfully deleted the activity."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM audit WHERE activity_id = ? AND action = 'delete'"
                " AND result = ? LIMIT 1",
                (activity_id, RESULT_SUCCESS),
            ).fetchone()
        return row is not None

    def rows_for_intent(self, intent_id: int) -> list[AuditEntry]:
        """All rows that refer to an intent or a trim."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit WHERE intent_id = ? ORDER BY id", (intent_id,)
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def creates_with_key_prefix(self, prefix: str) -> list[AuditEntry]:
        """Successful creates whose idempotency key starts with ``prefix``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit WHERE action = 'create' AND result = ?"
                " AND substr(idempotency_key, 1, ?) = ? ORDER BY id",
                (RESULT_SUCCESS, len(prefix), prefix),
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def open_trims(self) -> list[AuditEntry]:
        """Trims whose free parts have not all been created again."""
        return self._open_rows(ACTION_TRIM, ACTION_TRIM_CLOSED)

    def open_intents(self) -> list[AuditEntry]:
        """Intent rows without a closing row: writes with an unknown outcome."""
        return self._open_rows(ACTION_INTENT, ACTION_INTENT_CLOSED)

    def _open_rows(self, action: str, closed_by: str) -> list[AuditEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit i WHERE i.action = ? AND NOT EXISTS ("
                " SELECT 1 FROM audit c WHERE c.action = ? AND c.intent_id = i.id)"
                " ORDER BY i.id",
                (action, closed_by),
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def owned_create(self, activity_id: str) -> AuditEntry | None:
        """The successful create entry for a proposal not yet deleted by us."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audit c WHERE c.activity_id = ? AND c.action = 'create'"
                " AND c.result = ? AND NOT EXISTS (SELECT 1 FROM audit d"
                " WHERE d.activity_id = c.activity_id AND d.action = 'delete'"
                " AND d.result = ?) ORDER BY c.id LIMIT 1",
                (activity_id, RESULT_SUCCESS, RESULT_SUCCESS),
            ).fetchone()
        return _row_to_entry(row) if row else None

    def owned_creates_in_range(
        self, start_wall: datetime, end_wall: datetime
    ) -> list[AuditEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit c WHERE c.action = 'create' AND c.result = ?"
                " AND c.start_wall < ? AND c.end_wall > ? AND NOT EXISTS ("
                " SELECT 1 FROM audit d WHERE d.activity_id = c.activity_id"
                " AND d.action = 'delete' AND d.result = ?) ORDER BY c.start_wall",
                (
                    RESULT_SUCCESS,
                    end_wall.isoformat(),
                    start_wall.isoformat(),
                    RESULT_SUCCESS,
                ),
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def entries_for(self, activity_ids: list[str]) -> dict[str, list[AuditEntry]]:
        if not activity_ids:
            return {}
        placeholders = ",".join("?" * len(activity_ids))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit WHERE activity_id IN ({placeholders})"  # noqa: S608 - placeholders only
                " ORDER BY id",
                activity_ids,
            ).fetchall()
        result: dict[str, list[AuditEntry]] = {}
        for row in rows:
            entry = _row_to_entry(row)
            if entry.activity_id is not None:
                result.setdefault(entry.activity_id, []).append(entry)
        return result
