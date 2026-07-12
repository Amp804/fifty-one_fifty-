from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from time import perf_counter
from typing import Any

from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.image_io.formats import IMAGE_EXTENSIONS


ALLOWED_SOURCE_TYPES = frozenset({"instagram", "erome", "manual", "decided", "other"})
DEFAULT_MAX_FILES = 5_000
MAX_FILES = 10_000
DEFAULT_LARGE_SCAN_THRESHOLD = 50_000
DEFAULT_SAMPLE_LIMIT = 25
MAX_SAMPLE_LIMIT = 100
HASH_CHUNK_SIZE = 1024 * 1024
SUPPORTED_STATUSES = frozenset({"ok", "ready", "verified"})

PROPOSED_PROCESSING_STATES = (
    "metadata_pending",
    "exact_hash_pending",
    "face_embedding_pending",
    "global_image_embedding_pending",
    "tag_normalization_pending",
    "model_stage_pending",
)


@dataclass(frozen=True)
class IngestionPreflightRequest:
    profile: str = "production"
    root_id: str = ""
    relative_path: str | None = None
    folder: str | None = None
    recursive: bool = True
    source_type: str | None = None
    source_reference: str | None = None
    compute_hashes: bool = False
    max_files: int = DEFAULT_MAX_FILES
    large_scan_threshold: int = DEFAULT_LARGE_SCAN_THRESHOLD
    allow_large_scan: bool = False
    sample_limit: int = DEFAULT_SAMPLE_LIMIT

    def normalized(self) -> "IngestionPreflightRequest":
        source_type = _normalized_text(self.source_type)
        if source_type is not None:
            source_type = source_type.lower()
        folder = _normalized_scope_fragment(self.folder)
        relative_path = _normalized_scope_fragment(self.relative_path)
        if folder and relative_path and folder != relative_path:
            raise ValueError("relative_path and folder refer to different scopes")
        scope = relative_path or folder
        if source_type and source_type not in ALLOWED_SOURCE_TYPES:
            raise ValueError(f"Unsupported source_type: {self.source_type}")
        return IngestionPreflightRequest(
            profile=self.profile,
            root_id=_normalized_text(self.root_id) or "",
            relative_path=scope,
            folder=scope,
            recursive=bool(self.recursive),
            source_type=source_type,
            source_reference=_normalized_text(self.source_reference),
            compute_hashes=bool(self.compute_hashes),
            max_files=_clamp_int(self.max_files, default=DEFAULT_MAX_FILES, minimum=1, maximum=MAX_FILES),
            large_scan_threshold=max(0, int(self.large_scan_threshold or DEFAULT_LARGE_SCAN_THRESHOLD)),
            allow_large_scan=bool(self.allow_large_scan),
            sample_limit=_clamp_int(self.sample_limit, default=DEFAULT_SAMPLE_LIMIT, minimum=1, maximum=MAX_SAMPLE_LIMIT),
        )


