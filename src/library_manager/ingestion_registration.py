from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import stat
import tempfile
import unicodedata
import uuid
from pathlib import Path, PureWindowsPath
from time import monotonic, perf_counter
from typing import Any, Callable, Iterable

from library_manager.asset_identity import (
    AssetIdentityCallerLocalTriggerError,
    AssetIdentityMigrationRequiredError,
    plan_asset_identity_backfill,
    read_asset_identities,
)
from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.controlled_writer import (
    DatabaseIdentityChangedError,
    FILE_INSERT_COLUMNS,
    FILE_REQUIRED_DEFAULTS,
    REGISTRATION_APPLY_DEADLINE_SECONDS,
    REGISTRATION_MAX_APPLY_BYTES,
    REGISTRATION_MAX_APPLY_CANDIDATES,
    RegistrationDeadlineExceededError,
    RegistrationGuardedRecoveryActiveError,
    ControlledSQLiteWriter,
    capture_registration_database_identity,
)
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
from library_manager.source_registration import SourceHistoryConflict, plan_registration
from library_manager.db.repositories import display_path
from library_manager.image_io.formats import is_image_extension, known_image_signature_extensions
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
    IngestionPreflightDeadlineExceededError,
    IngestionPreflightRequest,
    IngestionPreflightService,
    _clamp_int,
    _coerce_bool,
    _is_acceptable_hash_status,
    _is_valid_hash_value,
    _normalized_nonnegative_int,
    _normalized_text,
)
from library_manager.path_identity import (
    PathIdentityError,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    filesystem_absolute_path_key,
    join_root_relative_exact,
    path_is_equal_or_beneath,
)
from library_manager.workflow_policy import (
    WorkflowPolicyResolver,
    normalize_workflow_path_prefix,
)


