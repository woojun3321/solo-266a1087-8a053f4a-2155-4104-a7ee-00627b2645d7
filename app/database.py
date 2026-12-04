"""SQLite persistence for jobs, attempts and verification records."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    prefixes_json TEXT NOT NULL,
    max_attempts INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    status TEXT NOT NULL,
    baseline_fingerprint_json TEXT,
    shortest_json TEXT,
    verification_json TEXT,
    note TEXT,
    watch_file TEXT,
    trace_body_limit INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    seq INTEGER NOT NULL,
    phase TEXT NOT NULL,
    sequence_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    target_ran INTEGER NOT NULL,
    target_outcome TEXT,
    fingerprint_json TEXT,
    return_code INTEGER,
    duration_ms INTEGER,
    workdir TEXT,
    output TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    case_id TEXT,
    elapsed_ms INTEGER,
    file_exists INTEGER NOT NULL,
    size INTEGER,
    sha256 TEXT,
    body_saved INTEGER NOT NULL,
    body_bytes INTEGER NOT NULL DEFAULT 0,
    body_note TEXT,
    watch_file TEXT,
    body BLOB,
    created_at TEXT NOT NULL,
    UNIQUE(attempt_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_attempt
    ON file_checkpoints(attempt_id, seq);
"""

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the initial schema to old databases."""
    job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "watch_file" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN watch_file TEXT")
    if "trace_body_limit" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN trace_body_limit INTEGER")


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(_SCHEMA)
        _migrate(conn)


def create_job(target: str, prefixes: list[str], max_attempts: int,
               timeout_seconds: int,
               watch_file: str | None = None,
               trace_body_limit: int | None = None) -> int:
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO jobs(target, prefixes_json, max_attempts, timeout_seconds,
                                status, watch_file, trace_body_limit,
                                created_at, updated_at)
               VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)""",
            (target, json.dumps(prefixes), max_attempts, timeout_seconds,
             watch_file, trace_body_limit, _now(), _now()),
        )
        return cur.lastrowid


def get_job(job_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def list_jobs(limit: int = 50) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


def list_attempts(job_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY seq", (job_id,)
        ).fetchall()


def add_attempt(job_id: int, seq: int, phase: str, sequence: list[str],
                record: dict) -> int:
    with _lock, connect() as conn:
        cur = conn.execute(
            """INSERT INTO attempts(job_id, seq, phase, sequence_json, verdict,
                                    target_ran, target_outcome, fingerprint_json,
                                    return_code, duration_ms, workdir, output,
                                    created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id, seq, phase, json.dumps(sequence), record["verdict"],
                1 if record.get("target_ran") else 0,
                record.get("target_outcome"),
                json.dumps(record.get("fingerprint"))
                if record.get("fingerprint") else None,
                record.get("return_code"), record.get("duration_ms"),
                record.get("workdir"), record.get("output"), _now(),
            ),
        )
        return cur.lastrowid


def insert_checkpoints(job_id: int, attempt_id: int, watch_file: str | None,
                       checkpoints: list[dict]) -> int:
    """Persist imported checkpoint events; ``body`` is optional raw bytes."""
    if not checkpoints:
        return 0
    with _lock, connect() as conn:
        conn.executemany(
            """INSERT INTO file_checkpoints(
                   job_id, attempt_id, seq, kind, case_id, elapsed_ms,
                   file_exists, size, sha256, body_saved, body_bytes,
                   body_note, watch_file, body, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    job_id, attempt_id, cp["seq"], cp["kind"],
                    cp.get("case_id"), cp.get("elapsed_ms"),
                    1 if cp.get("exists") else 0,
                    cp.get("size"), cp.get("sha256"),
                    1 if cp.get("body_saved") else 0,
                    cp.get("body_bytes") or 0,
                    cp.get("note"), watch_file, cp.get("body"), _now(),
                )
                for cp in checkpoints
            ],
        )
    return len(checkpoints)


def list_checkpoints(attempt_id: int) -> list[sqlite3.Row]:
    """Checkpoint metadata for one attempt (bodies are fetched separately)."""
    with connect() as conn:
        return conn.execute(
            """SELECT id, job_id, attempt_id, seq, kind, case_id, elapsed_ms,
                      file_exists AS "exists", size, sha256, body_saved,
                      body_bytes, body_note, watch_file, created_at
               FROM file_checkpoints WHERE attempt_id=? ORDER BY seq""",
            (attempt_id,),
        ).fetchall()


def get_checkpoint(cp_id: int, job_id: int, attempt_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM file_checkpoints WHERE id=? AND job_id=? AND attempt_id=?",
            (cp_id, job_id, attempt_id),
        ).fetchone()


def update_job(job_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{k}=?" for k in fields)
    # Callers pass *_json fields already serialized; store them as-is.
    values = list(fields.values())
    values.append(job_id)
    with _lock, connect() as conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id=?", values)


def next_queued_job() -> sqlite3.Row | None:
    """Atomically claim one queued job."""
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status='running', updated_at=? WHERE id=?",
            (_now(), row["id"]),
        )
        return row
