from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
from time import perf_counter
from typing import Any, Sequence

from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.controlled_writer import ControlledExactHashWriter
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.db.sql_scope import literal_relative_scope_query_values
from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
)
from library_manager.ingestion_preflight import (
    DEFAULT_LARGE_SCAN_THRESHOLD,
    _clamp_int,
    _normalized_nonnegative_int,
    _normalized_scope_fragment,
    _normalized_text,
)
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver


HASH_PERSISTENCE_CONFIRMATION_TOKEN = "".join(("PERSIST_", "EXACT_", "HASHES_OK"))
HASH_PERSISTENCE_MAX_FILES = 1000
HASH_PERSISTENCE_SAMPLE_LIMIT = 25
HASH_PERSISTENCE_BATCH_SIZE = 200


@dataclass(frozen=True)
class IngestionHashPersistenceRequest:
    profile: str = "production"
    root_id: str = ""
    relative_path: str | None = None
    folder: str | None = None
    recursive: bool = True
    file_ids: Sequence[int] = ()
    max_files: int = HASH_PERSISTENCE_MAX_FILES
    apply: bool = False
    confirmation_token: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    source_type: str | None = None
    source_reference: str | None = None
    sample_limit: int = HASH_PERSISTENCE_SAMPLE_LIMIT

    def normalized(self) -> "IngestionHashPersistenceRequest":
        folder = _normalized_scope_fragment(self.folder)
        relative_path = _normalized_scope_fragment(self.relative_path)
        if folder and relative_path and folder != relative_path:
            raise ValueError("relative_path and folder refer to different scopes")
        scope = relative_path or folder
        file_ids = list(dict.fromkeys(int(value) for value in self.file_ids or []))
        confirmation = _normalized_text(self.confirmation_token)
        operation = _normalized_text(self.operation_id)
        requested_by = _normalized_text(self.requested_by)
        reason = _normalized_text(self.reason)
        source_type = _normalized_text(self.source_type)
        source_reference = _normalized_text(self.source_reference)
        return IngestionHashPersistenceRequest(
            profile=self.profile,
            root_id=_normalized_text(self.root_id) or "",
            relative_path=scope,
            folder=scope,
            recursive=bool(self.recursive),
            file_ids=file_ids,
            max_files=_clamp_int(self.max_files, default=HASH_PERSISTENCE_MAX_FILES, minimum=1, maximum=HASH_PERSISTENCE_MAX_FILES),
            apply=bool(self.apply),
            confirmation_token=confirmation,
            operation_id=operation,
            requested_by=requested_by,
            reason=reason,
            source_type=source_type,
            source_reference=source_reference,
            sample_limit=_clamp_int(self.sample_limit, default=HASH_PERSISTENCE_SAMPLE_LIMIT, minimum=1, maximum=HASH_PERSISTENCE_SAMPLE_LIMIT),
        )


