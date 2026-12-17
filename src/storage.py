from __future__ import annotations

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
class MessageRevision:
    chat_id: int
    msg_id: int
    content_hash: str
    edit_count: int
    last_edit_at: float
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

            CREATE TABLE IF NOT EXISTS edited_messages (
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                edit_count INTEGER NOT NULL DEFAULT 0,
                last_edit_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (chat_id, msg_id)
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

    def get_message_revision(self, chat_id: int, msg_id: int) -> Optional[MessageRevision]:
        row = self._conn.execute(
            "SELECT * FROM edited_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        ).fetchone()
        if not row:
            return None
        return MessageRevision(
            chat_id=int(row["chat_id"]),
            msg_id=int(row["msg_id"]),
            content_hash=str(row["content_hash"]),
            edit_count=int(row["edit_count"]),
            last_edit_at=float(row["last_edit_at"]),
            updated_at=float(row["updated_at"]),
        )

    def is_revision_handled(self, chat_id: int, msg_id: int, content_hash: str) -> bool:
        row = self._conn.execute(
            "SELECT content_hash FROM edited_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        ).fetchone()
        return row is not None and str(row["content_hash"]) == content_hash

    def record_message_revision(
        self,
        chat_id: int,
        msg_id: int,
        content_hash: str,
        is_edit: bool = False,
        edit_at: float = 0.0,
    ) -> int:
        now = time.time()
        existing = self._conn.execute(
            "SELECT content_hash, edit_count FROM edited_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        ).fetchone()
        if existing is None:
            edit_count = 1 if is_edit else 0
            self._conn.execute(
                """
                INSERT INTO edited_messages (chat_id, msg_id, content_hash, edit_count, last_edit_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chat_id, msg_id, content_hash, edit_count, edit_at, now),
            )
            self._conn.commit()
            return edit_count

        prev_hash = str(existing["content_hash"])
        prev_count = int(existing["edit_count"])
        if prev_hash == content_hash:
            return prev_count

        new_count = prev_count + 1
        self._conn.execute(
            """
            UPDATE edited_messages
            SET content_hash = ?, edit_count = ?, last_edit_at = ?, updated_at = ?
            WHERE chat_id = ? AND msg_id = ?
            """,
            (content_hash, new_count, edit_at, now, chat_id, msg_id),
        )
        self._conn.commit()
        return new_count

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

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        row = self._conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def update_task_deadline(self, task_id: str, deadline_at: float) -> None:
        self._conn.execute(
            "UPDATE tasks SET deadline_at = ?, updated_at = ? WHERE task_id = ?",
            (deadline_at, time.time(), task_id),
        )
        self._conn.commit()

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
