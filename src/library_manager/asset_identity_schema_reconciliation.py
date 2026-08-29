"""One-trigger reconciliation for the historical pre-authorization v1 schema.

This module deliberately does not extend the normal schema installer.  It
recognizes one repository-proven source state, takes a verified SQLite backup,
revalidates that state under ``BEGIN IMMEDIATE``, and creates exactly the
current insert-authorization trigger.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping

from library_manager.asset_identity import (
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL,
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    ASSET_IDENTITY_TABLE_SQL,
    ASSET_IDENTITY_RETIREMENT_TABLE_SQL,
    _EXPECTED_ACTIVE_COLUMNS,
    _EXPECTED_OBJECT_NAMES,
    _EXPECTED_RETIREMENT_COLUMNS,
    _EXPECTED_TRIGGER_SQL,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_coverage_connection,
)
from library_manager.asset_identity_schema_installation import (
    AssetIdentitySchemaInstaller,
    BackupError,
    SchemaInstallationError,
    _canonical_sha256,
    _required_provenance,
    _safe_backup_directory,
    _target_summary_for_block,
)
from library_manager.config import AppConfig
from library_manager.db.controlled_writer import (
    capture_registration_database_identity,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.verified_sqlite_backup import (
    BACKUP_HASH_CHUNK_SIZE,
    BACKUP_PAGE_BATCH_SIZE,
    VerifiedSQLiteBackup,
    VerifiedSQLiteBackupPolicy,
)
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    _normalized_registration_profile,
    registration_database_target_summary,
)
from library_manager.path_identity import canonical_absolute_path_key


RECONCILIATION_ACKNOWLEDGEMENT = (
    "RECONCILE_ASSET_IDENTITY_INSERT_AUTHORIZATION"
)
RECONCILIATION_DESCRIPTOR_VERSION = (
    "asset-identity-insert-authorization-reconciliation.v1"
)
RECONCILIATION_IMPLEMENTATION_VERSION = (
    "asset-identity-insert-authorization-reconciler.v1"
)
HISTORICAL_SOURCE_COMMIT = "de8350df6dc2ed9b4595ca55e6bf02925580f9b3"
AUTHORIZATION_INTRODUCTION_COMMIT = (
    "a069bc52b6e685320b88f6d8dbf7d655934dd135"
)
HISTORICAL_SOURCE_DEFINITION_FINGERPRINT = (
    "921047eefb163cc1dbcd4d15759fbbbc3436508b7e0ea1bde3a3527021b4a263"
)
DEFAULT_TIMEOUT_SECONDS = 900
MAX_TIMEOUT_SECONDS = 86_400
REQUESTED_BY_MAX_BYTES = 256
REASON_MAX_BYTES = 2048


class AssetIdentitySchemaReconciliationError(RuntimeError):
    """A supported reconciliation could not safely continue."""


@dataclass(frozen=True)
class AssetIdentitySchemaReconciliationRequest:
    database_path: Path
    backup_directory: Path
    requested_by: str | None = None
    reason: str | None = None
    profile: str = "production"
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    apply: bool = False
    preview_digest: str | None = None
    acknowledgement: str | None = None


def _historical_source_schema_sql() -> str:
    return ";\n".join(
        (
            ASSET_IDENTITY_TABLE_SQL.strip(),
            ASSET_IDENTITY_RETIREMENT_TABLE_SQL.strip(),
            *(
                sql.strip()
                for name, (_, sql) in _EXPECTED_TRIGGER_SQL.items()
                if name != ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER
            ),
        )
    ) + ";\n"


def recognized_source_definition_fingerprint() -> str:
    """Reconstruct the exact canonical definition immediately before PR #53."""

    definition = {
        "label": ASSET_IDENTITY_SCHEMA_LABEL,
        "version": ASSET_IDENTITY_SCHEMA_VERSION,
        "canonical_schema_sql": _historical_source_schema_sql(),
        "expected_objects": [
            name
            for name in _EXPECTED_OBJECT_NAMES
            if name != ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER
        ],
        "active_columns": list(_EXPECTED_ACTIVE_COLUMNS),
        "retirement_columns": list(_EXPECTED_RETIREMENT_COLUMNS),
    }
    serialized = json.dumps(
        definition,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _trigger_sql_fingerprint() -> str:
    return hashlib.sha256(
        ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL.strip().encode("utf-8")
    ).hexdigest()


def _normalized_digest(value: Any, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ValueError("preview_digest is required for apply")
        return None
    if (
        type(value) is not str
        or len(value) != 64
        or value != value.lower()
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(
            "preview_digest must be exactly 64 lowercase hexadecimal characters"
        )
    return value


def _normalized_options(
    request: AssetIdentitySchemaReconciliationRequest,
    *,
    apply: bool,
) -> dict[str, Any]:
    timeout = request.timeout_seconds
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(
            f"timeout_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}"
        )
    return {
        "profile": _normalized_registration_profile(request.profile),
        "timeout_seconds": timeout,
        "requested_by": _required_provenance(
            request.requested_by,
            "requested_by",
            REQUESTED_BY_MAX_BYTES,
            True,
        ),
        "reason": _required_provenance(
            request.reason,
            "reason",
            REASON_MAX_BYTES,
            True,
        ),
        "preview_digest": _normalized_digest(
            request.preview_digest,
            required=apply,
        ),
    }


def _source_shape_recognized(schema: Mapping[str, Any]) -> bool:
    return bool(
        recognized_source_definition_fingerprint()
        == HISTORICAL_SOURCE_DEFINITION_FINGERPRINT
        and schema.get("schema_status") == "partial"
        and schema.get("schema_ready") is False
        and schema.get("missing_object_count") == 1
        and schema.get("missing_objects")
        == [ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER]
        and schema.get("missing_objects_truncated") is False
        and schema.get("exact_active_table_ready") is True
        and schema.get("exact_retirement_table_ready") is True
        and schema.get("files_table_exists") is True
        and schema.get("files_file_id_ready") is True
        and schema.get("files_path_guard_ready") is True
        and schema.get("files_index_collations_ready") is True
        and schema.get("files_index_write_program_ready") is True
        and schema.get("files_write_dependencies_ready") is True
        and schema.get("unique_asset_id_ready") is True
        and schema.get("retired_asset_id_reservation_ready") is True
        and schema.get("retired_file_id_reservation_ready") is True
        and schema.get("foreign_key_ready") is True
        and schema.get("immutability_triggers_ready") is True
        and schema.get("referential_integrity_triggers_ready") is True
        and schema.get("retirement_lifecycle_ready") is True
        and schema.get("controlled_insert_authorization_ready") is False
        and schema.get("incompatible_reason_count") == 0
        and schema.get("case_conflicting_object_count") == 0
        and schema.get("runtime_namespace_conflict_count") == 0
        and schema.get("attached_schema_alias_conflict_count") == 0
        and schema.get("unexpected_files_trigger_count") == 0
        and schema.get("unexpected_identity_trigger_count") == 0
        and not schema.get("inspection_errors")
    )


def _source_facts(conn: sqlite3.Connection) -> dict[str, Any]:
    coverage = inspect_asset_identity_coverage_connection(conn)
    schema = coverage["schema"]
    source_shape_recognized = _source_shape_recognized(schema)
    already_ready = bool(schema["schema_ready"])
    identity_rows = coverage["identity_row_count"]
    retirement_rows = coverage["retirement_row_count"]
    source_empty = identity_rows == 0 and retirement_rows == 0
    return {
        "schema_state": schema,
        "schema_status": schema["schema_status"],
        "schema_ready": schema["schema_ready"],
        "files_rows": coverage["total_registered_records"],
        "identity_rows": identity_rows,
        "retirement_rows": retirement_rows,
        "coverage_ready": coverage["coverage_ready"],
        "source_shape_recognized": source_shape_recognized,
        "source_empty": source_empty,
        "eligible": source_shape_recognized and source_empty,
        "already_ready": already_ready,
    }


def _source_proof(facts: Mapping[str, Any]) -> dict[str, Any]:
    schema = facts["schema_state"]
    return {
        "historical_source_commit": HISTORICAL_SOURCE_COMMIT,
        "authorization_introduction_commit": AUTHORIZATION_INTRODUCTION_COMMIT,
        "historical_source_definition_fingerprint": (
            HISTORICAL_SOURCE_DEFINITION_FINGERPRINT
        ),
        "reconstructed_source_definition_fingerprint": (
            recognized_source_definition_fingerprint()
        ),
        "recognized_historical_shape": facts["source_shape_recognized"],
        "exact_active_table": schema.get("exact_active_table_ready"),
        "exact_retirement_table": schema.get("exact_retirement_table_ready"),
        "supported_files_contract": bool(
            schema.get("files_file_id_ready")
            and schema.get("files_path_guard_ready")
            and schema.get("files_index_collations_ready")
            and schema.get("files_index_write_program_ready")
            and schema.get("files_write_dependencies_ready")
        ),
        "all_other_owned_contracts_exact": facts["source_shape_recognized"],
        "missing_objects": list(schema.get("missing_objects") or []),
        "unexpected_files_trigger_count": schema.get(
            "unexpected_files_trigger_count"
        ),
        "unexpected_identity_trigger_count": schema.get(
            "unexpected_identity_trigger_count"
        ),
        "case_conflicting_object_count": schema.get(
            "case_conflicting_object_count"
        ),
        "runtime_namespace_conflict_count": schema.get(
            "runtime_namespace_conflict_count"
        ),
    }


class AssetIdentityInsertAuthorizationReconciler(AssetIdentitySchemaInstaller):
    """Preview and apply only the exact pre-PR #53 to current-v1 transition."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        backup_page_batch_size: int = BACKUP_PAGE_BATCH_SIZE,
        hash_chunk_size: int = BACKUP_HASH_CHUNK_SIZE,
    ) -> None:
        super().__init__(
            config,
            clock=clock,
            backup_page_batch_size=backup_page_batch_size,
            hash_chunk_size=hash_chunk_size,
        )
        self._verified_backup = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".asset_identity_reconcile_",
                temporary_suffix=".tmp",
                published_prefix="asset_identity_v1_prereconcile_",
                published_suffix=".sqlite",
                cleanup_version=(
                    "asset-identity-reconciliation-temporary-cleanup.v1"
                ),
                required_false_classification_fields=(
                    "repository_overlap",
                    "source_directory_overlap",
                    "configured_library_overlap",
                    "configured_database_or_sidecar_overlap",
                ),
            ),
            destination_classifier=lambda source, directory: (
                _safe_backup_directory(source, directory, self.config)
            ),
            clock=clock,
            backup_page_batch_size=backup_page_batch_size,
            hash_chunk_size=hash_chunk_size,
        )

    def _revalidate_target(
        self,
        request: AssetIdentitySchemaReconciliationRequest,
        options: dict[str, Any],
        *,
        stage: str,
    ) -> tuple[Path, dict[str, Any]]:
        """Apply reconciliation-local production or fixture target rules.

        The generic installer intentionally accepts only the configured
        production target.  Reconciliation also supports disposable fixtures,
        but only when the requested path is the explicitly configured fixture
        path; an arbitrary non-production path is never sufficient.
        """

        source = Path(request.database_path).resolve(strict=True)
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise SchemaInstallationError(f"target classification failed at {stage}")

        service = ControlledFileRegistrationService(
            ReadOnlySQLite(source), config=self.config
        )
        target = service._registration_database_target(options["profile"])
        profile = options["profile"]

        if profile == "production":
            if not target["is_production_target"] or not target["profile_database_match"]:
                raise SchemaInstallationError(
                    f"target classification failed at {stage}"
                )
            return source, target

        if profile == "fixture":
            # A positively recognized production target cannot be relabeled as
            # a fixture.  Require exact equality with the configured fixture
            # target instead of treating every non-production path as valid.
            if target["is_production_target"]:
                raise SchemaInstallationError(
                    f"target classification failed at {stage}"
                )
            fixture = Path(self.config.database.fixture_path).resolve(strict=True)
            if not stat.S_ISREG(os.lstat(fixture).st_mode):
                raise SchemaInstallationError(
                    f"target classification failed at {stage}"
                )
            if (
                canonical_absolute_path_key(source)
                != canonical_absolute_path_key(fixture)
                or not target["profile_database_match"]
            ):
                raise SchemaInstallationError(
                    f"target classification failed at {stage}"
                )
            return source, target

        # ``_normalized_registration_profile`` currently rejects all other
        # values, but retain a local fail-closed branch for direct callers.
        raise SchemaInstallationError(f"target classification failed at {stage}")

    def _build_descriptor(
        self,
        request: AssetIdentitySchemaReconciliationRequest,
        options: Mapping[str, Any],
        *,
        stage: str,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, Any]]:
        source, target = self._revalidate_target(
            request,
            dict(options),
            stage=stage,
        )
        backup_parent = _safe_backup_directory(
            source,
            request.backup_directory,
            self.config,
        )
        if connection is None:
            reader = ReadOnlySQLite(
                source,
                query_timeout_ms=int(options["timeout_seconds"]) * 1000,
            )
            with reader.read_snapshot() as read_conn:
                facts = _source_facts(read_conn)
            identity = capture_registration_database_identity(source)
        else:
            facts = _source_facts(connection)
            identity = capture_registration_database_identity(
                source,
                connection=connection,
                connection_progress_handler_managed=True,
            )
        descriptor = {
            "descriptor_version": RECONCILIATION_DESCRIPTOR_VERSION,
            "implementation_version": RECONCILIATION_IMPLEMENTATION_VERSION,
            "database_identity": identity,
            "asset_identity_schema": {
                "label": ASSET_IDENTITY_SCHEMA_LABEL,
                "version": ASSET_IDENTITY_SCHEMA_VERSION,
                "current_definition_fingerprint": (
                    asset_identity_schema_definition_fingerprint()
                ),
            },
            "recognized_source": _source_proof(facts),
            "exact_target": {
                "object_name": ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                "object_type": "trigger",
                "canonical_sql_sha256": _trigger_sql_fingerprint(),
                "definition_source": (
                    "library_manager.asset_identity."
                    "ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL"
                ),
            },
            "existing_counts": {
                "files_rows": facts["files_rows"],
                "identity_rows": facts["identity_rows"],
                "retirement_rows": facts["retirement_rows"],
            },
            "expected_counts_after": {
                "files_rows": facts["files_rows"],
                "identity_rows": 0,
                "retirement_rows": 0,
            },
            "target_classification": target,
            "backup_parent": backup_parent,
            "provenance": {
                "requested_by": options["requested_by"],
                "reason": options["reason"],
            },
            "request_options": {
                "profile": options["profile"],
                "timeout_seconds": options["timeout_seconds"],
            },
        }
        return descriptor, source, target, facts

    @staticmethod
    def _result(
        status: str,
        *,
        descriptor: Mapping[str, Any] | None = None,
        preview_digest: str | None = None,
        target_summary: Mapping[str, Any] | None = None,
        failure_classification: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": status,
            "database_written": False,
            "backup_created": False,
            "backup_verified": False,
            "trigger_created": False,
            "preview_digest": preview_digest,
            "failure_classification": failure_classification,
            "target_summary": dict(target_summary or {}),
            "recovery_status": "not_started",
        }
        if descriptor is not None:
            result["descriptor"] = dict(descriptor)
            result["source_shape_recognized"] = bool(
                descriptor["recognized_source"]["recognized_historical_shape"]
            )
            result["identity_rows"] = descriptor["existing_counts"][
                "identity_rows"
            ]
            result["retirement_rows"] = descriptor["existing_counts"][
                "retirement_rows"
            ]
        result.update(extra)
        backup = result.get("backup")
        if isinstance(backup, Mapping):
            result["backup_cleanup_complete"] = backup.get("cleanup_complete")
            result["backup_cleanup_state"] = backup.get("cleanup_state")
        return result

    @staticmethod
    def _eligibility_failure(facts: Mapping[str, Any]) -> str | None:
        if facts["already_ready"]:
            return None
        if facts["source_shape_recognized"] and not facts["source_empty"]:
            return "reconciliation_source_not_empty"
        if not facts["source_shape_recognized"]:
            return "unsupported_reconciliation_source_state"
        return None

    def preview(
        self,
        request: AssetIdentitySchemaReconciliationRequest,
    ) -> dict[str, Any]:
        try:
            options = _normalized_options(request, apply=False)
        except ValueError:
            return self._result(
                "blocked",
                target_summary=_target_summary_for_block(None),
                failure_classification="invalid_request",
            )
        try:
            descriptor, _source, target, facts = self._build_descriptor(
                request,
                options,
                stage="preview",
            )
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            return self._result(
                "blocked",
                target_summary=_target_summary_for_block(options["profile"]),
                failure_classification="preview_inspection_failed",
            )
        digest = _canonical_sha256(descriptor)
        target_summary = registration_database_target_summary(target)
        if facts["already_ready"]:
            return self._result(
                "already_ready",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=target_summary,
            )
        failure = self._eligibility_failure(facts)
        if failure is not None:
            return self._result(
                "blocked",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=target_summary,
                failure_classification=failure,
            )
        return self._result(
            "eligible",
            descriptor=descriptor,
            preview_digest=digest,
            target_summary=target_summary,
            backup_readiness="safe_directory_verified",
        )

    def _after_backup(self) -> None:
        """Controlled concurrency seam; production behavior is intentionally empty."""

    def _after_writer_revalidation(self) -> None:
        """Controlled writer-exclusion seam; production behavior is empty."""

    @staticmethod
    def _create_authorization_trigger(conn: sqlite3.Connection) -> None:
        conn.execute(ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL)

    @staticmethod
    def _verify_after_create(
        conn: sqlite3.Connection,
        before: Mapping[str, Any],
    ) -> dict[str, Any]:
        after = _source_facts(conn)
        if (
            not after["schema_ready"]
            or after["schema_status"] != "ready"
            or after["files_rows"] != before["files_rows"]
            or after["identity_rows"] != 0
            or after["retirement_rows"] != 0
        ):
            raise AssetIdentitySchemaReconciliationError(
                "post-create exact schema verification failed"
            )
        return after

    @staticmethod
    def _open_fresh_facts(source: Path) -> dict[str, Any]:
        reader = ReadOnlySQLite(source, query_timeout_ms=30_000)
        with reader.read_snapshot() as conn:
            return _source_facts(conn)

    def _classify_durable_state(
        self,
        source: Path,
        expected: Mapping[str, Any],
    ) -> tuple[str, dict[str, Any] | None]:
        try:
            facts = self._open_fresh_facts(source)
        except BaseException:
            return "indeterminate", None
        counts_match = bool(
            facts["files_rows"] == expected["files_rows"]
            and facts["identity_rows"] == 0
            and facts["retirement_rows"] == 0
        )
        if facts["schema_ready"] and counts_match:
            return "applied_exact", facts
        if facts["source_shape_recognized"] and facts["source_empty"] and counts_match:
            return "source_exact", facts
        return "contradictory", facts

    def _rollback_after_backup(
        self,
        conn: sqlite3.Connection,
        *,
        source: Path,
        descriptor: Mapping[str, Any],
        target: Mapping[str, Any],
        digest: str,
        backup: Mapping[str, Any],
        classification: str,
    ) -> dict[str, Any]:
        rollback_completed = False
        try:
            conn.rollback()
            rollback_completed = not conn.in_transaction
        except BaseException:
            rollback_completed = False
        durable_state, _facts = self._classify_durable_state(
            source,
            descriptor["existing_counts"],
        )
        if not rollback_completed or durable_state != "source_exact":
            return self._result(
                "recovery_required",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=registration_database_target_summary(target),
                failure_classification="rollback_outcome_indeterminate",
                backup_created=True,
                backup_verified=True,
                backup=dict(backup),
                recovery_status="rollback_outcome_indeterminate_backup_retained",
                rollback_source_state=durable_state,
            )
        return self._result(
            "blocked",
            descriptor=descriptor,
            preview_digest=digest,
            target_summary=registration_database_target_summary(target),
            failure_classification=classification,
            backup_created=True,
            backup_verified=True,
            backup=dict(backup),
            recovery_status="rolled_back_exact_source_backup_retained",
            rollback_source_state=durable_state,
        )

    def _commit_outcome_result(
        self,
        *,
        source: Path,
        descriptor: Mapping[str, Any],
        target: Mapping[str, Any],
        digest: str,
        backup: Mapping[str, Any],
        commit_raised: bool,
    ) -> dict[str, Any]:
        durable_state, _facts = self._classify_durable_state(
            source,
            descriptor["existing_counts"],
        )
        common = {
            "descriptor": descriptor,
            "preview_digest": digest,
            "target_summary": registration_database_target_summary(target),
            "backup_created": True,
            "backup_verified": True,
            "backup": dict(backup),
            "durable_state": durable_state,
        }
        if durable_state == "applied_exact":
            if commit_raised:
                return self._result(
                    "recovery_required",
                    failure_classification="commit_confirmed_after_error",
                    database_written=True,
                    trigger_created=True,
                    recovery_status=(
                        "commit_confirmed_after_error_backup_retained"
                    ),
                    **common,
                )
            return self._result(
                "reconciled",
                database_written=True,
                trigger_created=True,
                recovery_status="committed",
                **common,
            )
        if durable_state == "source_exact":
            return self._result(
                "blocked" if commit_raised else "recovery_required",
                failure_classification=(
                    "commit_not_applied"
                    if commit_raised
                    else "postcommit_verification_not_applied"
                ),
                recovery_status="commit_not_applied_backup_retained",
                **common,
            )
        if durable_state == "contradictory":
            return self._result(
                "recovery_required",
                failure_classification="commit_outcome_contradictory",
                database_written=None,
                trigger_created=None,
                recovery_status="commit_outcome_contradictory_backup_retained",
                **common,
            )
        return self._result(
            "recovery_required",
            failure_classification="commit_outcome_indeterminate",
            database_written=None,
            trigger_created=None,
            recovery_status="commit_outcome_indeterminate_backup_retained",
            **common,
        )

    def _writer_phase_failure(
        self,
        *,
        conn: sqlite3.Connection | None,
        source: Path,
        descriptor: Mapping[str, Any],
        target: Mapping[str, Any],
        digest: str,
        backup: Mapping[str, Any],
        failure_phase: str,
        failure_classification: str,
    ) -> dict[str, Any]:
        """Classify a pre-commit writer failure without masking its evidence."""

        transaction_active: bool | None = None
        rollback_attempted = False
        rollback_completed = False
        if conn is not None:
            try:
                transaction_active = bool(conn.in_transaction)
            except BaseException:
                transaction_active = None
            if transaction_active is True:
                rollback_attempted = True
                try:
                    conn.rollback()
                    transaction_active = bool(conn.in_transaction)
                    rollback_completed = not transaction_active
                except BaseException:
                    rollback_completed = False

        durable_state, _facts = self._classify_durable_state(
            source,
            descriptor["existing_counts"],
        )
        common = {
            "descriptor": descriptor,
            "preview_digest": digest,
            "target_summary": registration_database_target_summary(target),
            "backup_created": True,
            "backup_verified": True,
            "backup": dict(backup),
            "failure_phase": failure_phase,
            "transaction_active_before_failure": (
                True if rollback_attempted else transaction_active
            ),
            "transaction_active": transaction_active,
            "rollback_attempted": rollback_attempted,
            "rollback_completed": rollback_completed,
            "durable_state": durable_state,
        }
        if (
            transaction_active is True
            and rollback_completed
            and durable_state == "source_exact"
        ) or (
            transaction_active is False and durable_state == "source_exact"
        ):
            return self._result(
                "blocked",
                failure_classification=failure_classification,
                recovery_status=(
                    "rolled_back_exact_source_backup_retained"
                    if rollback_attempted
                    else "backup_verified_no_database_write"
                ),
                **common,
            )
        return self._result(
            "recovery_required",
            failure_classification="rollback_outcome_indeterminate"
            if transaction_active is True
            else "writer_phase_outcome_indeterminate",
            recovery_status=(
                "rollback_outcome_indeterminate_backup_retained"
                if transaction_active is True
                else "backup_verified_outcome_indeterminate"
            ),
            **common,
        )

    def apply(
        self,
        request: AssetIdentitySchemaReconciliationRequest,
    ) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _normalized_options(request, apply=True)
        except ValueError:
            return self._result(
                "blocked",
                target_summary=_target_summary_for_block(None),
                failure_classification="invalid_request",
            )
        if request.acknowledgement != RECONCILIATION_ACKNOWLEDGEMENT:
            return self._result(
                "blocked",
                target_summary=_target_summary_for_block(options["profile"]),
                preview_digest=options["preview_digest"],
                failure_classification="acknowledgement_invalid",
            )
        try:
            descriptor, source, target, facts = self._build_descriptor(
                request,
                options,
                stage="apply_authorization",
            )
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            return self._result(
                "blocked",
                target_summary=_target_summary_for_block(options["profile"]),
                preview_digest=options["preview_digest"],
                failure_classification="apply_inspection_failed",
            )
        digest = _canonical_sha256(descriptor)
        target_summary = registration_database_target_summary(target)
        if facts["already_ready"]:
            return self._result(
                "already_ready",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=target_summary,
            )
        if digest != options["preview_digest"]:
            return self._result(
                "blocked",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=target_summary,
                failure_classification="stale_preview",
            )
        failure = self._eligibility_failure(facts)
        if failure is not None:
            return self._result(
                "blocked",
                descriptor=descriptor,
                preview_digest=digest,
                target_summary=target_summary,
                failure_classification=failure,
            )
        deadline = self._clock() + int(options["timeout_seconds"])
        watcher = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        watcher.execute("PRAGMA query_only=ON")
        watched_version = int(watcher.execute("PRAGMA data_version").fetchone()[0])
        try:
            try:
                backup = self._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=deadline,
                )
            except BackupError as exc:
                return self._result(
                    "blocked",
                    descriptor=descriptor,
                    preview_digest=digest,
                    target_summary=target_summary,
                    failure_classification=exc.classification,
                    backup_created=exc.state != "not_started",
                    backup_verified=exc.state == "published_verified",
                    backup=exc.evidence,
                    recovery_status=exc.recovery_status,
                )
            conn: sqlite3.Connection | None = None
            commit_raised = False
            try:
                failure_phase = "after_backup_callback"
                self._after_backup()
                failure_phase = "writer_connection_acquisition"
                uri = source.resolve().as_uri() + "?mode=rw"
                conn = self._open_writer_connection(
                    uri,
                    timeout=max(0.0, deadline - self._clock()),
                )
                failure_phase = "writer_transaction_setup"
                conn.set_progress_handler(
                    lambda: 1 if self._clock() >= deadline else 0,
                    1_000,
                )
                conn.execute("PRAGMA foreign_keys=ON")
                self._begin_writer_transaction(conn)
                if int(watcher.execute("PRAGMA data_version").fetchone()[0]) != watched_version:
                    return self._rollback_after_backup(
                        conn,
                        source=source,
                        descriptor=descriptor,
                        target=target,
                        digest=digest,
                        backup=backup,
                        classification="source_changed_after_backup",
                    )
                try:
                    current, _source, current_target, current_facts = (
                        self._build_descriptor(
                            request,
                            options,
                            stage="after_begin",
                            connection=conn,
                        )
                    )
                except BaseException:
                    return self._rollback_after_backup(
                        conn,
                        source=source,
                        descriptor=descriptor,
                        target=target,
                        digest=digest,
                        backup=backup,
                        classification="writer_held_source_revalidation_failed",
                    )
                if current != descriptor or not current_facts["eligible"]:
                    return self._rollback_after_backup(
                        conn,
                        source=source,
                        descriptor=descriptor,
                        target=current_target,
                        digest=digest,
                        backup=backup,
                        classification="writer_held_source_changed",
                    )
                failure_phase = "after_writer_revalidation"
                self._after_writer_revalidation()
                failure_phase = "trigger_creation_and_verification"
                try:
                    self._create_authorization_trigger(conn)
                    self._verify_after_create(conn, facts)
                except BaseException:
                    return self._rollback_after_backup(
                        conn,
                        source=source,
                        descriptor=descriptor,
                        target=current_target,
                        digest=digest,
                        backup=backup,
                        classification="reconciliation_transaction_failed",
                    )
                try:
                    self._commit_writer(conn)
                except BaseException:
                    commit_raised = True
                    if conn.in_transaction:
                        try:
                            conn.rollback()
                        except BaseException:
                            pass
            except BaseException:
                return self._writer_phase_failure(
                    conn=conn,
                    source=source,
                    descriptor=descriptor,
                    target=target,
                    digest=digest,
                    backup=backup,
                    failure_phase=failure_phase,
                    failure_classification="writer_phase_failed",
                )
            finally:
                try:
                    conn.set_progress_handler(None, 0)
                except BaseException:
                    pass
                try:
                    if conn is not None:
                        conn.close()
                except BaseException:
                    pass
            return self._commit_outcome_result(
                source=source,
                descriptor=descriptor,
                target=target,
                digest=digest,
                backup=backup,
                commit_raised=commit_raised,
            )
        finally:
            watcher.close()
