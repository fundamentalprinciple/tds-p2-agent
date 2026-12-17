from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


def normalize_answer_key(key: str) -> str:
    """Normalize a task/agreement key for deterministic persistence and lookup."""
    return re.sub(r"\s+", " ", key).strip().lower()


@dataclass
class RecordedAnswer:
    answer_key: str
    answer_value: str
    status: str
    source: str
    task_id: str = ""
    notes: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer_key": self.answer_key,
            "answer_value": self.answer_value,
            "status": self.status,
            "source": self.source,
            "task_id": self.task_id,
            "notes": self.notes,
            "updated_at": self.updated_at,
        }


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

            CREATE TABLE IF NOT EXISTS recorded_answers (
                answer_key TEXT PRIMARY KEY,
                answer_value TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'recorded',
                source TEXT NOT NULL DEFAULT 'solver',
                task_id TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_recorded_answers_task_id
            ON recorded_answers (task_id);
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

    def recent_tasks(self, limit: int = 5) -> list[TaskRecord]:
        rows = self._conn.execute(
            "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def record_answer(
        self,
        answer_key: str,
        answer_value: str,
        status: str = "recorded",
        source: str = "solver",
        task_id: str = "",
        notes: str = "",
    ) -> RecordedAnswer:
        norm_key = normalize_answer_key(answer_key)
        if not norm_key:
            raise ValueError("answer_key must not be empty")
        now = time.time()
        self._conn.execute(
            """
            INSERT INTO recorded_answers (
                answer_key, answer_value, status, source, task_id, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(answer_key) DO UPDATE SET
                answer_value = excluded.answer_value,
                status = excluded.status,
                source = excluded.source,
                task_id = CASE WHEN excluded.task_id != '' THEN excluded.task_id ELSE recorded_answers.task_id END,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE recorded_answers.notes END,
                updated_at = excluded.updated_at
            """,
            (norm_key, str(answer_value), status, source, task_id, notes, now, now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM recorded_answers WHERE answer_key = ?", (norm_key,)
        ).fetchone()
        return self._row_to_recorded_answer(row)

    def get_recorded_answer(
        self,
        answer_key: str,
        max_age_seconds: Optional[int] = None,
        include_rejected: bool = False,
    ) -> Optional[RecordedAnswer]:
        norm_key = normalize_answer_key(answer_key)
        if not norm_key:
            return None
        clauses = ["answer_key = ?"]
        params: list[Any] = [norm_key]
        if max_age_seconds is not None:
            clauses.append("updated_at >= ?")
            params.append(time.time() - max_age_seconds)
        if not include_rejected:
            clauses.append("status != 'rejected'")
        sql = f"SELECT * FROM recorded_answers WHERE {' AND '.join(clauses)}"
        row = self._conn.execute(sql, params).fetchone()
        return self._row_to_recorded_answer(row) if row else None

    def find_recorded_answers(
        self,
        query: str = "",
        limit: int = 10,
        max_age_seconds: Optional[int] = None,
        include_rejected: bool = False,
    ) -> list[RecordedAnswer]:
        clauses: list[str] = []
        params: list[Any] = []
        if max_age_seconds is not None:
            clauses.append("updated_at >= ?")
            params.append(time.time() - max_age_seconds)
        if not include_rejected:
            clauses.append("status != 'rejected'")
        norm_q = normalize_answer_key(query)
        if norm_q:
            like_q = f"%{norm_q}%"
            clauses.append("(answer_key LIKE ? OR LOWER(task_id) = ? OR LOWER(notes) LIKE ?)")
            params.extend([like_q, norm_q, like_q])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM recorded_answers {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 50)))
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_recorded_answer(r) for r in rows]

    def get_recorded_answers_for_task(
        self,
        task_id: str,
        include_rejected: bool = True,
    ) -> list[RecordedAnswer]:
        if not task_id:
            return []
        if include_rejected:
            rows = self._conn.execute(
                "SELECT * FROM recorded_answers WHERE task_id = ? ORDER BY updated_at DESC",
                (task_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM recorded_answers WHERE task_id = ? AND status != 'rejected' ORDER BY updated_at DESC",
                (task_id,),
            ).fetchall()
        return [self._row_to_recorded_answer(r) for r in rows]

    def update_recorded_answer_status(
        self,
        answer_key: str,
        status: str,
        notes: str = "",
    ) -> bool:
        norm_key = normalize_answer_key(answer_key)
        if not norm_key:
            return False
        cur = self._conn.execute(
            """
            UPDATE recorded_answers
            SET status = ?,
                notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                updated_at = ?
            WHERE answer_key = ?
            """,
            (status, notes, notes, time.time(), norm_key),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def update_task_answers_status(
        self,
        task_id: str,
        status: str,
        from_statuses: tuple[str, ...] = ("submitted", "agreed", "recorded", "proposed"),
        notes: str = "",
    ) -> int:
        if not task_id or not from_statuses:
            return 0
        placeholders = ",".join("?" for _ in from_statuses)
        cur = self._conn.execute(
            f"""
            UPDATE recorded_answers
            SET status = ?,
                notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                updated_at = ?
            WHERE task_id = ? AND status IN ({placeholders})
            """,
            (status, notes, notes, time.time(), task_id, *from_statuses),
        )
        self._conn.commit()
        return int(cur.rowcount)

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

    @staticmethod
    def _row_to_recorded_answer(row: sqlite3.Row) -> RecordedAnswer:
        return RecordedAnswer(
            answer_key=str(row["answer_key"]),
            answer_value=str(row["answer_value"]),
            status=str(row["status"]),
            source=str(row["source"]),
            task_id=str(row["task_id"]),
            notes=str(row["notes"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )
