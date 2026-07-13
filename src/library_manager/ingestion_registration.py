from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import uuid
from pathlib import Path, PureWindowsPath
from time import perf_counter
from typing import Any

from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.controlled_writer import (
    FILE_INSERT_COLUMNS,
    FILE_REQUIRED_DEFAULTS,
    ControlledSQLiteWriter,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.image_io.formats import is_image_extension
from library_manager.ingestion_preflight import (
    ALLOWED_SOURCE_TYPES,
    DEFAULT_LARGE_SCAN_THRESHOLD,
    DEFAULT_MAX_FILES,
    DEFAULT_SAMPLE_LIMIT,
    HASH_LOOKUP_BATCH_SIZE,
    MAX_FILES,
    MAX_SAMPLE_LIMIT,
    MAX_DISCOVERY_COUNT,
    NAME_SIZE_LOOKUP_BATCH_SIZE,
    PATH_LOOKUP_BATCH_SIZE,
    IngestionPreflightRequest,
    IngestionPreflightService,
    _clamp_int,
    _coerce_bool,
    _is_acceptable_hash_status,
    _is_valid_hash_value,
    _normalized_nonnegative_int,
    _normalized_scope_fragment,
    _normalized_text,
)


REGISTRATION_CONFIRMATION_TOKEN = "REGISTER_NEW_OK"
REGISTRATION_SCHEMA_REQUIRED_COLUMNS = tuple(FILE_INSERT_COLUMNS)
REGISTRATION_SCHEMA_REQUIRED_DEFAULTS = dict(FILE_REQUIRED_DEFAULTS)


@dataclass(frozen=True)
class IngestionRegistrationRequest:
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
    apply: bool = False
    confirmation_token: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None

    def normalized(self) -> "IngestionRegistrationRequest":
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
        confirmation = _normalized_text(self.confirmation_token)
        return IngestionRegistrationRequest(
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
            apply=bool(self.apply),
            confirmation_token=confirmation,
            operation_id=_normalized_text(self.operation_id),
            requested_by=_normalized_text(self.requested_by),
            reason=_normalized_text(self.reason),
        )

    def to_preflight_request(self) -> IngestionPreflightRequest:
        normalized = self.normalized()
        return IngestionPreflightRequest(
            profile=normalized.profile,
            root_id=normalized.root_id,
            relative_path=normalized.relative_path,
            folder=normalized.folder,
            recursive=normalized.recursive,
            source_type=normalized.source_type,
            source_reference=normalized.source_reference,
            compute_hashes=normalized.compute_hashes,
            max_files=normalized.max_files,
            large_scan_threshold=normalized.large_scan_threshold,
            allow_large_scan=normalized.allow_large_scan,
            sample_limit=normalized.sample_limit,
        )


class ControlledFileRegistrationService:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig | None = None):
        self.db = db
        self.config = config or load_config()

    def register(self, request: IngestionRegistrationRequest) -> dict[str, Any]:
        started = perf_counter()
        normalized = request.normalized()
        apply_requested = bool(normalized.apply)
        operation_id = normalized.operation_id or "reg_" + uuid.uuid4().hex
        if apply_requested and not normalized.relative_path:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked",
                preview={
                    "status": "blocked",
                    "warnings": [],
                    "blocked_reasons": [
                        "Apply requires an explicit nonempty relative_path or folder scope.",
                    ],
                    "timing_ms": {},
                    "database_path_lookup_ms": 0.0,
                    "database_name_size_lookup_ms": 0.0,
                    "database_hash_lookup_ms": 0.0,
                    "missing_file_assessment_ms": 0.0,
                    "filesystem_discovery_ms": 0.0,
                    "scan_capped": False,
                    "discovered_count_is_lower_bound": False,
                    "would_exceed_threshold": None,
                    "missing_assessment_complete": False,
                    "discovered_count": 0,
                    "retained_count": 0,
                    "supported_count": 0,
                    "classification_counts": {},
                    "missing_rows": [],
                    "missing_count": None,
                    "hash_index_available": False,
                    "preferred_hash_algorithm": "sha256",
                    "sample_rows": [],
                    "threshold": normalized.large_scan_threshold,
                    "would_run": False,
                    "threshold_assessment_complete": False,
                    "hash_eligible_count": 0,
                    "hash_algorithm_lookup_queries": 0,
                    "path_lookup_queries": 0,
                    "name_size_lookup_queries": 0,
                    "hash_lookup_queries": 0,
                    "missing_file_queries": 0,
                    "total_preflight_queries": len(self.db.query_log),
                    "resolved_root_name": None,
                    "requested_root_id": normalized.root_id,
                },
                warnings=[],
                blocked_reasons=[
                    "Apply requires an explicit nonempty relative_path or folder scope.",
                ],
                apply_requested=True,
                confirmation_valid=False,
                proposed_rows=[],
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=0,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=False,
                discovery_complete=False,
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=None,
                root=None,
                root_defaults={"role": None, "phase": "unknown", "priority": 0},
                started=started,
                query_log_started=len(self.db.query_log),
                database_written_reason="apply requires a nonempty relative_path or folder scope",
                schema_guard={"schema_compatible": None, "missing_required_columns": [], "incompatible_columns": [], "file_id_generation_supported": None},
            )
        inspection = self._inspect_scope(normalized.to_preflight_request())
        preview = inspection["public_result"]
        retained_rows = inspection["retained_rows"]
        root = inspection["root"]
        resolved_root_name = inspection["resolved_root_name"]
        root_defaults = inspection["root_defaults"]
        schema_guard = self._schema_guard()
        confirmation_valid = normalized.confirmation_token == REGISTRATION_CONFIRMATION_TOKEN
        proposed_rows = [row for row in retained_rows if row.get("classification") == "new"]
        proposed_insert_count = len(proposed_rows)
        proposed_sample = self._sample_rows(proposed_rows, normalized.sample_limit)
        preflight_complete = self._preflight_complete(preview)
        warnings = list(preview.get("warnings") or [])
        blocked_reasons = list(preview.get("blocked_reasons") or [])

        if not apply_requested:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status=str(preview.get("status") or "ok"),
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=False,
                confirmation_valid=confirmation_valid,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="dry run preview only",
                schema_guard=schema_guard,
            )

        if not confirmation_valid:
            blocked_reasons.append(f"Confirmation token must be {REGISTRATION_CONFIRMATION_TOKEN!r}.")
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked",
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=False,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="confirmation token missing or invalid",
                schema_guard=schema_guard,
            )

        if not schema_guard["schema_compatible"]:
            blocked_reasons.append("Registration requires a schema-compatible files table before any writes can be applied.")
            if schema_guard.get("missing_required_columns"):
                blocked_reasons.append(
                    "Missing required columns: "
                    + ", ".join(str(item) for item in schema_guard.get("missing_required_columns") or [])
                )
            if schema_guard.get("incompatible_columns"):
                blocked_reasons.extend(
                    f"{item.get('column')}: {item.get('reason')}" for item in schema_guard.get("incompatible_columns") or []
                )
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked",
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=True,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="schema guard blocked registration writes",
                schema_guard=schema_guard,
            )

        if not preflight_complete:
            blocked_reasons.append("Registration requires a completed, uncapped preflight discovery.")
        if preview.get("status") == "blocked":
            blocked_reasons.extend(item for item in preview.get("blocked_reasons") or [])
        if preview.get("scan_capped"):
            blocked_reasons.append("Registration cannot apply when filesystem discovery or retention was capped.")
        if preview.get("discovered_count_is_lower_bound"):
            blocked_reasons.append("Registration cannot apply when discovery count is only a lower bound.")
        if preview.get("would_exceed_threshold") is not False:
            blocked_reasons.append("Registration cannot apply until the scope has been confirmed below the large-search threshold.")
        if not preview.get("missing_assessment_complete"):
            blocked_reasons.append("Registration cannot apply until missing-file assessment is complete.")
        if preview.get("conflict_count"):
            blocked_reasons.append("Registration cannot apply while path conflicts remain unresolved.")

        if blocked_reasons:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="blocked",
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=True,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="preflight did not satisfy apply requirements",
                schema_guard=schema_guard,
            )

        if proposed_insert_count == 0:
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status="ok",
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=True,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=[],
                inserted_file_ids=[],
                proposed_insert_count=0,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=True,
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="no new rows to register",
                schema_guard=schema_guard,
                applied_noop=True,
            )

        root_real = Path(root.path).resolve(strict=True)
        filesystem_validation = self._revalidate_filesystem_rows(proposed_rows, root_real=root_real)
        filesystem_skipped_changed_rows = filesystem_validation["skipped_changed_rows"]
        filesystem_skipped_missing_rows = filesystem_validation["skipped_missing_rows"]
        filesystem_conflict_rows = filesystem_validation["conflict_rows"]
        active_rows = filesystem_validation["verified_rows"]
        warnings.extend(filesystem_validation["warnings"])

        if not active_rows:
            status = "blocked" if filesystem_conflict_rows else "partially_available"
            if filesystem_conflict_rows:
                blocked_reasons.append("Filesystem revalidation failed for every proposed row before the write transaction could start.")
            elif filesystem_skipped_changed_rows or filesystem_skipped_missing_rows:
                warnings.append("All proposed rows were skipped after filesystem revalidation; no write transaction was started.")
            return self._result_payload(
                request=normalized,
                operation_id=operation_id,
                status=status,
                preview=preview,
                warnings=warnings,
                blocked_reasons=blocked_reasons,
                apply_requested=True,
                confirmation_valid=True,
                proposed_rows=proposed_sample,
                inserted_rows=[],
                skipped_rows=self._sample_rows(filesystem_skipped_changed_rows + filesystem_skipped_missing_rows + filesystem_conflict_rows, normalized.sample_limit),
                inserted_file_ids=[],
                proposed_insert_count=proposed_insert_count,
                inserted_count=0,
                skipped_existing_count=0,
                database_written=False,
                processing_capped=bool(preview.get("scan_capped")),
                discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
                transaction_ms=0.0,
                transaction_queries=0,
                transaction_lookup_queries=0,
                transaction_insert_queries=0,
                requested_root_id=normalized.root_id,
                resolved_root_name=resolved_root_name,
                root=root,
                root_defaults=root_defaults,
                started=started,
                query_log_started=inspection["query_log_started"],
                database_written_reason="filesystem revalidation removed every candidate",
                schema_guard=schema_guard,
                applied_noop=status != "blocked",
                filesystem_skipped_changed_count=len(filesystem_skipped_changed_rows),
                filesystem_skipped_missing_count=len(filesystem_skipped_missing_rows),
                filesystem_conflict_count=len(filesystem_conflict_rows),
                filesystem_skipped_changed_rows=filesystem_skipped_changed_rows,
                filesystem_skipped_missing_rows=filesystem_skipped_missing_rows,
                filesystem_conflict_rows=filesystem_conflict_rows,
            )

        writer = ControlledSQLiteWriter(self._registration_db_path())
        row_payloads = [
            self._shape_registration_row(row, root=root, root_defaults=root_defaults, resolved_root_name=resolved_root_name)
            for row in active_rows
        ]
        write_result = writer.apply_new_files(resolved_root_name, row_payloads)
        processing_gap_rows = self._processing_gap_rows(write_result.inserted_file_ids)
        inserted_row_samples = self._sample_inserted_rows(write_result.inserted_rows, write_result.inserted_file_ids, normalized.sample_limit)
        skipped_row_samples = self._sample_skipped_rows(write_result.skipped_existing_rows, normalized.sample_limit)
        registration_conflict_rows = write_result.conflict_rows
        if registration_conflict_rows:
            warnings.append(
                f"{len(registration_conflict_rows)} proposed rows conflicted with existing canonical file identity evidence and the transaction was rolled back."
            )
        if write_result.skipped_existing_count:
            warnings.append("One or more proposed rows already existed when the transaction was rechecked, so they were skipped.")
        status = "blocked" if registration_conflict_rows and not write_result.inserted_count else ("partially_available" if (write_result.skipped_existing_count or filesystem_skipped_changed_rows or filesystem_skipped_missing_rows) else "ok")
        return self._result_payload(
            request=normalized,
            operation_id=operation_id,
            status=status,
            preview=preview,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            apply_requested=True,
            confirmation_valid=True,
            proposed_rows=proposed_sample,
            inserted_rows=inserted_row_samples,
            skipped_rows=skipped_row_samples,
            inserted_file_ids=write_result.inserted_file_ids,
            proposed_insert_count=proposed_insert_count,
            inserted_count=write_result.inserted_count,
            skipped_existing_count=write_result.skipped_existing_count,
            database_written=bool(write_result.inserted_count),
            processing_capped=bool(preview.get("scan_capped")),
            discovery_complete=not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")),
            transaction_ms=write_result.transaction_ms,
            transaction_queries=write_result.lookup_queries + write_result.insert_queries,
            transaction_lookup_queries=write_result.lookup_queries,
            transaction_insert_queries=write_result.insert_queries,
            requested_root_id=normalized.root_id,
            resolved_root_name=resolved_root_name,
            root=root,
            root_defaults=root_defaults,
            started=started,
            query_log_started=inspection["query_log_started"],
            database_written_reason="registered new rows" if write_result.inserted_count else "no new rows inserted",
            applied_noop=bool(apply_requested and not write_result.inserted_count and not registration_conflict_rows),
            write_transaction_executed=True,
            schema_guard=schema_guard,
            filesystem_skipped_changed_count=len(filesystem_skipped_changed_rows),
            filesystem_skipped_missing_count=len(filesystem_skipped_missing_rows),
            filesystem_conflict_count=len(filesystem_conflict_rows),
            filesystem_skipped_changed_rows=filesystem_skipped_changed_rows,
            filesystem_skipped_missing_rows=filesystem_skipped_missing_rows,
            filesystem_conflict_rows=filesystem_conflict_rows,
            registration_conflict_count=len(registration_conflict_rows),
            registration_conflict_rows=registration_conflict_rows,
            processing_gap_rows=processing_gap_rows,
        )

    def _inspect_scope(self, request: IngestionPreflightRequest) -> dict[str, Any]:
        started = perf_counter()
        query_log_started = len(self.db.query_log)
        preflight_service = IngestionPreflightService(self.db, config=self.config)
        normalized = request.normalized()
        warnings: list[str] = []
        blocked_reasons: list[str] = []

        root = preflight_service._resolve_root(normalized.root_id)
        if root is None:
            public_result = preflight_service._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                reason=f"Root {normalized.root_id!r} is not configured.",
                query_log_started=query_log_started,
            )
            return {
                "public_result": public_result,
                "retained_rows": [],
                "root": None,
                "resolved_root_name": None,
                "root_defaults": self._default_root_file_state(None, None),
                "query_log_started": query_log_started,
            }

        root_path = Path(root.path)
        if not root_path.exists():
            public_result = preflight_service._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Configured root path does not exist: {root_path}",
                query_log_started=query_log_started,
            )
            return {
                "public_result": public_result,
                "retained_rows": [],
                "root": root,
                "resolved_root_name": root.root_name,
                "root_defaults": self._default_root_file_state(root, root.root_name),
                "query_log_started": query_log_started,
            }

        try:
            root_real = root_path.resolve(strict=True)
            scoped_root = preflight_service._resolve_scoped_root(root_real, normalized.relative_path)
        except ValueError as exc:
            public_result = preflight_service._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=str(exc),
                query_log_started=query_log_started,
            )
            return {
                "public_result": public_result,
                "retained_rows": [],
                "root": root,
                "resolved_root_name": root.root_name,
                "root_defaults": self._default_root_file_state(root, root.root_name),
                "query_log_started": query_log_started,
            }
        except OSError as exc:
            public_result = preflight_service._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Unable to resolve scoped root: {exc}",
                query_log_started=query_log_started,
            )
            return {
                "public_result": public_result,
                "retained_rows": [],
                "root": root,
                "resolved_root_name": root.root_name,
                "root_defaults": self._default_root_file_state(root, root.root_name),
                "query_log_started": query_log_started,
            }

        if not scoped_root.exists():
            public_result = preflight_service._blocked(
                normalized,
                warnings,
                blocked_reasons,
                started,
                root=root,
                reason=f"Requested scope does not exist: {scoped_root}",
                query_log_started=query_log_started,
            )
            return {
                "public_result": public_result,
                "retained_rows": [],
                "root": root,
                "resolved_root_name": root.root_name,
                "root_defaults": self._default_root_file_state(root, root.root_name),
                "query_log_started": query_log_started,
            }

        resolved_root_name = preflight_service._resolve_database_root_name(root)
        threshold = normalized.large_scan_threshold
        retained_rows: list[dict[str, Any]] = []
        discovered_count = 0
        scan_started = perf_counter()
        processing_capped = False
        discovery_capped = False
        for discovered in preflight_service._iter_discovered_files(scoped_root, normalized.recursive):
            discovered_count += 1
            if discovered_count > MAX_DISCOVERY_COUNT:
                discovery_capped = True
                warnings.append(f"Discovery hard cap reached at {MAX_DISCOVERY_COUNT} entries; counts may be incomplete.")
                break
            if not normalized.allow_large_scan and discovered_count > threshold:
                blocked_reasons.extend(
                    [
                        f"Discovered candidate count {discovered_count} exceeds large_scan_threshold={threshold}.",
                        "Use a smaller root/path/folder scope or pass --allow-large-scan.",
                    ]
                )
                scan_ms = round((perf_counter() - scan_started) * 1000.0, 3)
                public_result = preflight_service._result_payload(
                    normalized,
                    root=root,
                    warnings=warnings,
                    blocked_reasons=blocked_reasons,
                    status="blocked",
                    discovered_count=discovered_count,
                    retained_count=len(retained_rows),
                    hash_eligible_count=0,
                    supported_count=sum(1 for row in retained_rows if row["supported"]),
                    classification_counts=preflight_service._classification_counts(retained_rows),
                    missing_rows=[],
                    missing_count=None,
                    missing_assessment_complete=False,
                    sample_rows=preflight_service._sample_rows(retained_rows, normalized.sample_limit),
                    threshold=threshold,
                    would_exceed_threshold=True,
                    would_run=False,
                    threshold_assessment_complete=True,
                    discovered_count_is_lower_bound=True,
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
                )
                return {
                    "public_result": public_result,
                    "retained_rows": retained_rows,
                    "root": root,
                    "resolved_root_name": resolved_root_name,
                    "root_defaults": self._default_root_file_state(root, resolved_root_name),
                    "query_log_started": query_log_started,
                }
            if discovered_count > normalized.max_files:
                processing_capped = True
                continue
            info = preflight_service._build_discovered_row(discovered, normalized, root_real)
            info["scan_index"] = len(retained_rows)
            retained_rows.append(info)
        scan_ms = round((perf_counter() - scan_started) * 1000.0, 3)

        retained_count = len(retained_rows)
        discovery_complete = not discovery_capped
        threshold_assessment_complete = bool(discovery_complete or discovered_count > threshold)
        would_exceed_threshold: bool | None = discovered_count > threshold if threshold_assessment_complete else None
        files_table_available = self.db.table_exists("files")
        hash_index_available = self.db.table_exists("asset_hashes")
        hash_metadata_ms = 0.0
        hash_metadata_queries = 0
        preferred_hash_algorithm = "sha256"
        if hash_index_available:
            hash_metadata_started = perf_counter()
            preferred_hash_algorithm = preflight_service._preferred_hash_algorithm(resolved_root_name)
            hash_metadata_ms = round((perf_counter() - hash_metadata_started) * 1000.0, 3)
            hash_metadata_queries = 1
        if normalized.compute_hashes and not hash_index_available:
            warnings.append("asset_hashes table is unavailable; exact duplicate and replacement comparisons are limited.")

        path_lookup_candidates = [row for row in retained_rows if row.get("classification") is None]
        path_lookup_started = perf_counter()
        path_matches: dict[int, list[dict[str, Any]]] = {}
        path_lookup_queries = 0
        if path_lookup_candidates and files_table_available:
            path_matches, path_lookup_queries = preflight_service._lookup_existing_rows_batch(resolved_root_name, path_lookup_candidates)
        path_lookup_ms = round((perf_counter() - path_lookup_started) * 1000.0, 3)
        unresolved_rows: list[dict[str, Any]] = []
        for row in path_lookup_candidates:
            matches = path_matches.get(int(row["scan_index"]), [])
            if len(matches) > 1:
                row["classification"] = "path_conflict"
                row["reason"] = "More than one existing file row shares this root-relative path."
                continue
            if matches:
                preflight_service._apply_existing_row_match(row, matches[0])
                continue
            unresolved_rows.append(row)

        name_size_lookup_started = perf_counter()
        name_size_matches: dict[int, list[dict[str, Any]]] = {}
        name_size_lookup_queries = 0
        if unresolved_rows and files_table_available:
            name_size_matches, name_size_lookup_queries = preflight_service._lookup_existing_name_size_matches_batch(
                resolved_root_name,
                unresolved_rows,
            )
        name_size_lookup_ms = round((perf_counter() - name_size_lookup_started) * 1000.0, 3)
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
        file_hashing_started = perf_counter()
        hash_lookup_ms = 0.0
        hash_lookup_queries = 0
        if normalized.compute_hashes and hash_candidates:
            preflight_service._hash_candidate_rows(hash_candidates, preferred_hash_algorithm)
            hash_lookup_started = perf_counter()
            hash_matches, hash_lookup_queries = preflight_service._lookup_hash_matches_batch(
                resolved_root_name,
                preferred_hash_algorithm,
                [row["content_hash"] for row in hash_candidates if row.get("content_hash")],
            )
            hash_lookup_ms = round((perf_counter() - hash_lookup_started) * 1000.0, 3)
            for row in hash_candidates:
                preflight_service._finalize_hash_row(row, hash_matches.get(str(row.get("content_hash") or "").lower(), []))
        file_hashing_ms = round((perf_counter() - file_hashing_started) * 1000.0, 3) if normalized.compute_hashes else 0.0

        classification_counts = preflight_service._classification_counts(retained_rows)
        supported_count = sum(1 for row in retained_rows if row["supported"])
        missing_assessment_complete = discovery_complete and not processing_capped and files_table_available
        missing_rows: list[dict[str, Any]] = []
        missing_count: int | None = None
        missing_file_queries = 0
        missing_assessment_ms = 0.0
        if missing_assessment_complete and files_table_available:
            missing_assessment_started = perf_counter()
            missing_rows = preflight_service._missing_rows(
                resolved_root_name,
                normalized.relative_path,
                normalized.recursive,
                retained_rows,
            )
            missing_assessment_ms = round((perf_counter() - missing_assessment_started) * 1000.0, 3)
            missing_count = len(missing_rows)
            missing_file_queries = 1
        status = "ok"
        if processing_capped or discovery_capped or (normalized.compute_hashes and not hash_index_available):
            status = "partially_available"
        if processing_capped:
            warnings.append(
                f"max_files processing cap reached at {normalized.max_files}; only the retained subset was classified and eligible for hashing."
            )
            warnings.append("Missing files were not assessed because discovery retained only a bounded subset of the scope.")
        if discovery_capped:
            warnings.append(
                f"Discovery hard cap reached at {MAX_DISCOVERY_COUNT}; counts may be incomplete for the full scope."
            )
            warnings.append("Missing files were not assessed because filesystem discovery ended before the scope was complete.")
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

        public_result = preflight_service._result_payload(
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
            sample_rows=preflight_service._sample_rows(retained_rows, normalized.sample_limit),
            threshold=threshold,
            would_exceed_threshold=would_exceed_threshold,
            would_run=not would_exceed_threshold or normalized.allow_large_scan,
            threshold_assessment_complete=threshold_assessment_complete,
            discovered_count_is_lower_bound=not discovery_complete,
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
        return {
            "public_result": public_result,
            "retained_rows": retained_rows,
            "root": root,
            "resolved_root_name": resolved_root_name,
            "root_defaults": self._default_root_file_state(root, resolved_root_name),
            "query_log_started": query_log_started,
        }

    def _preflight_complete(self, preview: dict[str, Any]) -> bool:
        return not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")) and preview.get("would_exceed_threshold") is False and bool(preview.get("missing_assessment_complete"))

    def _registration_db_path(self) -> Path:
        return self.db.db_path

    def _schema_guard(self) -> dict[str, Any]:
        if not self.db.table_exists("files"):
            return {
                "schema_compatible": False,
                "missing_required_columns": list(REGISTRATION_SCHEMA_REQUIRED_COLUMNS),
                "incompatible_columns": [{"column": "files", "reason": "files table is missing"}],
                "file_id_generation_supported": False,
            }
        table_row = self.db.fetch_one("SELECT sql FROM sqlite_schema WHERE type='table' AND name='files'")
        columns = self.db.fetch_all("PRAGMA table_info(files)")
        column_map = {str(row.get("name")): row for row in columns}
        missing_required_columns = [name for name in REGISTRATION_SCHEMA_REQUIRED_COLUMNS if name not in column_map]
        incompatible_columns: list[dict[str, Any]] = []
        for column, expected_default in REGISTRATION_SCHEMA_REQUIRED_DEFAULTS.items():
            row = column_map.get(column)
            actual_default = None if row is None else row.get("dflt_value")
            if row is None:
                continue
            if str(actual_default) not in {"0", "1"}:
                incompatible_columns.append(
                    {
                        "column": column,
                        "expected_default": expected_default,
                        "actual_default": actual_default,
                        "reason": "required default is not a supported boolean-style value",
                    }
                )
        file_id_row = column_map.get("file_id")
        file_id_generation_supported = bool(
            file_id_row
            and str(file_id_row.get("type") or "").upper() == "INTEGER"
            and int(file_id_row.get("pk") or 0) == 1
            and "WITHOUT ROWID" not in str(table_row.get("sql") or "").upper()
        )
        if not file_id_generation_supported:
            incompatible_columns.append(
                {
                    "column": "file_id",
                    "reason": "file_id must remain an INTEGER PRIMARY KEY rowid column with implicit generation support",
                }
            )
        schema_compatible = not missing_required_columns and not incompatible_columns
        return {
            "schema_compatible": schema_compatible,
            "missing_required_columns": missing_required_columns,
            "incompatible_columns": incompatible_columns,
            "file_id_generation_supported": file_id_generation_supported,
        }

    def _revalidate_filesystem_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        root_real: Path,
    ) -> dict[str, Any]:
        verified_rows: list[dict[str, Any]] = []
        skipped_changed_rows: list[dict[str, Any]] = []
        skipped_missing_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        warnings: list[str] = []
        for row in rows:
            candidate_path = Path(str(row.get("path") or ""))
            relative_path = str(row.get("relative_path") or "")
            expected_size = row.get("size_bytes")
            expected_mtime = row.get("mtime_ns")
            sample = {
                "path": str(candidate_path),
                "display_path": display_path(row.get("root_name"), relative_path, str(candidate_path)),
                "relative_path": relative_path,
                "filename": row.get("filename"),
                "size_bytes": expected_size,
                "mtime_ns": expected_mtime,
            }
            try:
                if not candidate_path.exists():
                    sample["reason"] = "File disappeared before registration."
                    skipped_missing_rows.append(sample)
                    continue
                if self._is_reparse_escape(candidate_path):
                    sample["reason"] = "File became a symlink or reparse point."
                    conflict_rows.append(sample)
                    continue
                resolved = candidate_path.resolve(strict=True)
                if not self._path_within_root(resolved, root_real):
                    sample["reason"] = "Resolved path escapes the approved root."
                    conflict_rows.append(sample)
                    continue
                if not candidate_path.is_file():
                    sample["reason"] = "Path is no longer a regular file."
                    skipped_changed_rows.append(sample)
                    continue
                current_stat = candidate_path.stat()
                if current_stat.st_size != expected_size or current_stat.st_mtime_ns != expected_mtime:
                    sample["current_size_bytes"] = current_stat.st_size
                    sample["current_mtime_ns"] = current_stat.st_mtime_ns
                    sample["reason"] = "File size or modification time changed after inspection."
                    skipped_changed_rows.append(sample)
                    continue
                if not is_image_extension(str(row.get("extension") or candidate_path.suffix)):
                    sample["reason"] = "File extension is no longer supported."
                    skipped_changed_rows.append(sample)
                    continue
                verified_rows.append(row)
            except FileNotFoundError:
                sample["reason"] = "File disappeared before registration."
                skipped_missing_rows.append(sample)
            except OSError as exc:
                sample["reason"] = f"Filesystem revalidation failed: {exc}"
                conflict_rows.append(sample)
        if skipped_changed_rows:
            warnings.append(f"{len(skipped_changed_rows)} proposed files changed after preflight and were skipped.")
        if skipped_missing_rows:
            warnings.append(f"{len(skipped_missing_rows)} proposed files disappeared after preflight and were skipped.")
        if conflict_rows:
            warnings.append(f"{len(conflict_rows)} proposed files failed filesystem containment or reparse checks.")
        return {
            "verified_rows": verified_rows,
            "skipped_changed_rows": skipped_changed_rows,
            "skipped_missing_rows": skipped_missing_rows,
            "conflict_rows": conflict_rows,
            "warnings": warnings,
        }

    def _processing_gap_rows(self, file_ids: list[int]) -> list[dict[str, Any]]:
        if not file_ids:
            return []
        if not self.db.view_exists("v_search_processing_gaps") or not self.db.table_exists("files"):
            return []
        view_columns = {str(row.get("name")) for row in self.db.fetch_all("PRAGMA table_info(v_search_processing_gaps)")}
        gap_selects = []
        for column in [
            "search_processing_status",
            "has_face_embedding",
            "has_siglip_embedding",
            "has_dino_embedding",
            "has_identity_link",
            "identity_link_count",
        ]:
            if column in view_columns:
                gap_selects.append(f"gap.{column} AS {column}")
            else:
                gap_selects.append(f"NULL AS {column}")
        rows: list[dict[str, Any]] = []
        for start in range(0, len(file_ids), 200):
            batch = file_ids[start : start + 200]
            placeholders = ",".join("?" for _ in batch)
            rows.extend(
                self.db.fetch_all(
                    f"""
                    SELECT
                        f.file_id,
                        f.root_name,
                        f.relative_path,
                        f.needs_metadata,
                        f.needs_face_embedding,
                        f.needs_image_embedding,
                        f.needs_tag_normalization,
                        f.face_status,
                        {", ".join(gap_selects)}
                    FROM files AS f
                    LEFT JOIN v_search_processing_gaps AS gap ON gap.file_id = f.file_id
                    WHERE f.file_id IN ({placeholders})
                    ORDER BY f.file_id
                    """,
                    batch,
                )
            )
        return rows

    def _path_within_root(self, candidate: Path, root_real: Path) -> bool:
        try:
            candidate.relative_to(root_real)
            return True
        except ValueError:
            return False

    def _is_reparse_escape(self, path: Path) -> bool:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction):
            try:
                return bool(is_junction())
            except OSError:
                return True
        return False

    def _default_root_file_state(self, root: LibraryRootConfig | None, root_name: str | None) -> dict[str, Any]:
        if root_name is None:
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

    def _shape_registration_row(
        self,
        row: dict[str, Any],
        *,
        root: LibraryRootConfig,
        root_defaults: dict[str, Any],
        resolved_root_name: str,
    ) -> dict[str, Any]:
        relative_path = str(row.get("relative_path") or "")
        relative_windows = PureWindowsPath(relative_path.replace("/", "\\"))
        parent_folder = str(relative_windows.parent)
        if parent_folder in {".", ""}:
            parent_folder = resolved_root_name
        top_folder = str(relative_windows.parts[0]) if len(relative_windows.parts) > 1 else "_root"
        absolute_path = str(Path(root.path) / Path(relative_windows.as_posix()))
        now = _utc_now()
        return {
            "path": absolute_path,
            "root_name": resolved_root_name,
            "role": root_defaults.get("role") or root.role,
            "priority": root_defaults.get("priority") if root_defaults.get("priority") is not None else root.order,
            "phase": root_defaults.get("phase") or "unknown",
            "relative_path": str(relative_windows),
            "parent_folder": parent_folder,
            "top_folder": top_folder,
            "filename": row.get("filename"),
            "stem": Path(str(row.get("filename") or "")).stem,
            "extension": str(row.get("extension") or Path(str(row.get("filename") or "")).suffix.lower()),
            "size_bytes": row.get("size_bytes"),
            "mtime_ns": row.get("mtime_ns"),
            "width": None,
            "height": None,
            "image_pixels": None,
            "ig_timestamp_ms": None,
            "first_seen": now,
            "last_seen": now,
            "last_changed": now,
            "missing": 0,
            "needs_metadata": 1,
            "needs_face_embedding": 0,
            "needs_image_embedding": 0,
            "needs_tag_normalization": 1,
            "read_error": None,
            "face_status": None,
            "face_count": None,
            "primary_face_score": None,
            "primary_face_area_ratio": None,
            "primary_face_center_score": None,
            "extra_face_count": None,
            "face_processed_at": None,
        }

    def _sample_rows(self, rows: list[dict[str, Any]], sample_limit: int) -> list[dict[str, Any]]:
        sample: list[dict[str, Any]] = []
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

    def _sample_inserted_rows(self, rows: list[dict[str, Any]], inserted_file_ids: list[int], sample_limit: int) -> list[dict[str, Any]]:
        sample: list[dict[str, Any]] = []
        for file_id, row in zip(inserted_file_ids, rows, strict=False):
            if len(sample) >= sample_limit:
                break
            sample.append({"file_id": file_id, "path": row.get("path"), "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("path")), "relative_path": row.get("relative_path"), "filename": row.get("filename"), "size_bytes": row.get("size_bytes")})
        return sample

    def _sample_skipped_rows(self, skipped_rows: list[dict[str, Any]], sample_limit: int) -> list[dict[str, Any]]:
        sample: list[dict[str, Any]] = []
        for row in skipped_rows[:sample_limit]:
            sample.append(
                {
                    "file_id": row.get("file_id"),
                    "path": row.get("path"),
                    "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("path")),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "size_bytes": row.get("size_bytes"),
                }
            )
        return sample

    def _result_payload(
        self,
        *,
        request: IngestionRegistrationRequest,
        operation_id: str,
        status: str,
        preview: dict[str, Any],
        warnings: list[str],
        blocked_reasons: list[str],
        apply_requested: bool,
        confirmation_valid: bool,
        proposed_rows: list[dict[str, Any]],
        inserted_rows: list[dict[str, Any]],
        skipped_rows: list[dict[str, Any]],
        inserted_file_ids: list[int],
        proposed_insert_count: int,
        inserted_count: int,
        skipped_existing_count: int,
        database_written: bool,
        processing_capped: bool,
        discovery_complete: bool,
        transaction_ms: float,
        transaction_queries: int,
        transaction_lookup_queries: int,
        transaction_insert_queries: int,
        requested_root_id: str,
        resolved_root_name: str,
        root: LibraryRootConfig | None,
        root_defaults: dict[str, Any],
        started: float,
        query_log_started: int,
        database_written_reason: str,
        applied_noop: bool = False,
        write_transaction_executed: bool = False,
        schema_guard: dict[str, Any] | None = None,
        filesystem_skipped_changed_count: int = 0,
        filesystem_skipped_missing_count: int = 0,
        filesystem_conflict_count: int = 0,
        filesystem_skipped_changed_rows: list[dict[str, Any]] | None = None,
        filesystem_skipped_missing_rows: list[dict[str, Any]] | None = None,
        filesystem_conflict_rows: list[dict[str, Any]] | None = None,
        registration_conflict_count: int = 0,
        registration_conflict_rows: list[dict[str, Any]] | None = None,
        processing_gap_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        result = dict(preview)
        result.update(
            {
                "search_id": "ingestion_registration",
                "status": status,
                "registration_batch_id": operation_id,
                "request_id": operation_id,
                "operation_id": operation_id,
                "apply_requested": apply_requested,
                "dry_run": not database_written,
                "confirmation_valid": confirmation_valid,
                "read_only": not database_written,
                "database_written": database_written,
                "source_files_written": False,
                "requested_root_id": requested_root_id,
                "root_id": root.root_id if root else requested_root_id,
                "root_name": resolved_root_name,
                "configured_root_name": root.root_name if root else resolved_root_name,
                "resolved_root_name": resolved_root_name,
                "root_path": str(root.path) if root else None,
                "requested_by": request.requested_by,
                "reason": request.reason,
                "source_type": request.source_type,
                "source_reference": request.source_reference,
                "proposed_insert_count": proposed_insert_count,
                "inserted_count": inserted_count,
                "skipped_existing_count": skipped_existing_count,
                "inserted_file_ids": inserted_file_ids,
                "proposed_rows": proposed_rows,
                "inserted_rows": inserted_rows,
                "skipped_rows": skipped_rows,
                "processing_capped": processing_capped,
                "discovery_complete": discovery_complete,
                "applied_noop": applied_noop,
                "write_transaction_executed": write_transaction_executed,
                "read_only": not write_transaction_executed,
                "dry_run": not apply_requested,
                "transaction_ms": transaction_ms,
                "timing_ms": {
                    "total": round((perf_counter() - started) * 1000.0, 3),
                    "discovery": preview.get("timing_ms", {}).get("filesystem_discovery", 0.0),
                    "database_lookup": round(
                        float(preview.get("timing_ms", {}).get("database_path_lookup", 0.0))
                        + float(preview.get("timing_ms", {}).get("database_name_size_lookup", 0.0))
                        + float(preview.get("timing_ms", {}).get("database_hash_lookup", 0.0))
                        + float(preview.get("timing_ms", {}).get("missing_file_assessment", 0.0)),
                        3,
                    ),
                    "transaction": transaction_ms,
                },
                "query_counts": {
                    "preflight_path_lookup": preview.get("database_path_lookup_queries", 0),
                    "preflight_name_size_lookup": preview.get("database_name_size_lookup_queries", 0),
                    "preflight_hash_lookup": preview.get("database_hash_lookup_queries", 0),
                    "preflight_missing_file": preview.get("missing_file_queries", 0),
                    "preflight_total": preview.get("total_preflight_queries", 0),
                    "transaction_lookup": transaction_lookup_queries,
                    "transaction_insert": transaction_insert_queries,
                    "transaction_total": transaction_queries,
                    "total": int(preview.get("total_preflight_queries", 0)) + transaction_queries,
                },
                "warnings": warnings,
                "blocked_reasons": blocked_reasons,
                "database_written_reason": database_written_reason,
                "audit_record_id": None,
                "audit_status": "unavailable",
                "schema_compatible": None if schema_guard is None else schema_guard.get("schema_compatible"),
                "missing_required_columns": [] if schema_guard is None else schema_guard.get("missing_required_columns", []),
                "incompatible_columns": [] if schema_guard is None else schema_guard.get("incompatible_columns", []),
                "file_id_generation_supported": None if schema_guard is None else schema_guard.get("file_id_generation_supported"),
                "filesystem_skipped_changed_count": filesystem_skipped_changed_count,
                "filesystem_skipped_missing_count": filesystem_skipped_missing_count,
                "filesystem_conflict_count": filesystem_conflict_count,
                "skipped_changed_count": filesystem_skipped_changed_count,
                "skipped_missing_count": filesystem_skipped_missing_count,
                "skipped_conflict_count": filesystem_conflict_count,
                "filesystem_skipped_changed_rows": filesystem_skipped_changed_rows or [],
                "filesystem_skipped_missing_rows": filesystem_skipped_missing_rows or [],
                "filesystem_conflict_rows": filesystem_conflict_rows or [],
                "registration_conflict_count": registration_conflict_count,
                "registration_conflict_rows": registration_conflict_rows or [],
                "processing_gap_rows": processing_gap_rows or [],
                "processing_gap_note": (
                    "New registrations remain visible through the existing processing-gap view, which is derived from current file flags and artifact presence rather than a separate registration queue."
                ),
                "preview": preview,
            }
        )
        return result


def write_registration_report(result: dict[str, Any], output_path: str | Path, output_format: str) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = output_format.lower()
    if normalized == "json":
        path.write_text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, default=str) + "\n", encoding="utf-8")
    elif normalized == "md":
        path.write_text(render_markdown(result), encoding="utf-8")
    else:
        raise ValueError(f"Unsupported ingestion registration format: {output_format}")
    return path


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Controlled File Registration",
        "",
        f"- status: `{result.get('status')}`",
        f"- registration_batch_id: `{result.get('registration_batch_id')}`",
        f"- apply_requested: `{result.get('apply_requested')}`",
        f"- dry_run: `{result.get('dry_run')}`",
        f"- applied_noop: `{result.get('applied_noop')}`",
        f"- write_transaction_executed: `{result.get('write_transaction_executed')}`",
        f"- confirmation_valid: `{result.get('confirmation_valid')}`",
        f"- database_written: `{result.get('database_written')}`",
        f"- requested_root_id: `{result.get('requested_root_id')}`",
        f"- root_id: `{result.get('root_id')}`",
        f"- resolved_root_name: `{result.get('resolved_root_name')}`",
        f"- normalized_relative_scope: `{result.get('normalized_relative_scope')}`",
        f"- requested_by: `{result.get('requested_by')}`",
        f"- reason: `{result.get('reason')}`",
        f"- source_type: `{result.get('source_type')}`",
        f"- source_reference: `{result.get('source_reference')}`",
        f"- schema_compatible: `{result.get('schema_compatible')}`",
        f"- file_id_generation_supported: `{result.get('file_id_generation_supported')}`",
        f"- discovered_count: `{result.get('discovered_count')}`",
        f"- proposed_insert_count: `{result.get('proposed_insert_count')}`",
        f"- inserted_count: `{result.get('inserted_count')}`",
        f"- skipped_existing_count: `{result.get('skipped_existing_count')}`",
        f"- conflict_count: `{result.get('conflict_count')}`",
        f"- skipped_changed_count: `{result.get('skipped_changed_count')}`",
        f"- skipped_missing_count: `{result.get('skipped_missing_count')}`",
        f"- registration_conflict_count: `{result.get('registration_conflict_count')}`",
        f"- unsupported_count: `{result.get('unsupported_count')}`",
        f"- unreadable_count: `{result.get('unreadable_count')}`",
        "",
        "## Warnings",
        "",
    ]
    warnings = result.get("warnings") or []
    lines.extend(f"- {item}" for item in warnings) if warnings else lines.append("- none")
    lines.extend(["", "## Blocked Reasons", ""])
    blocked = result.get("blocked_reasons") or []
    lines.extend(f"- {item}" for item in blocked) if blocked else lines.append("- none")
    lines.extend(["", "## Proposed Rows", ""])
    for row in result.get("proposed_rows", [])[:5]:
        lines.append(f"- `{row.get('relative_path')}`: {row.get('classification')} ({row.get('reason')})")
    lines.extend(["", "## Inserted Rows", ""])
    for row in result.get("inserted_rows", [])[:5]:
        lines.append(f"- `{row.get('relative_path')}` -> `file_id={row.get('file_id')}`")
    lines.extend(["", "## Skipped Rows", ""])
    for row in result.get("skipped_rows", [])[:5]:
        lines.append(f"- `{row.get('relative_path')}` -> `file_id={row.get('file_id')}`")
    lines.extend(["", "## Processing Gaps", ""])
    gap_rows = result.get("processing_gap_rows") or []
    if gap_rows:
        for row in gap_rows[:5]:
            lines.append(
                f"- `{row.get('file_id')}`: {row.get('search_processing_status')} "
                f"(metadata={row.get('needs_metadata')}, face={row.get('needs_face_embedding')}, image={row.get('needs_image_embedding')}, tag_norm={row.get('needs_tag_normalization')})"
            )
    else:
        lines.append("- none")
    lines.extend(["", "## Timing", ""])
    timing = result.get("timing_ms") or {}
    for key in ["total", "discovery", "database_lookup", "transaction"]:
        if key in timing:
            lines.append(f"- {key}: `{timing.get(key)}`")
    lines.extend(["", "## Query Counts", ""])
    query_counts = result.get("query_counts") or {}
    for key in sorted(query_counts):
        lines.append(f"- {key}: `{query_counts.get(key)}`")
    lines.extend(["", "## Schema Guard", ""])
    lines.append(f"- schema_compatible: `{result.get('schema_compatible')}`")
    lines.append(f"- file_id_generation_supported: `{result.get('file_id_generation_supported')}`")
    lines.append(f"- missing_required_columns: `{', '.join(result.get('missing_required_columns') or []) or 'none'}`")
    incompatible = result.get("incompatible_columns") or []
    if incompatible:
        for item in incompatible:
            lines.append(f"- {item.get('column')}: {item.get('reason')}")
    else:
        lines.append("- incompatible_columns: none")
    return "\n".join(lines) + "\n"


def infer_registration_report_format(output_path: str | Path, requested_format: str | None) -> str:
    if requested_format:
        return requested_format.lower()
    suffix = Path(output_path).suffix.lower().lstrip(".")
    return suffix if suffix in {"json", "md"} else "json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