class IngestionPreflightService:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig | None = None):
        self.db = db
        self.config = config or load_config()

    def preflight(self, request: IngestionPreflightRequest) -> dict[str, Any]:
        started = perf_counter()
        normalized = request.normalized()
        warnings: list[str] = []
        blocked_reasons: list[str] = []

        root = self._resolve_root(normalized.root_id)
        if root is None:
            return self._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                reason=f"Root {normalized.root_id!r} is not configured.",
            )

        root_path = Path(root.path)
        if not root_path.exists():
            return self._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Configured root path does not exist: {root_path}",
            )

        try:
            root_real = root_path.resolve(strict=True)
            scoped_root = self._resolve_scoped_root(root_real, normalized.relative_path)
        except ValueError as exc:
            return self._blocked(normalized, warnings, blocked_reasons, started, root=root, reason=str(exc))
        except OSError as exc:
            return self._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Unable to resolve scoped root: {exc}",
            )

        if not scoped_root.exists():
            return self._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Requested scope does not exist: {scoped_root}",
            )

        existing_rows = self._existing_file_rows(normalized.root_id)
        existing_by_relative = _group_by(existing_rows, "relative_path")
        existing_by_filename_size = _group_by_filename_size(existing_rows)
        existing_paths_in_scope = {
            str(row.get("relative_path") or ""): row
            for row in existing_rows
            if self._row_in_scope(str(row.get("relative_path") or ""), normalized.relative_path, normalized.recursive)
        }
        existing_hash_index = self._load_existing_hash_index(normalized.root_id)
        hash_index_available = bool(existing_hash_index["available"])
        preferred_hash_algorithm = self._preferred_hash_algorithm(existing_hash_index) if hash_index_available else "sha256"
        if normalized.compute_hashes and not hash_index_available:
            warnings.append("asset_hashes table is unavailable; exact duplicate and replacement comparisons are limited.")
        scanned_rows: list[dict[str, Any]] = []
        scan_started = perf_counter()
        scan_capped = False
        for discovered in self._discover_files(scoped_root, normalized.recursive):
            if len(scanned_rows) >= normalized.max_files:
                scan_capped = True
                warnings.append(f"max_files cap reached at {normalized.max_files} discovered entries.")
                break
            info = self._build_discovered_row(
                discovered,
                normalized,
                root_real,
                existing_by_relative,
                existing_by_filename_size,
            )
            scanned_rows.append(info)
        scan_ms = round((perf_counter() - scan_started) * 1000.0, 3)

        discovered_count = len(scanned_rows)
        supported_count = sum(1 for row in scanned_rows if row["supported"])
        classification_counts = self._classification_counts(scanned_rows)
        missing_rows = self._missing_rows(existing_paths_in_scope, scanned_rows)
        missing_count = len(missing_rows)

        threshold = max(0, int(normalized.large_scan_threshold))
        would_exceed_threshold = discovered_count > threshold
        if would_exceed_threshold and not normalized.allow_large_scan:
            blocked_reasons.extend(
                [
                    f"Discovered candidate count {discovered_count} exceeds large_scan_threshold={threshold}.",
                    "Use a smaller root/path/folder scope or pass --allow-large-scan.",
                ]
            )
            payload = self._result_payload(
                normalized,
                root=root,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                status="blocked",
                discovered_count=discovered_count,
                supported_count=supported_count,
                classification_counts=classification_counts,
                missing_rows=missing_rows,
                sample_rows=self._sample_rows(scanned_rows, normalized.sample_limit),
                threshold=threshold,
                would_exceed_threshold=True,
                would_run=False,
                hash_index_available=hash_index_available,
                preferred_hash_algorithm=preferred_hash_algorithm,
                started=started,
                scan_ms=scan_ms,
                hash_ms=0.0,
                scan_capped=scan_capped,
            )
            return payload

        hash_started = perf_counter()
        if normalized.compute_hashes:
            self._apply_hashes(scanned_rows, existing_hash_index)
        hash_ms = round((perf_counter() - hash_started) * 1000.0, 3)

        classification_counts = self._classification_counts(scanned_rows)
        missing_rows = self._missing_rows(existing_paths_in_scope, scanned_rows)
        missing_count = len(missing_rows)
        supported_count = sum(1 for row in scanned_rows if row["supported"])
        status = "ok"
        if scan_capped or (normalized.compute_hashes and not hash_index_available):
            status = "partially_available"
        if not hash_index_available and normalized.compute_hashes:
            warnings.append("Exact duplicate detection is partially available because asset_hashes is missing.")

        payload = self._result_payload(
            normalized,
            root=root,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            status=status,
            discovered_count=discovered_count,
            supported_count=supported_count,
            classification_counts=classification_counts,
            missing_rows=missing_rows,
            sample_rows=self._sample_rows(scanned_rows, normalized.sample_limit),
            threshold=threshold,
            would_exceed_threshold=would_exceed_threshold,
            would_run=True,
            hash_index_available=hash_index_available,
            preferred_hash_algorithm=preferred_hash_algorithm,
            started=started,
            scan_ms=scan_ms,
            hash_ms=hash_ms,
            scan_capped=scan_capped,
        )
        return payload

    def _resolve_root(self, root_id: str) -> LibraryRootConfig | None:
        for root in self.config.library_roots:
            if root.root_id == root_id or root.root_name == root_id:
                return root
        return None

    def _resolve_scoped_root(self, root_path: Path, relative_path: str | None) -> Path:
        scope = relative_path or ""
        if not scope:
            return root_path
        scoped = root_path / Path(scope)
        scoped_real = scoped.resolve(strict=False)
        try:
            scoped_real.relative_to(root_path)
        except ValueError as exc:
            raise ValueError("Requested scope escapes the configured root") from exc
        return scoped_real

    def _existing_file_rows(self, root_id: str) -> list[dict[str, Any]]:
        if not self.db.table_exists("files"):
            return []
        return self.db.fetch_all(
            """
            SELECT file_id, root_name, relative_path, parent_folder, filename, extension,
                   size_bytes, mtime_ns, missing, read_error, path AS absolute_path
            FROM files
            WHERE root_name = ?
            ORDER BY file_id
            """,
            (root_id,),
        )

    def _load_existing_hash_index(self, root_id: str) -> dict[str, Any]:
        if not self.db.table_exists("asset_hashes"):
            return {"available": False, "by_value": {}, "by_file": {}, "algorithm_counts": []}
        rows = self.db.fetch_all(
            """
            SELECT ah.file_id, ah.hash_algorithm, ah.content_hash, ah.status
            FROM asset_hashes ah
            JOIN files f ON f.file_id = ah.file_id
            WHERE f.root_name = ?
            ORDER BY ah.file_id, ah.hash_id
            """,
            (root_id,),
        )
        by_value: dict[tuple[str, str], set[int]] = {}
        by_file: dict[int, list[dict[str, Any]]] = {}
        algorithm_counts: dict[str, int] = {}
        for row in rows:
            algorithm = _normalized_text(row.get("hash_algorithm")) or "unknown"
            content_hash = _normalized_text(row.get("content_hash"))
            status = _normalized_text(row.get("status"))
            if not content_hash or not _is_valid_hash_value(algorithm, content_hash) or not _is_acceptable_hash_status(status):
                continue
            file_id = int(row["file_id"])
            algorithm_counts[algorithm] = algorithm_counts.get(algorithm, 0) + 1
            by_value.setdefault((algorithm, content_hash.lower()), set()).add(file_id)
            by_file.setdefault(file_id, []).append(
                {
                    "file_id": file_id,
                    "hash_algorithm": algorithm,
                    "content_hash": content_hash.lower(),
                    "status": status,
                }
            )
        return {
            "available": True,
            "by_value": by_value,
            "by_file": by_file,
            "algorithm_counts": [
                {"hash_algorithm": algorithm, "row_count": count}
                for algorithm, count in sorted(algorithm_counts.items(), key=lambda item: (-item[1], item[0]))
            ],
        }

    def _discover_files(self, scoped_root: Path, recursive: bool) -> list[dict[str, Any]]:
        discovered: list[dict[str, Any]] = []
        stack = [scoped_root]
        visited: set[str] = set()
        while stack:
            current = stack.pop()
            current_key = str(current.resolve(strict=False)).lower()
            if current_key in visited:
                continue
            visited.add(current_key)
            try:
                entries = sorted(os.scandir(current), key=lambda item: item.name.lower())
            except OSError as exc:
                discovered.append(
                    {
                        "path": str(current),
                        "relative_path": None,
                        "filename": current.name,
                        "extension": current.suffix.lower(),
                        "size_bytes": None,
                        "mtime_ns": None,
                        "supported": False,
                        "readable": False,
                        "classification": "unreadable",
                        "reason": f"Unable to read directory: {exc}",
                        "hash_needed": False,
                        "hash_algorithm": None,
                        "content_hash": None,
                    }
                )
                continue
            for entry in entries:
                try:
                    entry_path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        if entry.is_symlink():
                            discovered.append(
                                {
                                    "path": str(entry_path),
                                    "relative_path": None,
                                    "filename": entry.name,
                                    "extension": "",
                                    "size_bytes": None,
                                    "mtime_ns": None,
                                    "supported": False,
                                    "readable": False,
                                    "classification": "path_conflict",
                                    "reason": "Directory symlink or reparse point was skipped to preserve root containment.",
                                    "hash_needed": False,
                                    "hash_algorithm": None,
                                    "content_hash": None,
                                }
                            )
                            continue
                        if recursive:
                            stack.append(entry_path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    discovered.append(
                        {
                            "path": str(entry_path),
                            "relative_path": None,
                            "filename": entry.name,
                            "extension": entry_path.suffix.lower(),
                            "size_bytes": int(stat.st_size),
                            "mtime_ns": int(stat.st_mtime_ns),
                            "supported": entry_path.suffix.lower() in IMAGE_EXTENSIONS,
                            "readable": True,
                            "classification": None,
                            "reason": "",
                            "hash_needed": False,
                            "hash_algorithm": None,
                            "content_hash": None,
                        }
                    )
                except OSError as exc:
                    discovered.append(
                        {
                            "path": str(entry.path),
                            "relative_path": None,
                            "filename": entry.name,
                            "extension": Path(entry.name).suffix.lower(),
                            "size_bytes": None,
                            "mtime_ns": None,
                            "supported": Path(entry.name).suffix.lower() in IMAGE_EXTENSIONS,
                            "readable": False,
                            "classification": "unreadable",
                            "reason": f"Unable to inspect file: {exc}",
                            "hash_needed": False,
                            "hash_algorithm": None,
                            "content_hash": None,
                        }
                    )
        return discovered

    def _build_discovered_row(
        self,
        row: dict[str, Any],
        request: IngestionPreflightRequest,
        root_path: Path,
        existing_by_relative: dict[str, list[dict[str, Any]]],
        existing_by_filename_size: dict[tuple[str, int | None], list[dict[str, Any]]],
    ) -> dict[str, Any]:
        path = Path(row["path"])
        try:
            root_relative_path = str(path.resolve(strict=False).relative_to(root_path))
        except ValueError:
            row["classification"] = "path_conflict"
            row["reason"] = "Discovered file escapes the configured root through a symlink or reparse point."
            row["readable"] = False
            row["supported"] = False
            row["relative_path"] = None
            row["display_path"] = display_path(request.root_id, None, row["path"])
            return row
        row["relative_path"] = root_relative_path
        row["display_path"] = display_path(request.root_id, root_relative_path, row["path"])
        if not row["readable"]:
            row["classification"] = row["classification"] or "unreadable"
            return row
        if not row["supported"]:
            row["classification"] = "unsupported"
            row["reason"] = "File extension is not in the supported image list."
            return row
        existing_rows = existing_by_relative.get(root_relative_path or "", [])
        if len(existing_rows) > 1:
            row["classification"] = "path_conflict"
            row["reason"] = "More than one existing file row shares this root-relative path."
            return row
        if existing_rows:
            existing = existing_rows[0]
            same_size = _same_int(existing.get("size_bytes"), row.get("size_bytes"))
            same_mtime = _same_int(existing.get("mtime_ns"), row.get("mtime_ns"))
            if same_size and same_mtime and not _coerce_bool(existing.get("missing")):
                row["classification"] = "unchanged"
                row["reason"] = "Cheap evidence matches the existing file row."
            else:
                row["classification"] = "changed_at_existing_path"
                row["reason"] = "Size or modification time differs from the existing file row."
                row["hash_needed"] = True
            row["existing_file_id"] = existing.get("file_id")
            row["existing_missing"] = _coerce_bool(existing.get("missing"))
            row["existing_size_bytes"] = existing.get("size_bytes")
            row["existing_mtime_ns"] = existing.get("mtime_ns")
            row["existing_relative_path"] = existing.get("relative_path")
            row["existing_root_name"] = existing.get("root_name")
            row["existing_display_path"] = display_path(existing.get("root_name"), existing.get("relative_path"), existing.get("absolute_path"))
            return row

        same_name_size_matches = existing_by_filename_size.get((str(row.get("filename") or "").lower(), row.get("size_bytes")))
        if same_name_size_matches:
            row["classification"] = "requires_hash_for_classification"
            row["reason"] = "A same-root file with the same filename and size exists, so exact duplicate classification needs a hash."
            row["hash_needed"] = True
            if same_name_size_matches:
                row["candidate_existing_file_ids"] = [match.get("file_id") for match in same_name_size_matches if match.get("file_id") is not None][:10]
            return row

        row["classification"] = "new"
        row["reason"] = "No matching existing file row was found for this root-relative path."
        row["hash_needed"] = True
        return row

    def _apply_hashes(self, rows: list[dict[str, Any]], hash_index: dict[str, Any]) -> None:
        if not hash_index["available"]:
            for row in rows:
                if row.get("hash_needed") and row.get("supported") and row.get("readable"):
                    row["hash_algorithm"] = "sha256"
                    row["content_hash"] = _hash_file(Path(row["path"]), algorithm="sha256")
            return

        by_value: dict[tuple[str, str], set[int]] = hash_index["by_value"]
        by_file: dict[int, list[dict[str, Any]]] = hash_index["by_file"]
        for row in rows:
            if not row.get("hash_needed") or not row.get("supported") or not row.get("readable"):
                continue
            algorithm = self._preferred_hash_algorithm(hash_index)
            content_hash = _hash_file(Path(row["path"]), algorithm=algorithm)
            row["hash_algorithm"] = algorithm
            row["content_hash"] = content_hash
            existing_file_id = row.get("existing_file_id")
            own_matches = {
                item["content_hash"]
                for item in by_file.get(int(existing_file_id), [])
                if int(existing_file_id) == item["file_id"]
            } if existing_file_id is not None else set()
            if existing_file_id is not None and content_hash in own_matches:
                row["classification"] = "unchanged"
                row["reason"] = "Exact hash confirms the file matches the existing file row."
                continue
            matched_file_ids = sorted(by_value.get((algorithm, content_hash.lower()), set()))
            if matched_file_ids:
                if existing_file_id is None:
                    row["classification"] = "exact_duplicate_existing_file"
                    row["reason"] = "Computed hash matches an existing file row."
                else:
                    row["classification"] = "possible_replacement"
                    row["reason"] = "Computed hash matches a different existing file row, so this path may have been replaced."
                row["matched_exact_file_ids"] = matched_file_ids
            else:
                if row["classification"] == "changed_at_existing_path":
                    row["reason"] = "Cheap evidence changed and the computed hash did not match an existing exact hash."
                elif row["classification"] == "requires_hash_for_classification":
                    row["classification"] = "new"
                    row["reason"] = "Computed hash did not match any existing exact hash."
                else:
                    row["reason"] = "Computed hash did not match an existing exact hash."

    def _preferred_hash_algorithm(self, hash_index: dict[str, Any]) -> str:
        counts = hash_index.get("algorithm_counts") or []
        for item in counts:
            if str(item.get("hash_algorithm") or "").lower() == "sha256":
                return "sha256"
        if counts:
            return str(counts[0].get("hash_algorithm") or "sha256").lower()
        return "sha256"

    def _missing_rows(self, existing_rows: dict[str, dict[str, Any]], scanned_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        discovered = {str(row.get("relative_path") or "") for row in scanned_rows}
        missing = []
        for relative_path, row in existing_rows.items():
            if relative_path not in discovered:
                missing.append(
                    {
                        "file_id": row.get("file_id"),
                        "relative_path": relative_path,
                        "path": row.get("absolute_path"),
                        "root_name": row.get("root_name"),
                        "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path")),
                    }
                )
        return missing

    def _row_in_scope(self, relative_path: str, scope: str | None, recursive: bool) -> bool:
        path = PureWindowsPath(relative_path.replace("/", "\\"))
        if not scope:
            return recursive or len(path.parts) == 1
        scope_path = PureWindowsPath(scope.replace("/", "\\"))
        if recursive:
            return path == scope_path or str(path).lower().startswith(str(scope_path).lower().rstrip("\\") + "\\")
        return path.parent == scope_path

    def _sample_rows(self, rows: list[dict[str, Any]], sample_limit: int) -> list[dict[str, Any]]:
        sample = []
        for index, row in enumerate(sorted(rows, key=lambda item: str(item.get("relative_path") or item.get("path") or "")), start=1):
            if len(sample) >= sample_limit:
                break
            sample.append(
                {
                    "row_index": index,
                    "file_id": row.get("existing_file_id") or None,
                    "path": row.get("path"),
                    "display_path": row.get("display_path"),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "extension": row.get("extension"),
                    "size_bytes": row.get("size_bytes"),
                    "mtime_ns": row.get("mtime_ns"),
                    "classification": row.get("classification"),
                    "reason": row.get("reason"),
                    "supported": row.get("supported"),
                    "readable": row.get("readable"),
                    "hash_needed": row.get("hash_needed"),
                    "hash_algorithm": row.get("hash_algorithm"),
                    "content_hash": row.get("content_hash"),
                    "existing_file_id": row.get("existing_file_id"),
                    "matched_exact_file_ids": row.get("matched_exact_file_ids", []),
                }
            )
        return sample

    def _classification_counts(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in rows:
            classification = str(row.get("classification") or "new")
            counts[classification] = counts.get(classification, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[0]))

    def _result_payload(
        self,
        request: IngestionPreflightRequest,
        *,
        root: LibraryRootConfig,
        warnings: list[str],
        blocked_reasons: list[str],
        status: str,
        discovered_count: int,
        supported_count: int,
        classification_counts: dict[str, int],
        missing_rows: list[dict[str, Any]],
        sample_rows: list[dict[str, Any]],
        threshold: int,
        would_exceed_threshold: bool,
        would_run: bool,
        hash_index_available: bool,
        preferred_hash_algorithm: str,
        started: float,
        scan_ms: float,
        hash_ms: float,
        scan_capped: bool,
    ) -> dict[str, Any]:
        counts = classification_counts
        result = {
            "search_id": "ingestion_preflight",
            "status": status,
            "read_only": True,
            "database_written": False,
            "source_files_written": False,
            "root_id": root.root_id,
            "root_name": root.root_name,
            "root_path": str(root.path),
            "normalized_relative_scope": request.relative_path or "",
            "recursive": request.recursive,
            "source_type": request.source_type,
            "source_reference": request.source_reference,
            "compute_hashes": request.compute_hashes,
            "hash_index_available": hash_index_available,
            "discovered_count": discovered_count,
            "supported_count": supported_count,
            "proposed_new_count": counts.get("new", 0),
            "unchanged_count": counts.get("unchanged", 0),
            "changed_count": counts.get("changed_at_existing_path", 0) + counts.get("possible_replacement", 0),
            "exact_duplicate_count": counts.get("exact_duplicate_existing_file", 0),
            "unsupported_count": counts.get("unsupported", 0),
            "unreadable_count": counts.get("unreadable", 0),
            "conflict_count": counts.get("path_conflict", 0),
            "missing_count": len(missing_rows),
            "requires_hash_count": counts.get("requires_hash_for_classification", 0),
            "threshold": threshold,
            "would_exceed_threshold": would_exceed_threshold,
            "would_run": would_run,
            "classification_counts": counts,
            "sample_rows": sample_rows,
            "missing_rows": missing_rows[: request.sample_limit],
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "proposed_processing_states": list(PROPOSED_PROCESSING_STATES),
            "proposed_ingestion_batch": {
                "root_id": root.root_id,
                "root_name": root.root_name,
                "root_path": str(root.path),
                "normalized_relative_scope": request.relative_path or "",
                "recursive": request.recursive,
                "source_type": request.source_type,
                "source_reference": request.source_reference,
                "compute_hashes": request.compute_hashes,
                "threshold": threshold,
                "hash_algorithm": preferred_hash_algorithm,
                "discovered_count": discovered_count,
                "supported_count": supported_count,
                "new_count": counts.get("new", 0),
                "changed_count": counts.get("changed_at_existing_path", 0) + counts.get("possible_replacement", 0),
                "exact_duplicate_count": counts.get("exact_duplicate_existing_file", 0),
            },
            "timing_ms": {
                "total": round((perf_counter() - started) * 1000.0, 3),
                "scan": scan_ms,
                "hash": hash_ms,
            },
            "scan_capped": scan_capped,
        }
        return result

    def _blocked(
        self,
        request: IngestionPreflightRequest,
        warnings: list[str],
        blocked_reasons: list[str],
        started: float,
        *,
        root: LibraryRootConfig | None = None,
        reason: str,
    ) -> dict[str, Any]:
        if reason:
            blocked_reasons.append(reason)
        result = {
            "search_id": "ingestion_preflight",
            "status": "blocked",
            "read_only": True,
            "database_written": False,
            "source_files_written": False,
            "root_id": request.root_id,
            "root_name": root.root_name if root else None,
            "root_path": str(root.path) if root else None,
            "normalized_relative_scope": request.relative_path or "",
            "recursive": request.recursive,
            "source_type": request.source_type,
            "source_reference": request.source_reference,
            "compute_hashes": request.compute_hashes,
            "hash_index_available": False,
            "discovered_count": 0,
            "supported_count": 0,
            "proposed_new_count": 0,
            "unchanged_count": 0,
            "changed_count": 0,
            "exact_duplicate_count": 0,
            "unsupported_count": 0,
            "unreadable_count": 0,
            "conflict_count": 0,
            "missing_count": 0,
            "requires_hash_count": 0,
            "threshold": max(0, int(request.large_scan_threshold or DEFAULT_LARGE_SCAN_THRESHOLD)),
            "would_exceed_threshold": False,
            "would_run": False,
            "classification_counts": {},
            "sample_rows": [],
            "missing_rows": [],
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "proposed_processing_states": list(PROPOSED_PROCESSING_STATES),
            "proposed_ingestion_batch": None,
            "timing_ms": {
                "total": round((perf_counter() - started) * 1000.0, 3),
                "scan": 0.0,
                "hash": 0.0,
            },
            "scan_capped": False,
        }
        return result


