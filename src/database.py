"""SQLite persistence for Instahyre Autonomous Assistant."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


def current_ist_date(tz_name: str = "Asia/Kolkata") -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def now_ist_iso(tz_name: str = "Asia/Kolkata") -> str:
    return datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")


class InstahyreDatabase:
    def __init__(self, db_path: str | Path = "data/instahyre.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    location TEXT DEFAULT '',
                    url TEXT NOT NULL,
                    status TEXT NOT NULL,
                    match_score INTEGER DEFAULT 0,
                    reason TEXT DEFAULT '',
                    jd_text TEXT DEFAULT '',
                    applied_date TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worker_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    component TEXT NOT NULL,
                    error_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    context TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM worker_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO worker_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now_ist_iso()),
            )

    def is_worker_paused(self) -> tuple[bool, str]:
        return self.get_state("paused", "false") == "true", self.get_state("pause_reason", "")

    def pause_worker(self, reason: str) -> None:
        self.set_state("paused", "true")
        self.set_state("pause_reason", reason)

    def resume_worker(self) -> None:
        self.set_state("paused", "false")
        self.set_state("pause_reason", "")
        self.set_state("consecutive_selector_failures", "0")

    def increment_selector_failures(self, reason: str) -> int:
        cnt = int(self.get_state("consecutive_selector_failures", "0") or 0) + 1
        self.set_state("consecutive_selector_failures", str(cnt))
        self.log_error("instahyre_worker", "selector_failure", reason)
        return cnt

    def reset_selector_failures(self) -> None:
        self.set_state("consecutive_selector_failures", "0")

    def is_job_seen(self, job_id: str, ignore_statuses: tuple[str, ...] = ("dry_run",)) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return bool(row and row["status"] not in ignore_statuses)

    def can_apply_today(self, daily_cap: int = 20) -> tuple[bool, int]:
        today = current_ist_date()
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM jobs WHERE status='applied' AND applied_date=?", (today,)).fetchone()
            cnt = int(row["cnt"]) if row else 0
            return cnt < daily_cap, cnt

    def record_job(
        self,
        job_id: str,
        title: str,
        company: str,
        url: str,
        status: str,
        location: str = "",
        match_score: int = 0,
        reason: str = "",
        jd_text: str = "",
    ) -> None:
        now = now_ist_iso()
        applied_date = current_ist_date() if status == "applied" else ""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (job_id, title, company, location, url, status, match_score, reason, jd_text, applied_date, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status=excluded.status, match_score=excluded.match_score, reason=excluded.reason,
                    jd_text=excluded.jd_text, applied_date=excluded.applied_date, updated_at=excluded.updated_at
                """,
                (job_id, title, company, location, url, status, match_score, reason, jd_text[:6000], applied_date, now, now),
            )

    def log_error(self, component: str, error_type: str, message: str, context: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO error_logs (component, error_type, message, context, created_at) VALUES (?, ?, ?, ?, ?)",
                (component, error_type, message, context, now_ist_iso()),
            )

    def get_today_summary(self) -> dict[str, Any]:
        today = current_ist_date()
        with self._connect() as conn:
            rows = conn.execute("SELECT status, title, company, match_score, url FROM jobs WHERE date(updated_at)=?", (today,)).fetchall()
        counts: dict[str, int] = {}
        applied = []
        for r in rows:
            st = r["status"]
            counts[st] = counts.get(st, 0) + 1
            if st == "applied":
                applied.append(dict(r))
        return {"date": today, "counts": counts, "applied_jobs": applied}
