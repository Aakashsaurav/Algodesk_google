"""
core/jobs.py
============
Lightweight ThreadPool-backed AsyncJobRunner with cooperative cancellation
for long-running screener scans (e.g. NIFTY 500) and backtests.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from config import IST_TZ, config


class JobCancelledError(RuntimeError):
    """Raised cooperatively when an operator cancels an active background job."""


class AsyncJobRunner:
    """ThreadPool-backed AsyncJobRunner with SQLite persistence, history recovery & cooperative cancel."""

    def __init__(
        self,
        max_workers: Optional[int] = None,
        max_history: Optional[int] = None,
        db_path: Optional[Path] = None,
    ) -> None:
        eff_workers = max(1, int(max_workers or os.environ.get("ALGODESK_JOB_WORKERS") or 2))
        eff_history = max(10, int(max_history or os.environ.get("ALGODESK_JOB_HISTORY") or 50))
        self._pool = ThreadPoolExecutor(max_workers=eff_workers, thread_name_prefix="AlgoDeskJob")
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._max_history = eff_history
        self._explicit_db_path = db_path
        self._initialized_paths: set[Path] = set()
        self._load_persisted_jobs()

    @property
    def db_path(self) -> Path:
        return self._explicit_db_path or (config.DATA_DIR / "jobs.db")

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        if path not in self._initialized_paths:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS async_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    progress_message TEXT DEFAULT '',
                    created_at_ist TEXT NOT NULL,
                    finished_at_ist TEXT,
                    meta_json TEXT DEFAULT '{}',
                    result_json TEXT,
                    error TEXT,
                    updated_at_ist TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_async_jobs_created ON async_jobs (created_at_ist);"
            )
            conn.commit()
            self._initialized_paths.add(path)
        return conn

    def _load_persisted_jobs(self) -> None:
        try:
            with self._connect() as conn:
                now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                # Any QUEUED/RUNNING job left from a crashed/restarted process can no longer execute in-memory
                conn.execute(
                    """
                    UPDATE async_jobs
                    SET status = 'INTERRUPTED',
                        progress_message = 'Interrupted by server restart',
                        finished_at_ist = COALESCE(finished_at_ist, ?),
                        error = COALESCE(error, 'Process restarted while job was active'),
                        updated_at_ist = ?
                    WHERE status IN ('QUEUED', 'RUNNING')
                    """,
                    (now_ist, now_ist),
                )
                conn.commit()
                rows = conn.execute(
                    "SELECT * FROM async_jobs ORDER BY rowid DESC LIMIT ?",
                    (self._max_history,),
                ).fetchall()
            with self._lock:
                for row in reversed(rows):
                    try:
                        meta = json.loads(row["meta_json"] or "{}")
                    except Exception:
                        meta = {}
                    try:
                        result = json.loads(row["result_json"]) if row["result_json"] else None
                    except Exception:
                        result = None
                    jid = str(row["job_id"])
                    self._jobs[jid] = {
                        "job_id": jid,
                        "job_type": str(row["job_type"]),
                        "status": str(row["status"]),
                        "progress_pct": int(row["progress_pct"] or 0),
                        "progress_message": str(row["progress_message"] or ""),
                        "created_at_ist": str(row["created_at_ist"]),
                        "finished_at_ist": row["finished_at_ist"],
                        "meta": meta,
                        "result": result,
                        "error": row["error"],
                    }
        except Exception:
            pass

    def _persist_job(self, record: Dict[str, Any]) -> None:
        try:
            now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO async_jobs (
                        job_id, job_type, status, progress_pct, progress_message,
                        created_at_ist, finished_at_ist, meta_json, result_json, error, updated_at_ist
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(record["job_id"]),
                        str(record["job_type"]),
                        str(record["status"]),
                        int(record.get("progress_pct") or 0),
                        str(record.get("progress_message") or ""),
                        str(record["created_at_ist"]),
                        record.get("finished_at_ist"),
                        json.dumps(record.get("meta") or {}, default=str),
                        json.dumps(record["result"], default=str) if record.get("result") is not None else None,
                        record.get("error"),
                        now_ist,
                    ),
                )
                conn.commit()
        except Exception:
            pass

    def _prune_locked(self) -> None:
        while len(self._jobs) > self._max_history:
            oldest_id, _ = self._jobs.popitem(last=False)
            self._cancel_events.pop(oldest_id, None)

    def submit(
        self,
        job_type: str,
        meta: Dict[str, Any],
        fn: Callable[[Callable[[int, int, str], None], threading.Event], Dict[str, Any]],
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        cancel_ev = threading.Event()
        record: Dict[str, Any] = {
            "job_id": job_id,
            "job_type": job_type,
            "status": "QUEUED",
            "progress_pct": 0,
            "progress_message": "Queued...",
            "created_at_ist": now_ist,
            "finished_at_ist": None,
            "meta": dict(meta),
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = record
            self._cancel_events[job_id] = cancel_ev
            self._prune_locked()
            self._persist_job(record)

        def _progress(done: int, total: int, message: str) -> None:
            pct = int(round((done / float(total)) * 100.0)) if total > 0 else 0
            snap: Optional[Dict[str, Any]] = None
            with self._lock:
                if job_id in self._jobs and self._jobs[job_id]["status"] not in {"CANCELLED", "COMPLETED", "FAILED", "INTERRUPTED"}:
                    self._jobs[job_id]["status"] = "RUNNING"
                    self._jobs[job_id]["progress_pct"] = max(0, min(100, pct))
                    self._jobs[job_id]["progress_message"] = message
                    snap = dict(self._jobs[job_id])
            if snap is not None and pct in {0, 25, 50, 75, 100}:
                self._persist_job(snap)

        def _worker() -> None:
            if cancel_ev.is_set():
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "CANCELLED"
                        self._jobs[job_id]["progress_message"] = "Cancelled before execution."
                        self._jobs[job_id]["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                        self._persist_job(self._jobs[job_id])
                return

            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["status"] = "RUNNING"
                    self._jobs[job_id]["progress_message"] = f"Starting {job_type}..."
                    self._persist_job(self._jobs[job_id])
            try:
                res = fn(_progress, cancel_ev)
                with self._lock:
                    if job_id in self._jobs:
                        if cancel_ev.is_set():
                            self._jobs[job_id]["status"] = "CANCELLED"
                            self._jobs[job_id]["progress_message"] = "Cancelled by operator."
                        else:
                            self._jobs[job_id]["status"] = "COMPLETED"
                            self._jobs[job_id]["progress_pct"] = 100
                            self._jobs[job_id]["progress_message"] = "Completed"
                            self._jobs[job_id]["result"] = res
                        self._jobs[job_id]["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                        self._persist_job(self._jobs[job_id])
            except JobCancelledError as exc:
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "CANCELLED"
                        self._jobs[job_id]["progress_message"] = str(exc) or "Cancelled by operator."
                        self._jobs[job_id]["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                        self._persist_job(self._jobs[job_id])
            except Exception as exc:
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "FAILED"
                        self._jobs[job_id]["progress_pct"] = 100
                        self._jobs[job_id]["progress_message"] = str(exc)
                        self._jobs[job_id]["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                        self._jobs[job_id]["error"] = str(exc)
                        self._persist_job(self._jobs[job_id])

        self._pool.submit(_worker)
        return self.get_job(job_id) or record

    def run_sync(
        self,
        job_type: str,
        meta: Dict[str, Any],
        fn: Callable[[Callable[[int, int, str], None], threading.Event], Dict[str, Any]],
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        cancel_ev = threading.Event()
        record: Dict[str, Any] = {
            "job_id": job_id,
            "job_type": job_type,
            "status": "RUNNING",
            "progress_pct": 0,
            "progress_message": f"Running {job_type}...",
            "created_at_ist": now_ist,
            "finished_at_ist": None,
            "meta": dict(meta),
            "result": None,
            "error": None,
        }
        res = fn(lambda _d, _t, _m: None, cancel_ev)
        record["status"] = "COMPLETED"
        record["progress_pct"] = 100
        record["progress_message"] = "Completed"
        record["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        record["result"] = res
        with self._lock:
            self._jobs[job_id] = record
            self._cancel_events[job_id] = cancel_ev
            self._prune_locked()
            self._persist_job(record)
        return record

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ValueError(f"Job '{job_id}' not found.")
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
            if job["status"] in {"QUEUED", "RUNNING"}:
                job["status"] = "CANCELLED"
                job["progress_message"] = "Cancellation requested by operator..."
                job["finished_at_ist"] = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
                self._persist_job(job)
            return dict(job)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def list_jobs(self, limit: int = 15) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())
        items.reverse()
        capped = max(1, min(int(limit), self._max_history))
        out: List[Dict[str, Any]] = []
        for item in items[:capped]:
            slim = dict(item)
            if isinstance(slim.get("result"), dict) and "equity_curve" in slim["result"]:
                slim["result"] = {k: v for k, v in slim["result"].items() if k not in {"equity_curve", "trades"}}
            out.append(slim)
        return out


analytics_job_runner = AsyncJobRunner()

__all__ = ["AsyncJobRunner", "JobCancelledError", "analytics_job_runner"]