class ExactHashPersistenceService:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig | None = None):
        self.db = db
        self.config = config or load_config()
        self.root_resolver = LibraryRootResolver(db, self.config)
        self.file_location_resolver = CurrentFileLocationResolver(db, self.config)

    def persist(self, request: IngestionHashPersistenceRequest) -> dict[str, Any]:
        started = perf_counter()
        query_log_started = len(self.db.query_log)
        normalized = request.normalized()
        warnings: list[str] = []
        blocked_reasons: list[str] = []
        apply_requested = bool(normalized.apply)
        operation_id = normalized.operation_id or f"hash_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        confirmation_valid = normalized.confirmation_token == HASH_PERSISTENCE_CONFIRMATION_TOKEN

        if not normalized.relative_path:
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + ["Hash persistence requires an explicit nonempty relative_path or folder scope."],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )
        if apply_requested and not normalized.file_ids:
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + ["Apply requires explicit file_ids."],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )
        if apply_requested and not normalized.operation_id:
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + ["Apply requires a nonempty operation_id."],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )
        if apply_requested and not confirmation_valid:
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + [f"Confirmation token must be {HASH_PERSISTENCE_CONFIRMATION_TOKEN!r}."],
                operation_id=operation_id,
                confirmation_valid=False,
            )
        if len(normalized.file_ids) > normalized.max_files:
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + [f"Requested file_ids exceed the hard cap of {normalized.max_files}."],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )

        try:
            resolved_root = self.root_resolver.resolve(
                normalized.root_id,
                require_database=True,
                require_enabled=True,
            )
        except LibraryRootResolutionError as exc:
            result = self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + [str(exc)],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )
            result["validation_errors"] = [exc.operator_dict()]
            return result
        root = resolved_root.configured_root
        resolved_root_name = str(resolved_root.database_root_name)
        warnings.extend(resolved_root.warnings)

        if not self.db.table_exists("files"):
            return self._schema_blocked(
                normalized,
                started,
                query_log_started,
                root,
                resolved_root_name,
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
                missing_required_columns=["files table missing"],
                incompatible_columns=[{"column": "files", "reason": "files table is missing"}],
                file_id_generation_supported=False,
                warnings=["files table is missing."],
            )

        schema_guard = self._schema_guard()
        if not schema_guard["schema_compatible"]:
            return self._schema_blocked(
                normalized,
                started,
                query_log_started,
                root,
                resolved_root_name,
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
                missing_required_columns=schema_guard["missing_required_columns"],
                incompatible_columns=schema_guard["incompatible_columns"],
                file_id_generation_supported=bool(schema_guard.get("file_id_generation_supported")),
                warnings=["asset_hashes schema is incompatible with controlled exact hash persistence."],
            )

        try:
            root_real = Path(root.path).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return self._blocked(
                normalized,
                started,
                query_log_started,
                warnings,
                blocked_reasons + [f"Configured root {root.path!r} is unavailable or unreadable."],
                operation_id=operation_id,
                confirmation_valid=confirmation_valid,
            )
        scope = normalized.relative_path or ""
        if scope:
            scope = self._normalize_scope(scope)

        discovery_started = perf_counter()
        requested_rows, discovery_query_count = self._lookup_scope_and_ids(
            resolved_root_name,
            scope,
            normalized.recursive,
            normalized.file_ids,
            normalized.max_files,
        )
        discovery_ms = round((perf_counter() - discovery_started) * 1000.0, 3)
        read_only_query_delta = len(self.db.query_log) - query_log_started
        processing_capped = len(requested_rows) > normalized.max_files if scope or normalized.file_ids else False
        if processing_capped:
            blocked_reasons.append(
                f"The requested scope exceeded the processing cap of {normalized.max_files} registered files."
            )
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked",
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=apply_requested,
                confirmation_valid=confirmation_valid,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=scope,
                candidate_count=len(requested_rows),
                eligible_file_ids=[],
                hashed_count=0,
                proposed_insert_count=0,
                inserted_count=0,
                already_present_count=0,
                conflict_count=0,
                duplicate_content_match_count=0,
                missing_count=0,
                unreadable_count=0,
                unstable_count=0,
                schema_compatible=True,
                hash_algorithm="sha256",
                bytes_hashed=0,
                timing_ms={
                    "total": round((perf_counter() - started) * 1000.0, 3),
                    "discovery": discovery_ms,
                    "database_lookup": 0.0,
                    "existing_hash_lookup": 0.0,
                    "hashing": 0.0,
                    "duplicate_lookup": 0.0,
                    "transaction_recheck": 0.0,
                    "transaction_insert": 0.0,
                    "transaction": 0.0,
                },
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    "discovery": discovery_query_count,
                    "hash_lookup": 0,
                    "duplicate_lookup": 0,
                    "transaction_lookup": 0,
                    "transaction_insert": 0,
                    "read_only_query_log_delta": read_only_query_delta,
                    "total": read_only_query_delta,
                },
                sample_rows=[],
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=[],
                conflict_rows=[],
                duplicate_content_matches=[],
                applied_noop=False,
                dry_run=not apply_requested,
                processing_capped=True,
                discovery_complete=False,
            )
        candidate_count = len(requested_rows)
        if normalized.file_ids and candidate_count != len(normalized.file_ids):
            blocked_reasons.append("One or more requested file_ids could not be resolved inside the requested scope.")

        if normalized.file_ids:
            requested_set = set(int(value) for value in normalized.file_ids)
            requested_rows = [row for row in requested_rows if int(row.get("file_id")) in requested_set]
        if not requested_rows:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked" if blocked_reasons else "ok",
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=apply_requested,
                confirmation_valid=confirmation_valid,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=scope,
                candidate_count=candidate_count,
                eligible_file_ids=[],
                hashed_count=0,
                proposed_insert_count=0,
                inserted_count=0,
                already_present_count=0,
                conflict_count=0,
                duplicate_content_match_count=0,
                missing_count=0,
                unreadable_count=0,
                unstable_count=0,
                schema_compatible=True,
                hash_algorithm="sha256",
                bytes_hashed=0,
                timing_ms={
                    "total": round((perf_counter() - started) * 1000.0, 3),
                    "discovery": discovery_ms,
                    "database_lookup": 0.0,
                    "existing_hash_lookup": 0.0,
                    "hashing": 0.0,
                    "duplicate_lookup": 0.0,
                    "transaction_recheck": 0.0,
                    "transaction_insert": 0.0,
                    "transaction": 0.0,
                },
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    "discovery": discovery_query_count,
                    "hash_lookup": 0,
                    "duplicate_lookup": 0,
                    "transaction_lookup": 0,
                    "transaction_insert": 0,
                    "read_only_query_log_delta": read_only_query_delta,
                    "total": read_only_query_delta,
                },
                sample_rows=[],
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=[],
                conflict_rows=[],
                duplicate_content_matches=[],
                applied_noop=apply_requested,
                dry_run=not apply_requested,
                processing_capped=processing_capped,
                discovery_complete=not processing_capped,
            )

        validation = self._validate_and_hash_rows(
            requested_rows,
            root_real=root_real,
            scope=scope or "",
            resolved_root_name=resolved_root_name,
            discovery_query_count=discovery_query_count,
        )
        warnings.extend(validation["warnings"])
        blocked_reasons.extend(validation["blocked_reasons"])
        read_only_query_delta = len(self.db.query_log) - query_log_started
        validation_timing = dict(validation["timing_ms"])
        validation_timing["discovery"] = discovery_ms
        validation_timing["total"] = round(discovery_ms + validation_timing["database_lookup"] + validation_timing["hashing"] + validation_timing["duplicate_lookup"], 3)

        eligible_rows = validation["eligible_rows"]
        already_present_rows = validation["already_present_rows"]
        conflict_rows = validation["conflict_rows"]
        unreadable_rows = validation["unreadable_rows"]
        missing_rows = validation["missing_rows"]
        unstable_rows = validation["unstable_rows"]
        duplicate_content_matches = validation["duplicate_content_matches"]
        bytes_hashed = validation["bytes_hashed"]
        hashed_count = validation["hashed_count"]

        proposed_insert_rows = eligible_rows
        proposed_insert_count = len(proposed_insert_rows)
        sample_rows = self._sample_rows(validation["rows"], normalized.sample_limit)
        eligible_file_ids = [int(row["file_id"]) for row in proposed_insert_rows]

        if apply_requested and (conflict_rows or unreadable_rows or missing_rows or unstable_rows or validation["outside_scope_rows"]):
            blocked_reasons.append("Apply cannot proceed because one or more requested files were missing, unreadable, unstable, or outside scope.")

        if blocked_reasons:
            status = "blocked"
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status=status,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=apply_requested,
                confirmation_valid=confirmation_valid,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=scope,
                candidate_count=candidate_count,
                eligible_file_ids=eligible_file_ids,
                hashed_count=hashed_count,
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                already_present_count=len(already_present_rows),
                conflict_count=len(conflict_rows) + len(validation["outside_scope_rows"]),
                duplicate_content_match_count=sum(len(row.get("duplicate_file_ids") or []) for row in duplicate_content_matches),
                missing_count=len(missing_rows),
                unreadable_count=len(unreadable_rows),
                unstable_count=len(unstable_rows),
                schema_compatible=True,
                hash_algorithm="sha256",
                bytes_hashed=bytes_hashed,
                timing_ms=validation["timing_ms"],
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    **validation["query_counts"],
                    "read_only_query_log_delta": read_only_query_delta,
                    "total": read_only_query_delta,
                },
                sample_rows=sample_rows,
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=self._sample_rows(already_present_rows, normalized.sample_limit),
                conflict_rows=self._sample_rows(conflict_rows + validation["outside_scope_rows"], normalized.sample_limit),
                duplicate_content_matches=duplicate_content_matches[: normalized.sample_limit],
                applied_noop=False,
                dry_run=not apply_requested,
                processing_capped=processing_capped,
                discovery_complete=not processing_capped,
            )

        if not apply_requested:
            status = "partially_available" if already_present_rows else "ok"
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status=status,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=False,
                confirmation_valid=confirmation_valid,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=scope,
                candidate_count=candidate_count,
                eligible_file_ids=eligible_file_ids,
                hashed_count=hashed_count,
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                already_present_count=len(already_present_rows),
                conflict_count=len(conflict_rows),
                duplicate_content_match_count=sum(len(row.get("duplicate_file_ids") or []) for row in duplicate_content_matches),
                missing_count=len(missing_rows),
                unreadable_count=len(unreadable_rows),
                unstable_count=len(unstable_rows),
                schema_compatible=True,
                hash_algorithm="sha256",
                bytes_hashed=bytes_hashed,
                timing_ms=validation_timing,
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    **validation["query_counts"],
                    "read_only_query_log_delta": read_only_query_delta,
                    "total": read_only_query_delta,
                },
                sample_rows=sample_rows,
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=self._sample_rows(already_present_rows, normalized.sample_limit),
                conflict_rows=self._sample_rows(conflict_rows, normalized.sample_limit),
                duplicate_content_matches=duplicate_content_matches[: normalized.sample_limit],
                applied_noop=False,
                dry_run=True,
                processing_capped=processing_capped,
                discovery_complete=not processing_capped,
            )

        if not proposed_insert_rows:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="ok",
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=confirmation_valid,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=scope,
                candidate_count=candidate_count,
                eligible_file_ids=eligible_file_ids,
                hashed_count=hashed_count,
                proposed_insert_count=0,
                inserted_count=0,
                already_present_count=len(already_present_rows),
                conflict_count=len(conflict_rows),
                duplicate_content_match_count=sum(len(row.get("duplicate_file_ids") or []) for row in duplicate_content_matches),
                missing_count=len(missing_rows),
                unreadable_count=len(unreadable_rows),
                unstable_count=len(unstable_rows),
                schema_compatible=True,
                hash_algorithm="sha256",
                bytes_hashed=bytes_hashed,
                timing_ms=validation_timing,
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    **validation["query_counts"],
                    "read_only_query_log_delta": read_only_query_delta,
                    "total": read_only_query_delta,
                },
                sample_rows=sample_rows,
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=self._sample_rows(already_present_rows, normalized.sample_limit),
                conflict_rows=self._sample_rows(conflict_rows, normalized.sample_limit),
                duplicate_content_matches=duplicate_content_matches[: normalized.sample_limit],
                applied_noop=True,
                dry_run=False,
                processing_capped=processing_capped,
                discovery_complete=not processing_capped,
            )

        writer = ControlledExactHashWriter(self._registration_db_path())
        write_result = writer.apply_sha256_hashes(resolved_root_name, scope, root_real, proposed_insert_rows)
        if write_result.conflict_count:
            blocked_reasons.append("Transaction-time conflict caused a rollback before hash inserts could be committed.")
        write_timing = {
            "transaction_recheck": write_result.lookup_ms,
            "transaction_insert": write_result.insert_ms,
            "transaction": write_result.transaction_ms,
        }
        inserted_rows = self._sample_rows(write_result.inserted_rows, normalized.sample_limit)
        write_duplicate_matches = validation["duplicate_content_matches"]
        query_counts = dict(validation["query_counts"])
        query_counts.update(
            {
                "transaction_lookup": write_result.lookup_queries,
                "transaction_insert": write_result.insert_queries,
                "read_only_query_log_delta": read_only_query_delta,
                "total": int(read_only_query_delta) + write_result.lookup_queries + write_result.insert_queries,
            }
        )
        if write_result.conflict_count:
            status = "blocked"
        else:
            status = "partially_available" if write_result.already_present_count else "ok"
        return self._result_payload(
            request=normalized,
            operation_id=operation_id,
            status=status,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            apply_requested=True,
            confirmation_valid=confirmation_valid,
            requested_root_id=normalized.root_id,
            resolved_root_name=resolved_root_name,
            relative_path=scope,
            candidate_count=candidate_count,
            eligible_file_ids=eligible_file_ids,
            hashed_count=hashed_count,
            proposed_insert_count=proposed_insert_count,
            inserted_count=write_result.inserted_count,
            already_present_count=len(already_present_rows) + write_result.already_present_count,
            conflict_count=write_result.conflict_count + len(conflict_rows),
            duplicate_content_match_count=sum(len(row.get("duplicate_file_ids") or []) for row in write_duplicate_matches),
            missing_count=len(missing_rows),
            unreadable_count=len(unreadable_rows),
            unstable_count=len(unstable_rows),
            schema_compatible=True,
            hash_algorithm="sha256",
            bytes_hashed=bytes_hashed,
            timing_ms={
                **validation_timing,
                **write_timing,
                "total": round(validation_timing["total"] + write_result.transaction_ms, 3),
            },
            write_transaction_executed=True,
            database_written=bool(write_result.inserted_count and not write_result.conflict_count),
            source_files_written=False,
            source_files_modified=False,
            query_only=False,
            query_counts=query_counts,
            sample_rows=sample_rows,
            inserted_rows=inserted_rows,
            inserted_hash_ids=write_result.inserted_hash_ids,
            inserted_file_ids=write_result.inserted_file_ids,
            already_present_rows=self._sample_rows(already_present_rows, normalized.sample_limit),
            conflict_rows=self._sample_rows(conflict_rows + write_result.conflict_rows, normalized.sample_limit),
            duplicate_content_matches=write_duplicate_matches[: normalized.sample_limit],
            applied_noop=bool(not write_result.inserted_count and not write_result.conflict_count),
            dry_run=False,
            processing_capped=processing_capped,
            discovery_complete=not processing_capped,
        )

    def _registration_db_path(self) -> Path:
        return self.db.db_path

    def _schema_guard(self) -> dict[str, Any]:
        required_columns = {"file_id", "hash_algorithm", "content_hash", "size_bytes", "source_mtime_ns", "processed_at", "status", "error"}
        file_id_generation_supported = False
        if self.db.table_exists("files"):
            file_columns = {str(row.get("name")): row for row in self.db.fetch_all("PRAGMA table_info(files)")}
            file_id_column = file_columns.get("file_id")
            file_id_generation_supported = bool(
                file_id_column
                and "INT" in str(file_id_column.get("type") or "").upper()
                and int(file_id_column.get("pk") or 0) == 1
            )
        if not self.db.table_exists("asset_hashes"):
            return {
                "schema_compatible": False,
                "missing_required_columns": sorted(required_columns),
                "incompatible_columns": [{"column": "asset_hashes", "reason": "asset_hashes table is missing"}],
                "file_id_generation_supported": file_id_generation_supported,
            }
        columns = {str(row.get("name")): row for row in self.db.fetch_all("PRAGMA table_info(asset_hashes)")}
        missing = sorted(column for column in required_columns if column not in columns)
        incompatible: list[dict[str, Any]] = []
        index_names = {str(row.get("name")) for row in self.db.fetch_all("PRAGMA index_list(asset_hashes)")}
        if "ux_asset_hashes_file_algorithm" not in index_names:
            incompatible.append({"column": "asset_hashes", "reason": "unique file_id/hash_algorithm index is missing"})
        status_row = self.db.fetch_one("SELECT status, COUNT(*) AS row_count FROM asset_hashes GROUP BY status ORDER BY row_count DESC LIMIT 1")
        if status_row and status_row.get("status") is None:
            incompatible.append({"column": "status", "reason": "asset_hashes status convention is not established"})
        if not file_id_generation_supported:
            incompatible.append({"column": "file_id", "reason": "files.file_id generation contract is not supported"})
        return {
            "schema_compatible": not missing and not incompatible,
            "missing_required_columns": missing,
            "incompatible_columns": incompatible,
            "file_id_generation_supported": file_id_generation_supported,
        }

    def _result_payload(
        self,
        *,
        request: IngestionHashPersistenceRequest,
        operation_id: str,
        status: str,
        warnings: list[str],
        blocked_reasons: list[str],
        apply_requested: bool,
        confirmation_valid: bool,
        requested_root_id: str,
        resolved_root_name: str,
        relative_path: str,
        candidate_count: int,
        eligible_file_ids: list[int],
        hashed_count: int,
        proposed_insert_count: int,
        inserted_count: int,
        already_present_count: int,
        conflict_count: int,
        duplicate_content_match_count: int,
        missing_count: int,
        unreadable_count: int,
        unstable_count: int,
        schema_compatible: bool,
        hash_algorithm: str,
        bytes_hashed: int,
        timing_ms: dict[str, float],
        write_transaction_executed: bool,
        database_written: bool,
        source_files_written: bool,
        source_files_modified: bool,
        query_only: bool,
        query_counts: dict[str, int],
        sample_rows: list[dict[str, Any]],
        inserted_rows: list[dict[str, Any]],
        inserted_hash_ids: list[int],
        inserted_file_ids: list[int] | None = None,
        already_present_rows: list[dict[str, Any]],
        conflict_rows: list[dict[str, Any]],
        duplicate_content_matches: list[dict[str, Any]],
        applied_noop: bool = False,
        dry_run: bool = True,
        processing_capped: bool = False,
        discovery_complete: bool = True,
    ) -> dict[str, Any]:
        return {
            "search_id": "ingestion_hash_persistence",
            "operation_id": operation_id,
            "request_id": operation_id,
            "status": status,
            "dry_run": dry_run,
            "read_only": not write_transaction_executed,
            "database_written": database_written,
            "source_files_written": source_files_written,
            "source_files_modified": source_files_modified,
            "apply_requested": apply_requested,
            "confirmation_valid": confirmation_valid,
            "requested_root_id": requested_root_id,
            "logical_root_id": self._logical_root_id(requested_root_id),
            "database_root_name": resolved_root_name or None,
            "resolved_root_name": resolved_root_name,
            "relative_path": relative_path,
            "requested_file_ids": list(request.file_ids or []),
            "eligible_file_ids": eligible_file_ids,
            "candidate_count": candidate_count,
            "hashed_count": hashed_count,
            "proposed_insert_count": proposed_insert_count,
            "inserted_count": inserted_count,
            "already_present_count": already_present_count,
            "conflict_count": conflict_count,
            "duplicate_content_match_count": duplicate_content_match_count,
            "missing_count": missing_count,
            "unreadable_count": unreadable_count,
            "unstable_count": unstable_count,
            "schema_compatible": schema_compatible,
            "hash_algorithm": hash_algorithm,
            "bytes_hashed": bytes_hashed,
            "timing_ms": timing_ms,
            "write_transaction_executed": write_transaction_executed,
            "query_only": query_only,
            "query_counts": query_counts,
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "processing_capped": processing_capped,
            "discovery_complete": discovery_complete,
            "sample_rows": sample_rows,
            "inserted_rows": inserted_rows,
            "inserted_hash_ids": inserted_hash_ids,
            "inserted_file_ids": list(inserted_file_ids or []),
            "already_present_rows": already_present_rows,
            "conflict_rows": conflict_rows,
            "duplicate_content_matches": duplicate_content_matches,
            "applied_noop": applied_noop,
            "requested_by": request.requested_by,
            "reason": request.reason,
            "source_type": request.source_type,
            "source_reference": request.source_reference,
            "audit_status": "unavailable",
            "audit_record_id": None,
        }

    def _blocked(
        self,
        request: IngestionHashPersistenceRequest,
        started: float,
        query_log_started: int,
        warnings: list[str],
        blocked_reasons: list[str],
        *,
        operation_id: str,
        confirmation_valid: bool,
    ) -> dict[str, Any]:
        return self._result_payload(
            request=request,
            operation_id=operation_id,
            status="blocked",
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            apply_requested=bool(request.apply),
            confirmation_valid=confirmation_valid,
            requested_root_id=request.root_id,
            resolved_root_name="",
            relative_path=request.relative_path or request.folder or "",
            candidate_count=0,
            eligible_file_ids=[],
            hashed_count=0,
            proposed_insert_count=0,
            inserted_count=0,
            already_present_count=0,
            conflict_count=0,
            duplicate_content_match_count=0,
            missing_count=0,
            unreadable_count=0,
            unstable_count=0,
            schema_compatible=False,
            hash_algorithm="sha256",
            bytes_hashed=0,
            timing_ms={
                "discovery": 0.0,
                "database_lookup": 0.0,
                "existing_hash_lookup": 0.0,
                "hashing": 0.0,
                "duplicate_lookup": 0.0,
                "transaction_recheck": 0.0,
                "transaction_insert": 0.0,
                "transaction": 0.0,
                "total": round((perf_counter() - started) * 1000.0, 3),
            },
            write_transaction_executed=False,
            database_written=False,
            source_files_written=False,
            source_files_modified=False,
            query_only=self.db.is_query_only(),
            query_counts={
                "discovery": 0,
                "hash_lookup": 0,
                "duplicate_lookup": 0,
                "transaction_lookup": 0,
                "transaction_insert": 0,
                "read_only_query_log_delta": len(self.db.query_log) - query_log_started,
                "total": len(self.db.query_log) - query_log_started,
            },
            sample_rows=[],
            inserted_rows=[],
            inserted_hash_ids=[],
            already_present_rows=[],
            conflict_rows=[],
            duplicate_content_matches=[],
            applied_noop=False,
            dry_run=not request.apply,
            processing_capped=False,
            discovery_complete=False,
        )

    def _schema_blocked(
        self,
        request: IngestionHashPersistenceRequest,
        started: float,
        query_log_started: int,
        root: LibraryRootConfig,
        resolved_root_name: str,
        *,
        operation_id: str,
        confirmation_valid: bool,
        missing_required_columns: list[str],
        incompatible_columns: list[dict[str, Any]],
        file_id_generation_supported: bool,
        warnings: list[str],
    ) -> dict[str, Any]:
        return {
            **self._result_payload(
                request=request,
                operation_id=operation_id,
                status="blocked",
                warnings=warnings,
                blocked_reasons=["asset_hashes table is missing or incompatible with controlled exact hash persistence."],
                apply_requested=bool(request.apply),
                confirmation_valid=confirmation_valid,
                requested_root_id=request.root_id,
                resolved_root_name=resolved_root_name,
                relative_path=request.relative_path or request.folder or "",
                candidate_count=0,
                eligible_file_ids=[],
                hashed_count=0,
                proposed_insert_count=0,
                inserted_count=0,
                already_present_count=0,
                conflict_count=0,
                duplicate_content_match_count=0,
                missing_count=0,
                unreadable_count=0,
                unstable_count=0,
                schema_compatible=False,
                hash_algorithm="sha256",
                bytes_hashed=0,
                timing_ms={
                    "discovery": 0.0,
                    "database_lookup": 0.0,
                    "existing_hash_lookup": 0.0,
                    "hashing": 0.0,
                    "duplicate_lookup": 0.0,
                    "transaction_recheck": 0.0,
                    "transaction_insert": 0.0,
                    "transaction": 0.0,
                    "total": round((perf_counter() - started) * 1000.0, 3),
                },
                write_transaction_executed=False,
                database_written=False,
                source_files_written=False,
                source_files_modified=False,
                query_only=self.db.is_query_only(),
                query_counts={
                    "discovery": 0,
                    "hash_lookup": 0,
                    "duplicate_lookup": 0,
                    "transaction_lookup": 0,
                    "transaction_insert": 0,
                    "read_only_query_log_delta": len(self.db.query_log) - query_log_started,
                    "total": len(self.db.query_log) - query_log_started,
                },
                sample_rows=[],
                inserted_rows=[],
                inserted_hash_ids=[],
                already_present_rows=[],
                conflict_rows=[],
                duplicate_content_matches=[],
                applied_noop=False,
                dry_run=not request.apply,
                processing_capped=False,
                discovery_complete=False,
            ),
            "schema_compatible": False,
            "missing_required_columns": missing_required_columns,
            "incompatible_columns": incompatible_columns,
            "file_id_generation_supported": file_id_generation_supported,
        }

    def _logical_root_id(self, requested_root_id: str) -> str | None:
        try:
            return self.root_resolver.resolve(
                requested_root_id,
                require_database=False,
                require_enabled=False,
            ).logical_root_id
        except LibraryRootResolutionError:
            return None

    def _is_valid_sha256(self, content_hash: str) -> bool:
        return len(content_hash) == 64 and all(char in "0123456789abcdef" for char in content_hash.lower())

    def _lookup_scope_and_ids(
        self,
        root_name: str,
        scope: str,
        recursive: bool,
        file_ids: Sequence[int],
        max_files: int,
    ) -> tuple[list[dict[str, Any]], int]:
        if file_ids:
            rows: list[dict[str, Any]] = []
            unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
            query_count = 0
            for start in range(0, len(unique_ids), HASH_PERSISTENCE_BATCH_SIZE):
                batch = unique_ids[start : start + HASH_PERSISTENCE_BATCH_SIZE]
                if not batch:
                    continue
                placeholders = ",".join("?" for _ in batch)
                rows.extend(
                    self.db.fetch_all(
                        f"""
                        SELECT file_id, path, root_name, relative_path, parent_folder, filename, extension, size_bytes, mtime_ns, missing, read_error
                        FROM files
                        WHERE file_id IN ({placeholders})
                        ORDER BY file_id
                        """,
                        batch,
                    )
                )
                query_count += 1
            return rows, query_count
        if not scope:
            return [], 0
        scope_back, scope_slash, descendant_back, descendant_slash = literal_relative_scope_query_values(scope)
        if recursive:
            rows = self.db.fetch_all(
                """
                SELECT file_id, path, root_name, relative_path, parent_folder, filename, extension, size_bytes, mtime_ns, missing, read_error
                FROM files
                WHERE root_name = ?
                  AND (
                        relative_path IN (?, ?)
                        OR relative_path LIKE ? ESCAPE '!'
                        OR relative_path LIKE ? ESCAPE '!'
                      )
                ORDER BY file_id
                LIMIT ?
                """,
                (root_name, scope_back, scope_slash, descendant_back, descendant_slash, max_files + 1),
            )
        else:
            rows = self.db.fetch_all(
                """
                SELECT file_id, path, root_name, relative_path, parent_folder, filename, extension, size_bytes, mtime_ns, missing, read_error
                FROM files
                WHERE root_name = ?
                  AND (
                        relative_path IN (?, ?)
                        OR parent_folder IN (?, ?)
                      )
                ORDER BY file_id
                LIMIT ?
                """,
                (root_name, scope_back, scope_slash, scope_back, scope_slash, max_files + 1),
            )
        return rows, 1 if scope else 0

    def _validate_and_hash_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        root_real: Path,
        scope: str,
        resolved_root_name: str,
        discovery_query_count: int,
    ) -> dict[str, Any]:
        result_rows: list[dict[str, Any]] = []
        eligible_rows: list[dict[str, Any]] = []
        already_present_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        outside_scope_rows: list[dict[str, Any]] = []
        unreadable_rows: list[dict[str, Any]] = []
        missing_rows: list[dict[str, Any]] = []
        unstable_rows: list[dict[str, Any]] = []
        duplicate_content_matches: list[dict[str, Any]] = []
        warnings: list[str] = []
        blocked_reasons: list[str] = []
        bytes_hashed = 0
        hashed_count = 0
        timing_started = perf_counter()
        existing_hash_lookup_started = perf_counter()
        existing_hash_rows, hash_lookup_queries = self._lookup_existing_hash_rows([int(row["file_id"]) for row in rows])
        existing_hash_lookup_ms = round((perf_counter() - existing_hash_lookup_started) * 1000.0, 3)
        location_batch = self.file_location_resolver.resolve_file_ids_with_errors(
            [int(row["file_id"]) for row in rows]
        )
        hashing_started = perf_counter()
        candidate_rows: list[dict[str, Any]] = []
        candidate_hashes: list[str] = []
        for row in rows:
            payload = dict(row)
            payload["file_id"] = int(payload["file_id"])
            payload["display_path"] = display_path(payload.get("root_name"), payload.get("relative_path"), payload.get("path"))
            result_rows.append(payload)
            if str(payload.get("root_name") or "") != resolved_root_name:
                payload["status"] = "outside_scope"
                payload["reason"] = "The file is registered under a different root."
                outside_scope_rows.append(payload)
                continue
            if not self._relative_path_in_scope(payload.get("relative_path"), scope):
                payload["status"] = "outside_scope"
                payload["reason"] = "The file is outside the requested scope."
                outside_scope_rows.append(payload)
                continue
            if payload.get("missing"):
                payload["status"] = "missing"
                payload["reason"] = "The registered file is marked missing."
                missing_rows.append(payload)
                continue
            if payload.get("read_error") not in (None, ""):
                payload["status"] = "unreadable"
                payload["reason"] = "The registered file is marked unreadable."
                unreadable_rows.append(payload)
                continue
            if not self._is_supported_image(payload.get("extension")):
                payload["status"] = "unsupported"
                payload["reason"] = "The registered file is not a supported image type."
                conflict_rows.append(payload)
                continue
            current_location = location_batch.locations.get(payload["file_id"])
            location_error = location_batch.errors.get(payload["file_id"])
            if location_error is not None or current_location is None:
                exc = location_error or CurrentFileLocationError(
                    "unknown_file_id",
                    f"No registered file exists for file_id {payload['file_id']}.",
                )
                payload["location_resolution_error"] = exc.operator_dict()
                if exc.code == "missing_file":
                    payload["status"] = "missing"
                    payload["reason"] = str(exc)
                    missing_rows.append(payload)
                elif exc.code in {"unreadable_file", "verified_descriptor_unavailable"}:
                    payload["status"] = "unreadable"
                    payload["reason"] = str(exc)
                    unreadable_rows.append(payload)
                else:
                    payload["status"] = "unstable"
                    payload["reason"] = str(exc)
                    unstable_rows.append(payload)
                continue
            path = current_location.path
            current_root = current_location.filesystem_root
            try:
                with self.file_location_resolver.open_resolved(current_location) as verified:
                    content_hash = _sha256_verified_read(verified)
                    verified_identity = verified.identity_token
                    verified_size = verified.size_bytes
                    verified_mtime_ns = verified.mtime_ns
            except CurrentFileLocationError as exc:
                payload["location_resolution_error"] = exc.operator_dict()
                payload["reason"] = str(exc)
                if exc.code in {"unreadable_file", "verified_descriptor_unavailable"}:
                    payload["status"] = "unreadable"
                    unreadable_rows.append(payload)
                else:
                    payload["status"] = "unstable"
                    unstable_rows.append(payload)
                continue
            except OSError as exc:
                payload["status"] = "unreadable"
                payload["reason"] = f"Unable to hash file: {exc}"
                unreadable_rows.append(payload)
                continue
            hashed_count += 1
            bytes_hashed += int(verified_size)
            payload["hashed_path"] = str(path)
            payload["legacy_path"] = payload.get("path")
            payload["hashed_relative_path"] = self._normalize_scope(str(payload.get("relative_path") or ""))
            payload["hashed_root_name"] = resolved_root_name
            payload["resolved_filesystem_root"] = str(current_root)
            payload["hashed_size_bytes"] = int(verified_size)
            payload["hashed_mtime_ns"] = int(verified_mtime_ns)
            payload["_verified_file_identity"] = tuple(int(value) for value in verified_identity)
            payload["size_bytes"] = int(verified_size)
            payload["source_mtime_ns"] = int(verified_mtime_ns)
            payload["processed_at"] = datetime.now(timezone.utc).isoformat()
            payload["hash_algorithm"] = "sha256"
            payload["content_hash"] = content_hash
            existing_hash = existing_hash_rows.get(payload["file_id"])
            if existing_hash:
                existing_content_hash = str(existing_hash.get("content_hash") or "").lower()
                existing_status = str(existing_hash.get("status") or "").lower()
                if self._is_acceptable_hash(existing_hash.get("hash_algorithm"), existing_content_hash, existing_status) and existing_content_hash == content_hash:
                    payload["status"] = "already_present"
                    payload["reason"] = "The same valid SHA-256 value is already stored for this file."
                    already_present_rows.append(payload)
                else:
                    payload["status"] = "conflict"
                    payload["reason"] = "A different or invalid SHA-256 row already occupies this file slot."
                    payload["existing_hash_row"] = existing_hash
                    conflict_rows.append(payload)
                continue
            payload["status"] = "eligible"
            payload["reason"] = "The file is stable and does not yet have a stored SHA-256 value."
            eligible_rows.append(payload)
            candidate_rows.append(payload)
            candidate_hashes.append(content_hash)
        hashing_ms = round((perf_counter() - hashing_started) * 1000.0, 3)

        duplicate_lookup_started = perf_counter()
        duplicate_index, duplicate_lookup_queries = self._lookup_duplicate_content_matches(candidate_hashes)
        duplicate_lookup_ms = round((perf_counter() - duplicate_lookup_started) * 1000.0, 3)
        batch_duplicate_index: dict[str, list[int]] = {}
        for candidate in candidate_rows:
            content_hash = str(candidate.get("content_hash") or "").lower()
            batch_duplicate_index.setdefault(content_hash, []).append(int(candidate["file_id"]))
        for payload in candidate_rows:
            content_hash = str(payload.get("content_hash") or "").lower()
            duplicate_file_ids = set(file_id for file_id in duplicate_index.get(content_hash, []) if file_id != payload["file_id"])
            duplicate_file_ids.update(file_id for file_id in batch_duplicate_index.get(content_hash, []) if file_id != payload["file_id"])
            duplicate_file_ids = set(duplicate_file_ids)
            if duplicate_file_ids:
                payload["duplicate_file_ids"] = sorted(duplicate_file_ids)
                duplicate_content_matches.append(
                    {
                        "file_id": payload["file_id"],
                        "duplicate_file_ids": sorted(duplicate_file_ids),
                        "content_hash": content_hash,
                        "path": payload.get("path"),
                        "relative_path": payload.get("relative_path"),
                    }
                )

        if conflict_rows:
            blocked_reasons.append(f"{len(conflict_rows)} files have conflicting SHA-256 evidence.")
        if missing_rows:
            blocked_reasons.append(f"{len(missing_rows)} files are missing from the filesystem.")
        if unreadable_rows:
            blocked_reasons.append(f"{len(unreadable_rows)} files were unreadable.")
        if unstable_rows:
            blocked_reasons.append(f"{len(unstable_rows)} files changed during hashing.")
        if outside_scope_rows:
            blocked_reasons.append(f"{len(outside_scope_rows)} files fell outside the requested scope.")
        if eligible_rows:
            warnings.append(f"{len(eligible_rows)} files are eligible for SHA-256 persistence.")
        if already_present_rows:
            warnings.append(f"{len(already_present_rows)} files already had matching SHA-256 evidence.")
        return {
            "rows": result_rows,
            "eligible_rows": eligible_rows,
            "already_present_rows": already_present_rows,
            "conflict_rows": conflict_rows,
            "outside_scope_rows": outside_scope_rows,
            "unreadable_rows": unreadable_rows,
            "missing_rows": missing_rows,
            "unstable_rows": unstable_rows,
            "duplicate_content_matches": duplicate_content_matches,
            "bytes_hashed": bytes_hashed,
            "hashed_count": hashed_count,
            "blocked_reasons": blocked_reasons,
            "warnings": warnings,
            "query_counts": {
                "discovery": discovery_query_count,
                "hash_lookup": hash_lookup_queries,
                "duplicate_lookup": duplicate_lookup_queries,
                "transaction_lookup": 0,
                "transaction_insert": 0,
            },
            "timing_ms": {
                "discovery": 0.0,
                "database_lookup": existing_hash_lookup_ms,
                "existing_hash_lookup": existing_hash_lookup_ms,
                "hashing": hashing_ms,
                "duplicate_lookup": duplicate_lookup_ms,
                "transaction_recheck": 0.0,
                "transaction_insert": 0.0,
                "transaction": 0.0,
                "total": round((perf_counter() - timing_started) * 1000.0, 3),
            },
        }

    def _normalize_scope(self, scope: str) -> str:
        return str(PureWindowsPath(scope.replace("/", "\\")))

    def _relative_path_in_scope(self, relative_path: Any, scope: str) -> bool:
        path = str(relative_path or "").replace("/", "\\").casefold()
        scope_key = str(scope or "").replace("/", "\\").casefold()
        if not scope_key:
            return True
        return path == scope_key or path.startswith(scope_key.rstrip("\\") + "\\")

    def _is_supported_image(self, extension: Any) -> bool:
        from library_manager.image_io.formats import is_image_extension

        return is_image_extension(str(extension or ""))

    def _path_still_valid(self, path: Path, root_real: Path, row: dict[str, Any]) -> bool:
        try:
            if not path.exists() or path.is_symlink():
                return False
            if not path.is_file():
                return False
            resolved = path.resolve(strict=True)
            resolved.relative_to(root_real)
            current_stat = path.stat()
        except Exception:
            return False
        return int(current_stat.st_size) == int(row.get("size_bytes") or 0) and int(current_stat.st_mtime_ns) == int(row.get("mtime_ns") or 0)

    def _sha256_file(self, path: Path) -> str:
        return _sha256_file(path)

    def _lookup_existing_hash_rows(self, file_ids: Sequence[int]) -> tuple[dict[int, dict[str, Any]], int]:
        if not self.db.table_exists("asset_hashes") or not file_ids:
            return {}, 0
        rows: dict[int, dict[str, Any]] = {}
        query_count = 0
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        for start in range(0, len(unique_ids), HASH_PERSISTENCE_BATCH_SIZE):
            batch = unique_ids[start : start + HASH_PERSISTENCE_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            for row in self.db.fetch_all(
                f"""
                SELECT hash_id, file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                FROM asset_hashes
                WHERE file_id IN ({placeholders})
                  AND hash_algorithm = 'sha256'
                ORDER BY file_id, hash_id
                """,
                batch,
            ):
                rows[int(row["file_id"])] = row
            query_count += 1
        return rows, query_count

    def _lookup_duplicate_content_matches(self, content_hashes: Sequence[str]) -> tuple[dict[str, list[int]], int]:
        if not self.db.table_exists("asset_hashes") or not content_hashes:
            return {}, 0
        result: dict[str, list[int]] = {}
        query_count = 0
        unique_hashes = list(dict.fromkeys(str(value).lower() for value in content_hashes if value))
        for start in range(0, len(unique_hashes), HASH_PERSISTENCE_BATCH_SIZE):
            batch = unique_hashes[start : start + HASH_PERSISTENCE_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = self.db.fetch_all(
                f"""
                SELECT LOWER(ah.content_hash) AS content_hash, ah.file_id AS file_id
                FROM asset_hashes ah
                JOIN files f ON f.file_id = ah.file_id
                WHERE ah.hash_algorithm = 'sha256'
                  AND ah.content_hash IN ({placeholders})
                  AND ah.status IN ('ok', 'ready', 'verified')
                ORDER BY ah.file_id
                """,
                batch,
            )
            query_count += 1
            for row in rows:
                result.setdefault(str(row["content_hash"]).lower(), []).append(int(row["file_id"]))
        return result, query_count

    def _sample_rows(self, rows: list[dict[str, Any]], sample_limit: int) -> list[dict[str, Any]]:
        sample: list[dict[str, Any]] = []
        for index, row in enumerate(rows, start=1):
            if len(sample) >= sample_limit:
                break
            sample.append(
                {
                    "row_index": index,
                    "file_id": row.get("file_id"),
                    "path": row.get("path"),
                    "display_path": row.get("display_path"),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "size_bytes": row.get("size_bytes"),
                    "mtime_ns": row.get("mtime_ns"),
                    "status": row.get("status"),
                    "reason": row.get("reason"),
                    "hash_algorithm": row.get("hash_algorithm"),
                    "content_hash": row.get("content_hash"),
                    "duplicate_file_ids": row.get("duplicate_file_ids", []),
                }
            )
        return sample

    def _is_acceptable_hash(self, algorithm: Any, content_hash: str, status: str) -> bool:
        return str(algorithm or "").lower() == "sha256" and self._is_valid_sha256(content_hash) and status in {"ok", "ready", "verified"}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_verified_read(verified: Any) -> str:
    digest = hashlib.sha256()
    verified.handle.seek(0)
    while True:
        chunk = verified.handle.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def infer_hash_persistence_report_format(path: str | Path, explicit_format: str | None = None) -> str:
    if explicit_format:
        return explicit_format.lower()
    suffix = Path(path).suffix.lower()
    if suffix in {".md", ".markdown"}:
        return "md"
    return "json"


def write_hash_persistence_report(result: dict[str, Any], path: str | Path, report_format: str) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    if report_format == "md":
        output.write_text(render_hash_persistence_markdown(result), encoding="utf-8")
        return
    output.write_text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, default=str), encoding="utf-8")


