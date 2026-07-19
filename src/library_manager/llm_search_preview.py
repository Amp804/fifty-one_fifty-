from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import secrets
from threading import RLock
from typing import Any, Mapping
from urllib.parse import urlparse

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.search_export import (
    SearchThumbnailOptions,
    attach_search_thumbnails,
    build_search_manifest,
    search_manifest_to_html,
)


MAX_PREVIEW_RESULTS = 25
PREVIEW_ID_PATTERN = re.compile(r"[0-9a-f]{48}")


@dataclass(frozen=True)
class PreviewArtifact:
    preview_id: str
    report_path: Path
    thumbnail_paths: tuple[Path | None, ...]


class SearchPreviewStore:
    """Create and serve request-scoped, read-only search preview artifacts."""

    def __init__(self, preview_root: Path, *, approved_reports_root: Path) -> None:
        self.preview_root = _approved_child(preview_root, approved_reports_root)
        self._artifacts: dict[str, PreviewArtifact] = {}
        self._lock = RLock()

    def create_preview(
        self,
        db: ReadOnlySQLite,
        *,
        raw_result: Mapping[str, Any],
        projected_result: Mapping[str, Any],
        base_url: str,
    ) -> dict[str, Any]:
        base = validate_loopback_base_url(base_url)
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
        source_paths = _source_paths_by_file_id(db, resolved_ids)

        preview_id = secrets.token_hex(24)
        preview_dir = _approved_child(self.preview_root / preview_id, self.preview_root)
        thumbnail_dir = preview_dir / "thumbnails"
        report_path = preview_dir / "review.html"

        thumbnail_rows = []
        for row, file_id in zip(projected_rows, resolved_ids, strict=True):
            thumbnail_rows.append(
                {
                    "file_id": file_id,
                    "path": source_paths.get(file_id),
                    "metadata": dict(row.get("metadata") or {}),
                }
            )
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

        artifact = PreviewArtifact(
            preview_id=preview_id,
            report_path=report_path,
            thumbnail_paths=tuple(served_thumbnails),
        )
        with self._lock:
            self._artifacts[preview_id] = artifact

        response.update(
            {
                "preview_status": "generated" if generated_count == len(sanitized_rows) else "partially_available",
                "preview_result_count": len(sanitized_rows),
                "preview_thumbnail_count": generated_count,
                "review_url": f"{base}/tools/library-search/previews/{preview_id}/",
            }
        )
        return response

    def get(self, preview_id: str) -> PreviewArtifact | None:
        if PREVIEW_ID_PATTERN.fullmatch(preview_id or "") is None:
            return None
        with self._lock:
            return self._artifacts.get(preview_id)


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


def _source_paths_by_file_id(db: ReadOnlySQLite, file_ids: list[int]) -> dict[int, str]:
    unique_ids = list(dict.fromkeys(file_ids))[:MAX_PREVIEW_RESULTS]
    if not unique_ids:
        return {}
    placeholders = ",".join("?" for _ in unique_ids)
    rows = db.fetch_all(
        f"SELECT file_id, path FROM files WHERE file_id IN ({placeholders})",
        unique_ids,
        limit=MAX_PREVIEW_RESULTS,
    )
    return {
        int(row["file_id"]): str(row["path"])
        for row in rows
        if row.get("file_id") is not None and row.get("path")
    }


def _approved_child(path: Path, approved_root: Path) -> Path:
    resolved_path = Path(path).resolve()
    resolved_root = Path(approved_root).resolve()
    if resolved_path != resolved_root and resolved_root not in resolved_path.parents:
        raise ValueError("preview artifacts must remain under the approved reports directory")
    return resolved_path
