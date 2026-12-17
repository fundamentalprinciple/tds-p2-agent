from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class TaskRecord:
    task_id: str
    chat_key: str
    root_msg_id: int
    workspace_dir: str
    attempts: int
    status: str
    summary: str
    created_at: float
    updated_at: float
    deadline_at: float = 0.0


@dataclass
class FollowupRecord:
    id: int
    task_id: str
    chat_key: str
    wait_for: list[str]
    what_is_needed: str
    next_check_at: float
    expires_at: float
    nudges_sent: int
    status: str
    created_at: float
    updated_at: float


class StateStore:
    """SQLite persistence for message deduplication, active tasks, retry counts, and runtime flags."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS processed_messages (
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                processed_at REAL NOT NULL,
                PRIMARY KEY (chat_id, msg_id)
            );

            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                chat_key TEXT NOT NULL,
                root_msg_id INTEGER NOT NULL,
                workspace_dir TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                deadline_at REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS followups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                chat_key TEXT NOT NULL,
                wait_for_json TEXT NOT NULL,
                what_is_needed TEXT NOT NULL,
                next_check_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                nudges_sent INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'open',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        # Migrate older databases that lack deadline_at
        cols = {row[1] for row in cur.execute("PRAGMA table_info(tasks)").fetchall()}
        if "deadline_at" not in cols:
            cur.execute("ALTER TABLE tasks ADD COLUMN deadline_at REAL NOT NULL DEFAULT 0")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def is_processed(self, chat_id: int, msg_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        ).fetchone()
        return row is not None

    def mark_processed(self, chat_id: int, msg_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO processed_messages (chat_id, msg_id, processed_at) VALUES (?, ?, ?)",
            (chat_id, msg_id, time.time()),
        )
        self._conn.commit()

    def max_processed_msg_id(self, chat_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(msg_id), 0) AS max_id FROM processed_messages WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return int(row["max_id"]) if row else 0

    def get_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, time.time()),
        )
        self._conn.commit()

    def create_or_get_task(
        self,
        task_id: str,
        chat_key: str,
        root_msg_id: int,
        workspace_dir: Path,
        deadline_at: float = 0.0,
    ) -> TaskRecord:
        now = time.time()
        existing = self._conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if existing:
            return self._row_to_task(existing)

        self._conn.execute(
            """
            INSERT INTO tasks (task_id, chat_key, root_msg_id, workspace_dir, attempts, status, summary, created_at, updated_at, deadline_at)
            VALUES (?, ?, ?, ?, 0, 'active', '', ?, ?, ?)
            """,
            (task_id, chat_key, root_msg_id, str(workspace_dir), now, now, deadline_at),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def get_latest_active_task(self, chat_key: str, max_age_seconds: int = 3600) -> Optional[TaskRecord]:
        cutoff = time.time() - max_age_seconds
        row = self._conn.execute(
            """
            SELECT * FROM tasks
            WHERE chat_key = ? AND updated_at >= ? AND status IN ('active', 'retrying')
            ORDER BY updated_at DESC LIMIT 1
            """,
            (chat_key, cutoff),
        ).fetchone()
        return self._row_to_task(row) if row else None

    def get_latest_task(self, chat_key: str, max_age_seconds: int = 3600) -> Optional[TaskRecord]:
        cutoff = time.time() - max_age_seconds
        row = self._conn.execute(
            """
            SELECT * FROM tasks
            WHERE chat_key = ? AND updated_at >= ?
            ORDER BY updated_at DESC LIMIT 1
            """,
            (chat_key, cutoff),
        ).fetchone()
        return self._row_to_task(row) if row else None

    def increment_attempt(self, task_id: str, status: str = "retrying", summary: str = "") -> int:
        now = time.time()
        self._conn.execute(
            """
            UPDATE tasks
            SET attempts = attempts + 1, status = ?, summary = CASE WHEN ? != '' THEN ? ELSE summary END, updated_at = ?
            WHERE task_id = ?
            """,
            (status, summary, summary, now, task_id),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT attempts FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return int(row["attempts"]) if row else 0

    def update_task_status(self, task_id: str, status: str, summary: str = "") -> None:
        self._conn.execute(
            """
            UPDATE tasks
            SET status = ?, summary = CASE WHEN ? != '' THEN ? ELSE summary END, updated_at = ?
            WHERE task_id = ?
            """,
            (status, summary, summary, time.time(), task_id),
        )
        self._conn.commit()

    # ---- team-task follow-ups -------------------------------------------
    def add_followup(
        self,
        task_id: str,
        chat_key: str,
        wait_for: list[str],
        what_is_needed: str,
        check_after_seconds: int = 600,
        expires_in_seconds: int = 7200,
    ) -> int:
        now = time.time()
        cleaned = [u.strip().lstrip("@").lower() for u in wait_for if u and u.strip().lstrip("@")]
        check_after = min(max(60, int(check_after_seconds)), 6 * 3600)
        expires_in = min(max(300, int(expires_in_seconds)), 12 * 3600)
        # one open follow-up per task: replace any older one
        self._conn.execute(
            "UPDATE followups SET status = 'replaced', updated_at = ? WHERE task_id = ? AND status = 'open'",
            (now, task_id),
        )
        cur = self._conn.execute(
            """
            INSERT INTO followups (task_id, chat_key, wait_for_json, what_is_needed,
                                   next_check_at, expires_at, nudges_sent, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, 'open', ?, ?)
            """,
            (task_id, chat_key, json.dumps(cleaned), what_is_needed.strip(),
             now + check_after, now + expires_in, now, now),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def open_followups(self, chat_key: Optional[str] = None) -> list[FollowupRecord]:
        if chat_key:
            rows = self._conn.execute(
                "SELECT * FROM followups WHERE status = 'open' AND chat_key = ? ORDER BY next_check_at ASC",
                (chat_key,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM followups WHERE status = 'open' ORDER BY next_check_at ASC"
            ).fetchall()
        return [self._row_to_followup(r) for r in rows]

    def close_followup(self, followup_id: int, status: str = "closed") -> None:
        self._conn.execute(
            "UPDATE followups SET status = ?, updated_at = ? WHERE id = ?",
            (status, time.time(), followup_id),
        )
        self._conn.commit()

    def bump_nudge(self, followup_id: int, next_check_at: float) -> None:
        self._conn.execute(
            "UPDATE followups SET nudges_sent = nudges_sent + 1, next_check_at = ?, updated_at = ? WHERE id = ?",
            (next_check_at, time.time(), followup_id),
        )
        self._conn.commit()

    @staticmethod
    def _row_to_followup(row: sqlite3.Row) -> FollowupRecord:
        try:
            wait_for = [str(x).lstrip("@").lower() for x in json.loads(row["wait_for_json"] or "[]") if str(x).strip()]
        except Exception:
            wait_for = []
        return FollowupRecord(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            chat_key=str(row["chat_key"]),
            wait_for=wait_for,
            what_is_needed=str(row["what_is_needed"]),
            next_check_at=float(row["next_check_at"]),
            expires_at=float(row["expires_at"]),
            nudges_sent=int(row["nudges_sent"]),
            status=str(row["status"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def recent_tasks(self, limit: int = 5) -> list[TaskRecord]:
        rows = self._conn.execute(
            "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._row_to_task(r) for r in rows]

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=str(row["task_id"]),
            chat_key=str(row["chat_key"]),
            root_msg_id=int(row["root_msg_id"]),
            workspace_dir=str(row["workspace_dir"]),
            attempts=int(row["attempts"]),
            status=str(row["status"]),
            summary=str(row["summary"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            deadline_at=float(row["deadline_at"]) if "deadline_at" in row.keys() else 0.0,
        )
