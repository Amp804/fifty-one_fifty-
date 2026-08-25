"""Guarded, schema-only installation for the canonical ``asset_identity.v1`` contract.

The preview descriptor is deliberately private: it binds path and filesystem
evidence needed to authorize a write, while every operator-facing result uses
the same bounded target projection as controlled registration.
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
from typing import Any, Callable

from library_manager.asset_identity import (
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_coverage_connection,
    install_asset_identity_schema_in_transaction,
    plan_asset_identity_backfill,
)
from library_manager.config import AppConfig, REPO_ROOT, load_config
from library_manager.db.controlled_writer import (
    RegistrationDeadlineExceededError,
    capture_registration_database_identity,
    capture_registration_database_identity_connection,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    _normalized_provenance,
    _normalized_registration_profile,
    registration_database_target_summary,
)
from library_manager.path_identity import canonical_absolute_path_key, path_is_equal_or_beneath


SCHEMA_INSTALL_ACKNOWLEDGEMENT = "INSTALL_ASSET_IDENTITY_SCHEMA"
PREVIEW_VERSION = "asset-identity-schema-install-preview.v1"
INSTALLER_IMPLEMENTATION_VERSION = "asset-identity-schema-installer.v1"
OPERATION_ID_MAX_BYTES = 128
REQUESTED_BY_MAX_BYTES = 256
REASON_MAX_BYTES = 2048
DEFAULT_TIMEOUT_SECONDS = 120
MAX_TIMEOUT_SECONDS = 900
from library_manager.db.verified_sqlite_backup import (
    BACKUP_HASH_CHUNK_SIZE,
    BACKUP_PAGE_BATCH_SIZE,
    VerifiedSQLiteBackup,
    VerifiedSQLiteBackupError,
    VerifiedSQLiteBackupPolicy,
    _BackupReservation,
    _artifact_stat_evidence,
    _has_reparse_component,
    _object_identity,
    _stable_artifact_filesystem_identity,
)
class SchemaInstallationError(RuntimeError):
    pass



BackupError = VerifiedSQLiteBackupError

@dataclass(frozen=True)
class SchemaInstallationRequest:
    database_path: Path
    backup_directory: Path
    apply: bool = False
    preview_digest: str | None = None
    acknowledgement: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    profile: str = "production"


def _canonical_sha256(value: Any) -> str:
    serialized = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _normalized_digest(value: Any, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ValueError("preview_digest is required for apply.")
        return None
    if (
        not isinstance(value, str) or len(value) != 64 or value != value.lower()
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("preview_digest must be exactly 64 lowercase hexadecimal characters.")
    return value


def _normalized_timeout(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}.")
    return value


def _required_provenance(value: Any, field_name: str, maximum_utf8_bytes: int, required: bool) -> str | None:
    """Direct wrapper around the controlled-registration normalizer."""

    normalized = _normalized_provenance(value, field_name, maximum_utf8_bytes)
    if required and normalized is None:
        raise ValueError(f"{field_name} is required for apply.")
    return normalized


def _normalized_request_options(request: SchemaInstallationRequest, *, apply: bool) -> dict[str, Any]:
    """Validate all no-I/O authorization inputs before any writer resource."""

    return {
        "profile": _normalized_registration_profile(request.profile),
        "timeout_seconds": _normalized_timeout(request.timeout_seconds),
        "preview_digest": _normalized_digest(request.preview_digest, required=apply),
        "operation_id": _required_provenance(request.operation_id, "operation_id", OPERATION_ID_MAX_BYTES, apply),
        "requested_by": _required_provenance(request.requested_by, "requested_by", REQUESTED_BY_MAX_BYTES, apply),
        "reason": _required_provenance(request.reason, "reason", REASON_MAX_BYTES, apply),
    }


def _is_equal_or_beneath_any(candidate: Path, roots: list[Path]) -> bool:
    for root in roots:
        if path_is_equal_or_beneath(candidate, root):
            return True
        try:
            if path_is_equal_or_beneath(candidate.resolve(strict=False), root.resolve(strict=False)):
                return True
        except OSError:
            return True
    return False


def _backup_destination_classification(source: Path, directory: Path, config: AppConfig) -> dict[str, Any]:
    """Capture complete private parent/destination evidence before reservation."""

    parent = Path(os.path.abspath(directory))
    source_directory = source.resolve(strict=True).parent
    parent_exists = parent.exists()
    parent_details = os.lstat(parent) if parent_exists else None
    parent_is_directory = bool(parent_details and stat.S_ISDIR(parent_details.st_mode))
    parent_reparse_free = bool(parent_is_directory and not _has_reparse_component(parent))
    resolved_parent = parent.resolve(strict=True) if parent_reparse_free else None
    protected_database_targets = [
        Path(config.database.production_path),
        Path(str(config.database.production_path) + "-wal"),
        Path(str(config.database.production_path) + "-shm"),
        Path(str(config.database.production_path) + "-journal"),
    ]
    repository_overlap = _is_equal_or_beneath_any(parent, [REPO_ROOT])
    source_overlap = _is_equal_or_beneath_any(parent, [source_directory])
    library_overlap = _is_equal_or_beneath_any(parent, [Path(root.path) for root in config.library_roots])
    database_overlap = _is_equal_or_beneath_any(parent, protected_database_targets)
    allowed = bool(
        parent_is_directory
        and parent_reparse_free
        and resolved_parent is not None
        and not repository_overlap
        and not source_overlap
        and not library_overlap
        and not database_overlap
    )
    return {
        "lexical_absolute_parent": str(parent),
        "canonical_parent_key": canonical_absolute_path_key(parent),
        "resolved_parent": None if resolved_parent is None else str(resolved_parent),
        "parent_exists": parent_exists,
        "parent_is_directory": parent_is_directory,
        "parent_reparse_free": parent_reparse_free,
        "parent_filesystem_identity": None if parent_details is None else _object_identity(parent_details),
        "repository_overlap": repository_overlap,
        "source_directory_overlap": source_overlap,
        "configured_library_overlap": library_overlap,
        "configured_database_or_sidecar_overlap": database_overlap,
        "destination_type": "absent_unallocated",
        "existing_destination_collision": False,
        "temporary_destination_collision": False,
        "destination_policy": {
            "temporary_prefix": ".asset_identity_v1_",
            "final_prefix": "asset_identity_v1_preinstall_",
            "suffix": ".sqlite",
            "must_not_preexist": True,
            "same_directory_no_overwrite_publication": True,
        },
        "allowed": allowed,
    }


def _safe_backup_directory(source: Path, directory: Path, config: AppConfig) -> dict[str, Any]:
    classification = _backup_destination_classification(source, directory, config)
    if not classification["allowed"]:
        raise SchemaInstallationError("backup destination classification failed")
    return classification


def _target_summary_for_block(profile: str | None) -> dict[str, Any]:
    return registration_database_target_summary({
        "classification_version": "registration-database-target.v1",
        "requested_profile": profile, "target_kind": "unclassified",
        "is_production_target": False, "profile_database_match": False,
        "match_basis": None,
    })


def _schema_facts_from_connection(conn: sqlite3.Connection) -> dict[str, Any]:
    coverage = inspect_asset_identity_coverage_connection(conn)
    return {
        "schema_state": coverage["schema"],
        "schema_status": coverage["schema"]["schema_status"],
        "schema_ready": coverage["schema"]["schema_ready"],
        "files_rows": coverage["total_registered_records"],
        "identity_rows": coverage["identity_row_count"],
        "coverage_ready": coverage["coverage_ready"],
    }


class AssetIdentitySchemaInstaller:
    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        backup_page_batch_size: int = BACKUP_PAGE_BATCH_SIZE,
        hash_chunk_size: int = BACKUP_HASH_CHUNK_SIZE,
    ) -> None:
        self.config = config or load_config()
        self._clock = clock
        self._backup_page_batch_size = backup_page_batch_size
        self._hash_chunk_size = hash_chunk_size
        self._verified_backup = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".asset_identity_v1_",
                temporary_suffix=".tmp",
                published_prefix="asset_identity_v1_preinstall_",
                published_suffix=".sqlite",
                cleanup_version="asset-identity-backup-temporary-cleanup.v1",
                required_false_classification_fields=(
                    "repository_overlap",
                    "source_directory_overlap",
                    "configured_library_overlap",
                    "configured_database_or_sidecar_overlap",
                ),
            ),
            destination_classifier=lambda source, directory: _safe_backup_directory(
                source, directory, self.config
            ),
            clock=clock,
            backup_page_batch_size=backup_page_batch_size,
            hash_chunk_size=hash_chunk_size,
        )
    def __getattr__(self, name: str) -> Any:
        """Preserve reviewed private seams while composing generic mechanics."""

        backup = self.__dict__.get("_verified_backup")
        if backup is not None and name.startswith("_") and hasattr(backup, name):
            return getattr(backup, name)
        raise AttributeError(name)

    def _revalidate_target(self, request: SchemaInstallationRequest, options: dict[str, Any], *, stage: str) -> tuple[Path, dict[str, Any]]:
        """Classify the exact target again at every write boundary."""

        source = Path(request.database_path).resolve(strict=True)
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise SchemaInstallationError(f"target classification failed at {stage}")
        service = ControlledFileRegistrationService(ReadOnlySQLite(source), config=self.config)
        target = service._registration_database_target(options["profile"])
        if not target["is_production_target"] or not target["profile_database_match"]:
            raise SchemaInstallationError(f"target classification failed at {stage}")
        return source, target

    def _build_private_descriptor(self, request: SchemaInstallationRequest, options: dict[str, Any], *, stage: str, connection: sqlite3.Connection | None = None) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, Any]]:
        """Build the one canonical private authorization descriptor."""

        source, target = self._revalidate_target(request, options, stage=stage)
        backup_parent = _safe_backup_directory(
            source, request.backup_directory, self.config
        )
        if connection is None:
            plan = plan_asset_identity_backfill(ReadOnlySQLite(source, query_timeout_ms=options["timeout_seconds"] * 1000))
            schema_facts = {
                "schema_state": plan["schema"], "schema_status": plan["schema_status"],
                "schema_ready": plan["schema_ready"], "files_rows": plan["total_registered_records"],
                "identity_rows": plan["identity_row_count"], "coverage_ready": plan["coverage_ready"],
            }
            identity = capture_registration_database_identity(source)
        else:
            schema_facts = _schema_facts_from_connection(connection)
            identity = capture_registration_database_identity(source, connection=connection, connection_progress_handler_managed=True)
        descriptor = {
            "descriptor_version": PREVIEW_VERSION,
            "installer_implementation_version": INSTALLER_IMPLEMENTATION_VERSION,
            "asset_identity_schema": {
                "label": ASSET_IDENTITY_SCHEMA_LABEL, "version": ASSET_IDENTITY_SCHEMA_VERSION,
                "definition_fingerprint": asset_identity_schema_definition_fingerprint(),
            },
            "target_classification": target,
            "database_identity": identity,
            "existing_schema": schema_facts["schema_state"],
            "existing_counts": {"files_rows": schema_facts["files_rows"], "identity_rows": schema_facts["identity_rows"]},
            "expected_transition": {
                "schema_status_before": "absent", "schema_status_after": "ready",
                "coverage_ready_after": False, "identity_rows_after": 0,
            },
            "backup_parent": backup_parent,
            "provenance": {key: options[key] for key in ("operation_id", "requested_by", "reason")},
            # ``apply`` is not preview policy: it merely selects this method.
            # Binding it would make a preview created with apply=False unusable
            # by the corresponding apply request.
            "request_options": {"profile": options["profile"], "timeout_seconds": options["timeout_seconds"]},
        }
        return descriptor, source, target, schema_facts

    def _result(self, *, status: str, target_summary: dict[str, Any], preview_digest: str | None = None, failure_classification: str | None = None, schema_facts: dict[str, Any] | None = None, provenance: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        facts = schema_facts or {}
        result: dict[str, Any] = {
            "status": status, "database_written": False, "backup_created": False,
            "backup_verified": False, "schema_installed": False,
            "schema_state_before": facts.get("schema_status"), "schema_state_after": None,
            "identity_rows_before": facts.get("identity_rows"), "identity_rows_after": None,
            "files_rows_before": facts.get("files_rows"), "files_rows_after": None,
            "preview_digest": preview_digest, "failure_classification": failure_classification,
            "recovery_status": "not_started", "target_summary": target_summary,
            # Provenance is authorization evidence, not public operator output.
            # The complete normalized object remains in the private descriptor
            # and therefore changes the preview digest without leaking text.
            "provenance_bound": provenance is not None,
        }
        result.update(extra)
        backup = result.get("backup")
        if isinstance(backup, dict) and "cleanup_complete" in backup:
            result["backup_cleanup_complete"] = backup["cleanup_complete"]
            result["backup_cleanup_state"] = backup.get("cleanup_state")
        return result

    def preview(self, request: SchemaInstallationRequest) -> dict[str, Any]:
        try:
            options = _normalized_request_options(request, apply=False)
        except ValueError:
            return self._result(status="blocked", target_summary=_target_summary_for_block(None), failure_classification="invalid_request")
        try:
            descriptor, _source, target, facts = self._build_private_descriptor(request, options, stage="preview")
        except (OSError, SchemaInstallationError, ValueError):
            return self._result(status="blocked", target_summary=_target_summary_for_block(options["profile"]), failure_classification="target_or_backup_validation_failed", provenance={key: options[key] for key in ("operation_id", "requested_by", "reason")})
        digest = _canonical_sha256(descriptor)
        status = "already_installed" if facts["schema_status"] == "ready" else "installable" if facts["schema_status"] == "absent" else "requires_reconciliation"
        return self._result(status=status, target_summary=registration_database_target_summary(target), preview_digest=digest, schema_facts=facts, provenance=descriptor["provenance"], backup_readiness="safe_directory_verified")

    def apply(self, request: SchemaInstallationRequest) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _normalized_request_options(request, apply=True)
        except ValueError:
            return self._result(status="blocked", target_summary=_target_summary_for_block(None), failure_classification="invalid_request")
        if request.acknowledgement != SCHEMA_INSTALL_ACKNOWLEDGEMENT:
            return self._result(status="blocked", target_summary=_target_summary_for_block(options["profile"]), preview_digest=options["preview_digest"], failure_classification="acknowledgement_invalid", provenance={key: options[key] for key in ("operation_id", "requested_by", "reason")})
        try:
            descriptor, source, target, facts = self._build_private_descriptor(request, options, stage="apply_authorization")
        except (OSError, SchemaInstallationError, ValueError):
            return self._result(status="blocked", target_summary=_target_summary_for_block(options["profile"]), preview_digest=options["preview_digest"], failure_classification="target_or_backup_validation_failed", provenance={key: options[key] for key in ("operation_id", "requested_by", "reason")})
        fresh_digest = _canonical_sha256(descriptor)
        if fresh_digest != options["preview_digest"]:
            return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=fresh_digest, failure_classification="stale_preview", schema_facts=facts, provenance=descriptor["provenance"])
        if facts["schema_status"] == "ready":
            return self._result(status="already_installed", target_summary=registration_database_target_summary(target), preview_digest=fresh_digest, schema_facts=facts, provenance=descriptor["provenance"], schema_state_after="ready", identity_rows_after=facts["identity_rows"], files_rows_after=facts["files_rows"])
        if facts["schema_status"] != "absent":
            return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=fresh_digest, failure_classification="requires_reconciliation", schema_facts=facts, provenance=descriptor["provenance"])
        try:
            _source, target_before_backup = self._revalidate_target(request, options, stage="before_backup")
        except (OSError, SchemaInstallationError):
            return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=fresh_digest, failure_classification="target_revalidation_before_backup_failed", schema_facts=facts, provenance=descriptor["provenance"])
        if target_before_backup != descriptor["target_classification"]:
            return self._result(status="blocked", target_summary=registration_database_target_summary(target_before_backup), preview_digest=fresh_digest, failure_classification="target_changed_before_backup", schema_facts=facts, provenance=descriptor["provenance"])
        deadline = self._clock() + options["timeout_seconds"]
        try:
            backup = self._create_verified_backup(
                source, descriptor, facts, deadline=deadline
            )
        except BackupError as exc:
            return self._result(
                status="blocked",
                target_summary=registration_database_target_summary(target),
                preview_digest=fresh_digest,
                failure_classification=exc.classification,
                schema_facts=facts,
                provenance=descriptor["provenance"],
                backup_created=(
                    exc.state
                    in {
                        "temporary_created",
                        "copied",
                        "logically_verified",
                        "hashed",
                        "published_verified",
                    }
                    or exc.evidence.get("durable_backup_state")
                    in {"published", "published_verified"}
                ),
                backup_verified=exc.state == "published_verified",
                backup=exc.evidence,
                recovery_status=exc.recovery_status,
            )
        # Rebuild all mutable authorization evidence after the read-only copy.
        try:
            current_descriptor, source, target_before_writer, current_facts = self._build_private_descriptor(
                request, options, stage="before_writer_connection"
            )
        except (OSError, SchemaInstallationError, ValueError):
            return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=fresh_digest, failure_classification="target_revalidation_before_writer_failed", schema_facts=facts, provenance=descriptor["provenance"], backup_created=True, backup_verified=True, backup=backup, recovery_status="backup_verified_no_database_write")
        if current_descriptor != descriptor:
            return self._result(status="blocked", target_summary=registration_database_target_summary(target_before_writer), preview_digest=fresh_digest, failure_classification="source_changed_during_backup", schema_facts=current_facts, provenance=descriptor["provenance"], backup_created=True, backup_verified=True, backup=backup, recovery_status="backup_verified_restore_requires_separate_authorization")
        if backup.get("connection_retirement_proven") is not True:
            return self._result(
                status="blocked",
                target_summary=registration_database_target_summary(
                    target_before_writer
                ),
                preview_digest=fresh_digest,
                failure_classification="backup_connection_retirement_unproven",
                schema_facts=current_facts,
                provenance=descriptor["provenance"],
                backup_created=True,
                backup_verified=False,
                backup=backup,
                recovery_status="failed_cleanup_unproven",
            )
        uri = source.resolve().as_uri() + "?mode=rw"
        conn = self._open_writer_connection(
            uri, timeout=max(0.0, deadline - self._clock())
        )
        commit_attempted = False
        commit_error: BaseException | None = None
        commit_transaction_active: bool | None = None
        commit_recovery: dict[str, Any] | None = None
        try:
            if backup.get("connection_retirement_proven") is not True:
                raise SchemaInstallationError(
                    "backup connection retirement is unproven"
                )
            conn.set_progress_handler(lambda: 1 if self._clock() >= deadline else 0, 1_000)
            conn.execute("PRAGMA foreign_keys=ON")
            self._begin_writer_transaction(conn)
            try:
                current, _source, current_target, current_facts = self._build_private_descriptor(
                    request, options, stage="after_begin", connection=conn
                )
            except Exception:
                return self._rollback_blocked(
                    conn, target=target, digest=fresh_digest, facts=facts,
                    provenance=descriptor["provenance"],
                    classification="target_revalidation_after_begin_failed", backup=backup,
                )
            if current != descriptor:
                return self._rollback_blocked(conn, target=current_target, digest=fresh_digest, facts=current_facts, provenance=descriptor["provenance"], classification="descriptor_changed_after_begin", backup=backup)
            if backup.get("connection_retirement_proven") is not True:
                return self._rollback_blocked(
                    conn,
                    target=current_target,
                    digest=fresh_digest,
                    facts=current_facts,
                    provenance=descriptor["provenance"],
                    classification="backup_connection_retirement_unproven",
                    backup=backup,
                )
            installed = install_asset_identity_schema_in_transaction(conn)
            after = _schema_facts_from_connection(conn)
            try:
                source, target_before_commit = self._revalidate_target(
                    request, options, stage="before_commit"
                )
                stable_identity = capture_registration_database_identity(
                    source, connection=conn, connection_progress_handler_managed=True
                )
            except Exception:
                return self._rollback_blocked(
                    conn, target=target, digest=fresh_digest, facts=after,
                    provenance=descriptor["provenance"],
                    classification="target_revalidation_before_commit_failed", backup=backup,
                )
            if (target_before_commit != descriptor["target_classification"] or stable_identity["filesystem_identity"] != descriptor["database_identity"]["filesystem_identity"] or after["files_rows"] != facts["files_rows"] or after["identity_rows"] != 0 or after["schema_status"] != "ready" or not after["schema_ready"] or self._clock() >= deadline):
                return self._rollback_blocked(conn, target=target_before_commit, digest=fresh_digest, facts=after, provenance=descriptor["provenance"], classification="precommit_revalidation_failed", backup=backup)
            try:
                commit_attempted = True
                self._commit_writer(conn)
            except BaseException as exc:
                # A driver may report an error only after SQLite has durably
                # committed.  ``in_transaction`` is the only state we can use
                # before closing this failed writer; do not call that rollback
                # a recovery when it is already false.
                commit_error = exc
                commit_transaction_active = conn.in_transaction
                if commit_transaction_active:
                    commit_recovery = self._rollback_writer_safely(conn)
        except BaseException:
            if conn.in_transaction:
                self._rollback_writer_safely(conn)
            return self._result(status="blocked", target_summary=registration_database_target_summary(target_before_writer), preview_digest=fresh_digest, failure_classification="schema_installation_failed", schema_facts=facts, provenance=descriptor["provenance"], backup_created=True, backup_verified=True, backup=backup, recovery_status="rolled_back_backup_verified_restore_requires_separate_authorization")
        finally:
            try:
                conn.set_progress_handler(None, 0)
            except BaseException:
                pass
            try:
                conn.close()
            except BaseException:
                pass
        if commit_error is not None:
            return self._commit_error_result(
                source=source,
                descriptor=descriptor,
                facts=facts,
                target=target_before_writer,
                digest=fresh_digest,
                provenance=descriptor["provenance"],
                backup=backup,
                commit_attempted=commit_attempted,
                transaction_active=bool(commit_transaction_active),
                rollback_evidence=commit_recovery,
            )
        return self._result(status="installed", target_summary=registration_database_target_summary(target_before_commit), preview_digest=fresh_digest, schema_facts=facts, provenance=descriptor["provenance"], database_written=True, backup_created=True, backup_verified=True, backup=backup, schema_installed=True, schema_state_after=installed["schema_status"], identity_rows_after=after["identity_rows"], files_rows_after=after["files_rows"], recovery_status="committed")

    @staticmethod
    def _rollback_writer_safely(conn: sqlite3.Connection) -> dict[str, Any]:
        """Attempt rollback without allowing cleanup to replace the primary error."""

        try:
            conn.rollback()
        except BaseException:
            return {"rollback_attempted": True, "rollback_completed": False}
        return {"rollback_attempted": True, "rollback_completed": not conn.in_transaction}

    def _inspect_durable_commit_outcome(
        self,
        source: Path,
        descriptor: dict[str, Any],
        facts: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
        """Classify a failed commit using a fresh, query-only connection only."""

        try:
            reader = ReadOnlySQLite(source, query_timeout_ms=30_000)
            with reader.read_snapshot() as conn:
                durable = _schema_facts_from_connection(conn)
                identity = capture_registration_database_identity(
                    source,
                    connection=conn,
                    connection_progress_handler_managed=True,
                )
            expected_fingerprint = asset_identity_schema_definition_fingerprint()
            evidence = {
                "independent_read_only_inspection": "completed",
                "durable_schema_status": durable["schema_status"],
                "durable_files_rows": durable["files_rows"],
                "durable_identity_rows": durable["identity_rows"],
                "schema_definition_fingerprint": expected_fingerprint,
                "exact_schema_contract_verified": durable["schema_ready"],
                "durable_database_schema_fingerprint": identity["schema_fingerprint"],
            }
        except BaseException:
            return "commit_outcome_indeterminate", None, {
                "independent_read_only_inspection": "failed"
            }
        if (
            durable["schema_status"] == "ready"
            and durable["files_rows"] == facts["files_rows"]
            and durable["identity_rows"] == 0
            and not durable["coverage_ready"]
        ):
            return "commit_confirmed_after_error", durable, evidence
        if (
            durable["schema_status"] == facts["schema_status"]
            and durable["files_rows"] == facts["files_rows"]
            and durable["identity_rows"] == facts["identity_rows"]
        ):
            return "commit_not_applied", durable, evidence
        return "commit_outcome_indeterminate", durable, evidence

    def _commit_error_result(
        self,
        *,
        source: Path,
        descriptor: dict[str, Any],
        facts: dict[str, Any],
        target: dict[str, Any],
        digest: str,
        provenance: dict[str, Any],
        backup: dict[str, Any],
        commit_attempted: bool,
        transaction_active: bool,
        rollback_evidence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        outcome, durable, evidence = self._inspect_durable_commit_outcome(
            source, descriptor, facts
        )
        evidence = {
            "commit_attempted": commit_attempted,
            "writer_transaction_active_after_error": transaction_active,
            "rollback": rollback_evidence,
            **evidence,
        }
        if outcome == "commit_confirmed_after_error":
            assert durable is not None
            return self._result(
                status="recovery_required",
                target_summary=registration_database_target_summary(target),
                preview_digest=digest,
                failure_classification=outcome,
                schema_facts=durable,
                provenance=provenance,
                database_written=True,
                schema_installed=True,
                backup_created=True,
                backup_verified=True,
                backup=backup,
                schema_state_after="ready",
                identity_rows_after=durable["identity_rows"],
                files_rows_after=durable["files_rows"],
                recovery_status="commit_confirmed_after_error_backup_retained",
                commit_recovery=evidence,
            )
        if outcome == "commit_not_applied":
            return self._result(
                status="blocked",
                target_summary=registration_database_target_summary(target),
                preview_digest=digest,
                failure_classification=outcome,
                schema_facts=durable or facts,
                provenance=provenance,
                database_written=False,
                schema_installed=False,
                backup_created=True,
                backup_verified=True,
                backup=backup,
                recovery_status="commit_not_applied_backup_retained",
                commit_recovery=evidence,
            )
        return self._result(
            status="recovery_required",
            target_summary=registration_database_target_summary(target),
            preview_digest=digest,
            failure_classification="commit_outcome_indeterminate",
            schema_facts=durable or facts,
            provenance=provenance,
            database_written=None,
            schema_installed=None,
            backup_created=True,
            backup_verified=True,
            backup=backup,
            recovery_status="commit_outcome_indeterminate_backup_retained",
            commit_recovery=evidence,
        )

    def _capture_backup_source_identity(
        self,
        source: Path,
        reservation: _BackupReservation,
        deadline: float,
    ) -> dict[str, Any]:
        """Capture source identity through the same tracked retirement state."""

        connection = self._backup_connection(
            source,
            "ro",
            deadline,
            "source_identity",
            reservation=reservation,
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            identity = capture_registration_database_identity_connection(
                source,
                connection,
                deadline=deadline,
                clock=self._clock,
                connection_progress_handler_managed=True,
            )
        finally:
            self._close_backup_connection(connection, reservation)
        self._require_backup_retirement_proven(reservation, "source_identity")
        return identity
    def _verify_backup(self, reservation: _BackupReservation, descriptor: dict[str, Any], facts: dict[str, Any], deadline: float) -> dict[str, Any]:
        self._check_backup_deadline(deadline, "logical_verification")
        self._revalidate_backup_reservation(reservation)
        header_flags = os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0)
        header_flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        header_descriptor = os.open(reservation.temporary_path, header_flags)
        try:
            if _object_identity(os.fstat(header_descriptor)) != reservation.temporary_identity:
                raise BackupError("backup_temporary_replaced", "copied", recovery_status="failed_cleanup_unproven")
            header = os.read(header_descriptor, 16)
        finally:
            os.close(header_descriptor)
        if header != b"SQLite format 3\x00":
            raise BackupError("backup_header_invalid", "copied", recovery_status="failed_cleanup_proven")
        check = self._backup_connection(
            reservation.temporary_path,
            "ro",
            deadline,
            "logical_verification",
            reservation=reservation,
            immutable=(
                str(
                    descriptor["database_identity"]["schema_facts"][
                        "journal_mode"
                    ]
                ).lower()
                == "wal"
            ),
        )
        backup_identity: dict[str, Any] | None = None
        backup_facts: dict[str, Any] | None = None
        try:
            check.execute("PRAGMA query_only=ON")
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("backup_integrity_failed", "copied", recovery_status="failed_cleanup_proven")
            backup_identity = capture_registration_database_identity_connection(
                reservation.temporary_path,
                check,
                deadline=deadline,
                clock=self._clock,
                connection_progress_handler_managed=True,
            )
            backup_facts = _schema_facts_from_connection(check)
        except RegistrationDeadlineExceededError as exc:
            raise BackupError(
                "backup_deadline_exceeded",
                "logical_verification",
                recovery_status="failed_cleanup_proven",
            ) from exc
        except sqlite3.OperationalError as exc:
            self._raise_backup_sqlite_error_if_expired(
                exc, deadline, "logical_verification"
            )
            raise
        finally:
            self._close_backup_connection(
                check,
                reservation,
                observe_temporary_sidecars=True,
            )
        self._require_backup_retirement_proven(
            reservation, "logical_verification"
        )
        self._check_backup_deadline(deadline, "logical_verification")
        if backup_identity is None or backup_facts is None:
            raise BackupError(
                "backup_logical_verification_failed",
                "copied",
                recovery_status="failed_cleanup_proven",
            )
        expected_identity = descriptor["database_identity"]
        if (
            backup_identity["schema_fingerprint"] != expected_identity["schema_fingerprint"]
            or backup_identity["registration_state_facts"] != expected_identity["registration_state_facts"]
            or backup_facts["schema_status"] != facts["schema_status"]
            or backup_facts["files_rows"] != facts["files_rows"]
            or backup_facts["identity_rows"] != facts["identity_rows"]
        ):
            raise BackupError("backup_logical_verification_failed", "copied", recovery_status="failed_cleanup_proven")
        # Ensure it remains independently reopenable after all prior handles close.
        reopen = self._backup_connection(
            reservation.temporary_path,
            "ro",
            deadline,
            "reopen_verification",
            reservation=reservation,
            immutable=(
                str(
                    descriptor["database_identity"]["schema_facts"][
                        "journal_mode"
                    ]
                ).lower()
                == "wal"
            ),
        )
        try:
            reopen.execute("SELECT 1").fetchone()
            self._check_backup_deadline(deadline, "reopen_verification")
        finally:
            self._close_backup_connection(
                reopen,
                reservation,
                observe_temporary_sidecars=True,
            )
        self._require_backup_retirement_proven(
            reservation, "reopen_verification"
        )
        self._check_backup_deadline(deadline, "logical_verification")
        return {
            "sqlite_header_valid": True,
            "integrity_check_ok": True,
            "schema_fingerprint_matches": True,
            "registration_state_matches": True,
            "files_rows": facts["files_rows"],
            "identity_rows": facts["identity_rows"],
            "schema_state": facts["schema_status"],
            "reopen_verified": True,
        }
    def _create_verified_backup(self, source: Path, descriptor: dict[str, Any], facts: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        reservation: _BackupReservation | None = None
        published: dict[str, Any] | None = None
        state = "not_started"
        try:
            directory = Path(descriptor["backup_parent"]["lexical_absolute_parent"])
            self._check_backup_deadline(deadline, "destination_reservation")
            reservation = self._reserve_backup_destination(
                source, directory, deadline=deadline
            )
            state = "temporary_created"
            self._check_backup_deadline(deadline, "backup_start")
            try:
                source_identity = self._capture_backup_source_identity(
                    source, reservation, deadline
                )
            except RegistrationDeadlineExceededError as exc:
                raise BackupError(
                    "backup_deadline_exceeded", state,
                    recovery_status="failed_cleanup_proven",
                ) from exc
            if source_identity != descriptor["database_identity"]:
                raise BackupError(
                    "source_changed_before_backup", state,
                    recovery_status="failed_cleanup_proven",
                )
            self._copy_sqlite_backup(source, reservation, deadline)
            state = "copied"
            logical = self._verify_backup(reservation, descriptor, facts, deadline)
            state = "logically_verified"
            hashed = self._hash_and_fsync_backup(reservation, deadline)
            hashed["logical_verification"] = logical
            state = "hashed"
            try:
                published = self._publish_backup(reservation, hashed, deadline)
                state = "published_verified"
                self._verify_published_backup(
                    reservation, str(published["sha256"]), deadline
                )
                published["postpublication_verified"] = True
                return published
            except BackupError as exc:
                durable_state = self._published_durable_state(reservation)
                evidence = dict(exc.evidence)
                evidence["durable_backup_state"] = durable_state
                if (
                    state == "published_verified"
                    and isinstance(published, dict)
                ):
                    evidence.setdefault(
                        "temporary_cleanup",
                        published.get("temporary_cleanup", {}),
                    )
                    evidence.setdefault(
                        "cleanup_complete", published.get("cleanup_complete")
                    )
                    evidence.setdefault(
                        "cleanup_state", published.get("cleanup_state")
                    )
                if durable_state == "published":
                    evidence.setdefault("name", reservation.final_path.name)
                    evidence["published_name"] = reservation.final_path.name
                raise BackupError(
                    exc.classification,
                    state,
                    recovery_status=exc.recovery_status,
                    evidence=evidence,
                ) from exc
            except BaseException as exc:
                durable_state = self._published_durable_state(reservation)
                evidence = {"durable_backup_state": durable_state}
                if state == "published_verified" and isinstance(published, dict):
                    evidence["temporary_cleanup"] = published.get(
                        "temporary_cleanup", {}
                    )
                    evidence["cleanup_complete"] = published.get(
                        "cleanup_complete"
                    )
                    evidence["cleanup_state"] = published.get("cleanup_state")
                if durable_state == "published":
                    evidence["name"] = reservation.final_path.name
                    evidence["published_name"] = reservation.final_path.name
                raise BackupError(
                    (
                        "backup_postpublication_verification_failed"
                        if state == "published_verified"
                        else "backup_publication_failed"
                    ),
                    state,
                    recovery_status=(
                        "published_backup_retained"
                        if durable_state == "published"
                        else "failed_cleanup_proven"
                    ),
                    evidence=evidence,
                ) from exc
        except BackupError as exc:
            prior_cleanup = exc.evidence.get("temporary_cleanup")
            durable_state = exc.evidence.get("durable_backup_state")
            if (
                state == "published_verified"
                and durable_state == "published"
                and isinstance(prior_cleanup, dict)
            ):
                cleanup_evidence = dict(prior_cleanup)
                cleanup = "published_backup_retained"
            else:
                cleanup_evidence = {}
                cleanup = self._cleanup_backup_temporary(
                    reservation, diagnostics=cleanup_evidence
                )
            evidence = dict(exc.evidence)
            evidence.setdefault("backup_state", state)
            evidence["temporary_cleanup"] = cleanup_evidence
            raise BackupError(exc.classification, state, recovery_status=cleanup, evidence=evidence) from exc
        except BaseException as exc:
            cleanup_evidence = {}
            cleanup = self._cleanup_backup_temporary(
                reservation, diagnostics=cleanup_evidence
            )
            raise BackupError(
                "backup_failed",
                state,
                recovery_status=cleanup,
                evidence={
                    "backup_state": state,
                    "temporary_cleanup": cleanup_evidence,
                },
            ) from exc

    def _rollback_blocked(self, conn: sqlite3.Connection, *, target: dict[str, Any], digest: str, facts: dict[str, Any], provenance: dict[str, Any], classification: str, backup: dict[str, Any]) -> dict[str, Any]:
        conn.rollback()
        return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=digest, failure_classification=classification, schema_facts=facts, provenance=provenance, backup_created=True, backup_verified=True, backup=backup, recovery_status="rolled_back_backup_verified_restore_requires_separate_authorization")

    @staticmethod
    def _open_writer_connection(uri: str, *, timeout: float) -> sqlite3.Connection:
        """Small controlled seam for no-touch authorization regressions."""

        return sqlite3.connect(uri, uri=True, timeout=timeout)

    @staticmethod
    def _begin_writer_transaction(conn: sqlite3.Connection) -> None:
        """Execute the production writer transaction boundary."""

        conn.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _commit_writer(conn: sqlite3.Connection) -> None:
        """Controlled seam for proving a failed commit is never success."""

        conn.commit()
