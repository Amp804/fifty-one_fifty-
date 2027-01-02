from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import stat
from pathlib import Path, PureWindowsPath
from time import perf_counter
from typing import Any, Callable

from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.db.sql_scope import literal_relative_scope_query_values
from library_manager.image_io.formats import IMAGE_EXTENSIONS
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver, ResolvedLibraryRoot


ALLOWED_SOURCE_TYPES = frozenset({"instagram", "erome", "manual", "decided", "other"})
DEFAULT_MAX_FILES = 5_000
MAX_FILES = 10_000
DEFAULT_LARGE_SCAN_THRESHOLD = 50_000
DEFAULT_SAMPLE_LIMIT = 25
MAX_SAMPLE_LIMIT = 100
MAX_DISCOVERY_COUNT = 100_000
PATH_LOOKUP_BATCH_SIZE = 300
NAME_SIZE_LOOKUP_BATCH_SIZE = 300
HASH_LOOKUP_BATCH_SIZE = 400
HASH_CHUNK_SIZE = 1024 * 1024
SUPPORTED_STATUSES = frozenset({"ok", "ready", "verified"})
WINDOWS_REPARSE_ATTRIBUTE = 0x400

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
            large_scan_threshold=_normalized_nonnegative_int(self.large_scan_threshold, DEFAULT_LARGE_SCAN_THRESHOLD),
            allow_large_scan=bool(self.allow_large_scan),
            sample_limit=_clamp_int(self.sample_limit, default=DEFAULT_SAMPLE_LIMIT, minimum=1, maximum=MAX_SAMPLE_LIMIT),
        )


class _FilesystemSafetyError(RuntimeError):
    pass


class IngestionPreflightDeadlineExceededError(TimeoutError):
    """Raised when a registration-owned preflight exceeds its deadline."""

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f"Ingestion preflight deadline exceeded at {stage}.")