REGISTRATION_CONFIRMATION_TOKEN = "REGISTER_NEW" + "_FILES"
REGISTRATION_PREVIEW_DESCRIPTOR_VERSION = "registration-preview.v1"
REGISTRATION_DATABASE_TARGET_VERSION = "registration-database-target.v1"
REGISTRATION_SUPPORTED_PROFILES = frozenset({"fixture", "production"})
REGISTRATION_WORKFLOW_POLICY_SCHEMA_VERSION = "registration-workflow-policy.v1"
REGISTRATION_OPERATION_ID_MAX_UTF8_BYTES = 128
REGISTRATION_REQUESTED_BY_MAX_UTF8_BYTES = 256
REGISTRATION_REASON_MAX_UTF8_BYTES = 2048
REGISTRATION_REPORT_FAILURE_EXIT_CODE = 3
REGISTRATION_SCHEMA_REQUIRED_COLUMNS = tuple(FILE_INSERT_COLUMNS)
REGISTRATION_SCHEMA_REQUIRED_DEFAULTS = dict(FILE_REQUIRED_DEFAULTS)
REGISTRATION_BLOCKING_CLASSIFICATIONS = frozenset(
    {
        "changed_at_existing_path",
        "path_conflict",
        "possible_replacement",
        "requires_hash_for_classification",
        "unreadable",
    }
)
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
    preview_digest: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    source_history_job_id: str | None = None

    def normalized(self) -> "IngestionRegistrationRequest":
        profile = _normalized_registration_profile(self.profile)
        source_type = _normalized_text(self.source_type)
        if source_type is not None:
            source_type = source_type.lower()
        folder = _canonical_registration_scope(self.folder)
        relative_path = _canonical_registration_scope(self.relative_path)
        if (
            folder
            and relative_path
            and canonicalize_relative_path(folder).identity_key
            != canonicalize_relative_path(relative_path).identity_key
        ):
            raise ValueError("relative_path and folder refer to different scopes")
        scope = relative_path or folder
        if source_type and source_type not in ALLOWED_SOURCE_TYPES:
            raise ValueError(f"Unsupported source_type: {self.source_type}")
        confirmation = (
            None
            if self.confirmation_token is None
            else str(self.confirmation_token)
        )
        return IngestionRegistrationRequest(
            profile=profile,
            root_id=_normalized_text(self.root_id) or "",
            relative_path=scope,
            folder=scope,
            recursive=_strict_bool(self.recursive, "recursive"),
            source_type=source_type,
            source_reference=_normalized_text(self.source_reference),
            compute_hashes=_strict_bool(
                self.compute_hashes,
                "compute_hashes",
            ),
            max_files=_clamp_int(self.max_files, default=DEFAULT_MAX_FILES, minimum=1, maximum=MAX_FILES),
            large_scan_threshold=_normalized_nonnegative_int(self.large_scan_threshold, DEFAULT_LARGE_SCAN_THRESHOLD),
            allow_large_scan=_strict_bool(
                self.allow_large_scan,
                "allow_large_scan",
            ),
            sample_limit=_clamp_int(self.sample_limit, default=DEFAULT_SAMPLE_LIMIT, minimum=1, maximum=MAX_SAMPLE_LIMIT),
            apply=_strict_bool(self.apply, "apply"),
            confirmation_token=confirmation,
            preview_digest=_normalized_preview_digest(self.preview_digest),
            source_history_job_id=_normalized_provenance(
                self.source_history_job_id, "source_history_job_id", REGISTRATION_OPERATION_ID_MAX_UTF8_BYTES
            ),
            operation_id=_normalized_provenance(
                self.operation_id,
                "operation_id",
                REGISTRATION_OPERATION_ID_MAX_UTF8_BYTES,
            ),
            requested_by=_normalized_provenance(
                self.requested_by,
                "requested_by",
                REGISTRATION_REQUESTED_BY_MAX_UTF8_BYTES,
            ),
            reason=_normalized_provenance(
                self.reason,
                "reason",
                REGISTRATION_REASON_MAX_UTF8_BYTES,
            ),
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
    def __init__(
        self,
        db: ReadOnlySQLite,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = perf_counter,
        entry_guard: Callable[[Path, os.stat_result | None], None] | None = None,
    ):
        self.db = db
        self.config = config or load_config()
        self._clock = clock
        self._entry_guard = entry_guard
        self._cached_schema_guard: dict[str, Any] | None = None

    def register(
        self, request: IngestionRegistrationRequest, *,
        preview_rows: list[dict[str, Any]] | None = None,
        writer_precondition: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Optional in-process hooks supply dry-run evidence or guard the apply transaction."""
        if request.apply and (preview_rows is not None or self._entry_guard is not None):
            raise ValueError("Preview evidence hooks are read-only.")
        if writer_precondition is not None and not request.apply:
            raise ValueError("A writer precondition requires apply.")
        started = self._clock()
        normalized = request.normalized()
        apply_requested = bool(normalized.apply)
        apply_deadline = started + REGISTRATION_APPLY_DEADLINE_SECONDS
        operation_id = normalized.operation_id or "reg_" + uuid.uuid4().hex
        database_target = self._registration_database_target(normalized.profile)
        if not database_target["profile_database_match"]:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="profile_database_mismatch",
                failure_stage="database_target_classification",
                reason=(
                    "The requested profile does not match the canonically "
                    "classified registration database target."
                ),
                database_target=database_target,
                include_schema_guard=True,
            )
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
        production_target = bool(database_target["is_production_target"])
        pre_hash_workload: dict[str, Any] | None = None

        def pre_hash_guard(rows: list[dict[str, Any]]) -> bool:
            nonlocal pre_hash_workload
            pre_hash_workload = self._registration_apply_workload(
                normalized,
                rows,
                production_target=production_target,
                deadline=apply_deadline,
                eligible_classifications={
                    "new",
                    "requires_hash_for_classification",
                },
            )
            return bool(
                pre_hash_workload["within_candidate_limit"]
                and pre_hash_workload["within_source_byte_limit"]
                and not pre_hash_workload["invalid_size_count"]
            )

        try:
            inspection = self._inspect_scope(
                normalized.to_preflight_request(),
                deadline=apply_deadline,
                pre_hash_guard=pre_hash_guard,
            )
        except (
            IngestionPreflightDeadlineExceededError,
            QueryTimeoutError,
            RegistrationDeadlineExceededError,
        ) as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=getattr(exc, "stage", "preflight_database_query"),
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline before the write transaction."
                ),
                database_target=database_target,
            )
        preview = inspection["public_result"]
        preview["registration_database_target"] = (
            _public_database_target_summary(database_target)
        )
        retained_rows = inspection["retained_rows"]
        root = inspection["root"]
        resolved_root_name = inspection["resolved_root_name"]
        root_defaults = inspection["root_defaults"]
        root_real: Path | None = None
        if root is not None:
            try:
                root_real = Path(root.path).resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                preview["status"] = "blocked"
                preview.setdefault("blocked_reasons", []).append(
                    "The configured registration root could not be resolved "
                    "after preflight; registration failed closed without "
                    f"reaching the writer ({type(exc).__name__})."
                )
        try:
            schema_guard = self._schema_guard(deadline=apply_deadline)
            database_identity = capture_registration_database_identity(
                self._registration_db_path(),
                deadline=apply_deadline,
                clock=self._clock,
            )
        except (RegistrationDeadlineExceededError, QueryTimeoutError) as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=getattr(
                    exc,
                    "stage",
                    "schema_guard_database_scan",
                ),
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during database readiness scanning."
                ),
                database_target=database_target,
            )
        database_identity["registration_readiness_fingerprint"] = (
            _canonical_json_sha256(_descriptor_readiness_facts(schema_guard))
        )
        hashing_within_workload = bool(
            pre_hash_workload is None
            or (
                pre_hash_workload["within_candidate_limit"]
                and pre_hash_workload["within_source_byte_limit"]
                and not pre_hash_workload["invalid_size_count"]
            )
        )
        if (
            normalized.compute_hashes
            and root_real is not None
            and hashing_within_workload
        ):
            try:
                hash_failures = self._bind_candidate_sha256(
                    retained_rows,
                    root_real=root_real,
                    deadline=apply_deadline,
                )
            except RegistrationDeadlineExceededError as exc:
                return self._early_blocked_result(
                    request=normalized,
                    operation_id=operation_id,
                    started=started,
                    failure_code="registration_deadline_exceeded",
                    failure_stage=exc.stage,
                    reason=(
                        "Registration exceeded its non-bypassable 15-minute "
                        "deadline during preview hashing."
                    ),
                    database_target=database_target,
                )
            if hash_failures:
                preview["status"] = "blocked"
                preview.setdefault("blocked_reasons", []).append(
                    "Exact SHA-256 evidence could not be proven for every "
                    f"reviewed candidate ({len(hash_failures)} failure(s))."
                )
                preview["registration_sha256_failure_count"] = len(
                    hash_failures
                )
            preview["registration_content_review"] = self._registration_content_review(
                retained_rows, sample_limit=normalized.sample_limit
            )
        confirmation_valid = normalized.confirmation_token == REGISTRATION_CONFIRMATION_TOKEN
        provenance_blocked_reasons = self._apply_provenance_blocked_reasons(normalized)
        path_identity_assessment = self._registration_path_identity_assessment(
            retained_rows,
            resolved_root_name=resolved_root_name,
            root=root,
            root_path=root_real,
            sample_limit=normalized.sample_limit,
        )
        unresolved_classification_counts = self._blocking_classification_counts(
            retained_rows
        )
        preview["registration_path_identity"] = path_identity_assessment
        preview["registration_unresolved_classification_counts"] = (
            unresolved_classification_counts
        )
        preview["registration_unresolved_classification_count"] = sum(
            unresolved_classification_counts.values()
        )
        proposed_rows = []
        try:
            for row in retained_rows:
                self._assert_apply_deadline(
                    apply_deadline,
                    "workload_estimation",
                )
                if (
                    row.get("classification") == "new"
                    and not row.get("_registration_identity_conflict")
                ):
                    proposed_rows.append(row)
        except RegistrationDeadlineExceededError as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=exc.stage,
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during workload estimation."
                ),
                database_target=database_target,
            )
        proposed_insert_count = len(proposed_rows)
        try:
            workload = (
                dict(pre_hash_workload)
                if pre_hash_workload is not None and not hashing_within_workload
                else self._registration_apply_workload(
                    normalized,
                    proposed_rows,
                    production_target=production_target,
                    deadline=apply_deadline,
                )
            )
        except RegistrationDeadlineExceededError as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=exc.stage,
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during workload estimation."
                ),
                database_target=database_target,
            )
        preview["registration_apply_workload"] = workload
        try:
            workflow_assessment = self._workflow_registration_assessment(
                root_id=root.root_id if root else normalized.root_id,
                rows=proposed_rows,
                sample_limit=normalized.sample_limit,
                deadline=apply_deadline,
            )
        except RegistrationDeadlineExceededError as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=exc.stage,
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during workflow resolution."
                ),
                database_target=database_target,
            )
        complete_workflow_evidence = workflow_assessment.pop(
            "_complete_authorization_evidence"
        )
        preview["workflow_policy"] = workflow_assessment
        source_plan = None
        try:
            source_plan = plan_registration(
                self.db, operation_id=operation_id, source_job_id=normalized.source_history_job_id,
                root_id=root.root_id if root else None, root_name=resolved_root_name,
                rows=retained_rows, proposed=proposed_rows, compute_hashes=normalized.compute_hashes,
                deadline=monotonic() + max(0.0, apply_deadline - self._clock()),
                check_deadline=lambda: self._assert_apply_deadline(apply_deadline, "source_history"),
            )
        except (QueryTimeoutError, RegistrationDeadlineExceededError):
            return self._early_blocked_result(
                request=normalized, operation_id=operation_id, started=started,
                failure_code="registration_deadline_exceeded", failure_stage="source_history",
                reason="Source history verification timed out before registration.",
                database_target=database_target,
            )
        except SourceHistoryConflict as exc:
            preview["status"] = "blocked"
            preview.setdefault("blocked_reasons", []).append(str(exc))
        if source_plan:
            preview["source_history"] = source_plan.summary()
        try:
            descriptor = self._registration_preview_descriptor(
                request=normalized,
                operation_id=operation_id,
                preview=preview,
                retained_rows=retained_rows,
                root=root,
                root_real=root_real,
                resolved_root_name=resolved_root_name,
                root_defaults=root_defaults,
                schema_guard=schema_guard,
                database_identity=database_identity,
                workflow_assessment=workflow_assessment,
                workflow_authorization_evidence=complete_workflow_evidence,
                database_target=database_target,
                deadline=apply_deadline,
            )
            self._assert_apply_deadline(apply_deadline, "preview_descriptor")
            if source_plan or normalized.source_history_job_id is not None:
                descriptor["source_history"] = {
                    "requested_job_id": normalized.source_history_job_id,
                    "plan": source_plan.summary() if source_plan else None,
                }
            preview_digest = _canonical_json_sha256(descriptor)
            self._assert_apply_deadline(apply_deadline, "preview_descriptor")
        except RegistrationDeadlineExceededError as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=exc.stage,
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during preview descriptor generation."
                ),
                database_target=database_target,
            )
        preview["registration_preview_descriptor_version"] = (
            REGISTRATION_PREVIEW_DESCRIPTOR_VERSION
        )
        preview["registration_preview_digest"] = preview_digest
        preview["registration_preview_descriptor_summary"] = {
            "descriptor_version": REGISTRATION_PREVIEW_DESCRIPTOR_VERSION,
            "candidate_count": len(retained_rows),
            "workflow_policy_fingerprint": descriptor[
                "workflow_registration_state"
            ]["normalized_policy_fingerprint"],
        }
        proposed_sample = self._sample_rows(proposed_rows, normalized.sample_limit)
        preflight_complete = self._preflight_complete(preview)
        warnings = list(preview.get("warnings") or [])
        blocked_reasons = list(preview.get("blocked_reasons") or [])
        if (schema_guard.get("asset_identity_plan") or {}).get("guarded_recovery_active"):
            blocked_reasons.append("An active guarded operation must finish recovery before registration.")
        if apply_requested and not workflow_assessment["explicit_registration_allowed"]:
            blocked_reasons.extend(workflow_assessment["blocked_reasons"])
        if apply_requested:
            blocked_reasons.extend(provenance_blocked_reasons)
            if not workload["within_candidate_limit"]:
                blocked_reasons.append(
                    "Registration apply is limited to 1,000 candidates."
                )
            if not workload["within_source_byte_limit"]:
                blocked_reasons.append(
                    "Registration apply is limited to 10 GiB of candidate "
                    "source bytes."
                )
            if workload["invalid_size_count"]:
                blocked_reasons.append(
                    "Registration apply requires a valid nonnegative byte "
                    "size for every candidate."
                )
            if production_target and not normalized.compute_hashes:
                blocked_reasons.append(
                    "Production registration apply requires compute_hashes=true."
                )
            if self._deadline_expired(apply_deadline):
                blocked_reasons.append(
                    "Registration apply exceeded its non-bypassable 15-minute "
                    "deadline before the write transaction."
                )
            if normalized.preview_digest is None:
                blocked_reasons.append(
                    "Apply requires the registration_preview_digest returned "
                    "by the separately reviewed preview."
                )
            elif normalized.preview_digest != preview_digest:
                blocked_reasons.append(
                    "The supplied preview digest does not match the fresh "
                    "complete registration descriptor; reviewed evidence is "
                    "stale or the bound request changed."
                )
            if path_identity_assessment["conflict_count"]:
                blocked_reasons.append(
                    "Registration cannot apply while canonical Windows path "
                    f"identity conflicts remain unresolved "
                    f"({path_identity_assessment['conflict_count']} affected rows)."
                )
            if unresolved_classification_counts:
                rendered_counts = ", ".join(
                    f"{classification}={count}"
                    for classification, count in sorted(
                        unresolved_classification_counts.items()
                    )
                )
                blocked_reasons.append(
                    "Registration cannot apply while unresolved classifications "
                    f"remain in the complete scope ({rendered_counts})."
                )

        if not apply_requested:
            if preview_rows is not None:
                preview_rows.extend(retained_rows)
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
            blocked_reasons.append(
                "Registration requires a schema-compatible files table and a fully migrated "
                "immutable asset-identity mapping before any writes can be applied."
            )
            if schema_guard.get("missing_required_columns"):
                blocked_reasons.append(
                    "Missing required columns: "
                    + ", ".join(str(item) for item in schema_guard.get("missing_required_columns") or [])
                )
            if schema_guard.get("incompatible_columns"):
                blocked_reasons.extend(
                    f"{item.get('column')}: {item.get('reason')}" for item in schema_guard.get("incompatible_columns") or []
                )
            if schema_guard.get("asset_identity_migration_required"):
                blocked_reasons.append(
                    "Asset identity write-compatibility migration required; review the "
                    "reported schema and coverage plan. Any schema installation, parent-index "
                    "remediation, or UUID backfill remains separately authorized."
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
            existing_identity_rows = self._existing_identity_rows(retained_rows)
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
                skipped_rows=self._sample_rows_with_asset_ids(existing_identity_rows, normalized.sample_limit),
                inserted_file_ids=[],
                proposed_insert_count=0,
                inserted_count=0,
                skipped_existing_count=len(existing_identity_rows),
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
                inserted_asset_ids=[],
                asset_identity_rows=existing_identity_rows,
            )

        if root_real is None:
            raise RuntimeError(
                "Registration reached filesystem revalidation without an "
                "approved root."
            )
        try:
            filesystem_validation = self._revalidate_filesystem_rows(
                proposed_rows,
                root_real=root_real,
                deadline=apply_deadline,
            )
        except RegistrationDeadlineExceededError as exc:
            return self._early_blocked_result(
                request=normalized,
                operation_id=operation_id,
                started=started,
                failure_code="registration_deadline_exceeded",
                failure_stage=exc.stage,
                reason=(
                    "Registration exceeded its non-bypassable 15-minute "
                    "deadline during final filesystem revalidation."
                ),
                database_target=database_target,
            )
        filesystem_skipped_changed_rows = filesystem_validation["skipped_changed_rows"]
        filesystem_skipped_missing_rows = filesystem_validation["skipped_missing_rows"]
        filesystem_conflict_rows = filesystem_validation["conflict_rows"]
        active_rows = filesystem_validation["verified_rows"]
        warnings.extend(filesystem_validation["warnings"])

        if (
            filesystem_skipped_changed_rows
            or filesystem_skipped_missing_rows
            or filesystem_conflict_rows
        ):
            blocked_reasons.append(
                "Registration requires one stable approved batch. Filesystem "
                "revalidation found changed, missing, unsafe, or unresolved "
                "candidates, so no write transaction was started."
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
                database_written_reason=(
                    "post-preflight filesystem revalidation invalidated the "
                    "approved batch"
                ),
                schema_guard=schema_guard,
                applied_noop=False,
                filesystem_skipped_changed_count=len(filesystem_skipped_changed_rows),
                filesystem_skipped_missing_count=len(filesystem_skipped_missing_rows),
                filesystem_conflict_count=len(filesystem_conflict_rows),
                filesystem_skipped_changed_rows=filesystem_skipped_changed_rows,
                filesystem_skipped_missing_rows=filesystem_skipped_missing_rows,
                filesystem_conflict_rows=filesystem_conflict_rows,
            )

        writer = ControlledSQLiteWriter(
            self._registration_db_path(), clock=self._clock
        )
        row_payloads = [
            self._shape_registration_row(
                row,
                root=root,
                root_path=root_real,
                root_defaults=root_defaults,
                resolved_root_name=resolved_root_name,
            )
            for row in active_rows
        ]
        try:
            write_result = writer.apply_new_files(
                resolved_root_name,
                row_payloads,
                root_path=root_real,
                expected_database_identity=database_identity,
                deadline=apply_deadline,
                source_plan=source_plan,
                writer_precondition=writer_precondition,
            )
        except (
            SourceHistoryConflict,
            AssetIdentityCallerLocalTriggerError,
            AssetIdentityMigrationRequiredError,
            DatabaseIdentityChangedError,
            RegistrationDeadlineExceededError,
            RegistrationGuardedRecoveryActiveError,
        ) as exc:
            caller_local_trigger_conflict = isinstance(
                exc,
                AssetIdentityCallerLocalTriggerError,
            )
            database_identity_changed = isinstance(
                exc,
                DatabaseIdentityChangedError,
            )
            deadline_exceeded = isinstance(
                exc, RegistrationDeadlineExceededError
            )
            guarded_recovery_active = isinstance(exc, RegistrationGuardedRecoveryActiveError)
            history_conflict = isinstance(exc, SourceHistoryConflict)
            blocked_reasons.append(str(exc))
            blocked_result = self._result_payload(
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
                discovery_complete=not bool(preview.get("scan_capped"))
                and not bool(preview.get("discovered_count_is_lower_bound")),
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
                write_transaction_executed=history_conflict,
                database_written_reason=(
                    "caller-local TEMP trigger guard blocked registration writes"
                    if caller_local_trigger_conflict
                    else "registration deadline blocked or rolled back the write"
                    if deadline_exceeded
                    else "database identity revalidation blocked registration writes"
                    if database_identity_changed
                    else "active guarded recovery blocked registration writes"
                    if guarded_recovery_active
                    else "source history validation blocked registration writes"
                    if history_conflict
                    else "asset identity migration guard blocked registration writes"
                ),
                schema_guard=(
                    {
                        **schema_guard,
                        "caller_local_temp_trigger_conflict": True,
                    }
                    if caller_local_trigger_conflict
                    else schema_guard
                    if database_identity_changed or deadline_exceeded or guarded_recovery_active or history_conflict
                    else {
                        **schema_guard,
                        "schema_compatible": False,
                        "asset_identity_migration_required": True,
                    }
                ),
            )
            if history_conflict:
                proven = getattr(exc, "rollback_proven", True)
                blocked_result["source_history"]["committed_links"] = 0 if proven else None
                blocked_result["rollback_proven"] = proven
                blocked_result["failure_code"] = "source_history_conflict"
            if getattr(exc, "rollback_proven", True) is False:
                blocked_result.update(
                    {
                        "status": "recovery_unproven",
                        "database_written": None,
                        "read_only": False,
                        "rollback_proven": False,
                        "recovery_status": "manual_database_inspection_required",
                        "database_written_reason": (
                            "The primary failure survived a secondary rollback "
                            "failure; database outcome is unproven."
                        ),
                    }
                )
            if deadline_exceeded:
                blocked_result.update(
                    {
                        "failure_type": "registration_deadline_exceeded",
                        "failure_code": "registration_deadline_exceeded",
                        "failure_stage": exc.stage,
                    }
                )
            return blocked_result
        if source_plan:
            preview["source_history"]["committed_links"] = write_result.inserted_count
        registration_conflict_rows = write_result.conflict_rows
        if registration_conflict_rows:
            warnings.append(
                f"{len(registration_conflict_rows)} transaction-time database "
                "identity or filesystem-safety conflict(s) blocked the complete "
                "registration batch."
            )
            blocked_reasons.append(
                "Transaction-time database identity or filesystem revalidation "
                "failed closed before commit; no registration rows were "
                "retained."
            )
        if write_result.skipped_existing_count:
            warnings.append("One or more proposed rows already existed when the transaction was rechecked, so they were skipped.")
        status = (
            "blocked"
            if registration_conflict_rows
            else ("partially_available" if write_result.skipped_existing_count else "ok")
        )
        result_arguments = dict(
            request=normalized,
            operation_id=operation_id,
            status=status,
            preview=preview,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            apply_requested=True,
            confirmation_valid=True,
            proposed_rows=proposed_sample,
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
            database_written_reason=(
                "registered new rows"
                if write_result.inserted_count
                else (
                    "transaction-time identity or filesystem revalidation "
                    "blocked registration"
                    if registration_conflict_rows
                    else "no new rows inserted"
                )
            ),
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
            inserted_asset_ids=write_result.inserted_asset_ids,
        )
        authoritative_result = self._authoritative_writer_result(
            request=normalized,
            operation_id=operation_id,
            status=status,
            preview=preview,
            warnings=warnings,
            blocked_reasons=blocked_reasons,
            write_result=write_result,
            proposed_insert_count=proposed_insert_count,
            requested_root_id=normalized.root_id,
            resolved_root_name=resolved_root_name,
            root=root,
        )
        authoritative_result.update(
            {
                "commit_status": (
                    "committed"
                    if write_result.inserted_count
                    else "no_rows_committed"
                ),
                "enrichment_status": "pending",
                "inserted_id_pairs": [
                    {
                        "file_id": row["file_id"],
                        "asset_id": row["asset_id"],
                    }
                    for row in write_result.identity_rows
                ],
                "rollback_status": "not_applicable_after_commit"
                if write_result.inserted_count
                else "not_required",
                "rollback_proven": None,
                "recovery_status": "database_commit_authoritative"
                if write_result.inserted_count
                else "no_database_change",
            }
        )
        try:
            processing_gap_rows = self._processing_gap_rows(
                write_result.inserted_file_ids
            )
            inserted_row_samples = self._sample_inserted_rows(
                write_result.inserted_rows,
                write_result.inserted_file_ids,
                normalized.sample_limit,
            )
            skipped_row_samples = self._sample_skipped_rows(
                write_result.skipped_existing_rows, normalized.sample_limit
            )
            asset_identity_rows = [
                *write_result.identity_rows,
                *[
                    {
                        "file_id": row.get("file_id"),
                        "asset_id": row.get("asset_id"),
                    }
                    for row in write_result.skipped_existing_rows
                    if row.get("file_id") is not None and row.get("asset_id")
                ],
            ]
            enriched_result = self._result_payload(
                **result_arguments,
                inserted_rows=inserted_row_samples,
                skipped_rows=skipped_row_samples,
                processing_gap_rows=processing_gap_rows,
                asset_identity_rows=asset_identity_rows,
            )
            enriched_result.update(authoritative_result)
            enriched_result.update(
                {
                    "inserted_rows": inserted_row_samples,
                    "skipped_rows": skipped_row_samples,
                    "processing_gap_count": len(processing_gap_rows),
                    "processing_gap_rows": processing_gap_rows[
                        : max(1, normalized.sample_limit)
                    ],
                    "asset_identity_row_count": len(asset_identity_rows),
                    "asset_identity_rows": asset_identity_rows[
                        : max(1, normalized.sample_limit)
                    ],
                    "asset_identity_rows_truncated": (
                        len(asset_identity_rows)
                        > max(1, normalized.sample_limit)
                    ),
                    "enrichment_status": "complete",
                }
            )
            return enriched_result
        except BaseException:
            authoritative_result.update(
                {
                    "status": (
                        "committed_with_enrichment_failure"
                        if write_result.inserted_count
                        else status
                    ),
                    "enrichment_status": "failed",
                    "enrichment_failure": {
                        "code": "post_commit_enrichment_failed",
                        "stage": "result_enrichment",
                    },
                    "recovery_note": (
                        "The database commit is authoritative. Use the complete "
                        "inserted_id_pairs to resume processing/report recovery; "
                        "do not retry registration as though it rolled back."
                    ),
                }
            )
            return authoritative_result

    def _authoritative_writer_result(
        self,
        *,
        request: IngestionRegistrationRequest,
        operation_id: str,
        status: str,
        preview: dict[str, Any],
        warnings: list[str],
        blocked_reasons: list[str],
        write_result: Any,
        proposed_insert_count: int,
        requested_root_id: str,
        resolved_root_name: str | None,
        root: LibraryRootConfig | None,
    ) -> dict[str, Any]:
        """Build the non-enrichment-dependent response after writer return."""

        pairs = [
            {"file_id": row["file_id"], "asset_id": row["asset_id"]}
            for row in write_result.identity_rows
        ]
        result = dict(preview)
        result.update(
            {
                "search_id": "ingestion_registration",
                "status": status,
                "registration_batch_id": operation_id,
                "request_id": operation_id,
                "operation_id": operation_id,
                "apply_requested": True,
                "dry_run": False,
                "confirmation_valid": True,
                "preview_digest_supplied": request.preview_digest is not None,
                "preview_digest_valid": bool(
                    request.preview_digest
                    and request.preview_digest
                    == preview.get("registration_preview_digest")
                ),
                "apply_provenance_valid": True,
                "database_written": bool(write_result.inserted_count),
                "read_only": False,
                "source_files_written": False,
                "write_transaction_executed": True,
                "requested_root_id": requested_root_id,
                "root_id": root.root_id if root else requested_root_id,
                "logical_root_id": root.root_id if root else None,
                "root_name": resolved_root_name,
                "database_root_name": resolved_root_name,
                "requested_by": request.requested_by,
                "reason": request.reason,
                "source_type": request.source_type,
                "source_reference": request.source_reference,
                "proposed_insert_count": proposed_insert_count,
                "inserted_count": write_result.inserted_count,
                "skipped_existing_count": (
                    write_result.skipped_existing_count
                ),
                "inserted_file_ids": list(write_result.inserted_file_ids),
                "inserted_asset_ids": list(
                    write_result.inserted_asset_ids
                ),
                "inserted_id_pairs": pairs,
                "asset_identity_assignment_count": len(pairs),
                "asset_identity_row_count": len(pairs),
                "asset_identity_rows": pairs,
                "asset_identity_rows_truncated": False,
                "proposed_rows": [],
                "inserted_rows": [],
                "skipped_rows": [],
                "processing_gap_count": 0,
                "processing_gap_rows": [],
                "warnings": list(warnings),
                "blocked_reasons": list(blocked_reasons),
                "database_written_reason": (
                    "registered new rows"
                    if write_result.inserted_count
                    else "no new rows inserted"
                ),
                "transaction_ms": write_result.transaction_ms,
                "preview": preview,
            }
        )
        return result

    def _bind_candidate_sha256(
        self,
        rows: list[dict[str, Any]],
        *,
        root_real: Path,
        deadline: float | None,
    ) -> list[dict[str, Any]]:
        failures: list[dict[str, Any]] = []
        for row in rows:
            self._assert_apply_deadline(deadline, "preview_hash_candidate")
            path = Path(str(row.get("path") or ""))
            expected = row.get("_filesystem_evidence")
            try:
                if not isinstance(expected, dict):
                    raise ValueError("retained filesystem evidence is unavailable")
                if self._is_reparse_escape(path):
                    raise ValueError("candidate traverses a reparse point")
                resolved = path.resolve(strict=True)
                if not self._path_within_root(resolved, root_real):
                    raise ValueError("candidate resolves outside the approved root")
                before = os.lstat(path)
                before_evidence = _registration_stat_evidence(before)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before_evidence != {
                        key: int(expected[key])
                        for key in before_evidence
                    }
                ):
                    raise ValueError("candidate evidence changed before hashing")
                descriptor = os.open(
                    path,
                    os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0),
                )
                try:
                    opened = os.fstat(descriptor)
                    if _registration_stat_evidence(opened) != before_evidence:
                        raise ValueError("candidate changed before content read")
                    hasher = hashlib.sha256()
                    signature = b""
                    while True:
                        self._assert_apply_deadline(
                            deadline, "preview_hash_read"
                        )
                        chunk = os.read(descriptor, 1024 * 1024)
                        if not chunk:
                            break
                        if not signature:
                            signature = chunk[:16]
                        hasher.update(chunk)
                    if (
                        _registration_stat_evidence(os.fstat(descriptor))
                        != before_evidence
                    ):
                        raise ValueError("candidate changed during content read")
                finally:
                    os.close(descriptor)
                if _registration_stat_evidence(os.lstat(path)) != before_evidence:
                    raise ValueError("candidate changed after content read")
                row["_registration_sha256"] = hasher.hexdigest()
                row["_known_image_signature_extensions"] = known_image_signature_extensions(signature)
            except RegistrationDeadlineExceededError:
                raise
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                failures.append(
                    {
                        "relative_path": row.get("relative_path"),
                        "failure_type": type(exc).__name__,
                    }
                )
        return failures

    @staticmethod
    def _registration_content_review(rows: list[dict[str, Any]], *, sample_limit: int) -> dict[str, Any]:
        """Hold byte-identical peers and known extension mismatches without renaming."""
        by_digest: dict[str, list[dict[str, Any]]] = {}
        mismatches = []
        for row in rows:
            if row.get("supported") and (digest := row.get("_registration_sha256")):
                by_digest.setdefault(digest, []).append(row)
            allowed = row.get("_known_image_signature_extensions")
            extension = Path(str(row.get("path") or "")).suffix.lower()
            if row.get("classification") == "new" and allowed and extension not in allowed:
                row["classification"] = "unsupported"
                row["reason"] = "Recognized image signature does not match the filename extension."
                mismatches.append(row["relative_path"])
        groups = [group for group in by_digest.values() if len(group)>1]
        held = []
        for group in groups:
            for row in group:
                if row.get("classification") == "new":
                    row["classification"] = "exact_duplicate_in_scope"
                    row["reason"] = "Exact SHA-256 matches another file in the reviewed scope."
                    held.append(row["relative_path"])
        return {
            "known_signature_mismatch_count": len(mismatches),
            "known_signature_mismatch_sample": mismatches[:sample_limit],
            "same_scope_duplicate_group_count": len(groups),
            "same_scope_duplicate_file_count": sum(map(len, groups)),
            "same_scope_new_duplicate_hold_count": len(held),
            "same_scope_new_duplicate_hold_sample": held[:sample_limit],
        }

    def _registration_preview_descriptor(
        self,
        *,
        request: IngestionRegistrationRequest,
        operation_id: str,
        preview: dict[str, Any],
        retained_rows: list[dict[str, Any]],
        root: LibraryRootConfig | None,
        root_real: Path | None,
        resolved_root_name: str | None,
        root_defaults: dict[str, Any],
        schema_guard: dict[str, Any],
        database_identity: dict[str, Any],
        workflow_assessment: dict[str, Any],
        workflow_authorization_evidence: list[dict[str, Any]],
        database_target: dict[str, Any],
        deadline: float | None,
    ) -> dict[str, Any]:
        candidates: list[dict[str, Any]] = []
        for ordinal, row in enumerate(retained_rows):
            self._assert_apply_deadline(deadline, "preview_descriptor_candidate")
            relative_path = row.get("relative_path")
            try:
                relative_identity = canonicalize_relative_path(relative_path)
                canonical_relative_path = relative_identity.canonical_path
                relative_identity_key = relative_identity.identity_key
            except (PathIdentityError, TypeError, ValueError):
                canonical_relative_path = None
                relative_identity_key = None
            path = str(row.get("path") or "")
            evidence = dict(row.get("_filesystem_evidence") or {})
            if "ctime_ns" in evidence:
                ctime_value = int(evidence.pop("ctime_ns"))
                if os.name == "nt":
                    evidence["creation_time_ns"] = ctime_value
                else:
                    evidence["metadata_change_time_ns"] = ctime_value
            candidates.append(
                {
                    "ordinal": ordinal,
                    "path": path,
                    "canonical_absolute_path_key": (
                        canonical_absolute_path_key(path) if path else None
                    ),
                    "normalized_relative_path": canonical_relative_path,
                    "canonical_relative_path_identity_key": relative_identity_key,
                    "filename": row.get("filename"),
                    "extension": row.get("extension"),
                    "supported": bool(row.get("supported")),
                    "readable": bool(row.get("readable")),
                    "size_bytes": row.get("size_bytes"),
                    "modification_time_ns": row.get("mtime_ns"),
                    "filesystem_evidence": evidence,
                    "sha256": row.get("_registration_sha256")
                    if request.compute_hashes
                    else None,
                    "expected_classification": row.get("classification"),
                    "classification_reason": row.get("reason"),
                    "expected_existing_file_id": row.get("existing_file_id"),
                    "expected_existing_root_name": row.get(
                        "existing_root_name"
                    ),
                    "expected_existing_relative_path": row.get(
                        "existing_relative_path"
                    ),
                    "candidate_existing_file_ids": list(
                        row.get("candidate_existing_file_ids") or []
                    ),
                    "hash_algorithm": row.get("hash_algorithm"),
                    "content_hash": row.get("content_hash"),
                }
            )
        return {
            "descriptor_version": REGISTRATION_PREVIEW_DESCRIPTOR_VERSION,
            "database_target_classification": database_target,
            "database_identity": database_identity,
            "database_root_mapping": {
                "requested_root_id": request.root_id,
                "resolved_database_root_name": resolved_root_name,
                "mapping_proven": bool(resolved_root_name),
            },
            "configured_current_root_projection": None
            if root is None
            else {
                "root_id": root.root_id,
                "display_name": root.root_name,
                "database_root_name": root.database_root_name,
                "configured_path": str(root.path),
                "resolved_path": None if root_real is None else str(root_real),
                "canonical_path_key": canonical_absolute_path_key(root.path),
                "role": root.role,
                "enabled": root.enabled,
                "order": root.order,
            },
            "normalized_request": {
                "profile": request.profile,
                "root_id": request.root_id,
                "scope": request.relative_path or "",
                "recursive": request.recursive,
                "source_type": request.source_type,
                "source_reference": request.source_reference,
                "compute_hashes": request.compute_hashes,
                "max_files": request.max_files,
                "large_scan_threshold": request.large_scan_threshold,
                "allow_large_scan": request.allow_large_scan,
                "sample_limit": request.sample_limit,
            },
            "provenance": {
                "operation_id": operation_id,
                "requested_by": request.requested_by,
                "reason": request.reason,
            },
            "discovery_facts": {
                "status": preview.get("status"),
                "discovered_count": preview.get("discovered_count"),
                "retained_count": preview.get("retained_count"),
                "supported_count": preview.get("supported_count"),
                "scan_capped": bool(preview.get("scan_capped")),
                "discovered_count_is_lower_bound": bool(
                    preview.get("discovered_count_is_lower_bound")
                ),
                "missing_assessment_complete": bool(
                    preview.get("missing_assessment_complete")
                ),
                "classification_counts": dict(
                    preview.get("classification_counts") or {}
                ),
            },
            "expected_registration_classifications": [
                candidate["expected_classification"] for candidate in candidates
            ],
            "asset_identity_readiness": _descriptor_readiness_facts(
                schema_guard
            ),
            "root_file_defaults": root_defaults,
            "apply_workload": dict(
                preview.get("registration_apply_workload") or {}
            ),
            "workflow_registration_state": {
                **self._normalized_workflow_policy_descriptor(),
                "explicit_registration_allowed": bool(
                    workflow_assessment.get("explicit_registration_allowed")
                ),
                "automatic_discovery_allowed": bool(
                    workflow_assessment.get("automatic_discovery_allowed")
                ),
                "automatic_discovery_allowed_count": int(
                    workflow_assessment.get(
                        "automatic_discovery_allowed_count"
                    )
                    or 0
                ),
                "blocked_count": int(
                    workflow_assessment.get("blocked_count") or 0
                ),
                "evaluated_new_row_count": int(
                    workflow_assessment.get("evaluated_new_row_count") or 0
                ),
                "complete_authorization_evidence": (
                    workflow_authorization_evidence
                ),
            },
            "candidates": candidates,
        }

    def _normalized_workflow_policy_descriptor(self) -> dict[str, Any]:
        stages: list[dict[str, Any]] = []
        for stage in sorted(
            self.config.workflow_stages,
            key=lambda item: (item.stage_key.casefold(), item.stage_key),
        ):
            ownership = [
                {
                    "root_id": owner.root_id,
                    "normalized_path_prefix": normalize_workflow_path_prefix(
                        owner.path_prefix
                    ),
                    "precedence": int(owner.precedence),
                }
                for owner in stage.ownership
            ]
            ownership.sort(
                key=lambda item: (
                    item["root_id"].casefold(),
                    item["root_id"],
                    item["normalized_path_prefix"].casefold(),
                    item["normalized_path_prefix"],
                    item["precedence"],
                )
            )
            stages.append(
                {
                    "stage_key": stage.stage_key,
                    "label": stage.label,
                    "management_policy": stage.management_policy,
                    "registration_policy": stage.registration_policy,
                    "human_review_required": stage.human_review_required,
                    "processing_profile": stage.processing_profile,
                    "allowed_destination_stages": sorted(
                        stage.allowed_destination_stages,
                        key=lambda item: (item.casefold(), item),
                    ),
                    "ownership": ownership,
                }
            )
        normalized_policy = {
            "policy_schema_version": (
                REGISTRATION_WORKFLOW_POLICY_SCHEMA_VERSION
            ),
            "configured": bool(stages),
            "policy_mode": (
                "configured_workflow"
                if stages
                else "legacy_explicit_registration"
            ),
            "stages": stages,
        }
        return {
            **normalized_policy,
            "normalized_policy_fingerprint": _canonical_json_sha256(
                normalized_policy
            ),
        }

    def _inspect_scope(
        self,
        request: IngestionPreflightRequest,
        *,
        deadline: float | None = None,
        pre_hash_guard: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> dict[str, Any]:
        preflight_service = IngestionPreflightService(
            self.db,
            config=self.config,
            clock=self._clock,
        )
        preflight_service.entry_guard = self._entry_guard
        previous_deadline = self.db.operation_deadline
        if deadline is not None:
            remaining = max(0.0, deadline - self._clock())
            database_deadline = monotonic() + remaining
            self.db.operation_deadline = (
                database_deadline
                if previous_deadline is None
                else min(previous_deadline, database_deadline)
            )
        try:
            return preflight_service._inspect_request(
                request,
                deadline=deadline,
                pre_hash_guard=pre_hash_guard,
            )
        finally:
            self.db.operation_deadline = previous_deadline

    def _registration_apply_workload(
        self,
        request: IngestionRegistrationRequest,
        rows: Iterable[dict[str, Any]],
        *,
        production_target: bool = False,
        deadline: float | None = None,
        eligible_classifications: set[str] | None = None,
    ) -> dict[str, Any]:
        aggregate_bytes = 0
        invalid_size_count = 0
        candidate_count = 0
        for row in rows:
            self._assert_apply_deadline(deadline, "workload_estimation")
            if (
                eligible_classifications is not None
                and row.get("classification") not in eligible_classifications
            ):
                continue
            candidate_count += 1
            value = row.get("size_bytes")
            if type(value) is not int or value < 0:
                invalid_size_count += 1
                continue
            aggregate_bytes += value
        hash_passes = 4 if request.compute_hashes else 0
        return {
            "candidate_count": candidate_count,
            "aggregate_source_bytes": aggregate_bytes,
            "hash_passes": hash_passes,
            "estimated_hash_bytes": aggregate_bytes * hash_passes,
            "candidate_limit": REGISTRATION_MAX_APPLY_CANDIDATES,
            "source_byte_limit": REGISTRATION_MAX_APPLY_BYTES,
            "deadline_seconds": REGISTRATION_APPLY_DEADLINE_SECONDS,
            "invalid_size_count": invalid_size_count,
            "within_candidate_limit": (
                candidate_count <= REGISTRATION_MAX_APPLY_CANDIDATES
            ),
            "within_source_byte_limit": (
                aggregate_bytes <= REGISTRATION_MAX_APPLY_BYTES
                and invalid_size_count == 0
            ),
            "production_hash_requirement_satisfied": (
                not production_target or request.compute_hashes
            ),
        }

    def _registration_database_target(
        self,
        requested_profile: str,
    ) -> dict[str, Any]:
        selected = _registration_database_path_evidence(
            self._registration_db_path()
        )
        configured_production = _registration_database_path_evidence(
            self.config.database.production_path
        )
        match_basis: str | None = None
        if selected["canonical_path_key"] == configured_production["canonical_path_key"]:
            match_basis = "canonical_path"
        elif (
            selected.get("filesystem_identity") is not None
            and selected.get("filesystem_identity")
            == configured_production.get("filesystem_identity")
        ):
            match_basis = "filesystem_identity"
        is_production_target = match_basis is not None
        expected_production = requested_profile == "production"
        return {
            "classification_version": REGISTRATION_DATABASE_TARGET_VERSION,
            "requested_profile": requested_profile,
            "target_kind": (
                "production" if is_production_target else "fixture_or_other"
            ),
            "is_production_target": is_production_target,
            "profile_database_match": is_production_target == expected_production,
            "match_basis": match_basis,
            "selected_database": selected,
            "configured_production_database": configured_production,
        }

    def _early_blocked_result(
        self,
        *,
        request: IngestionRegistrationRequest,
        operation_id: str,
        started: float,
        failure_code: str,
        failure_stage: str,
        reason: str,
        database_target: dict[str, Any],
        include_schema_guard: bool = False,
    ) -> dict[str, Any]:
        schema_guard = (
            dict(self._cached_schema_guard or {})
            if include_schema_guard
            else {}
        )
        preview = {
            "status": "blocked",
            "warnings": [],
            "blocked_reasons": [reason],
            "registration_database_target": _public_database_target_summary(
                database_target
            ),
            "timing_ms": {"total": round((self._clock() - started) * 1000.0, 3)},
        }
        return {
            "status": "blocked",
            "operation_id": operation_id,
            "profile": request.profile,
            "requested_root_id": request.root_id,
            "apply_requested": bool(request.apply),
            "dry_run": not bool(request.apply),
            "confirmation_valid": False,
            "warnings": [],
            "blocked_reasons": [reason],
            "preview": preview,
            "proposed_rows": [],
            "inserted_rows": [],
            "skipped_rows": [],
            "inserted_file_ids": [],
            "inserted_asset_ids": [],
            "inserted_file_asset_pairs": [],
            "proposed_insert_count": 0,
            "inserted_count": 0,
            "skipped_existing_count": 0,
            "database_written": False,
            "write_transaction_executed": False,
            "read_only": True,
            "commit_status": "no_rows_committed",
            "rollback_status": "not_required",
            "recovery_status": "no_database_change",
            "database_written_reason": reason,
            "failure_type": failure_code,
            "failure_code": failure_code,
            "failure_stage": failure_stage,
            "schema_compatible": schema_guard.get("schema_compatible"),
            "files_schema_compatible": schema_guard.get(
                "files_schema_compatible"
            ),
            "missing_required_columns": list(
                schema_guard.get("missing_required_columns") or []
            ),
            "incompatible_columns": list(
                schema_guard.get("incompatible_columns") or []
            ),
            "file_id_generation_supported": schema_guard.get(
                "file_id_generation_supported"
            ),
            "asset_identity_schema_ready": schema_guard.get(
                "asset_identity_schema_ready"
            ),
            "asset_identity_backfill_required": schema_guard.get(
                "asset_identity_backfill_required"
            ),
            "asset_identity_migration_required": schema_guard.get(
                "asset_identity_migration_required"
            ),
            "asset_identity_plan": schema_guard.get("asset_identity_plan"),
        }

    def _deadline_expired(self, deadline: float | None) -> bool:
        return deadline is not None and self._clock() >= deadline

    def _assert_apply_deadline(
        self,
        deadline: float | None,
        stage: str,
    ) -> None:
        if self._deadline_expired(deadline):
            raise RegistrationDeadlineExceededError(stage)

    def _preflight_complete(self, preview: dict[str, Any]) -> bool:
        return not bool(preview.get("scan_capped")) and not bool(preview.get("discovered_count_is_lower_bound")) and preview.get("would_exceed_threshold") is False and bool(preview.get("missing_assessment_complete"))

    def _apply_provenance_blocked_reasons(
        self,
        request: IngestionRegistrationRequest,
    ) -> list[str]:
        blocked_reasons: list[str] = []
        if not request.operation_id:
            blocked_reasons.append(
                "Apply requires a nonempty operator-supplied operation_id."
            )
        if not request.requested_by:
            blocked_reasons.append(
                "Apply requires a nonempty requested_by operator identity."
            )
        if not request.reason:
            blocked_reasons.append(
                "Apply requires a nonempty reason."
            )
        return blocked_reasons

    def _blocking_classification_counts(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in rows:
            classification = str(row.get("classification") or "")
            if classification in REGISTRATION_BLOCKING_CLASSIFICATIONS:
                counts[classification] = counts.get(classification, 0) + 1
        return counts

    def _registration_path_identity_assessment(
        self,
        rows: list[dict[str, Any]],
        *,
        resolved_root_name: str | None,
        root: LibraryRootConfig | None,
        root_path: Path | None,
        sample_limit: int,
    ) -> dict[str, Any]:
        assessed_rows = [
            row
            for row in rows
            if row.get("relative_path")
        ]
        row_numbers = {id(row): index for index, row in enumerate(assessed_rows, start=1)}
        conflicts_by_row: dict[int, dict[str, Any]] = {}
        relative_groups: dict[str, list[dict[str, Any]]] = {}
        absolute_groups: dict[str, list[dict[str, Any]]] = {}

        def add_conflict(
            row: dict[str, Any],
            reason: str,
            *,
            existing_row: dict[str, Any] | None = None,
        ) -> None:
            row_number = row_numbers[id(row)]
            conflict = conflicts_by_row.setdefault(
                row_number,
                {
                    "row_index": row_number,
                    "path": row.get("path"),
                    "display_path": row.get("display_path"),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "classification": row.get("classification"),
                    "reasons": [],
                    "existing_file_ids": [],
                },
            )
            if reason not in conflict["reasons"]:
                conflict["reasons"].append(reason)
            if existing_row and existing_row.get("file_id") is not None:
                file_id = int(existing_row["file_id"])
                if file_id not in conflict["existing_file_ids"]:
                    conflict["existing_file_ids"].append(file_id)
            row["_registration_identity_conflict"] = True

        for row in assessed_rows:
            relative_path = str(row.get("relative_path") or "")
            try:
                identity = canonicalize_relative_path(relative_path)
            except PathIdentityError as exc:
                add_conflict(
                    row,
                    f"Root-relative path has no safe canonical Windows identity: {exc}",
                )
                continue
            if relative_path != identity.filesystem_path:
                add_conflict(
                    row,
                    "Discovered root-relative path is not in literal Windows form.",
                )
                continue
            row["_registration_relative_identity_key"] = identity.identity_key
            relative_groups.setdefault(identity.identity_key, []).append(row)

            if row.get("classification") == "unsupported":
                continue
            if (
                relative_path != identity.canonical_path
                and row.get("classification") == "new"
                and not row.get("_registration_sha256")
            ):
                add_conflict(
                    row,
                    "Registration of this Unicode spelling requires exact SHA-256 evidence.",
                )
                continue

            absolute_path = str(row.get("path") or "")
            if not absolute_path or not Path(absolute_path).is_absolute():
                add_conflict(
                    row,
                    "Discovered file does not have one absolute filesystem path.",
                )
                continue
            absolute_key = canonical_absolute_path_key(absolute_path)
            row["_registration_absolute_identity_key"] = absolute_key
            if root is not None and root_path is not None:
                configured_expected_path = join_root_relative_exact(
                    root.path,
                    relative_path,
                )
                if (
                    filesystem_absolute_path_key(configured_expected_path)
                    != filesystem_absolute_path_key(absolute_path)
                ):
                    add_conflict(
                        row,
                        "Discovered absolute path does not match the configured "
                        "root spelling plus literal root-relative path.",
                    )
                    continue
                retained_root = str(
                    row.get("_approved_root_path") or ""
                )
                if (
                    not retained_root
                    or canonical_absolute_path_key(retained_root)
                    != canonical_absolute_path_key(root_path)
                ):
                    add_conflict(
                        row,
                        "Retained preflight root identity does not match the "
                        "proven resolved registration root.",
                    )
                    continue
                absolute_key = canonical_absolute_path_key(
                    join_root_relative_exact(
                        root_path,
                        relative_path,
                    )
                )
                row["_registration_absolute_identity_key"] = absolute_key
            absolute_groups.setdefault(absolute_key, []).append(row)

        for grouped_rows in relative_groups.values():
            if len(grouped_rows) > 1:
                for row in grouped_rows:
                    add_conflict(
                        row,
                        "More than one discovered row has the same canonical "
                        "root-relative Windows path identity.",
                    )
        for grouped_rows in absolute_groups.values():
            if len(grouped_rows) > 1:
                for row in grouped_rows:
                    add_conflict(
                        row,
                        "More than one discovered row has the same canonical "
                        "absolute Windows path identity.",
                    )

        new_rows = [
            row
            for row in assessed_rows
            if row.get("classification") == "new"
            and not row.get("_registration_identity_conflict")
            and row.get("_registration_relative_identity_key")
        ]
        invalid_existing_relative_count = 0
        invalid_existing_relative_sample: dict[str, Any] | None = None
        if new_rows and resolved_root_name:
            (
                existing_by_relative,
                invalid_existing_relative_count,
                invalid_existing_relative_sample,
            ) = self._lookup_existing_canonical_relative_paths(
                resolved_root_name,
                new_rows,
            )
            for row in new_rows:
                if invalid_existing_relative_count:
                    add_conflict(
                        row,
                        "Existing rows in the approved database root contain "
                        "unsafe root-relative Windows path identities, so "
                        "registration cannot prove a conflict-free identity.",
                        existing_row=invalid_existing_relative_sample,
                    )
                identity_key = str(
                    row.get("_registration_relative_identity_key") or ""
                )
                for existing_row in existing_by_relative.get(identity_key, []):
                    add_conflict(
                        row,
                        "Canonical root-relative path identity already belongs to "
                        "an existing registered row.",
                        existing_row=existing_row,
                    )

        conflict_rows = [
            {
                **conflict,
                "existing_file_ids": sorted(conflict["existing_file_ids"]),
            }
            for _, conflict in sorted(conflicts_by_row.items())
        ]
        bounded_limit = max(1, int(sample_limit))
        return {
            "contract": "windows_nfc_casefold_separator_identity",
            "assessed_row_count": len(assessed_rows),
            "conflict_count": len(conflict_rows),
            "conflict_rows": conflict_rows[:bounded_limit],
            "sample_limit": bounded_limit,
            "samples_truncated": len(conflict_rows) > bounded_limit,
            "invalid_existing_relative_path_count": (
                invalid_existing_relative_count
            ),
        }

    def _lookup_existing_canonical_relative_paths(
        self,
        root_name: str,
        rows: list[dict[str, Any]],
    ) -> tuple[
        dict[str, list[dict[str, Any]]],
        int,
        dict[str, Any] | None,
    ]:
        if not self.db.table_exists("files"):
            return {}, 0, None
        candidate_keys = {
            str(row.get("_registration_relative_identity_key") or "")
            for row in rows
            if row.get("_registration_relative_identity_key")
        }
        by_key: dict[str, list[dict[str, Any]]] = {}
        invalid_count = 0
        invalid_sample: dict[str, Any] | None = None
        for existing in self.db.iter_all(
            """
            SELECT file_id, path, root_name, relative_path, filename,
                   size_bytes, mtime_ns, missing
            FROM files
            WHERE root_name COLLATE BINARY = ?
            ORDER BY file_id
            """,
            (root_name,),
        ):
            try:
                identity_key = canonicalize_relative_path(
                    existing.get("relative_path")
                ).identity_key
            except PathIdentityError:
                invalid_count += 1
                if invalid_sample is None:
                    invalid_sample = existing
                continue
            if identity_key in candidate_keys:
                by_key.setdefault(identity_key, []).append(existing)
        return by_key, invalid_count, invalid_sample

    def _workflow_registration_assessment(
        self,
        *,
        root_id: str,
        rows: list[dict[str, Any]],
        sample_limit: int,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        bounded_sample_limit = max(1, int(sample_limit))
        resolver = WorkflowPolicyResolver(self.config)
        if not resolver.configured:
            complete_evidence = []
            for ordinal, row in enumerate(rows):
                self._assert_apply_deadline(deadline, "workflow_resolution")
                resolution = resolver.resolve(
                    root_id, str(row.get("relative_path") or "")
                )
                complete_evidence.append(
                    {
                        "ordinal": ordinal,
                        "relative_path": row.get("relative_path"),
                        "stage_resolution": resolution.to_dict(),
                        "explicit_registration_allowed": True,
                        "automatic_registration_allowed": False,
                        "authorization_state": "allowed",
                        "blocked_reason_code": None,
                    }
                )
            return {
                "configured": False,
                "policy_mode": "legacy_explicit_registration",
                "evaluated_new_row_count": len(rows),
                "explicit_registration_allowed": True,
                "automatic_discovery_allowed": False,
                "blocked_count": 0,
                "blocked_reasons": [],
                "blocked_reason_samples": [],
                "rows": [],
                "sample_limit": bounded_sample_limit,
                "samples_truncated": False,
                "_complete_authorization_evidence": complete_evidence,
            }

        assessments: list[dict[str, Any]] = []
        complete_evidence: list[dict[str, Any]] = []
        blocked_reason_samples: list[str] = []
        blocked_count = 0
        automatic_allowed_count = 0
        for ordinal, row in enumerate(rows):
            self._assert_apply_deadline(deadline, "workflow_resolution")
            resolution = resolver.resolve(root_id, str(row.get("relative_path") or ""))
            explicit_allowed = bool(
                resolution.matched
                and resolution.management_policy != "excluded"
                and resolution.registration_policy in {"explicit_promotion", "discovery"}
            )
            if resolution.automatic_registration_allowed:
                automatic_allowed_count += 1
            reason = None
            if not explicit_allowed:
                blocked_count += 1
                reason = (
                    f"Workflow policy does not allow explicit registration for "
                    f"{row.get('relative_path')!r}: stage status={resolution.status}, "
                    f"management={resolution.management_policy}, "
                    f"registration={resolution.registration_policy}."
                )
                if len(blocked_reason_samples) < bounded_sample_limit:
                    blocked_reason_samples.append(reason)
            if len(assessments) < bounded_sample_limit:
                assessments.append(
                    {
                        "relative_path": row.get("relative_path"),
                        "stage": resolution.to_dict(),
                        "explicit_registration_allowed": explicit_allowed,
                        "reason": reason,
                    }
                )
            complete_evidence.append(
                {
                    "ordinal": ordinal,
                    "relative_path": row.get("relative_path"),
                    "stage_resolution": resolution.to_dict(),
                    "explicit_registration_allowed": explicit_allowed,
                    "automatic_registration_allowed": bool(
                        resolution.automatic_registration_allowed
                    ),
                    "authorization_state": (
                        "allowed" if explicit_allowed else "blocked"
                    ),
                    "blocked_reason_code": (
                        None
                        if explicit_allowed
                        else "workflow_explicit_registration_blocked"
                    ),
                }
            )
        blocked_reasons = (
            [
                f"Workflow policy blocked explicit registration for "
                f"{blocked_count} proposed row(s)."
            ]
            if blocked_count
            else []
        )
        return {
            "configured": True,
            "policy_mode": "configured_workflow",
            "evaluated_new_row_count": len(rows),
            "explicit_registration_allowed": blocked_count == 0,
            "automatic_discovery_allowed": bool(rows)
            and automatic_allowed_count == len(rows),
            "automatic_discovery_allowed_count": automatic_allowed_count,
            "blocked_count": blocked_count,
            "blocked_reasons": blocked_reasons,
            "blocked_reason_samples": blocked_reason_samples,
            "rows": assessments,
            "sample_limit": bounded_sample_limit,
            "samples_truncated": len(rows) > len(assessments)
            or blocked_count > len(blocked_reason_samples),
            "_complete_authorization_evidence": complete_evidence,
        }

    def _registration_db_path(self) -> Path:
        return self.db.db_path

    def _schema_guard(
        self,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        previous_deadline = self.db.operation_deadline
        if deadline is not None:
            remaining = max(0.0, deadline - self._clock())
            database_deadline = monotonic() + remaining
            self.db.operation_deadline = (
                database_deadline
                if previous_deadline is None
                else min(previous_deadline, database_deadline)
            )
        self._assert_apply_deadline(deadline, "schema_guard_database_scan")
        try:
            result = self._schema_guard_snapshot()
        finally:
            self.db.operation_deadline = previous_deadline
        self._assert_apply_deadline(deadline, "schema_guard_database_scan")
        self._cached_schema_guard = result
        return result

    def _schema_guard_snapshot(self) -> dict[str, Any]:
        if not self.db.table_exists("files"):
            identity_plan = plan_asset_identity_backfill(self.db, allow_checkpoint_v2=True)
            return {
                "schema_compatible": False,
                "files_schema_compatible": False,
                "missing_required_columns": list(REGISTRATION_SCHEMA_REQUIRED_COLUMNS),
                "incompatible_columns": [{"column": "files", "reason": "files table is missing"}],
                "file_id_generation_supported": False,
                "asset_identity_schema_ready": bool(identity_plan.get("schema_ready")),
                "asset_identity_backfill_required": bool(identity_plan.get("backfill_required")),
                "asset_identity_migration_required": True,
                "asset_identity_plan": identity_plan,
            }
        table_row = self.db.fetch_one("SELECT sql FROM sqlite_schema WHERE type='table' AND name='files'")
        columns = self.db.fetch_all("PRAGMA table_info(files)")
        indexes = self.db.fetch_all("PRAGMA index_list(files)")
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
            and not any(
                str(index.get("origin") or "").lower() == "pk"
                for index in indexes
            )
        )
        if not file_id_generation_supported:
            incompatible_columns.append(
                {
                    "column": "file_id",
                    "reason": "file_id must remain the sole INTEGER PRIMARY KEY true rowid alias with implicit generation support",
                }
            )
        files_schema_compatible = not missing_required_columns and not incompatible_columns
        identity_plan = plan_asset_identity_backfill(self.db, allow_checkpoint_v2=True)
        asset_identity_migration_required = bool(identity_plan.get("backfill_required"))
        schema_compatible = files_schema_compatible and not asset_identity_migration_required
        return {
            "schema_compatible": schema_compatible,
            "files_schema_compatible": files_schema_compatible,
            "missing_required_columns": missing_required_columns,
            "incompatible_columns": incompatible_columns,
            "file_id_generation_supported": file_id_generation_supported,
            "asset_identity_schema_ready": bool(identity_plan.get("schema_ready")),
            "asset_identity_backfill_required": bool(identity_plan.get("backfill_required")),
            "asset_identity_migration_required": asset_identity_migration_required,
            "asset_identity_plan": identity_plan,
        }

    def _revalidate_filesystem_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        root_real: Path,
        deadline: float | None,
    ) -> dict[str, Any]:
        verified_rows: list[dict[str, Any]] = []
        skipped_changed_rows: list[dict[str, Any]] = []
        skipped_missing_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        warnings: list[str] = []
        for row in rows:
            self._assert_apply_deadline(deadline, "final_revalidation")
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
            self._assert_apply_deadline(deadline, "final_revalidation")
        if skipped_changed_rows:
            warnings.append(
                f"{len(skipped_changed_rows)} proposed files changed after "
                "preflight and invalidated the complete registration batch."
            )
        if skipped_missing_rows:
            warnings.append(
                f"{len(skipped_missing_rows)} proposed files disappeared after "
                "preflight and invalidated the complete registration batch."
            )
        if conflict_rows:
            warnings.append(
                f"{len(conflict_rows)} proposed files failed filesystem "
                "containment or reparse checks and invalidated the complete "
                "registration batch."
            )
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
        root_path: Path,
        root_defaults: dict[str, Any],
        resolved_root_name: str,
    ) -> dict[str, Any]:
        relative_path = str(row.get("relative_path") or "")
        relative_windows = PureWindowsPath(relative_path)
        parent_folder = str(relative_windows.parent)
        if parent_folder in {".", ""}:
            parent_folder = resolved_root_name
        top_folder = str(relative_windows.parts[0]) if len(relative_windows.parts) > 1 else "_root"
        absolute_path = str(
            join_root_relative_exact(root_path, relative_path)
        )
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
            "_approved_root_path": str(
                row.get("_approved_root_path") or root.path
            ),
            "_filesystem_evidence": dict(
                row.get("_filesystem_evidence") or {}
            ),
            "_observed_path": str(row.get("path") or absolute_path),
            "_expected_sha256": row.get("_registration_sha256"),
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
            sample.append(
                {
                    "file_id": file_id,
                    "asset_id": row.get("asset_id"),
                    "path": row.get("path"),
                    "display_path": display_path(
                        row.get("root_name"),
                        row.get("relative_path"),
                        row.get("path"),
                    ),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "size_bytes": row.get("size_bytes"),
                }
            )
        return sample

    def _sample_skipped_rows(self, skipped_rows: list[dict[str, Any]], sample_limit: int) -> list[dict[str, Any]]:
        sample: list[dict[str, Any]] = []
        for row in skipped_rows[:sample_limit]:
            sample.append(
                {
                    "file_id": row.get("file_id"),
                    "asset_id": row.get("asset_id"),
                    "path": row.get("path"),
                    "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("path")),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "size_bytes": row.get("size_bytes"),
                }
            )
        return sample

    def _existing_identity_rows(self, retained_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        existing_rows = [
            row
            for row in retained_rows
            if row.get("existing_file_id") is not None
            and row.get("classification") == "unchanged"
        ]
        identities = read_asset_identities(
            self.db,
            [int(row["existing_file_id"]) for row in existing_rows],
            allow_checkpoint_v2=True,
        )
        result: list[dict[str, Any]] = []
        for row in sorted(existing_rows, key=lambda item: int(item["existing_file_id"])):
            file_id = int(row["existing_file_id"])
            asset_id = identities.get(file_id)
            if asset_id is None:
                continue
            result.append(
                {
                    "file_id": file_id,
                    "asset_id": asset_id,
                    "path": row.get("path"),
                    "display_path": row.get("display_path"),
                    "relative_path": row.get("relative_path"),
                    "filename": row.get("filename"),
                    "size_bytes": row.get("size_bytes"),
                    "classification": row.get("classification"),
                    "reason": row.get("reason"),
                }
            )
        return result

    def _sample_rows_with_asset_ids(
        self,
        rows: list[dict[str, Any]],
        sample_limit: int,
    ) -> list[dict[str, Any]]:
        return [dict(row) for row in rows[:sample_limit]]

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
        inserted_asset_ids: list[str] | None = None,
        asset_identity_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        result = dict(preview)
        path_identity_assessment = (
            preview.get("registration_path_identity") or {}
        )
        if not registration_conflict_count:
            registration_conflict_count = int(
                path_identity_assessment.get("conflict_count") or 0
            )
        if registration_conflict_rows is None:
            registration_conflict_rows = list(
                path_identity_assessment.get("conflict_rows") or []
            )
        row_sample_limit = max(1, int(request.sample_limit))
        asset_identity_rows = list(asset_identity_rows or [])
        filesystem_skipped_changed_rows = list(
            filesystem_skipped_changed_rows or []
        )
        filesystem_skipped_missing_rows = list(
            filesystem_skipped_missing_rows or []
        )
        filesystem_conflict_rows = list(filesystem_conflict_rows or [])
        registration_conflict_rows = list(registration_conflict_rows or [])
        processing_gap_rows = list(processing_gap_rows or [])
        result.update(
            {
                "search_id": "ingestion_registration",
                "status": status,
                "registration_batch_id": operation_id,
                "request_id": operation_id,
                "operation_id": operation_id,
                "apply_requested": apply_requested,
                "dry_run": not apply_requested,
                "confirmation_valid": confirmation_valid,
                "preview_digest_supplied": request.preview_digest is not None,
                "preview_digest_valid": bool(
                    request.preview_digest
                    and request.preview_digest
                    == preview.get("registration_preview_digest")
                ),
                "apply_provenance_valid": not bool(
                    self._apply_provenance_blocked_reasons(request)
                ),
                "read_only": not database_written,
                "database_written": database_written,
                "source_files_written": False,
                "requested_root_id": requested_root_id,
                "root_id": root.root_id if root else requested_root_id,
                "logical_root_id": root.root_id if root else None,
                "root_name": resolved_root_name,
                "database_root_name": resolved_root_name,
                "display_name": root.root_name if root else None,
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
                "inserted_asset_ids": inserted_asset_ids or [],
                "asset_identity_row_count": len(asset_identity_rows),
                "asset_identity_rows": asset_identity_rows[
                    :row_sample_limit
                ],
                "asset_identity_rows_truncated": (
                    len(asset_identity_rows) > row_sample_limit
                ),
                "asset_identity_assignment_count": len(inserted_asset_ids or []),
                "legacy_file_ids_preserved": True,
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
                "files_schema_compatible": None
                if schema_guard is None
                else schema_guard.get("files_schema_compatible"),
                "asset_identity_schema_ready": None
                if schema_guard is None
                else schema_guard.get("asset_identity_schema_ready"),
                "asset_identity_backfill_required": None
                if schema_guard is None
                else schema_guard.get("asset_identity_backfill_required"),
                "asset_identity_migration_required": None
                if schema_guard is None
                else schema_guard.get("asset_identity_migration_required"),
                "caller_local_temp_trigger_conflict": False
                if schema_guard is None
                else bool(
                    schema_guard.get(
                        "caller_local_temp_trigger_conflict",
                        False,
                    )
                ),
                "asset_identity_schema_label": "asset_identity.v1",
                "asset_identity_plan": None
                if schema_guard is None
                else schema_guard.get("asset_identity_plan"),
                "filesystem_skipped_changed_count": filesystem_skipped_changed_count,
                "filesystem_skipped_missing_count": filesystem_skipped_missing_count,
                "filesystem_conflict_count": filesystem_conflict_count,
                "skipped_changed_count": filesystem_skipped_changed_count,
                "skipped_missing_count": filesystem_skipped_missing_count,
                "skipped_conflict_count": filesystem_conflict_count,
                "filesystem_skipped_changed_rows": (
                    filesystem_skipped_changed_rows[:row_sample_limit]
                ),
                "filesystem_skipped_changed_rows_truncated": (
                    len(filesystem_skipped_changed_rows) > row_sample_limit
                ),
                "filesystem_skipped_missing_rows": (
                    filesystem_skipped_missing_rows[:row_sample_limit]
                ),
                "filesystem_skipped_missing_rows_truncated": (
                    len(filesystem_skipped_missing_rows) > row_sample_limit
                ),
                "filesystem_conflict_rows": filesystem_conflict_rows[
                    :row_sample_limit
                ],
                "filesystem_conflict_rows_truncated": (
                    len(filesystem_conflict_rows) > row_sample_limit
                ),
                "registration_conflict_count": registration_conflict_count,
                "registration_conflict_rows": registration_conflict_rows[
                    :row_sample_limit
                ],
                "registration_conflict_rows_truncated": (
                    registration_conflict_count
                    > min(
                        len(registration_conflict_rows),
                        row_sample_limit,
                    )
                ),
                "processing_gap_count": len(processing_gap_rows),
                "processing_gap_rows": processing_gap_rows[
                    :row_sample_limit
                ],
                "processing_gap_rows_truncated": (
                    len(processing_gap_rows) > row_sample_limit
                ),
                "processing_gap_note": (
                    "New registrations remain visible through the existing processing-gap view, which is derived from current file flags and artifact presence rather than a separate registration queue."
                ),
                "preview": preview,
            }
        )
        return result


@dataclass(frozen=True)
class RegistrationReportReservation:
    final_path: Path
    temporary_path: Path
    output_format: str
    resolved_reports_root: Path
    resolved_parent: Path
    parent_identity: dict[str, int]
    temporary_identity: dict[str, int]


class RegistrationReportPublicationError(RuntimeError):
    def __init__(self, classification: str, message: str):
        self.classification = classification
        super().__init__(message)


def preflight_registration_report(
    output_path: str | Path,
    output_format: str,
    *,
    config: AppConfig | None = None,
) -> RegistrationReportReservation:
    normalized, path, reports_root, resolved_root, resolved_parent = (
        _validate_registration_report_target(
            output_path,
            output_format,
            config=config or load_config(),
        )
    )
    parent_identity = _report_object_identity(os.lstat(path.parent))
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".registration.tmp",
        dir=path.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        if _report_object_identity(os.lstat(path.parent)) != parent_identity:
            raise RegistrationReportPublicationError(
                "parent_replaced_during_preflight",
                "The report parent changed while the temporary artifact was reserved.",
            )
        if temporary_path.parent.resolve(strict=True) != resolved_parent:
            raise RegistrationReportPublicationError(
                "temporary_parent_mismatch",
                "The reserved temporary artifact is outside the validated parent.",
            )
        temporary_identity = _report_object_identity(
            os.lstat(temporary_path)
        )
        return RegistrationReportReservation(
            final_path=path,
            temporary_path=temporary_path,
            output_format=normalized,
            resolved_reports_root=resolved_root,
            resolved_parent=resolved_parent,
            parent_identity=parent_identity,
            temporary_identity=temporary_identity,
        )
    except BaseException:
        try:
            temporary_path.unlink()
        except OSError:
            pass
        raise


def write_registration_report(
    result: dict[str, Any],
    output_path: str | Path,
    output_format: str,
    *,
    reservation: RegistrationReportReservation | None = None,
    config: AppConfig | None = None,
) -> Path:
    owned_reservation = reservation or preflight_registration_report(
        output_path,
        output_format,
        config=config,
    )
    if (
        Path(os.path.abspath(os.fspath(output_path)))
        != owned_reservation.final_path
        or output_format.lower() != owned_reservation.output_format
    ):
        _cleanup_registration_report_temporary(owned_reservation)
        raise ValueError("Report reservation does not match the requested target.")
    report_result = {
        **result,
        "report_status": "published",
        "report_path": str(owned_reservation.final_path),
    }
    if owned_reservation.output_format == "json":
        rendered = (
            json.dumps(
                report_result,
                indent=2,
                sort_keys=True,
                ensure_ascii=True,
                default=str,
            )
            + "\n"
        )
    else:
        rendered = render_markdown(report_result)
    encoded = rendered.encode("utf-8")

    try:
        _revalidate_registration_report_reservation(owned_reservation)
        flags = os.O_WRONLY | os.O_TRUNC | int(getattr(os, "O_BINARY", 0) or 0)
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(owned_reservation.temporary_path, flags)
        try:
            if (
                _report_object_identity(os.fstat(descriptor))
                != owned_reservation.temporary_identity
            ):
                raise RegistrationReportPublicationError(
                    "temporary_artifact_replaced",
                    "The owned report temporary artifact was replaced.",
                )
            offset = 0
            while offset < len(encoded):
                written = os.write(descriptor, encoded[offset:])
                if written <= 0:
                    raise OSError("report write made no forward progress")
                offset += written
            os.fsync(descriptor)
            final_temp_stat = os.fstat(descriptor)
            if int(final_temp_stat.st_size) != len(encoded):
                raise RegistrationReportPublicationError(
                    "partial_temporary_write",
                    "The complete report was not present in the temporary artifact.",
                )
        finally:
            os.close(descriptor)
        _revalidate_registration_report_reservation(owned_reservation)
        if os.path.lexists(owned_reservation.final_path):
            raise RegistrationReportPublicationError(
                "destination_created_concurrently",
                "The final report destination was created concurrently.",
            )
        try:
            os.link(
                owned_reservation.temporary_path,
                owned_reservation.final_path,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise RegistrationReportPublicationError(
                "destination_created_concurrently",
                "The final report destination was created concurrently.",
            ) from exc
        except OSError as exc:
            raise RegistrationReportPublicationError(
                "atomic_publication_failed",
                f"Atomic no-overwrite report publication failed: {type(exc).__name__}.",
            ) from exc
        final_identity = _report_object_identity(
            os.lstat(owned_reservation.final_path)
        )
        if final_identity != owned_reservation.temporary_identity:
            raise RegistrationReportPublicationError(
                "published_identity_mismatch",
                "The published report does not identify the complete temporary artifact.",
            )
        try:
            owned_reservation.temporary_path.unlink()
        except OSError:
            pass
        return owned_reservation.final_path
    except RegistrationReportPublicationError:
        _cleanup_registration_report_temporary(owned_reservation)
        raise
    except BaseException as exc:
        _cleanup_registration_report_temporary(owned_reservation)
        raise RegistrationReportPublicationError(
            "temporary_write_failed",
            f"Report publication failed before a complete final artifact was visible: "
            f"{type(exc).__name__}.",
        ) from exc


def discard_registration_report_reservation(
    reservation: RegistrationReportReservation,
) -> None:
    _cleanup_registration_report_temporary(reservation)


def _validate_registration_report_target(
    output_path: str | Path,
    output_format: str,
    *,
    config: AppConfig,
) -> tuple[str, Path, Path, Path, Path]:
    normalized = output_format.lower()
    if normalized not in {"json", "md"}:
        raise ValueError(
            f"Unsupported ingestion registration format: {output_format}"
        )
    requested_path_text = os.fspath(output_path)
    if requested_path_text != str(PureWindowsPath(requested_path_text)):
        raise ValueError(
            "Registration report target must be supplied in canonical Windows path spelling."
        )
    path = Path(os.path.abspath(requested_path_text))
    if path.suffix.lower() != f".{normalized}":
        raise ValueError(
            "Registration report suffix must match the selected output format."
        )
    reports_root = Path(os.path.abspath(config.paths.reports_dir))
    if path == reports_root or not path_is_equal_or_beneath(path, reports_root):
        raise ValueError(
            "Registration reports must stay beneath the configured reports directory."
        )
    report_relative = os.path.relpath(path, reports_root)
    try:
        report_identity = canonicalize_relative_path(report_relative)
    except PathIdentityError as exc:
        raise ValueError(
            f"Registration report target has no safe canonical Windows path identity: {exc}"
        ) from exc
    supplied_relative = str(PureWindowsPath(report_relative.replace("/", "\\")))
    if supplied_relative != report_identity.canonical_path:
        raise ValueError(
            "Registration report target must use canonical NFC Windows path spelling."
        )
    protected_database_paths = {
        canonical_absolute_path_key(config.database.production_path),
        canonical_absolute_path_key(config.database.fixture_path),
    }
    if canonical_absolute_path_key(path) in protected_database_paths:
        raise ValueError("A registration report may not target a configured SQLite database path.")
    for library_root in config.library_roots:
        if path_is_equal_or_beneath(path, library_root.path):
            raise ValueError("A registration report may not be written beneath a configured library root.")
    if os.path.lexists(path):
        raise FileExistsError(
            f"Registration report already exists and will not be overwritten: {path}"
        )
    if not reports_root.is_dir() or not path.parent.is_dir():
        raise ValueError(
            "The configured reports directory and selected parent must already exist."
        )
    if _path_has_reparse_component(path.parent):
        raise ValueError(
            "Registration report output may not traverse a symlink, junction, mount point, or reparse point."
        )
    resolved_reports_root = reports_root.resolve(strict=True)
    resolved_parent = path.parent.resolve(strict=True)
    resolved_target = resolved_parent / path.name
    if not path_is_equal_or_beneath(resolved_target, resolved_reports_root):
        raise ValueError(
            "Registration report parent resolution escapes the configured reports directory."
        )
    for library_root in config.library_roots:
        try:
            resolved_library_root = Path(library_root.path).resolve(strict=True)
        except OSError:
            continue
        if path_is_equal_or_beneath(resolved_target, resolved_library_root):
            raise ValueError(
                "A registration report may not resolve beneath a configured library root."
            )
    return normalized, path, reports_root, resolved_reports_root, resolved_parent


def _revalidate_registration_report_reservation(
    reservation: RegistrationReportReservation,
) -> None:
    if os.path.lexists(reservation.final_path):
        raise RegistrationReportPublicationError(
            "destination_created_concurrently",
            "The final report destination was created concurrently.",
        )
    if _path_has_reparse_component(reservation.final_path.parent):
        raise RegistrationReportPublicationError(
            "parent_reparse_detected",
            "The report parent chain became a reparse path before publication.",
        )
    if reservation.final_path.parent.resolve(strict=True) != reservation.resolved_parent:
        raise RegistrationReportPublicationError(
            "parent_replaced",
            "The report parent resolved to a different directory before publication.",
        )
    if (
        _report_object_identity(os.lstat(reservation.final_path.parent))
        != reservation.parent_identity
    ):
        raise RegistrationReportPublicationError(
            "parent_replaced",
            "The report parent filesystem identity changed before publication.",
        )
    if (
        _report_object_identity(os.lstat(reservation.temporary_path))
        != reservation.temporary_identity
    ):
        raise RegistrationReportPublicationError(
            "temporary_artifact_replaced",
            "The owned report temporary artifact changed before publication.",
        )


def _cleanup_registration_report_temporary(
    reservation: RegistrationReportReservation,
) -> None:
    try:
        if (
            os.path.lexists(reservation.temporary_path)
            and _report_object_identity(os.lstat(reservation.temporary_path))
            == reservation.temporary_identity
        ):
            reservation.temporary_path.unlink()
    except OSError:
        pass


def _report_object_identity(details: os.stat_result) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "file_attributes": int(getattr(details, "st_file_attributes", 0) or 0),
    }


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
        f"- preview_digest_valid: `{result.get('preview_digest_valid')}`",
        f"- registration_preview_descriptor_version: `{result.get('registration_preview_descriptor_version')}`",
        f"- registration_preview_digest: `{result.get('registration_preview_digest')}`",
        f"- apply_provenance_valid: `{result.get('apply_provenance_valid')}`",
        f"- database_written: `{result.get('database_written')}`",
        f"- report_status: `{result.get('report_status')}`",
        f"- requested_root_id: `{result.get('requested_root_id')}`",
        f"- root_id: `{result.get('root_id')}`",
        f"- resolved_root_name: `{result.get('resolved_root_name')}`",
        f"- normalized_relative_scope: `{result.get('normalized_relative_scope')}`",
        f"- requested_by: `{result.get('requested_by')}`",
        f"- reason: `{result.get('reason')}`",
        f"- source_type: `{result.get('source_type')}`",
        f"- source_reference: `{result.get('source_reference')}`",
        f"- source_history_mode: `{(result.get('source_history') or {}).get('mode')}`",
        f"- source_history_job_id: `{(result.get('source_history') or {}).get('job_id')}`",
        f"- source_history_planned_links: `{(result.get('source_history') or {}).get('planned_links', 0)}`",
        f"- source_history_committed_links: `{(result.get('source_history') or {}).get('committed_links')}`",
        f"- schema_compatible: `{result.get('schema_compatible')}`",
        f"- file_id_generation_supported: `{result.get('file_id_generation_supported')}`",
        f"- discovered_count: `{result.get('discovered_count')}`",
        f"- scan_capped: `{result.get('scan_capped')}`",
        (
            "- discovered_count_is_lower_bound: "
            f"`{result.get('discovered_count_is_lower_bound')}`"
        ),
        f"- would_exceed_threshold: `{result.get('would_exceed_threshold')}`",
        (
            "- missing_assessment_complete: "
            f"`{result.get('missing_assessment_complete')}`"
        ),
        (
            "- registration_unresolved_classification_count: "
            f"`{result.get('registration_unresolved_classification_count')}`"
        ),
        (
            "- registration_path_identity.conflict_count: "
            f"`{(result.get('registration_path_identity') or {}).get('conflict_count')}`"
        ),
        f"- proposed_insert_count: `{result.get('proposed_insert_count')}`",
        f"- inserted_count: `{result.get('inserted_count')}`",
        f"- inserted_file_ids: `{json.dumps(result.get('inserted_file_ids') or [])}`",
        f"- inserted_asset_ids: `{json.dumps(result.get('inserted_asset_ids') or [])}`",
        f"- skipped_existing_count: `{result.get('skipped_existing_count')}`",
        f"- conflict_count: `{result.get('conflict_count')}`",
        f"- skipped_changed_count: `{result.get('skipped_changed_count')}`",
        f"- skipped_missing_count: `{result.get('skipped_missing_count')}`",
        f"- registration_conflict_count: `{result.get('registration_conflict_count')}`",
        f"- unsupported_count: `{result.get('unsupported_count')}`",
        f"- unreadable_count: `{result.get('unreadable_count')}`",
        f"- audit_record_id: `{json.dumps(result.get('audit_record_id'))}`",
        f"- audit_status: `{result.get('audit_status')}`",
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


def _canonical_registration_scope(value: Any) -> str | None:
    if value is None:
        return None
    supplied = str(value)
    if supplied in {"", ".", ".\\"}:
        return None
    identity = canonicalize_relative_path(supplied)
    if supplied != identity.canonical_path:
        raise ValueError(
            "Registration scope must use canonical NFC Windows path spelling."
        )
    return identity.canonical_path


def _normalized_registration_profile(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("profile must be a string.")
    profile = unicodedata.normalize("NFC", value).strip().lower()
    if profile not in REGISTRATION_SUPPORTED_PROFILES:
        raise ValueError(
            "profile must be exactly 'fixture' or 'production'."
        )
    return profile


def _registration_database_path_evidence(path: str | Path) -> dict[str, Any]:
    supplied = Path(path)
    absolute = Path(os.path.abspath(supplied))
    resolved = absolute.resolve(strict=False)
    filesystem_identity: dict[str, int] | None = None
    try:
        details = os.stat(absolute, follow_symlinks=True)
        filesystem_identity = {
            "device": int(details.st_dev),
            "inode": int(details.st_ino),
            "file_type": int(stat.S_IFMT(details.st_mode)),
            "file_attributes": int(
                getattr(details, "st_file_attributes", 0) or 0
            ),
        }
    except OSError:
        pass
    return {
        "absolute_path": str(absolute),
        "resolved_path": str(resolved),
        "canonical_path_key": canonical_absolute_path_key(resolved),
        "exists": filesystem_identity is not None,
        "filesystem_identity": filesystem_identity,
    }


def registration_database_target_summary(
    target: dict[str, Any],
) -> dict[str, Any]:
    """Return the bounded, path-free public target classification.

    This is intentionally shared by every guarded writer.  The classifier
    contains private path and filesystem evidence needed for revalidation;
    callers presenting an operator-facing result must use this projection.
    """
    return {
        "classification_version": target["classification_version"],
        "requested_profile": target["requested_profile"],
        "target_kind": target["target_kind"],
        "is_production_target": target["is_production_target"],
        "profile_database_match": target["profile_database_match"],
        "match_basis": target["match_basis"],
    }


def _public_database_target_summary(
    target: dict[str, Any],
) -> dict[str, Any]:
    """Backward-compatible private spelling for existing registration code."""

    return registration_database_target_summary(target)


def _strict_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(
            f"{field_name} must be an explicit boolean value."
        )
    return value


def _normalized_provenance(
    value: Any,
    field_name: str,
    maximum_utf8_bytes: int,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    normalized_untrimmed = unicodedata.normalize("NFC", value)
    if any(
        not character.isprintable()
        or unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in normalized_untrimmed
    ):
        raise ValueError(
            f"{field_name} must contain only ordinary printable Unicode."
        )
    normalized = normalized_untrimmed.strip()
    if not normalized:
        raise ValueError(f"{field_name} must not be empty or whitespace-only.")
    length = len(normalized.encode("utf-8"))
    if length > maximum_utf8_bytes:
        raise ValueError(
            f"{field_name} exceeds its {maximum_utf8_bytes}-byte UTF-8 limit."
        )
    return normalized


def _normalized_preview_digest(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("preview_digest must be a string.")
    if (
        len(value) != 64
        or value != value.lower()
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(
            "preview_digest must be exactly 64 lowercase hexadecimal characters."
        )
    return value


def _canonical_json_sha256(value: Any) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _descriptor_readiness_facts(
    schema_guard: dict[str, Any],
) -> dict[str, Any]:
    plan = schema_guard.get("asset_identity_plan") or {}
    return {
        "schema_compatible": schema_guard.get("schema_compatible"),
        "files_schema_compatible": schema_guard.get(
            "files_schema_compatible"
        ),
        "missing_required_columns": list(
            schema_guard.get("missing_required_columns") or []
        ),
        "incompatible_columns": list(
            schema_guard.get("incompatible_columns") or []
        ),
        "file_id_generation_supported": schema_guard.get(
            "file_id_generation_supported"
        ),
        "asset_identity_schema_ready": schema_guard.get(
            "asset_identity_schema_ready"
        ),
        "asset_identity_backfill_required": schema_guard.get(
            "asset_identity_backfill_required"
        ),
        "asset_identity_migration_required": schema_guard.get(
            "asset_identity_migration_required"
        ),
        "asset_identity_schema_version": plan.get("schema_version"),
        "checkpoint_validation_version": (plan.get("schema") or {}).get("checkpoint_validation_version"),
        "guarded_recovery_active": bool(plan.get("guarded_recovery_active")),
        "asset_identity_total_files": plan.get("total_files"),
        "asset_identity_mapped_files": plan.get("mapped_files"),
        "asset_identity_missing_files": plan.get("missing_files"),
        "asset_identity_orphan_rows": plan.get("orphan_identity_rows"),
    }


def _registration_stat_evidence(
    details: os.stat_result,
) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "size_bytes": int(details.st_size),
        "mtime_ns": int(details.st_mtime_ns),
        "ctime_ns": int(details.st_ctime_ns),
        "file_attributes": int(
            getattr(details, "st_file_attributes", 0) or 0
        ),
    }


def _path_has_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    for component in (*reversed(absolute.parents), absolute):
        details = os.lstat(component)
        attributes = int(
            getattr(details, "st_file_attributes", 0) or 0
        )
        if stat.S_ISLNK(details.st_mode) or bool(attributes & 0x400):
            return True
    return False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