def write_ingestion_preflight_report(result: dict[str, Any], output_path: str | Path, output_format: str) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = output_format.lower()
    if normalized == "json":
        path.write_text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, default=str) + "\n", encoding="utf-8")
    elif normalized == "md":
        path.write_text(render_markdown(result), encoding="utf-8")
    else:
        raise ValueError(f"Unsupported ingestion preflight format: {output_format}")
    return path


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Ingestion Preflight",
        "",
        f"- status: `{result.get('status')}`",
        f"- read_only: `{result.get('read_only')}`",
        f"- database_written: `{result.get('database_written')}`",
        f"- source_files_written: `{result.get('source_files_written')}`",
        f"- root_id: `{result.get('root_id')}`",
        f"- normalized_relative_scope: `{result.get('normalized_relative_scope')}`",
        f"- recursive: `{result.get('recursive')}`",
        f"- source_type: `{result.get('source_type')}`",
        f"- source_reference: `{result.get('source_reference')}`",
        f"- discovered_count: `{result.get('discovered_count')}`",
        f"- supported_count: `{result.get('supported_count')}`",
        f"- proposed_new_count: `{result.get('proposed_new_count')}`",
        f"- unchanged_count: `{result.get('unchanged_count')}`",
        f"- changed_count: `{result.get('changed_count')}`",
        f"- exact_duplicate_count: `{result.get('exact_duplicate_count')}`",
        f"- unsupported_count: `{result.get('unsupported_count')}`",
        f"- unreadable_count: `{result.get('unreadable_count')}`",
        f"- conflict_count: `{result.get('conflict_count')}`",
        f"- missing_count: `{result.get('missing_count')}`",
        f"- requires_hash_count: `{result.get('requires_hash_count')}`",
        f"- threshold: `{result.get('threshold')}`",
        f"- would_exceed_threshold: `{result.get('would_exceed_threshold')}`",
        f"- would_run: `{result.get('would_run')}`",
        "",
        "## Warnings",
        "",
    ]
    warnings = result.get("warnings") or []
    if warnings:
        lines.extend(f"- {item}" for item in warnings)
    else:
        lines.append("- none")
    lines.extend(["", "## Blocked Reasons", ""])
    blocked = result.get("blocked_reasons") or []
    if blocked:
        lines.extend(f"- {item}" for item in blocked)
    else:
        lines.append("- none")
    lines.extend(["", "## Sample Rows", ""])
    for row in result.get("sample_rows", [])[:5]:
        lines.append(f"- `{row.get('relative_path')}`: {row.get('classification')} ({row.get('reason')})")
    lines.extend(["", "## Proposed Processing States", ""])
    lines.extend(f"- `{state}`" for state in result.get("proposed_processing_states", []))
    return "\n".join(lines) + "\n"