class IngestionPreflightService:
    def __init__(
        self,
        db: ReadOnlySQLite,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = perf_counter,
    ):
        self.db = db
        self.config = config or load_config()
        self.root_resolver = LibraryRootResolver(db, self.config)
        self._clock = clock
        self.entry_guard: Callable[[Path, os.stat_result | None], None] | None = None

    def preflight(
        self,
        request: IngestionPreflightRequest,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        inspection = self._inspect_request(request, deadline=deadline)
        return inspection["public_result"]

    def _inspect_request(
        self,
        request: IngestionPreflightRequest,
        *,
        deadline: float | None = None,
        pre_hash_guard: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> dict[str, Any]:
        started = self._clock()
        self._assert_deadline(deadline, "preflight_start")
        query_log_started = len(self.db.query_log)
        normalized = request.normalized()
        warnings: list[str] = []
        blocked_reasons: list[str] = []

        def package(
            public_result: dict[str, Any],
            *,
            retained_rows: list[dict[str, Any]],
            root: LibraryRootConfig | None,
            resolved_root_name: str | None,
            resolved_root: ResolvedLibraryRoot | None = None,
        ) -> dict[str, Any]:
            self._assert_deadline(deadline, "preflight_package")
            root_defaults = self._default_root_file_state(
                root,
                resolved_root_name,
                deadline=deadline,
            )
            public_result = dict(public_result)
            public_result["total_preflight_queries"] = len(self.db.query_log) - query_log_started
            return {
                "public_result": public_result,
                "retained_rows": retained_rows,
                "root": root,
                "resolved_root_name": resolved_root_name,
                "resolved_root": resolved_root,
                "root_defaults": root_defaults,
                "query_log_started": query_log_started,
            }

        try:
            self._assert_deadline(deadline, "preflight_database_resolution")
            resolved_root = self.root_resolver.resolve(
                normalized.root_id,
                require_database=True,
                require_enabled=True,
            )
            self._assert_deadline(deadline, "preflight_database_resolution")
        except LibraryRootResolutionError as exc:
            return package(
                self._blocked(
                    normalized,
                    warnings,
                    blocked_reasons,
                    started,
                    reason=str(exc),
                    query_log_started=query_log_started,
                    validation_error=exc.operator_dict(),
                ),
                retained_rows=[],
                root=None,
                resolved_root_name=None,
            )
        root = resolved_root.configured_root
        resolved_root_name = str(resolved_root.database_root_name)
        warnings.extend(resolved_root.warnings)

        root_path = Path(root.path)
        try:
            root_real, scoped_root, scoped_root_evidence = self._validate_scoped_root(
                root_path,
                normalized.relative_path,
                deadline=deadline,
            )
        except IngestionPreflightDeadlineExceededError:
            raise
        except (ValueError, _FilesystemSafetyError) as exc:
            return package(
                self._blocked(
                    normalized,
                    warnings,
                    blocked_reasons,
                    started,
                    root=root,
                    database_root_name=resolved_root_name,
                    reason=str(exc),
                    query_log_started=query_log_started,
                ),
                retained_rows=[],
                root=root,
                resolved_root_name=resolved_root_name,
                resolved_root=resolved_root,
            )
        except (FileNotFoundError, PermissionError, OSError, RuntimeError) as exc:
            return package(
                self._blocked(
                    normalized,
                    warnings,
                    blocked_reasons,
                    started,
                    root=root,
                    database_root_name=resolved_root_name,
                    reason=f"Unable to prove scoped-root filesystem safety: {type(exc).__name__}.",
                    query_log_started=query_log_started,
                ),
                retained_rows=[],
                root=root,
                resolved_root_name=resolved_root_name,
                resolved_root=resolved_root,
            )

        threshold = normalized.large_scan_threshold
        retained_rows: list[dict[str, Any]] = []
        discovered_count = 0
        scan_started = self._clock()
        processing_capped = False
        discovery_capped = False
        filesystem_issue_count = 0
        for discovered in self._iter_discovered_files(
            scoped_root,
            normalized.recursive,
            expected_root_evidence=scoped_root_evidence,
            deadline=deadline,
        ):
            self._assert_deadline(deadline, "discovery_entry")
            discovered_count += 1
            discovered_was_incomplete = bool(discovered.get("discovery_incomplete"))
            if discovered_was_incomplete:
                filesystem_issue_count += 1
            if discovered_count > MAX_DISCOVERY_COUNT:
                discovery_capped = True
                warnings.append(
                    f"Discovery hard cap reached at {MAX_DISCOVERY_COUNT} entries; counts may be incomplete."
                )
                break
            if not normalized.allow_large_scan and discovered_count > threshold:
                blocked_reasons.extend(
                    [
                        f"Discovered candidate count {discovered_count} exceeds large_scan_threshold={threshold}.",
                        "Use a smaller root/path/folder scope or pass --allow-large-scan.",
                    ]
                )
                scan_ms = round((self._clock() - scan_started) * 1000.0, 3)
                classification_counts = self._classification_counts(retained_rows)
                return package(
                    self._result_payload(
                        normalized,
                        root=root,
                        warnings=warnings,
                        blocked_reasons=blocked_reasons,
                        status="blocked",
                        discovered_count=discovered_count,
                        retained_count=len(retained_rows),
                        hash_eligible_count=0,
                        supported_count=sum(1 for row in retained_rows if row["supported"]),
                        classification_counts=classification_counts,
                        missing_rows=[],
                        missing_count=None,
                        missing_assessment_complete=False,
                        sample_rows=self._sample_rows(retained_rows, normalized.sample_limit),
                        threshold=threshold,
                        would_exceed_threshold=True,
                        would_run=False,
                        threshold_assessment_complete=True,
                        discovered_count_is_lower_bound=True,
                        discovery_complete=False,
                        filesystem_stability_proven=filesystem_issue_count == 0,
                        filesystem_issue_count=filesystem_issue_count,
                        hash_index_available=False,
                        preferred_hash_algorithm="sha256",
                        started=started,
                        filesystem_discovery_ms=scan_ms,
                        database_path_lookup_ms=0.0,
                        database_name_size_lookup_ms=0.0,
                        file_hashing_ms=0.0,
                        database_hash_lookup_ms=0.0,
                        missing_file_assessment_ms=0.0,
                        scan_ms=scan_ms,
                        hash_ms=0.0,
                        scan_capped=processing_capped or discovery_capped,
                        requested_root_id=normalized.root_id,
                        resolved_root_name=resolved_root_name,
                        path_lookup_queries=0,
                        name_size_lookup_queries=0,
                        hash_algorithm_lookup_queries=0,
                        hash_lookup_queries=0,
                        missing_file_queries=0,
                        total_preflight_queries=len(self.db.query_log) - query_log_started,
                    ),
                    retained_rows=retained_rows,
                    root=root,
                    resolved_root_name=resolved_root_name,
                )
            if discovered_count > normalized.max_files:
                processing_capped = True
                continue
            info = self._build_discovered_row(
                discovered,
                normalized,
                root_real,
                deadline=deadline,
            )
            if info.get("discovery_incomplete") and not discovered_was_incomplete:
                filesystem_issue_count += 1
            info["scan_index"] = len(retained_rows)
            retained_rows.append(info)
        self._assert_deadline(deadline, "discovery_complete")
        scan_ms = round((self._clock() - scan_started) * 1000.0, 3)

        retained_count = len(retained_rows)
        discovery_complete = not discovery_capped and filesystem_issue_count == 0
        threshold_assessment_complete = bool(discovery_complete or discovered_count > threshold)
        would_exceed_threshold: bool | None
        if threshold_assessment_complete:
            would_exceed_threshold = discovered_count > threshold
        else:
            would_exceed_threshold = None
        self._assert_deadline(deadline, "preflight_database_metadata")
        files_table_available = self.db.table_exists("files")
        hash_index_available = self.db.table_exists("asset_hashes")
        self._assert_deadline(deadline, "preflight_database_metadata")
        hash_metadata_ms = 0.0
        hash_metadata_queries = 0
        preferred_hash_algorithm = "sha256"
        if hash_index_available:
            hash_metadata_started = self._clock()
            preferred_hash_algorithm = self._preferred_hash_algorithm(
                resolved_root_name,
                deadline=deadline,
            )
            hash_metadata_ms = round((self._clock() - hash_metadata_started) * 1000.0, 3)
            hash_metadata_queries = 1
        if normalized.compute_hashes and not hash_index_available:
            warnings.append("asset_hashes table is unavailable; exact duplicate and replacement comparisons are limited.")

        path_lookup_candidates = [row for row in retained_rows if row.get("classification") is None]
        path_lookup_started = self._clock()
        path_matches: dict[int, list[dict[str, Any]]] = {}
        path_lookup_queries = 0
        if path_lookup_candidates and files_table_available:
            path_matches, path_lookup_queries = self._lookup_existing_rows_batch(
                resolved_root_name,
                path_lookup_candidates,
                deadline=deadline,
            )
        path_lookup_ms = round((self._clock() - path_lookup_started) * 1000.0, 3)
        unresolved_rows: list[dict[str, Any]] = []
        for row in path_lookup_candidates:
            matches = path_matches.get(int(row["scan_index"]), [])
            if len(matches) > 1:
                row["classification"] = "path_conflict"
                row["reason"] = "More than one existing file row shares this root-relative path."
                continue
            if matches:
                self._apply_existing_row_match(row, matches[0])
                continue
            unresolved_rows.append(row)

        name_size_lookup_started = self._clock()
        name_size_matches: dict[int, list[dict[str, Any]]] = {}
        name_size_lookup_queries = 0
        if unresolved_rows and files_table_available:
            name_size_matches, name_size_lookup_queries = self._lookup_existing_name_size_matches_batch(
                resolved_root_name,
                unresolved_rows,
                deadline=deadline,
            )
        name_size_lookup_ms = round((self._clock() - name_size_lookup_started) * 1000.0, 3)
        for row in unresolved_rows:
            matches = name_size_matches.get(int(row["scan_index"]), [])
            if matches:
                row["classification"] = "requires_hash_for_classification"
                row["reason"] = "A same-root file with the same filename and size exists, so exact duplicate classification needs a hash."
                row["hash_needed"] = True
                row["candidate_existing_file_ids"] = [match.get("file_id") for match in matches if match.get("file_id") is not None][:10]
            else:
                row["classification"] = "new"
                row["reason"] = "No matching existing file row was found for this root-relative path."
                row["hash_needed"] = True

        hash_candidates = [row for row in retained_rows if row.get("hash_needed") and row.get("supported") and row.get("readable")]
        self._assert_deadline(deadline, "pre_hash_workload_guard")
        hashing_allowed = (
            True if pre_hash_guard is None else bool(pre_hash_guard(retained_rows))
        )
        self._assert_deadline(deadline, "pre_hash_workload_guard")
        file_hashing_started = self._clock()
        hash_lookup_ms = 0.0
        hash_lookup_queries = 0
        if normalized.compute_hashes and hash_candidates and hashing_allowed:
            pre_hash_filesystem_issue_count = sum(
                1 for row in retained_rows if row.get("discovery_incomplete")
            )
            self._hash_candidate_rows(
                hash_candidates,
                preferred_hash_algorithm,
                deadline=deadline,
            )
            post_hash_filesystem_issue_count = sum(
                1 for row in retained_rows if row.get("discovery_incomplete")
            )
            filesystem_issue_count += max(
                0,
                post_hash_filesystem_issue_count - pre_hash_filesystem_issue_count,
            )
            hash_lookup_started = self._clock()
            hash_matches, hash_lookup_queries = self._lookup_hash_matches_batch(
                resolved_root_name,
                preferred_hash_algorithm,
                [row["content_hash"] for row in hash_candidates if row.get("content_hash")],
                deadline=deadline,
            )
            hash_lookup_ms = round((self._clock() - hash_lookup_started) * 1000.0, 3)
            for row in hash_candidates:
                if row.get("content_hash"):
                    self._finalize_hash_row(
                        row,
                        hash_matches.get(str(row.get("content_hash") or "").lower(), []),
                    )
        file_hashing_ms = round((self._clock() - file_hashing_started) * 1000.0, 3) if normalized.compute_hashes else 0.0

        discovery_complete = not discovery_capped and filesystem_issue_count == 0
        classification_counts = self._classification_counts(retained_rows)
        supported_count = sum(1 for row in retained_rows if row["supported"])
        missing_assessment_complete = discovery_complete and not processing_capped and files_table_available
        missing_rows: list[dict[str, Any]] = []
        missing_count: int | None = None
        missing_file_queries = 0
        missing_assessment_ms = 0.0
        if missing_assessment_complete and files_table_available:
            missing_assessment_started = self._clock()
            missing_rows = self._missing_rows(
                resolved_root_name,
                normalized.relative_path,
                normalized.recursive,
                retained_rows,
                deadline=deadline,
            )
            missing_assessment_ms = round((self._clock() - missing_assessment_started) * 1000.0, 3)
            missing_count = len(missing_rows)
            missing_file_queries = 1
        status = "ok"
        if (
            processing_capped
            or discovery_capped
            or filesystem_issue_count
            or (normalized.compute_hashes and not hash_index_available)
            or not hashing_allowed
        ):
            status = "partially_available"
        if not hashing_allowed:
            status = "blocked"
            blocked_reasons.append(
                "Registration workload limits blocked avoidable hashing before content reads."
            )
        if processing_capped:
            warnings.append(
                f"max_files processing cap reached at {normalized.max_files}; only the retained subset was classified and eligible for hashing."
            )
            warnings.append(
                "Missing files were not assessed because discovery retained only a bounded subset of the scope."
            )
        if discovery_capped:
            warnings.append(
                f"Discovery hard cap reached at {MAX_DISCOVERY_COUNT}; counts may be incomplete for the full scope."
            )
            warnings.append("Missing files were not assessed because filesystem discovery ended before the scope was complete.")
        if filesystem_issue_count:
            issue_label = "entry or path" if filesystem_issue_count == 1 else "entries or paths"
            warnings.append(
                f"Filesystem safety could not be proven for {filesystem_issue_count} encountered "
                f"{issue_label}; affected content was rejected."
            )
            warnings.append(
                "Missing files were not assessed because the filesystem scope was not proven stable and reparse-free."
            )
        if not hash_index_available and normalized.compute_hashes:
            warnings.append("Exact duplicate detection is partially available because asset_hashes is missing.")
        if would_exceed_threshold is True and not normalized.allow_large_scan:
            warnings.extend(
                [
                    f"Discovered candidate count {discovered_count} exceeds large_scan_threshold={threshold}.",
                    "Use a smaller root/path/folder scope or pass --allow-large-scan.",
                ]
            )
            status = "blocked"
        if would_exceed_threshold is None and normalized.allow_large_scan and processing_capped:
            warnings.append(
                "Threshold assessment is incomplete because the retained processing cap was reached before the tree could be fully counted."
            )

        payload = self._result_payload(
            normalized,
            root=root,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            status=status,
            discovered_count=discovered_count,
            retained_count=retained_count,
            hash_eligible_count=len(hash_candidates),
            supported_count=supported_count,
            classification_counts=classification_counts,
            missing_rows=missing_rows,
            missing_count=missing_count,
            missing_assessment_complete=missing_assessment_complete,
            sample_rows=self._sample_rows(retained_rows, normalized.sample_limit),
            threshold=threshold,
            would_exceed_threshold=would_exceed_threshold,
            would_run=not would_exceed_threshold or normalized.allow_large_scan,
            threshold_assessment_complete=threshold_assessment_complete,
            discovered_count_is_lower_bound=not discovery_complete,
            discovery_complete=discovery_complete,
            filesystem_stability_proven=filesystem_issue_count == 0,
            filesystem_issue_count=filesystem_issue_count,
            hash_index_available=hash_index_available,
            preferred_hash_algorithm=preferred_hash_algorithm,
            started=started,
            filesystem_discovery_ms=scan_ms,
            database_path_lookup_ms=path_lookup_ms,
            database_name_size_lookup_ms=name_size_lookup_ms,
            file_hashing_ms=file_hashing_ms,
            database_hash_lookup_ms=hash_metadata_ms + hash_lookup_ms,
            missing_file_assessment_ms=missing_assessment_ms,
            scan_ms=round(scan_ms + path_lookup_ms + name_size_lookup_ms + missing_assessment_ms, 3),
            hash_ms=round(file_hashing_ms + hash_metadata_ms + hash_lookup_ms, 3),
            scan_capped=processing_capped or discovery_capped,
            requested_root_id=normalized.root_id,
            resolved_root_name=resolved_root_name,
            path_lookup_queries=path_lookup_queries,
            name_size_lookup_queries=name_size_lookup_queries,
            hash_algorithm_lookup_queries=hash_metadata_queries,
            hash_lookup_queries=hash_lookup_queries,
            missing_file_queries=missing_file_queries,
            total_preflight_queries=len(self.db.query_log) - query_log_started,
        )
        return package(
            payload,
            retained_rows=retained_rows,
            root=root,
            resolved_root_name=resolved_root_name,
        )

    def _assert_deadline(self, deadline: float | None, stage: str) -> None:
        self._deadline_check_hook(stage)
        if deadline is not None and self._clock() >= deadline:
            raise IngestionPreflightDeadlineExceededError(stage)

    def _deadline_check_hook(self, stage: str) -> None:
        return None

    def _validate_scoped_root(
        self,
        root_path: Path,
        relative_path: str | None,
        *,
        deadline: float | None = None,
    ) -> tuple[Path, Path, dict[str, int]]:
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        supplied_root = Path(root_path)
        if not supplied_root.is_absolute():
            raise ValueError("Configured root path must be absolute")
        if any(part in {".", ".."} for part in supplied_root.parts):
            raise ValueError("Configured root path may not contain dot or traversal segments")
        lexical_root = Path(os.path.abspath(supplied_root))
        self._assert_reparse_free_path(lexical_root, deadline=deadline)
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        root_before = os.lstat(lexical_root)
        if not stat.S_ISDIR(root_before.st_mode):
            raise ValueError("Configured root path is not a directory")

        scope = relative_path or ""
        lexical_scope = lexical_root / Path(scope) if scope else lexical_root
        self._assert_reparse_free_path(lexical_scope, deadline=deadline)
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        scope_before = os.lstat(lexical_scope)
        if not stat.S_ISDIR(scope_before.st_mode):
            raise ValueError("Requested scope is not a directory")

        resolved_root = lexical_root.resolve(strict=True)
        resolved_scope = lexical_scope.resolve(strict=True)
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        if not _path_is_equal_or_beneath(resolved_scope, resolved_root):
            raise ValueError("Requested scope escapes the configured root")

        root_after = os.lstat(lexical_root)
        scope_after = os.lstat(lexical_scope)
        if (
            _is_reparse_stat(root_after)
            or not _same_filesystem_identity(root_before, root_after)
            or not _stable_metadata_matches(root_before, root_after, include_size=False)
        ):
            raise _FilesystemSafetyError(
                "Configured root changed while its filesystem safety was being inspected."
            )
        if (
            _is_reparse_stat(scope_after)
            or not _same_filesystem_identity(scope_before, scope_after)
            or not _stable_metadata_matches(scope_before, scope_after, include_size=False)
        ):
            raise _FilesystemSafetyError(
                "Requested scope changed while its filesystem safety was being inspected."
            )
        self._assert_reparse_free_path(lexical_scope, deadline=deadline)
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        return resolved_root, lexical_scope, _stat_evidence(scope_after)

    def _default_root_file_state(
        self,
        root: LibraryRootConfig | None,
        root_name: str | None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        self._assert_deadline(deadline, "root_defaults_database_query")
        if root_name is None or not self.db.table_exists("files"):
            return {"role": None, "phase": "unknown", "priority": 0}
        row = self.db.fetch_one(
            """
            SELECT role, phase, priority, COUNT(*) AS row_count
            FROM files
            WHERE root_name = ?
            GROUP BY role, phase, priority
            ORDER BY row_count DESC, priority ASC, role ASC, phase ASC
            LIMIT 1
            """,
            (root_name,),
        )
        self._assert_deadline(deadline, "root_defaults_database_query")
        if row:
            return {
                "role": _normalized_text(row.get("role")) or (root.role if root else None),
                "phase": _normalized_text(row.get("phase")) or "unknown",
                "priority": int(row.get("priority")) if row.get("priority") is not None else (root.order if root else 0),
            }
        return {
            "role": root.role if root else None,
            "phase": "unknown",
            "priority": root.order if root else 0,
        }

    def _normalize_relative_path(self, relative_path: str) -> str:
        return str(PureWindowsPath(relative_path.replace("/", "\\")))

    def _relative_path_variants(self, relative_path: str) -> tuple[str, str]:
        canonical = self._normalize_relative_path(relative_path)
        alternate = canonical.replace("\\", "/")
        return canonical, alternate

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

    def _iter_discovered_files(
        self,
        scoped_root: Path,
        recursive: bool,
        *,
        expected_root_evidence: dict[str, int] | None = None,
        deadline: float | None = None,
    ):
        self._assert_deadline(deadline, "discovery_start")
        if expected_root_evidence is None:
            try:
                self._assert_deadline(deadline, "filesystem_stat_iteration")
                root_details = os.lstat(scoped_root)
                expected_root_evidence = _stat_evidence(root_details)
            except IngestionPreflightDeadlineExceededError:
                raise
            except (FileNotFoundError, PermissionError, OSError) as exc:
                yield self._filesystem_issue_row(
                    scoped_root,
                    f"Unable to inspect requested scope before traversal: {type(exc).__name__}.",
                    classification="unreadable",
                )
                return
        stack: list[tuple[Path, dict[str, int]]] = [(scoped_root, expected_root_evidence)]
        visited: set[str] = set()
        while stack:
            self._assert_deadline(deadline, "directory_discovery")
            current, expected_evidence = stack.pop()
            current_key = os.path.normcase(os.path.abspath(current))
            if current_key in visited:
                continue
            visited.add(current_key)
            try:
                self._before_directory_open(current)
                self._assert_deadline(deadline, "directory_discovery")
                before = os.lstat(current)
                if (
                    _is_reparse_stat(before)
                    or not stat.S_ISDIR(before.st_mode)
                    or not _evidence_matches_stat(expected_evidence, before, include_size=False)
                ):
                    raise _FilesystemSafetyError(
                        "Directory identity changed before traversal."
                    )
                with os.scandir(current) as iterator:
                    entries = []
                    for entry in iterator:
                        self._assert_deadline(
                            deadline,
                            "directory_enumeration",
                        )
                        if self.entry_guard:
                            self.entry_guard(Path(entry.path), None)
                        entries.append(entry)
                entries.sort(key=lambda item: (item.name.casefold(), item.name))
                self._assert_deadline(deadline, "directory_discovery")
                staged: list[tuple[Path, os.stat_result]] = []
                for entry in entries:
                    self._assert_deadline(deadline, "filesystem_stat_iteration")
                    entry_path = Path(entry.path)
                    try:
                        if entry.is_symlink():
                            yield self._filesystem_issue_row(
                                entry_path,
                                "Symlink or reparse point was skipped to preserve root containment.",
                            )
                            continue
                        entry_details = entry.stat(follow_symlinks=False)
                        if _is_reparse_stat(entry_details):
                            yield self._filesystem_issue_row(
                                entry_path,
                                "Symlink or reparse point was skipped to preserve root containment.",
                            )
                            continue
                        details = os.lstat(entry_path)
                        if self.entry_guard:
                            self.entry_guard(entry_path, details)
                        if _is_reparse_stat(details):
                            yield self._filesystem_issue_row(
                                entry_path,
                                "Symlink or reparse point was skipped to preserve root containment.",
                            )
                            continue
                        if stat.S_IFMT(entry_details.st_mode) != stat.S_IFMT(details.st_mode):
                            raise _FilesystemSafetyError(
                                "Filesystem entry changed while it was being inspected."
                            )
                        staged.append((entry_path, details))
                    except IngestionPreflightDeadlineExceededError:
                        raise
                    except (FileNotFoundError, PermissionError, OSError) as exc:
                        yield self._filesystem_issue_row(
                            entry_path,
                            f"Unable to inspect filesystem entry: {type(exc).__name__}.",
                            classification="unreadable",
                        )
                after = os.lstat(current)
                if (
                    _is_reparse_stat(after)
                    or not _same_filesystem_identity(before, after)
                    or not _evidence_matches_stat(expected_evidence, after, include_size=False)
                    or not _stable_metadata_matches(before, after, include_size=False)
                ):
                    raise _FilesystemSafetyError(
                        "Directory identity changed while it was being traversed."
                    )
            except IngestionPreflightDeadlineExceededError:
                raise
            except _FilesystemSafetyError as exc:
                yield self._filesystem_issue_row(current, str(exc))
                continue
            except (FileNotFoundError, PermissionError, OSError) as exc:
                yield self._filesystem_issue_row(
                    current,
                    f"Unable to read directory safely: {type(exc).__name__}.",
                    classification="unreadable",
                )
                continue

            for entry_path, details in staged:
                self._assert_deadline(deadline, "discovery_entry")
                if stat.S_ISDIR(details.st_mode):
                    if recursive:
                        stack.append((entry_path, _stat_evidence(details)))
                    continue
                if not stat.S_ISREG(details.st_mode):
                    continue
                yield {
                    "path": str(entry_path),
                    "relative_path": None,
                    "filename": entry_path.name,
                    "extension": entry_path.suffix.lower(),
                    "size_bytes": int(details.st_size),
                    "mtime_ns": int(details.st_mtime_ns),
                    "supported": entry_path.suffix.lower() in IMAGE_EXTENSIONS,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                    "_filesystem_evidence": _stat_evidence(details),
                }

    def _before_directory_open(self, path: Path) -> None:
        return None

    def _before_file_retention(self, path: Path) -> None:
        return None

    def _before_file_hash(self, path: Path) -> None:
        return None

    def _filesystem_issue_row(
        self,
        path: Path,
        reason: str,
        *,
        classification: str = "path_conflict",
    ) -> dict[str, Any]:
        return {
            "path": str(path),
            "relative_path": None,
            "filename": path.name,
            "extension": path.suffix.lower(),
            "size_bytes": None,
            "mtime_ns": None,
            "supported": False,
            "readable": False,
            "classification": classification,
            "reason": reason,
            "hash_needed": False,
            "hash_algorithm": None,
            "content_hash": None,
            "discovery_incomplete": True,
        }

    def _assert_reparse_free_path(
        self,
        path: Path,
        *,
        deadline: float | None = None,
    ) -> None:
        for component in _path_components(Path(os.path.abspath(path))):
            self._assert_deadline(deadline, "filesystem_stat_iteration")
            details = os.lstat(component)
            if _is_reparse_stat(details):
                raise _FilesystemSafetyError(
                    "Filesystem traversal includes a symlink, junction, mount point, or reparse point."
                )

    def _build_discovered_row(
        self,
        row: dict[str, Any],
        request: IngestionPreflightRequest,
        root_path: Path,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        self._assert_deadline(deadline, "filesystem_stat_iteration")
        path = Path(row["path"])
        if row.get("discovery_incomplete"):
            row["display_path"] = display_path(request.root_id, None, row["path"])
            return row
        expected_evidence = row.get("_filesystem_evidence")
        try:
            if expected_evidence:
                self._before_file_retention(path)
                self._assert_deadline(deadline, "filesystem_stat_iteration")
                self._assert_reparse_free_path(path, deadline=deadline)
                before = os.lstat(path)
                if (
                    _is_reparse_stat(before)
                    or not stat.S_ISREG(before.st_mode)
                    or not _evidence_matches_stat(expected_evidence, before)
                ):
                    raise _FilesystemSafetyError(
                        "File identity changed between discovery and retention."
                    )
            resolved_path = path.resolve(strict=bool(expected_evidence))
            self._assert_deadline(deadline, "filesystem_stat_iteration")
            root_relative_path = _relative_path_beneath(path, root_path)
            if (
                root_relative_path is None
                or not _path_is_equal_or_beneath(resolved_path, root_path)
            ):
                raise _FilesystemSafetyError(
                    "Discovered file escapes the configured root."
                )
            if expected_evidence:
                after = os.lstat(path)
                self._assert_deadline(deadline, "filesystem_stat_iteration")
                if (
                    _is_reparse_stat(after)
                    or not _evidence_matches_stat(expected_evidence, after)
                    or not _same_filesystem_identity(before, after)
                    or not _stable_metadata_matches(before, after)
                ):
                    raise _FilesystemSafetyError(
                        "File identity changed while discovery evidence was retained."
                    )
        except IngestionPreflightDeadlineExceededError:
            raise
        except (ValueError, _FilesystemSafetyError, FileNotFoundError, PermissionError, OSError, RuntimeError) as exc:
            row["classification"] = "path_conflict"
            row["reason"] = f"Filesystem safety could not be proven for the discovered file: {exc}"
            row["readable"] = False
            row["supported"] = False
            row["relative_path"] = None
            row["display_path"] = display_path(request.root_id, None, row["path"])
            row["hash_needed"] = False
            row["discovery_incomplete"] = True
            return row
        root_relative_path = self._normalize_relative_path(root_relative_path)
        row["relative_path"] = root_relative_path
        row["relative_path_alt"] = self._relative_path_variants(root_relative_path)[1]
        row["display_path"] = display_path(request.root_id, root_relative_path, row["path"])
        row["_approved_root_path"] = str(root_path)
        if not row["readable"]:
            row["classification"] = row["classification"] or "unreadable"
            return row
        if not row["supported"]:
            row["classification"] = "unsupported"
            row["reason"] = "File extension is not in the supported image list."
            return row
        row["classification"] = None
        row["reason"] = ""
        row["hash_needed"] = False
        return row

    def _apply_existing_row_match(self, row: dict[str, Any], existing: dict[str, Any]) -> None:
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

    def _apply_name_size_fallback(self, row: dict[str, Any], matches: list[dict[str, Any]]) -> None:
        if matches:
            row["classification"] = "requires_hash_for_classification"
            row["reason"] = "A same-root file with the same filename and size exists, so exact duplicate classification needs a hash."
            row["hash_needed"] = True
            row["candidate_existing_file_ids"] = [match.get("file_id") for match in matches if match.get("file_id") is not None][:10]
            return
        row["classification"] = "new"
        row["reason"] = "No matching existing file row was found for this root-relative path."
        row["hash_needed"] = True

    def _apply_hashes(self, rows: list[dict[str, Any]], preferred_hash_algorithm: str, resolved_root_name: str) -> None:
        if not rows:
            return
        candidate_rows = [row for row in rows if row.get("hash_needed") and row.get("supported") and row.get("readable")]
        if not candidate_rows:
            return
        if not self.db.table_exists("asset_hashes"):
            self._hash_candidate_rows(candidate_rows, "sha256")
            for row in candidate_rows:
                if not row.get("content_hash"):
                    continue
                self._finalize_hash_row(row, [])
            return
        for start in range(0, len(candidate_rows), 100):
            batch = candidate_rows[start : start + 100]
            self._hash_candidate_rows(batch, preferred_hash_algorithm)
            matched = self._lookup_hash_matches(resolved_root_name, preferred_hash_algorithm, [row["content_hash"] for row in batch if row.get("content_hash")])
            for row in batch:
                if not row.get("content_hash"):
                    continue
                self._finalize_hash_row(row, matched.get(str(row.get("content_hash") or "").lower(), []))

    def _finalize_hash_row(self, row: dict[str, Any], matched_file_ids: list[int]) -> None:
        existing_file_id = row.get("existing_file_id")
        if existing_file_id is not None and existing_file_id in matched_file_ids:
            row["classification"] = "unchanged"
            row["reason"] = "Exact hash confirms the file matches the existing file row."
            return
        if matched_file_ids:
            if existing_file_id is None:
                row["classification"] = "exact_duplicate_existing_file"
                row["reason"] = "Computed hash matches an existing file row."
            else:
                row["classification"] = "possible_replacement"
                row["reason"] = "Computed hash matches a different existing file row, so this path may have been replaced."
            row["matched_exact_file_ids"] = matched_file_ids
            return
        if row["classification"] == "changed_at_existing_path":
            row["reason"] = "Cheap evidence changed and the computed hash did not match an existing exact hash."
        elif row["classification"] == "requires_hash_for_classification":
            row["classification"] = "new"
            row["reason"] = "Computed hash did not match any existing exact hash."
        else:
            row["reason"] = "Computed hash did not match an existing exact hash."

    def _preferred_hash_algorithm(
        self,
        root_name: str,
        *,
        deadline: float | None = None,
    ) -> str:
        self._assert_deadline(deadline, "preflight_hash_metadata_query")
        if not self.db.table_exists("asset_hashes"):
            return "sha256"
        row = self.db.fetch_one(
            """
            SELECT ah.hash_algorithm AS hash_algorithm, COUNT(*) AS row_count
            FROM asset_hashes ah
            JOIN files f ON f.file_id = ah.file_id
            WHERE f.root_name = ?
              AND ah.content_hash IS NOT NULL
              AND TRIM(ah.content_hash) <> ''
              AND ah.status IN ('ok', 'ready', 'verified')
            GROUP BY ah.hash_algorithm
            ORDER BY row_count DESC, LOWER(ah.hash_algorithm) ASC
            LIMIT 1
            """,
            (root_name,),
        )
        self._assert_deadline(deadline, "preflight_hash_metadata_query")
        if not row:
            return "sha256"
        return str(row.get("hash_algorithm") or "sha256").lower()

    def _lookup_existing_rows_batch(
        self,
        root_name: str,
        rows: list[dict[str, Any]],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[int, list[dict[str, Any]]], int]:
        if not rows:
            return {}, 0
        matches: dict[int, list[dict[str, Any]]] = {int(row["scan_index"]): [] for row in rows}
        query_count = 0
        for start in range(0, len(rows), PATH_LOOKUP_BATCH_SIZE):
            self._assert_deadline(deadline, "preflight_path_database_batch")
            batch = rows[start : start + PATH_LOOKUP_BATCH_SIZE]
            incoming_paths: dict[str, set[int]] = {}
            params: list[Any] = []
            for row in batch:
                scan_index = int(row["scan_index"])
                for variant in self._path_lookup_variants(row.get("relative_path")):
                    if variant not in incoming_paths:
                        incoming_paths[variant] = set()
                        params.append(variant)
                    incoming_paths[variant].add(scan_index)
            if not params:
                continue
            placeholders = ",".join("?" for _ in params)
            rows_out = self.db.fetch_all(
                f"""
                SELECT
                    f.file_id,
                    f.root_name,
                    f.relative_path,
                    f.parent_folder,
                    f.filename,
                    f.extension,
                    f.size_bytes,
                    f.mtime_ns,
                    f.missing,
                    f.read_error,
                    f.path AS absolute_path
                FROM files f
                WHERE f.root_name = ?
                  AND f.relative_path IN ({placeholders})
                ORDER BY f.file_id
                """,
                [root_name, *params],
            )
            query_count += 1
            self._assert_deadline(deadline, "preflight_path_database_batch")
            for row in rows_out:
                relative_path = str(row.get("relative_path") or "")
                scan_indexes = incoming_paths.get(relative_path)
                if not scan_indexes:
                    continue
                payload = dict(row)
                for scan_index in scan_indexes:
                    matches.setdefault(scan_index, []).append(dict(payload))
        return matches, query_count

    def _path_lookup_variants(self, relative_path: Any) -> list[str]:
        canonical = _normalized_text(relative_path)
        if canonical is None:
            return []
        canonical_path, alternate_path = self._relative_path_variants(canonical)
        variants: list[str] = []
        for variant in (canonical_path, alternate_path):
            if variant not in variants:
                variants.append(variant)
        return variants

    def _normalized_filename(self, filename: Any) -> str | None:
        text = _normalized_text(filename)
        return text.lower() if text is not None else None

    def _lookup_existing_name_size_matches_batch(
        self,
        root_name: str,
        rows: list[dict[str, Any]],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[int, list[dict[str, Any]]], int]:
        if not rows:
            return {}, 0
        matches: dict[int, list[dict[str, Any]]] = {int(row["scan_index"]): [] for row in rows}
        query_count = 0
        for start in range(0, len(rows), NAME_SIZE_LOOKUP_BATCH_SIZE):
            self._assert_deadline(deadline, "preflight_name_size_database_batch")
            batch = rows[start : start + NAME_SIZE_LOOKUP_BATCH_SIZE]
            incoming_pairs: dict[tuple[str, int | None], set[int]] = {}
            params: list[Any] = []
            for row in batch:
                scan_index = int(row["scan_index"])
                key = (self._normalized_filename(row.get("filename")) or "", row.get("size_bytes"))
                if key not in incoming_pairs:
                    incoming_pairs[key] = set()
                    params.extend([key[0], key[1]])
                incoming_pairs[key].add(scan_index)
            if not params:
                continue
            values = ",".join("(?, ?)" for _ in range(len(params) // 2))
            rows_out = self.db.fetch_all(
                f"""
                SELECT
                    f.file_id,
                    f.root_name,
                    f.relative_path,
                    f.parent_folder,
                    f.filename,
                    f.extension,
                    f.size_bytes,
                    f.mtime_ns,
                    f.missing,
                    f.read_error,
                    f.path AS absolute_path,
                    LOWER(f.filename) AS normalized_filename
                FROM files f
                WHERE f.root_name = ?
                  AND (LOWER(f.filename), f.size_bytes) IN (VALUES {values})
                ORDER BY f.file_id
                """,
                [root_name, *params],
            )
            query_count += 1
            self._assert_deadline(deadline, "preflight_name_size_database_batch")
            for row in rows_out:
                key = (str(row.get("normalized_filename") or ""), row.get("size_bytes"))
                scan_indexes = incoming_pairs.get(key)
                if not scan_indexes:
                    continue
                payload = dict(row)
                payload.pop("normalized_filename", None)
                for scan_index in scan_indexes:
                    matches.setdefault(scan_index, []).append(dict(payload))
        return matches, query_count

    def _lookup_hash_matches_batch(
        self,
        root_name: str,
        hash_algorithm: str,
        content_hashes: list[str],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[str, list[int]], int]:
        if not content_hashes:
            return {}, 0
        matches: dict[str, list[int]] = {}
        query_count = 0
        for start in range(0, len(content_hashes), HASH_LOOKUP_BATCH_SIZE):
            self._assert_deadline(deadline, "preflight_hash_database_batch")
            batch = [str(value).lower() for value in content_hashes[start : start + HASH_LOOKUP_BATCH_SIZE] if value]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = self.db.fetch_all(
                f"""
                SELECT LOWER(ah.content_hash) AS content_hash, ah.file_id AS file_id
                FROM asset_hashes ah
                JOIN files f ON f.file_id = ah.file_id
                WHERE f.root_name = ?
                  AND ah.hash_algorithm = ?
                  AND ah.content_hash IN ({placeholders})
                  AND ah.content_hash IS NOT NULL
                  AND TRIM(ah.content_hash) <> ''
                  AND ah.status IN ('ok', 'ready', 'verified')
                ORDER BY ah.file_id
                """,
                [root_name, hash_algorithm, *batch],
            )
            query_count += 1
            self._assert_deadline(deadline, "preflight_hash_database_batch")
            for row in rows:
                matches.setdefault(str(row.get("content_hash") or "").lower(), []).append(int(row["file_id"]))
        return matches, query_count

    def _hash_candidate_rows(
        self,
        rows: list[dict[str, Any]],
        preferred_hash_algorithm: str,
        *,
        deadline: float | None = None,
    ) -> None:
        for row in rows:
            self._assert_deadline(deadline, "preflight_hash_candidate")
            algorithm = preferred_hash_algorithm
            row["hash_algorithm"] = algorithm
            try:
                row["content_hash"] = self._hash_stable_file(
                    row,
                    algorithm,
                    deadline=deadline,
                )
            except IngestionPreflightDeadlineExceededError:
                raise
            except (ValueError, _FilesystemSafetyError, FileNotFoundError, PermissionError, OSError, RuntimeError) as exc:
                row["content_hash"] = None
                row["classification"] = "path_conflict"
                row["reason"] = f"File hashing was rejected because filesystem safety could not be proven: {exc}"
                row["readable"] = False
                row["supported"] = False
                row["hash_needed"] = False
                row["discovery_incomplete"] = True

    def _hash_stable_file(
        self,
        row: dict[str, Any],
        algorithm: str,
        *,
        deadline: float | None = None,
    ) -> str:
        self._assert_deadline(deadline, "preflight_hash_candidate")
        path = Path(str(row["path"]))
        approved_root = Path(str(row.get("_approved_root_path") or ""))
        expected_evidence = row.get("_filesystem_evidence")
        if not approved_root.is_absolute() or not expected_evidence:
            raise _FilesystemSafetyError("Retained filesystem identity evidence is unavailable.")
        if _relative_path_beneath(path, approved_root) is None:
            raise _FilesystemSafetyError("Hash candidate is outside its approved root.")

        self._assert_reparse_free_path(path, deadline=deadline)
        before = os.lstat(path)
        if (
            _is_reparse_stat(before)
            or not stat.S_ISREG(before.st_mode)
            or not _evidence_matches_stat(expected_evidence, before)
        ):
            raise _FilesystemSafetyError("Hash candidate changed after discovery.")
        self._before_file_hash(path)

        descriptor = os.open(path, os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0))
        try:
            opened = os.fstat(descriptor)
            if (
                not _same_filesystem_identity(before, opened)
                or not _evidence_matches_stat(expected_evidence, opened)
            ):
                raise _FilesystemSafetyError("Hash candidate changed before it was opened.")
            self._assert_reparse_free_path(path, deadline=deadline)
            opened_path = os.lstat(path)
            if (
                not _same_filesystem_identity(opened, opened_path)
                or not _evidence_matches_stat(expected_evidence, opened_path)
            ):
                raise _FilesystemSafetyError(
                    "Hash candidate path changed before content was read."
                )
            hasher = hashlib.new(algorithm)
            while True:
                self._assert_deadline(deadline, "preflight_hash_chunk")
                chunk = os.read(descriptor, HASH_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
            after_handle = os.fstat(descriptor)
            if (
                not _same_filesystem_identity(opened, after_handle)
                or not _evidence_matches_stat(expected_evidence, after_handle)
                or not _stable_metadata_matches(opened, after_handle)
            ):
                raise _FilesystemSafetyError("Hash candidate changed while it was read.")
        finally:
            os.close(descriptor)

        self._assert_deadline(deadline, "preflight_hash_candidate")
        self._assert_reparse_free_path(path, deadline=deadline)
        after_path = os.lstat(path)
        if (
            not _same_filesystem_identity(opened, after_path)
            or not _evidence_matches_stat(expected_evidence, after_path)
        ):
            raise _FilesystemSafetyError("Hash candidate path changed after it was read.")
        return hasher.hexdigest()

    def _lookup_existing_rows(self, root_name: str, relative_path: str) -> list[dict[str, Any]]:
        if not self.db.table_exists("files"):
            return []
        return self.db.fetch_all(
            """
            SELECT file_id, root_name, relative_path, parent_folder, filename, extension,
                   size_bytes, mtime_ns, missing, read_error, path AS absolute_path
            FROM files
            WHERE root_name = ?
              AND (
                    relative_path = ?
                    OR relative_path = REPLACE(?, '\\', '/')
                    OR relative_path = REPLACE(?, '/', '\\')
                  )
            ORDER BY file_id
            LIMIT 2
            """,
            (root_name, relative_path, relative_path, relative_path),
        )

    def _lookup_existing_name_size_matches(self, root_name: str, filename: str, size_bytes: int | None) -> list[dict[str, Any]]:
        if size_bytes is None or not self.db.table_exists("files"):
            return []
        return self.db.fetch_all(
            """
            SELECT file_id
            FROM files
            WHERE root_name = ?
              AND LOWER(filename) = LOWER(?)
              AND size_bytes = ?
            ORDER BY file_id
            LIMIT 10
            """,
            (root_name, filename, int(size_bytes)),
        )

    def _lookup_hash_matches(self, root_name: str, hash_algorithm: str, content_hashes: list[str]) -> dict[str, list[int]]:
        if not content_hashes or not self.db.table_exists("asset_hashes"):
            return {}
        matches: dict[str, list[int]] = {}
        for start in range(0, len(content_hashes), 100):
            batch = [str(value).lower() for value in content_hashes[start : start + 100] if value]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = self.db.fetch_all(
                f"""
                SELECT LOWER(ah.content_hash) AS content_hash, ah.file_id AS file_id
                FROM asset_hashes ah
                JOIN files f ON f.file_id = ah.file_id
                WHERE f.root_name = ?
                  AND ah.hash_algorithm = ?
                  AND ah.content_hash IN ({placeholders})
                  AND ah.content_hash IS NOT NULL
                  AND TRIM(ah.content_hash) <> ''
                  AND ah.status IN ('ok', 'ready', 'verified')
                ORDER BY ah.file_id
                """,
                [root_name, hash_algorithm, *batch],
            )
            for row in rows:
                matches.setdefault(str(row.get("content_hash") or "").lower(), []).append(int(row["file_id"]))
        return matches

    def _missing_rows(
        self,
        root_name: str,
        scope: str | None,
        recursive: bool,
        scanned_rows: list[dict[str, Any]],
        *,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        discovered = {str(row.get("relative_path") or "") for row in scanned_rows if row.get("relative_path")}
        missing: list[dict[str, Any]] = []
        if not self.db.table_exists("files"):
            return missing
        for row in self._iter_existing_rows_in_scope(
            root_name,
            scope,
            recursive,
            deadline=deadline,
        ):
            relative_path = str(row.get("relative_path") or "")
            if not self._row_in_scope(relative_path, scope, recursive):
                continue
            if relative_path in discovered:
                continue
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

    def _iter_existing_rows_in_scope(
        self,
        root_name: str,
        scope: str | None,
        recursive: bool,
        *,
        deadline: float | None = None,
    ):
        if not self.db.table_exists("files"):
            return
        sql = """
            SELECT file_id, root_name, relative_path, parent_folder, filename, extension,
                   size_bytes, mtime_ns, missing, read_error, path AS absolute_path
            FROM files
            WHERE root_name = ?
        """
        params: list[Any] = [root_name]
        if scope:
            scope_back, scope_slash, descendant_back, descendant_slash = literal_relative_scope_query_values(scope)
            if recursive:
                sql += """
                  AND (
                        relative_path IN (?, ?)
                        OR relative_path LIKE ? ESCAPE '!'
                        OR relative_path LIKE ? ESCAPE '!'
                      )
                """
                params.extend([scope_back, scope_slash, descendant_back, descendant_slash])
            else:
                sql += """
                  AND (
                        relative_path IN (?, ?)
                        OR parent_folder IN (?, ?)
                      )
                """
                params.extend([scope_back, scope_slash, scope_back, scope_slash])
        sql += " ORDER BY file_id"
        for row in self.db.iter_all(sql, params, batch_size=1000):
            self._assert_deadline(deadline, "preflight_missing_database_scan")
            yield row

    def _row_in_scope(self, relative_path: str, scope: str | None, recursive: bool) -> bool:
        path = PureWindowsPath(relative_path.replace("/", "\\"))
        if not scope:
            return recursive or len(path.parts) == 1
        scope_path = PureWindowsPath(scope.replace("/", "\\"))
        if recursive:
            return path == scope_path or str(path).lower().startswith(str(scope_path).lower().rstrip("\\") + "\\")
        return path == scope_path or path.parent == scope_path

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
        retained_count: int,
        hash_eligible_count: int,
        supported_count: int,
        classification_counts: dict[str, int],
        missing_rows: list[dict[str, Any]],
        missing_count: int | None,
        missing_assessment_complete: bool,
        sample_rows: list[dict[str, Any]],
        threshold: int,
        would_exceed_threshold: bool | None,
        would_run: bool,
        threshold_assessment_complete: bool,
        discovered_count_is_lower_bound: bool,
        discovery_complete: bool,
        filesystem_stability_proven: bool,
        filesystem_issue_count: int,
        hash_index_available: bool,
        preferred_hash_algorithm: str,
        requested_root_id: str,
        resolved_root_name: str,
        started: float,
        filesystem_discovery_ms: float,
        database_path_lookup_ms: float,
        database_name_size_lookup_ms: float,
        file_hashing_ms: float,
        database_hash_lookup_ms: float,
        missing_file_assessment_ms: float,
        scan_ms: float,
        hash_ms: float,
        scan_capped: bool,
        hash_algorithm_lookup_queries: int,
        path_lookup_queries: int,
        name_size_lookup_queries: int,
        hash_lookup_queries: int,
        missing_file_queries: int,
        total_preflight_queries: int,
    ) -> dict[str, Any]:
        counts = classification_counts
        result = {
            "search_id": "ingestion_preflight",
            "status": status,
            "read_only": True,
            "database_written": False,
            "source_files_written": False,
            "requested_root_id": requested_root_id,
            "root_id": root.root_id,
            "logical_root_id": root.root_id,
            "root_name": resolved_root_name,
            "database_root_name": resolved_root_name,
            "display_name": root.root_name,
            "configured_root_name": root.root_name,
            "resolved_root_name": resolved_root_name,
            "root_path": str(root.path),
            "normalized_relative_scope": request.relative_path or "",
            "recursive": request.recursive,
            "source_type": request.source_type,
            "source_reference": request.source_reference,
            "compute_hashes": request.compute_hashes,
            "hash_index_available": hash_index_available,
            "discovered_count": discovered_count,
            "retained_count": retained_count,
            "hash_eligible_count": hash_eligible_count,
            "supported_count": supported_count,
            "proposed_new_count": counts.get("new", 0),
            "unchanged_count": counts.get("unchanged", 0),
            "changed_count": counts.get("changed_at_existing_path", 0) + counts.get("possible_replacement", 0),
            "exact_duplicate_count": counts.get("exact_duplicate_existing_file", 0),
            "unsupported_count": counts.get("unsupported", 0),
            "unreadable_count": counts.get("unreadable", 0),
            "conflict_count": counts.get("path_conflict", 0),
            "missing_count": missing_count,
            "missing_assessment_complete": missing_assessment_complete,
            "requires_hash_count": counts.get("requires_hash_for_classification", 0),
            "threshold": threshold,
            "would_exceed_threshold": would_exceed_threshold,
            "threshold_assessment_complete": threshold_assessment_complete,
            "discovered_count_is_lower_bound": discovered_count_is_lower_bound,
            "discovery_complete": discovery_complete,
            "filesystem_stability_proven": filesystem_stability_proven,
            "filesystem_issue_count": filesystem_issue_count,
            "would_run": would_run,
            "classification_counts": counts,
            "sample_rows": sample_rows,
            "missing_rows": missing_rows[: request.sample_limit] if missing_assessment_complete else [],
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "proposed_processing_states": list(PROPOSED_PROCESSING_STATES),
            "proposed_ingestion_batch": {
                "root_id": root.root_id,
                "logical_root_id": root.root_id,
                "root_name": resolved_root_name,
                "database_root_name": resolved_root_name,
                "display_name": root.root_name,
                "configured_root_name": root.root_name,
                "resolved_root_name": resolved_root_name,
                "root_path": str(root.path),
                "normalized_relative_scope": request.relative_path or "",
                "recursive": request.recursive,
                "source_type": request.source_type,
                "source_reference": request.source_reference,
                "compute_hashes": request.compute_hashes,
                "threshold": threshold,
                "hash_algorithm": preferred_hash_algorithm,
                "discovered_count": discovered_count,
                "retained_count": retained_count,
                "hash_eligible_count": hash_eligible_count,
                "supported_count": supported_count,
                "new_count": counts.get("new", 0),
                "changed_count": counts.get("changed_at_existing_path", 0) + counts.get("possible_replacement", 0),
                "exact_duplicate_count": counts.get("exact_duplicate_existing_file", 0),
                "missing_assessment_complete": missing_assessment_complete,
                "missing_count": missing_count,
                "discovered_count_is_lower_bound": discovered_count_is_lower_bound,
                "discovery_complete": discovery_complete,
                "filesystem_stability_proven": filesystem_stability_proven,
                "filesystem_issue_count": filesystem_issue_count,
                "threshold_assessment_complete": threshold_assessment_complete,
                "path_lookup_queries": path_lookup_queries,
                "name_size_lookup_queries": name_size_lookup_queries,
                "hash_lookup_queries": hash_lookup_queries,
                "missing_file_queries": missing_file_queries,
                "total_preflight_queries": total_preflight_queries,
            },
            "timing_ms": {
                "total": round((self._clock() - started) * 1000.0, 3),
                "filesystem_discovery": filesystem_discovery_ms,
                "database_path_lookup": database_path_lookup_ms,
                "database_name_size_lookup": database_name_size_lookup_ms,
                "file_hashing": file_hashing_ms,
                "database_hash_lookup": database_hash_lookup_ms,
                "missing_file_assessment": missing_file_assessment_ms,
                "scan": scan_ms,
                "hash": hash_ms,
            },
            "database_path_lookup_queries": path_lookup_queries,
            "database_name_size_lookup_queries": name_size_lookup_queries,
            "database_hash_lookup_queries": hash_lookup_queries,
            "hash_algorithm_lookup_queries": hash_algorithm_lookup_queries,
            "missing_file_queries": missing_file_queries,
            "total_preflight_queries": total_preflight_queries,
            "asset_hashes_available": hash_index_available,
            "query_phase_breakdown": {
                "path_lookup": path_lookup_queries,
                "name_size_lookup": name_size_lookup_queries,
                "hash_algorithm_lookup": hash_algorithm_lookup_queries,
                "hash_lookup": hash_lookup_queries,
                "missing_file": missing_file_queries,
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
        database_root_name: str | None = None,
        reason: str,
        query_log_started: int,
        validation_error: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if reason:
            blocked_reasons.append(reason)
        result = {
            "search_id": "ingestion_preflight",
            "status": "blocked",
            "read_only": True,
            "database_written": False,
            "source_files_written": False,
            "requested_root_id": request.root_id,
            "root_id": request.root_id,
            "logical_root_id": root.root_id if root else None,
            "root_name": database_root_name,
            "database_root_name": database_root_name,
            "display_name": root.root_name if root else None,
            "configured_root_name": root.root_name if root else None,
            "resolved_root_name": database_root_name,
            "root_path": str(root.path) if root else None,
            "normalized_relative_scope": request.relative_path or "",
            "recursive": request.recursive,
            "source_type": request.source_type,
            "source_reference": request.source_reference,
            "compute_hashes": request.compute_hashes,
            "hash_index_available": False,
            "discovered_count": 0,
            "retained_count": 0,
            "hash_eligible_count": 0,
            "supported_count": 0,
            "proposed_new_count": 0,
            "unchanged_count": 0,
            "changed_count": 0,
            "exact_duplicate_count": 0,
            "unsupported_count": 0,
            "unreadable_count": 0,
            "conflict_count": 0,
            "missing_count": None,
            "missing_assessment_complete": False,
            "requires_hash_count": 0,
            "threshold": _normalized_nonnegative_int(request.large_scan_threshold, DEFAULT_LARGE_SCAN_THRESHOLD),
            "would_exceed_threshold": False,
            "threshold_assessment_complete": False,
            "discovered_count_is_lower_bound": False,
            "discovery_complete": False,
            "filesystem_stability_proven": False,
            "filesystem_issue_count": 0,
            "would_run": False,
            "classification_counts": {},
            "sample_rows": [],
            "missing_rows": [],
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "validation_errors": [validation_error] if validation_error else [],
            "proposed_processing_states": list(PROPOSED_PROCESSING_STATES),
            "proposed_ingestion_batch": None,
            "timing_ms": {
                "total": round((self._clock() - started) * 1000.0, 3),
                "filesystem_discovery": 0.0,
                "database_path_lookup": 0.0,
                "database_name_size_lookup": 0.0,
                "file_hashing": 0.0,
                "database_hash_lookup": 0.0,
                "missing_file_assessment": 0.0,
                "scan": 0.0,
                "hash": 0.0,
            },
            "database_path_lookup_queries": 0,
            "database_name_size_lookup_queries": 0,
            "database_hash_lookup_queries": 0,
            "hash_algorithm_lookup_queries": 0,
            "missing_file_queries": 0,
            "total_preflight_queries": len(self.db.query_log) - query_log_started,
            "asset_hashes_available": False,
            "query_phase_breakdown": {
                "path_lookup": 0,
                "name_size_lookup": 0,
                "hash_algorithm_lookup": 0,
                "hash_lookup": 0,
                "missing_file": 0,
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
        f"- missing_assessment_complete: `{result.get('missing_assessment_complete')}`",
        f"- requires_hash_count: `{result.get('requires_hash_count')}`",
        f"- threshold: `{result.get('threshold')}`",
        f"- would_exceed_threshold: `{result.get('would_exceed_threshold')}`",
        f"- threshold_assessment_complete: `{result.get('threshold_assessment_complete')}`",
        f"- discovered_count_is_lower_bound: `{result.get('discovered_count_is_lower_bound')}`",
        f"- discovery_complete: `{result.get('discovery_complete')}`",
        f"- filesystem_stability_proven: `{result.get('filesystem_stability_proven')}`",
        f"- filesystem_issue_count: `{result.get('filesystem_issue_count')}`",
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
    lines.extend(["", "## Timing", ""])
    timing = result.get("timing_ms") or {}
    for key in [
        "total",
        "filesystem_discovery",
        "database_path_lookup",
        "database_name_size_lookup",
        "file_hashing",
        "database_hash_lookup",
        "missing_file_assessment",
        "scan",
        "hash",
    ]:
        if key in timing:
            lines.append(f"- {key}: `{timing.get(key)}`")
    lines.extend(["", "## Query Counts", ""])
    for key in [
        "database_path_lookup_queries",
        "database_name_size_lookup_queries",
        "database_hash_lookup_queries",
        "hash_algorithm_lookup_queries",
        "missing_file_queries",
        "total_preflight_queries",
    ]:
        if key in result:
            lines.append(f"- {key}: `{result.get(key)}`")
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


def _normalized_nonnegative_int(value: Any, default: int) -> int:
    if value in (None, ""):
        return max(0, int(default))
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default))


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


def _stat_evidence(details: os.stat_result) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "size_bytes": int(details.st_size),
        "mtime_ns": int(details.st_mtime_ns),
        "ctime_ns": int(details.st_ctime_ns),
        "file_attributes": int(getattr(details, "st_file_attributes", 0) or 0),
    }


def _same_filesystem_identity(first: os.stat_result, second: os.stat_result) -> bool:
    return _identity_values_equal(_stat_evidence(first), _stat_evidence(second))


def _identity_values_equal(first: dict[str, int], second: dict[str, int]) -> bool:
    first_inode = int(first.get("inode") or 0)
    second_inode = int(second.get("inode") or 0)
    return bool(
        first_inode
        and second_inode
        and int(first.get("device") or 0) == int(second.get("device") or 0)
        and first_inode == second_inode
        and int(first.get("file_type") or 0) == int(second.get("file_type") or 0)
    )


def _evidence_matches_stat(
    evidence: dict[str, int],
    details: os.stat_result,
    *,
    include_size: bool = True,
) -> bool:
    actual = _stat_evidence(details)
    if not _identity_values_equal(evidence, actual):
        return False
    return _stable_evidence_matches(evidence, actual, include_size=include_size)


def _stable_metadata_matches(
    first: os.stat_result,
    second: os.stat_result,
    *,
    include_size: bool = True,
) -> bool:
    return _stable_evidence_matches(
        _stat_evidence(first),
        _stat_evidence(second),
        include_size=include_size,
    )


def _stable_evidence_matches(
    first: dict[str, int],
    second: dict[str, int],
    *,
    include_size: bool,
) -> bool:
    keys = ["mtime_ns", "ctime_ns", "file_attributes"]
    if include_size:
        keys.append("size_bytes")
    return all(int(first.get(key) or 0) == int(second.get(key) or 0) for key in keys)


def _path_components(path: Path) -> list[Path]:
    return [*reversed(path.parents), path]


def _path_is_equal_or_beneath(path: Path, root: Path) -> bool:
    return _relative_path_beneath(path, root) is not None


def _relative_path_beneath(path: Path, root: Path) -> str | None:
    candidate = Path(os.path.abspath(path))
    parent = Path(os.path.abspath(root))

    identity_relative = _relative_path_from_filesystem_identity(candidate, parent)
    if identity_relative is None:
        return None

    projected_candidate = _project_path_from_existing_ancestor(candidate)
    projected_parent = _project_path_from_existing_ancestor(parent)
    if (
        projected_candidate is not None
        and projected_parent is not None
        and _rendered_path_is_equal_or_beneath(projected_candidate, projected_parent)
    ):
        return os.path.relpath(projected_candidate, projected_parent)
    return None


def _project_path_from_existing_ancestor(path: Path) -> Path | None:
    candidate = Path(os.path.abspath(path))
    missing_suffix: list[str] = []
    current = candidate
    while True:
        try:
            os.lstat(current)
            break
        except (FileNotFoundError, NotADirectoryError):
            parent = current.parent
            if parent == current:
                return None
            missing_suffix.append(current.name)
            current = parent
        except (PermissionError, OSError):
            return None
    try:
        return current.resolve(strict=True).joinpath(*reversed(missing_suffix))
    except (OSError, RuntimeError, ValueError):
        return None


def _relative_path_from_filesystem_identity(path: Path, root: Path) -> str | None:
    try:
        root_details = os.lstat(root)
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        return None
    if _is_reparse_stat(root_details):
        return None

    current = path
    missing_parts: list[str] = []
    while True:
        try:
            os.lstat(current)
            break
        except (FileNotFoundError, NotADirectoryError):
            parent = current.parent
            if parent == current:
                return None
            missing_parts.append(current.name)
            current = parent
        except (PermissionError, OSError):
            return None

    existing_parts: list[str] = []
    while True:
        try:
            current_details = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            return None
        if _is_reparse_stat(current_details):
            return None
        if _same_filesystem_identity(current_details, root_details):
            relative_parts = [
                *reversed(existing_parts),
                *reversed(missing_parts),
            ]
            return os.path.join(*relative_parts) if relative_parts else "."
        parent = current.parent
        if parent == current:
            return None
        existing_parts.append(current.name)
        current = parent


def _rendered_path_is_equal_or_beneath(path: Path, root: Path) -> bool:
    path_text = os.path.normpath(os.path.abspath(path))
    root_text = os.path.normpath(os.path.abspath(root))
    if os.name == "nt":
        path_text = os.path.normcase(path_text).casefold()
        root_text = os.path.normcase(root_text).casefold()
    try:
        common = os.path.commonpath((path_text, root_text))
    except ValueError:
        return False
    return common == root_text


def _is_reparse_stat(details: os.stat_result) -> bool:
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(
        getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", WINDOWS_REPARSE_ATTRIBUTE)
        or WINDOWS_REPARSE_ATTRIBUTE
    )
    if attributes & reparse_flag:
        return True
    return stat.S_ISLNK(int(getattr(details, "st_mode", 0) or 0))