def render_hash_persistence_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Controlled Exact Hash Persistence",
        "",
        f"- status: `{result.get('status')}`",
        f"- operation_id: `{result.get('operation_id')}`",
        f"- requested_root_id: `{result.get('requested_root_id')}`",
        f"- resolved_root_name: `{result.get('resolved_root_name')}`",
        f"- relative_path: `{result.get('relative_path')}`",
        f"- dry_run: `{result.get('dry_run')}`",
        f"- apply_requested: `{result.get('apply_requested')}`",
        f"- confirmation_valid: `{result.get('confirmation_valid')}`",
        f"- read_only: `{result.get('read_only')}`",
        f"- database_written: `{result.get('database_written')}`",
        "",
        "## Counts",
        "",
    ]
    counts = [
        ("candidate_count", result.get("candidate_count")),
        ("hashed_count", result.get("hashed_count")),
        ("proposed_insert_count", result.get("proposed_insert_count")),
        ("inserted_count", result.get("inserted_count")),
        ("already_present_count", result.get("already_present_count")),
        ("conflict_count", result.get("conflict_count")),
        ("duplicate_content_match_count", result.get("duplicate_content_match_count")),
        ("missing_count", result.get("missing_count")),
        ("unreadable_count", result.get("unreadable_count")),
        ("unstable_count", result.get("unstable_count")),
        ("processing_capped", result.get("processing_capped")),
        ("discovery_complete", result.get("discovery_complete")),
        ("bytes_hashed", result.get("bytes_hashed")),
    ]
    lines.append("| metric | value |")
    lines.append("| --- | --- |")
    for key, value in counts:
        lines.append(f"| {key} | `{value}` |")
    if result.get("blocked_reasons"):
        lines.extend(["", "## Blocked Reasons", ""])
        for reason in result.get("blocked_reasons") or []:
            lines.append(f"- {reason}")
    if result.get("warnings"):
        lines.extend(["", "## Warnings", ""])
        for warning in result.get("warnings") or []:
            lines.append(f"- {warning}")
    sample_rows = result.get("sample_rows") or []
    if sample_rows:
        lines.extend(["", "## Sample Rows", "", "| file_id | status | relative_path | content_hash |", "| --- | --- | --- | --- |"])
        for row in sample_rows[:10]:
            lines.append(
                f"| `{row.get('file_id')}` | `{row.get('status')}` | `{row.get('relative_path')}` | `{row.get('content_hash')}` |"
            )
    return "\n".join(lines) + "\n"
