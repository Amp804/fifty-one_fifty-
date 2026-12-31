"""Bounded in-process background jobs for Studio's read-only library scans."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import logging
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location_generation import inspect_file_location_namespace_generation_connection
from library_manager.guarded_operation_checkpoint import inspect_guarded_operation_checkpoint_lookup_connection
from library_manager.studio_library_scan import LibraryScanner

LOGGER = logging.getLogger(__name__)
TERMINAL = frozenset({"complete", "partial", "cancelled", "failed"})


def catalog_state(db: ReadOnlySQLite) -> dict[str, Any]:
    """Bind scans to the database file and its maintained location generation."""
    path = db.db_path.resolve(strict=True)
    details = path.stat()
    with db.read_snapshot() as conn:
        checkpoint = inspect_guarded_operation_checkpoint_lookup_connection(conn)
        generation = inspect_file_location_namespace_generation_connection(conn, lookup_only=True)
        active = None
        if checkpoint.get("schema_ready"):
            active = conn.execute("SELECT count(*) FROM main.guarded_operations WHERE lifecycle='active' OR terminal_at IS NULL").fetchone()[0]
    return {
        "path": str(path),
        "device": details.st_dev,
        "inode": details.st_ino,
        "checkpoint_version": checkpoint.get("schema_version") if checkpoint.get("schema_ready") else None,
        "database_identity": generation.get("database_identity_sha256"),
        "generation": generation.get("generation") if generation.get("schema_ready") else None,
        "active_operations": active,
    }


@dataclass
class ScanJob:
    scan_id: str
    profile: str
    config: AppConfig
    db_path: Path
    root_id: str | None
    folder: str
    recursive: bool
    status: str = "queued"
    progress: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    classifications: dict[str, list[int]] = field(default_factory=dict)
    catalog: dict[str, Any] | None = None
    error: str | None = None
    validate_page: Callable[[], None] | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None

    def public(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "status": self.status,
            "scope": {"root_id": self.root_id, "folder": self.folder, "recursive": self.recursive},
            "progress": dict(self.progress),
            "summary": self.summary,
            "result_count": len(self.results),
            "error": self.error,
            "elapsed_seconds": round((self.finished or time.monotonic()) - self.started, 3),
            "read_only": True,
        }


class ScanInterrupted(Exception):
    """Expected cancellation or a safe, user-facing preview limit."""


class ScanJobRegistry:
    """Keep at most two jobs, one running, with immutable completed results."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, ScanJob] = {}

    def start(self, profile: str, config: AppConfig, db_path: Path, root_id: str | None,
              folder: str, recursive: bool, *, worker: Callable | None = None) -> dict[str, Any]:
        with self._lock:
            if any(job.status not in TERMINAL for job in self._jobs.values()):
                raise RuntimeError("A library scan is already running. Cancel it or wait for completion.")
            while len(self._jobs) >= 2:
                del self._jobs[next(iter(self._jobs))]
            job = ScanJob(uuid4().hex, profile, config, db_path, root_id, folder, recursive)
            self._jobs[job.scan_id] = job
            threading.Thread(target=self._run, args=(job, worker), daemon=True, name="studio-library-scan").start()
            return job.public()

    def _run(self, job: ScanJob, worker: Callable | None = None) -> None:
        def progress(update: dict[str, Any]) -> None:
            with self._lock:
                job.progress = dict(update)

        with self._lock:
            job.status = "running"
        try:
            db = ReadOnlySQLite(job.db_path, query_timeout_ms=120_000)
            before = catalog_state(db)
            scan = worker(db, job.cancel.is_set, progress) if worker else LibraryScanner(db, job.config).scan(
                job.root_id, job.folder, job.recursive, cancelled=job.cancel.is_set, progress=progress,
            )
            after = catalog_state(db)
            summary = scan["summary"]
            rows = scan["results"]
            classes: dict[str, list[int]] = {}
            for index, row in enumerate(rows):
                classes.setdefault(row["classification"], []).append(index)
                if row.get("duplicate"):
                    classes.setdefault("duplicate", []).append(index)
            with self._lock:
                job.summary = summary
                job.results = rows
                job.classifications = classes
                job.catalog = after
                job.validate_page = scan.get("validate_page")
                if job.cancel.is_set() or summary.get("cancelled") or scan.get("cancelled"):
                    job.status = "cancelled"
                elif before != after:
                    job.status = "partial"
                    job.error = "Catalog identity or location generation changed during the scan. Scan again before previewing."
                elif not summary.get("complete", scan.get("complete", True)):
                    job.status = "partial"
                else:
                    job.status = "complete"
        except ScanInterrupted as exc:
            with self._lock:
                job.status = "cancelled" if job.cancel.is_set() else "partial"
                job.error = str(exc)
        except Exception:
            LOGGER.exception("Studio library scan failed")
            with self._lock:
                job.status = "cancelled" if job.cancel.is_set() else "failed"
                job.error = "Scan could not finish. Check the configured catalog, roots and local service log."
        finally:
            with self._lock:
                job.finished = time.monotonic()

    def _get(self, scan_id: str, profile: str) -> ScanJob:
        job = self._jobs.get(scan_id)
        if job is None or job.profile != profile:
            raise KeyError(scan_id)
        return job

    def status(self, scan_id: str, profile: str) -> dict[str, Any]:
        with self._lock:
            return self._get(scan_id, profile).public()

    def cancel(self, scan_id: str, profile: str) -> dict[str, Any]:
        with self._lock:
            job = self._get(scan_id, profile)
            if job.status not in TERMINAL:
                job.cancel.set()
            return job.public()

    def page(self, scan_id: str, profile: str, classification: str | None,
             offset: int, limit: int) -> dict[str, Any]:
        with self._lock:
            job = self._get(scan_id, profile)
            if job.status not in TERMINAL:
                raise RuntimeError("Scan results are available after scanning finishes.")
            if job.validate_page and (job.error or job.status == "cancelled"):
                raise RuntimeError("This preview is incomplete. Refresh the selection.")
        # Rechecking local evidence can be slow. Never hold the registry lock for I/O.
        if job.validate_page:
            job.validate_page()
        with self._lock:
            indices = (job.classifications.get(classification, []) if classification
                       else range(len(job.results)))
            return {
                "items": [dict(job.results[index], index=index) for index in indices[offset:offset + limit]],
                "total": len(indices), "offset": offset, "limit": limit,
                "status": job.status,
            }

    def selected(self, scan_id: str, profile: str, indices: list[int]) -> tuple[ScanJob, list[dict[str, Any]]]:
        with self._lock:
            job = self._get(scan_id, profile)
            if job.status != "complete":
                raise RuntimeError("A complete, current scan is required for reconciliation preview.")
            if len(set(indices)) != len(indices) or any(index < 0 or index >= len(job.results) for index in indices):
                raise ValueError("Select distinct rows from the completed scan.")
            return job, [dict(job.results[index], index=index) for index in indices]