def infer_ingestion_preflight_format(output_path: str | Path, requested_format: str | None) -> str:
    if requested_format:
        return requested_format.lower()
    suffix = Path(output_path).suffix.lower().lstrip(".")
    return suffix if suffix in {"json", "md"} else "json"


def _normalized_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    return text or None


def _clamp_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    if value in (None, ""):
        return max(minimum, min(maximum, int(default)))
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return max(minimum, min(maximum, int(default)))


def _normalized_scope_fragment(value: Any) -> str | None:
    text = _normalized_text(value)
    if text is None:
        return None
    pure = PureWindowsPath(text.replace("/", "\\"))
    if pure.is_absolute() or pure.drive or pure.anchor or text.startswith("\\\\"):
        raise ValueError("Scope must be relative to the configured root")
    if any(part == ".." for part in pure.parts):
        raise ValueError("Scope traversal is not allowed")
    if text in {".", ".\\"}:
        return None
    return str(pure)


def _group_by(rows: list[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        value = str(row.get(key) or "")
        grouped.setdefault(value, []).append(row)
    return grouped


def _group_by_filename_size(rows: list[dict[str, Any]]) -> dict[tuple[str, int | None], list[dict[str, Any]]]:
    grouped: dict[tuple[str, int | None], list[dict[str, Any]]] = {}
    for row in rows:
        filename = str(row.get("filename") or "").lower()
        size_bytes = row.get("size_bytes")
        size_key = int(size_bytes) if size_bytes is not None else None
        grouped.setdefault((filename, size_key), []).append(row)
    return grouped


def _same_int(left: Any, right: Any) -> bool:
    if left in (None, "") or right in (None, ""):
        return False
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return False


def _coerce_bool(value: Any) -> bool:
    if value in (None, "", 0, "0", "false", "False"):
        return False
    return bool(value)


def _is_valid_hash_value(algorithm: str, content_hash: str) -> bool:
    algorithm = algorithm.lower()
    content_hash = content_hash.strip()
    if algorithm == "sha256":
        return len(content_hash) == 64 and all(char in "0123456789abcdefABCDEF" for char in content_hash)
    if algorithm == "sha1":
        return len(content_hash) == 40 and all(char in "0123456789abcdefABCDEF" for char in content_hash)
    if algorithm == "md5":
        return len(content_hash) == 32 and all(char in "0123456789abcdefABCDEF" for char in content_hash)
    return bool(content_hash)


def _is_acceptable_hash_status(status: str) -> bool:
    return status.lower() in SUPPORTED_STATUSES


def _hash_file(path: Path, *, algorithm: str = "sha256") -> str:
    hasher = hashlib.new(algorithm)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_SIZE), b""):
            hasher.update(chunk)
    return hasher.hexdigest()
