from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
from threading import RLock
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from library_manager.config import AppConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.search_export import (
    SearchThumbnailOptions,
    attach_search_thumbnails,
    build_search_manifest,
    search_manifest_to_html,
)


LOGGER = logging.getLogger(__name__)

MAX_PREVIEW_RESULTS = 25
DEFAULT_PREVIEW_TTL_SECONDS = 15 * 60
DEFAULT_MAX_ACTIVE_PREVIEWS = 32
PREVIEW_ID_PATTERN = re.compile(r"[0-9a-f]{48}")


@dataclass(frozen=True)
class PreviewArtifact:
    preview_id: str
    report_path: Path
    thumbnail_paths: tuple[Path | None, ...]
    created_at: float
    expires_at: float


class SearchPreviewStore:
    """Create, bound, and serve request-scoped read-only preview artifacts."""

    def __init__(
        self,
        preview_root: Path,
        *,
        approved_reports_root: Path,
        ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS,
        max_active: int = DEFAULT_MAX_ACTIVE_PREVIEWS,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("preview TTL must be a positive finite duration")
        if isinstance(max_active, bool) or int(max_active) < 1:
            raise ValueError("active preview cap must be at least one")
        self.preview_root = _approved_child(preview_root, approved_reports_root)
        self.ttl_seconds = ttl
        self.max_active = int(max_active)
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._artifacts: OrderedDict[str, PreviewArtifact] = OrderedDict()
        self._lock = RLock()
        self._cleanup_failures = 0
        with self._lock:
            self._cleanup_stale_unregistered_locked()

    @property
    def active_count(self) -> int:
        with self._lock:
            self._maintain_locked(self._clock())
            return len(self._artifacts)

    @property
    def cleanup_failures(self) -> int:
        with self._lock:
            return self._cleanup_failures

    def active_preview_ids(self) -> tuple[str, ...]:
        with self._lock:
            self._maintain_locked(self._clock())
            return tuple(self._artifacts)

    def cleanup_expired(self) -> int:
        with self._lock:
            before = len(self._artifacts)
            self._maintain_locked(self._clock())
            return before - len(self._artifacts)

    def create_preview(
        self,
        db: ReadOnlySQLite,
        *,
        raw_result: Mapping[str, Any],
        projected_result: Mapping[str, Any],
        base_url: str,
        config: AppConfig | None = None,
    ) -> dict[str, Any]:
        base = validate_loopback_base_url(base_url)
        self.cleanup_expired()
        response = {
            "preview_requested": True,
            "preview_status": "blocked",
            "preview_result_count": 0,
            "preview_thumbnail_count": 0,
        }
        if raw_result.get("read_only") is not True or raw_result.get("database_written") is not False:
            return response
        if projected_result.get("status") not in {"ok", "partially_available"}:
            return response

        projected_rows = projected_result.get("results")
        if not isinstance(projected_rows, list) or not projected_rows:
            response["preview_status"] = "unavailable"
            return response
        if len(projected_rows) > MAX_PREVIEW_RESULTS:
            return response

        raw_rows = raw_result.get("results")
        raw_returned = raw_result.get("returned")
        raw_limit = raw_result.get("limit")
        if (
            not isinstance(raw_rows, list)
            or isinstance(raw_returned, bool)
            or not isinstance(raw_returned, int)
            or isinstance(raw_limit, bool)
            or not isinstance(raw_limit, int)
            or raw_returned != len(raw_rows)
            or len(raw_rows) != len(projected_rows)
            or len(projected_rows) > min(MAX_PREVIEW_RESULTS, raw_limit)
        ):
            return response

        file_ids = [_validated_file_id(row) for row in projected_rows]
        if any(file_id is None for file_id in file_ids):
            return response
        resolved_ids = [int(file_id) for file_id in file_ids if file_id is not None]
        raw_file_ids = [_validated_file_id(row) for row in raw_rows]
        if raw_file_ids != resolved_ids:
            return response
        source_rows = _source_rows_by_file_id(db, resolved_ids)
        location_resolver = CurrentFileLocationResolver(db, config or load_config())

        preview_id = secrets.token_hex(24)
        preview_dir = self.preview_root / preview_id
        try:
            report_path, served_thumbnails, generated_count = self._write_preview_files(
                preview_dir=preview_dir,
                preview_id=preview_id,
                projected_result=projected_result,
                projected_rows=projected_rows,
                resolved_ids=resolved_ids,
                source_rows=source_rows,
                location_resolver=location_resolver,
            )
        except Exception:
            self._cleanup_directory(preview_dir)
            raise

        created_at = self._clock()
        artifact = PreviewArtifact(
            preview_id=preview_id,
            report_path=report_path,
            thumbnail_paths=tuple(served_thumbnails),
            created_at=created_at,
            expires_at=created_at + self.ttl_seconds,
        )
        with self._lock:
            self._maintain_locked(created_at)
            while len(self._artifacts) >= self.max_active:
                _, oldest = self._artifacts.popitem(last=False)
                self._cleanup_artifact_locked(oldest)
            self._artifacts[preview_id] = artifact

        response.update(
            {
                "preview_status": "generated" if generated_count == len(projected_rows) else "partially_available",
                "preview_result_count": len(projected_rows),
                "preview_thumbnail_count": generated_count,
                "review_url": f"{base}/tools/library-search/previews/{preview_id}/",
            }
        )
        return response

    def read_report(self, preview_id: str) -> str | None:
        with self._lock:
            artifact = self._active_artifact_locked(preview_id)
            if artifact is None:
                return None
            content = _read_preview_file(artifact.report_path, self.preview_root)
            if content is None:
                return None
            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                return None

    def read_thumbnail(self, preview_id: str, position: int) -> bytes | None:
        with self._lock:
            artifact = self._active_artifact_locked(preview_id)
            if artifact is None or position < 1 or position > len(artifact.thumbnail_paths):
                return None
            thumbnail_path = artifact.thumbnail_paths[position - 1]
            if thumbnail_path is None:
                return None
            return _read_preview_file(thumbnail_path, self.preview_root)

    def _write_preview_files(
        self,
        *,
        preview_dir: Path,
        preview_id: str,
        projected_result: Mapping[str, Any],
        projected_rows: list[dict[str, Any]],
        resolved_ids: list[int],
        source_rows: Mapping[int, Mapping[str, Any]],
        location_resolver: CurrentFileLocationResolver,
    ) -> tuple[Path, list[Path | None], int]:
        thumbnail_dir = preview_dir / "thumbnails"
        report_path = preview_dir / "review.html"
        thumbnail_rows = [
            {
                "file_id": file_id,
                "root_name": (source_rows.get(file_id) or {}).get("root_name"),
                "relative_path": (source_rows.get(file_id) or {}).get("relative_path"),
                "metadata": dict(row.get("metadata") or {}),
            }
            for row, file_id in zip(projected_rows, resolved_ids, strict=True)
        ]
        thumbnail_manifest = build_search_manifest(
            {
                "search_id": projected_result.get("search_id"),
                "status": projected_result.get("status"),
                "read_only": True,
                "database_written": False,
                "returned": len(thumbnail_rows),
                "scanned": projected_result.get("scanned"),
                "parameters": {},
                "results": thumbnail_rows,
            }
        )
        enriched = attach_search_thumbnails(
            thumbnail_manifest,
            report_path=report_path,
            options=SearchThumbnailOptions(thumbnail_dir=thumbnail_dir),
            location_resolver=location_resolver,
        )

        sanitized_rows: list[dict[str, Any]] = []
        served_thumbnails: list[Path | None] = []
        generated_count = 0
        for index, (row, enriched_row) in enumerate(
            zip(projected_rows, enriched.get("results") or [], strict=True),
            start=1,
        ):
            thumbnail = enriched_row.get("thumbnail") or {}
            generated = thumbnail.get("generated") is True
            thumbnail_path = Path(str(thumbnail["path"])) if generated and thumbnail.get("path") else None
            if thumbnail_path is not None:
                thumbnail_path = _approved_child(thumbnail_path, thumbnail_dir)
                generated_count += 1
            served_thumbnails.append(thumbnail_path)
            logical_root = str(row.get("logical_root") or "")
            relative_path = str(row.get("relative_path") or "")
            display_path = "/".join(part for part in (logical_root, relative_path) if part)
            sanitized_rows.append(
                {
                    "file_id": row.get("file_id"),
                    "display_path": display_path,
                    "root_id": logical_root,
                    "root_name": logical_root,
                    "relative_path": relative_path,
                    "path": None,
                    "filename": row.get("filename"),
                    "width": row.get("width"),
                    "height": row.get("height"),
                    "missing": row.get("missing"),
                    "score": row.get("score"),
                    "similarity": row.get("similarity"),
                    "reason": row.get("reason"),
                    "metadata": dict(row.get("metadata") or {}),
                    "thumbnail": {
                        "generated": generated,
                        "source_readonly": True,
                        "path": None,
                        "relative_path": f"thumbnail/{index}" if generated else None,
                        "kind": thumbnail.get("kind") if generated else None,
                        "fallback_reason": thumbnail.get("fallback_reason") if generated else None,
                        "error": None if generated else "Source image is unavailable or could not be decoded for preview.",
                    },
                }
            )

        sanitized_manifest = build_search_manifest(
            {
                "search_id": projected_result.get("search_id"),
                "status": projected_result.get("status"),
                "read_only": True,
                "database_written": False,
                "returned": len(sanitized_rows),
                "scanned": projected_result.get("scanned"),
                "parameters": {},
                "results": sanitized_rows,
            }
        )
        sanitized_manifest["export_safety"].update(
            {
                "metadata_only": False,
                "images_embedded": False,
                "images_copied": False,
                "thumbnails_generated": True,
                "derivative_thumbnails": True,
                "source_images_modified": False,
                "sidecars_written": False,
            }
        )
        report_path.write_text(search_manifest_to_html(sanitized_manifest), encoding="utf-8")
        return _approved_child(report_path, preview_dir), served_thumbnails, generated_count

    def _active_artifact_locked(self, preview_id: str) -> PreviewArtifact | None:
        if PREVIEW_ID_PATTERN.fullmatch(preview_id or "") is None:
            return None
        self._maintain_locked(self._clock())
        return self._artifacts.get(preview_id)

    def _maintain_locked(self, now: float) -> None:
        expired_ids = [
            preview_id
            for preview_id, artifact in self._artifacts.items()
            if artifact.expires_at <= now
        ]
        for preview_id in expired_ids:
            artifact = self._artifacts.pop(preview_id)
            self._cleanup_artifact_locked(artifact)
        self._cleanup_stale_unregistered_locked()

    def _cleanup_stale_unregistered_locked(self) -> None:
        if not self.preview_root.is_dir():
            return
        try:
            children = tuple(self.preview_root.iterdir())
        except OSError:
            self._record_cleanup_failure()
            return
        active_ids = set(self._artifacts)
        now = self._wall_clock()
        for child in children:
            if PREVIEW_ID_PATTERN.fullmatch(child.name) is None or child.name in active_ids:
                continue
            try:
                age_seconds = now - os.lstat(child).st_mtime
            except OSError:
                continue
            if age_seconds >= self.ttl_seconds:
                self._cleanup_directory(child)

    def _cleanup_artifact_locked(self, artifact: PreviewArtifact) -> None:
        self._cleanup_directory(artifact.report_path.parent)

    def _cleanup_directory(self, directory: Path) -> None:
        if not _remove_preview_directory(self.preview_root, directory):
            self._record_cleanup_failure()

    def _record_cleanup_failure(self) -> None:
        with self._lock:
            self._cleanup_failures += 1
        LOGGER.warning("Preview artifact cleanup failed closed; search execution remains unchanged.")


def validate_loopback_base_url(value: str) -> str:
    candidate = str(value or "").strip().rstrip("/")
    parsed = urlparse(candidate)
    if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("preview base URL must be an explicit loopback HTTP origin")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("preview base URL must be an explicit loopback HTTP origin")
    if parsed.path not in {"", "/"}:
        raise ValueError("preview base URL must be an explicit loopback HTTP origin")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("preview base URL must use a valid port") from exc
    if port is None or port < 1 or port > 65535:
        raise ValueError("preview base URL must use an explicit valid port")
    return candidate


def _validated_file_id(row: Any) -> int | None:
    if not isinstance(row, Mapping):
        return None
    value = row.get("file_id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _source_rows_by_file_id(
    db: ReadOnlySQLite,
    file_ids: list[int],
) -> dict[int, dict[str, Any]]:
    unique_ids = list(dict.fromkeys(file_ids))[:MAX_PREVIEW_RESULTS]
    if not unique_ids:
        return {}
    placeholders = ",".join("?" for _ in unique_ids)
    rows = db.fetch_all(
        f"SELECT file_id, root_name, relative_path FROM files WHERE file_id IN ({placeholders})",
        unique_ids,
        limit=MAX_PREVIEW_RESULTS,
    )
    return {
        int(row["file_id"]): dict(row)
        for row in rows
        if row.get("file_id") is not None
    }


def _approved_child(path: Path, approved_root: Path) -> Path:
    resolved_path = Path(path).resolve()
    resolved_root = Path(approved_root).resolve()
    if resolved_path != resolved_root and resolved_root not in resolved_path.parents:
        raise ValueError("preview artifacts must remain under the approved reports directory")
    return resolved_path


def _read_preview_file(path: Path, preview_root: Path) -> bytes | None:
    try:
        root = Path(preview_root).resolve(strict=True)
        candidate = Path(path)
        if not candidate.is_absolute() or _has_dot_segments(candidate):
            return None
        resolved = candidate.resolve(strict=True)
        if root not in resolved.parents or resolved != candidate:
            return None
        if _path_chain_has_reparse_point(root, resolved) or not resolved.is_file():
            return None
        return resolved.read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None


def _remove_preview_directory(preview_root: Path, candidate: Path) -> bool:
    """Remove one proven direct token child without following reparse points."""
    try:
        root = Path(preview_root).resolve(strict=False)
        target = Path(candidate)
        if not target.is_absolute() or _has_dot_segments(target):
            return False
        if target.parent != root or PREVIEW_ID_PATTERN.fullmatch(target.name) is None:
            return False
        if not os.path.lexists(target):
            return True
        if _is_reparse_point(target):
            return False
        resolved = target.resolve(strict=True)
        if resolved != target or resolved.parent != root or not resolved.is_dir():
            return False
        if _tree_has_reparse_point(resolved):
            return False
        shutil.rmtree(resolved)
        return not os.path.lexists(resolved)
    except (OSError, RuntimeError, ValueError):
        return False


def _has_dot_segments(path: Path) -> bool:
    return any(part in {".", ".."} for part in path.parts)


def _is_reparse_point(path: Path) -> bool:
    details = os.lstat(path)
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) or 0)
    return stat.S_ISLNK(details.st_mode) or bool(reparse_flag and attributes & reparse_flag)


def _path_chain_has_reparse_point(root: Path, target: Path) -> bool:
    relative = target.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if _is_reparse_point(current):
            return True
    return False


def _tree_has_reparse_point(root: Path) -> bool:
    pending = [root]
    while pending:
        current = pending.pop()
        if _is_reparse_point(current):
            return True
        with os.scandir(current) as entries:
            for entry in entries:
                path = Path(entry.path)
                if _is_reparse_point(path):
                    return True
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
    return False
