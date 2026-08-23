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
import math
import os
from pathlib import Path
import secrets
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
)
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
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
BACKUP_HASH_CHUNK_SIZE = 1024 * 1024
BACKUP_PAGE_BATCH_SIZE = 64


class SchemaInstallationError(RuntimeError):
    pass


class BackupError(SchemaInstallationError):
    """A failed backup whose ownership/cleanup state is known."""

    def __init__(
        self,
        classification: str,
        state: str,
        *,
        recovery_status: str,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        self.classification = classification
        self.state = state
        self.recovery_status = recovery_status
        self.evidence = evidence or {}
        super().__init__(classification)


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


@dataclass(frozen=True)
class _BackupReservation:
    parent: Path
    resolved_parent: Path
    parent_identity: dict[str, int]
    temporary_path: Path
    final_path: Path
    temporary_identity: dict[str, int]
    classification: dict[str, Any]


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


def _object_identity(details: os.stat_result) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "file_attributes": int(getattr(details, "st_file_attributes", 0) or 0),
    }


def _has_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    for component in (*reversed(absolute.parents), absolute):
        try:
            details = os.lstat(component)
        except OSError:
            return True
        if os.path.islink(component) or int(getattr(details, "st_file_attributes", 0) or 0) & 0x400:
            return True
    return False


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
                backup_created=exc.state in {"temporary_created", "copied", "logically_verified", "hashed", "published_verified"},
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
        uri = source.resolve().as_uri() + "?mode=rw"
        conn = self._open_writer_connection(
            uri, timeout=max(0.0, deadline - self._clock())
        )
        commit_attempted = False
        commit_error: BaseException | None = None
        commit_transaction_active: bool | None = None
        commit_recovery: dict[str, Any] | None = None
        try:
            conn.set_progress_handler(lambda: 1 if self._clock() >= deadline else 0, 1_000)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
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

    def _check_backup_deadline(self, deadline: float, stage: str) -> None:
        if self._clock() >= deadline:
            raise BackupError(
                "backup_deadline_exceeded", stage,
                recovery_status="failed_cleanup_proven",
            )

    def _remaining_backup_seconds(self, deadline: float, stage: str) -> float:
        self._check_backup_deadline(deadline, stage)
        remaining = deadline - self._clock()
        if remaining <= 0:
            self._check_backup_deadline(deadline, stage)
        return remaining

    def _backup_connection(self, path: Path, mode: str, deadline: float, stage: str) -> sqlite3.Connection:
        """Open one backup handle with no wait beyond the absolute deadline."""

        conn: sqlite3.Connection | None = None
        try:
            remaining = self._remaining_backup_seconds(deadline, stage)
            conn = sqlite3.connect(
                path.resolve().as_uri() + f"?mode={mode}",
                uri=True,
                timeout=remaining,
            )
            milliseconds = max(1, math.ceil(self._remaining_backup_seconds(deadline, stage) * 1000.0))
            conn.execute(f"PRAGMA busy_timeout={milliseconds}")
            conn.set_progress_handler(
                lambda: 1 if self._clock() >= deadline else 0,
                100,
            )
            self._check_backup_deadline(deadline, stage)
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            self._raise_backup_sqlite_error_if_expired(exc, deadline, stage)
            raise
        except BaseException:
            if conn is not None:
                conn.close()
            raise

    def _raise_backup_sqlite_error_if_expired(
        self, exc: sqlite3.Error, deadline: float, stage: str
    ) -> None:
        if self._clock() >= deadline and any(
            marker in str(exc).lower() for marker in ("busy", "locked", "interrupted")
        ):
            raise BackupError(
                "backup_deadline_exceeded", stage, recovery_status="failed_cleanup_proven"
            ) from exc

    def _revalidate_backup_reservation(self, reservation: _BackupReservation) -> None:
        if _has_reparse_component(reservation.parent):
            raise BackupError("backup_parent_reparse_detected", "temporary_created", recovery_status="failed_cleanup_proven")
        if reservation.parent.resolve(strict=True) != reservation.resolved_parent:
            raise BackupError("backup_parent_replaced", "temporary_created", recovery_status="failed_cleanup_proven")
        if _object_identity(os.lstat(reservation.parent)) != reservation.parent_identity:
            raise BackupError("backup_parent_replaced", "temporary_created", recovery_status="failed_cleanup_proven")
        if os.path.lexists(reservation.final_path):
            raise BackupError("backup_destination_collision", "temporary_created", recovery_status="failed_cleanup_proven")
        if (
            not os.path.lexists(reservation.temporary_path)
            or _object_identity(os.lstat(reservation.temporary_path)) != reservation.temporary_identity
        ):
            raise BackupError("backup_temporary_replaced", "temporary_created", recovery_status="failed_cleanup_unproven")

    def _reserve_backup_destination(self, source: Path, directory: Path) -> _BackupReservation:
        classification = _safe_backup_directory(source, directory, self.config)
        parent = Path(classification["lexical_absolute_parent"])
        resolved_parent = parent.resolve(strict=True)
        parent_identity = _object_identity(os.lstat(parent))
        reservation: _BackupReservation | None = None
        for _ in range(32):
            artifact_nonce = secrets.token_hex(16)
            temporary = parent / f".asset_identity_v1_{artifact_nonce}.tmp"
            final = parent / f"asset_identity_v1_preinstall_{artifact_nonce}.sqlite"
            if os.path.lexists(final) or os.path.lexists(temporary):
                continue
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_BINARY", 0) or 0)
            flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
            try:
                descriptor = os.open(temporary, flags, 0o600)
            except FileExistsError:
                continue
            else:
                os.close(descriptor)
            try:
                reservation = _BackupReservation(
                    parent=parent,
                    resolved_parent=resolved_parent,
                    parent_identity=parent_identity,
                    temporary_path=temporary,
                    final_path=final,
                    temporary_identity=_object_identity(os.lstat(temporary)),
                    classification=classification,
                )
                self._revalidate_backup_reservation(reservation)
                return reservation
            except BaseException:
                self._cleanup_backup_temporary(reservation)
                raise
        raise BackupError("backup_name_reservation_exhausted", "not_started", recovery_status="failed_cleanup_proven")

    def _cleanup_backup_temporary(self, reservation: _BackupReservation | None) -> str:
        if reservation is None:
            return "failed_cleanup_proven"
        try:
            if (
                os.path.lexists(reservation.temporary_path)
                and _object_identity(os.lstat(reservation.temporary_path)) == reservation.temporary_identity
            ):
                reservation.temporary_path.unlink()
                return "failed_cleanup_proven"
            return "failed_cleanup_unproven"
        except OSError:
            return "failed_cleanup_unproven"

    @staticmethod
    def _read_hash_chunk(descriptor: int, size: int) -> bytes:
        return os.read(descriptor, size)

    def _copy_sqlite_backup(self, source: Path, reservation: _BackupReservation, deadline: float) -> None:
        self._check_backup_deadline(deadline, "temporary_created")
        self._revalidate_backup_reservation(reservation)
        source_conn: sqlite3.Connection | None = None
        destination_conn: sqlite3.Connection | None = None
        callback_count = 0
        try:
            source_conn = self._backup_connection(source, "ro", deadline, "copying")
            destination_conn = self._backup_connection(
                reservation.temporary_path, "rw", deadline, "copying"
            )
            if _object_identity(os.lstat(reservation.temporary_path)) != reservation.temporary_identity:
                raise BackupError("backup_temporary_replaced", "temporary_created", recovery_status="failed_cleanup_unproven")

            def progress(_status: int, _remaining: int, _total: int) -> None:
                nonlocal callback_count
                callback_count += 1
                self._check_backup_deadline(deadline, "copying")
                if callback_count % 4 == 0:
                    self._revalidate_backup_reservation(reservation)

            source_conn.backup(
                destination_conn,
                pages=self._backup_page_batch_size,
                progress=progress,
                sleep=0.001,
            )
            self._check_backup_deadline(deadline, "copied")
            self._revalidate_backup_reservation(reservation)
        except sqlite3.OperationalError as exc:
            self._raise_backup_sqlite_error_if_expired(exc, deadline, "copying")
            raise
        finally:
            if destination_conn is not None:
                try:
                    destination_conn.set_progress_handler(None, 0)
                except BaseException:
                    pass
                destination_conn.close()
            if source_conn is not None:
                try:
                    source_conn.set_progress_handler(None, 0)
                except BaseException:
                    pass
                source_conn.close()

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
            reservation.temporary_path, "ro", deadline, "logical_verification"
        )
        try:
            check.execute("PRAGMA query_only=ON")
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("backup_integrity_failed", "copied", recovery_status="failed_cleanup_proven")
        except sqlite3.OperationalError as exc:
            self._raise_backup_sqlite_error_if_expired(
                exc, deadline, "logical_verification"
            )
            raise
        finally:
            check.set_progress_handler(None, 0)
            check.close()
        self._check_backup_deadline(deadline, "logical_verification")
        try:
            backup_identity = capture_registration_database_identity(
                reservation.temporary_path,
                deadline=deadline,
                clock=self._clock,
            )
        except RegistrationDeadlineExceededError as exc:
            raise BackupError(
                "backup_deadline_exceeded",
                "logical_verification",
                recovery_status="failed_cleanup_proven",
            ) from exc
        self._check_backup_deadline(deadline, "logical_verification")
        remaining_ms = max(
            1, math.ceil(self._remaining_backup_seconds(deadline, "logical_verification") * 1000.0)
        )
        try:
            backup_plan = plan_asset_identity_backfill(
                ReadOnlySQLite(
                    reservation.temporary_path,
                    query_timeout_ms=remaining_ms,
                    operation_deadline=time.monotonic() + (remaining_ms / 1000.0),
                )
            )
        except QueryTimeoutError as exc:
            if self._clock() >= deadline:
                raise BackupError(
                    "backup_deadline_exceeded",
                    "logical_verification",
                    recovery_status="failed_cleanup_proven",
                ) from exc
            raise
        self._check_backup_deadline(deadline, "logical_verification")
        expected_identity = descriptor["database_identity"]
        if (
            backup_identity["schema_fingerprint"] != expected_identity["schema_fingerprint"]
            or backup_identity["registration_state_facts"] != expected_identity["registration_state_facts"]
            or backup_plan["schema_status"] != facts["schema_status"]
            or backup_plan["total_registered_records"] != facts["files_rows"]
            or backup_plan["identity_row_count"] != facts["identity_rows"]
        ):
            raise BackupError("backup_logical_verification_failed", "copied", recovery_status="failed_cleanup_proven")
        # Ensure it remains independently reopenable after all prior handles close.
        reopen = self._backup_connection(
            reservation.temporary_path, "ro", deadline, "reopen_verification"
        )
        try:
            reopen.execute("SELECT 1").fetchone()
            self._check_backup_deadline(deadline, "reopen_verification")
        finally:
            reopen.set_progress_handler(None, 0)
            reopen.close()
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

    def _hash_and_fsync_backup(self, reservation: _BackupReservation, deadline: float) -> dict[str, Any]:
        self._revalidate_backup_reservation(reservation)
        # Windows requires a writable descriptor for fsync even though this
        # method never writes through it.
        flags = os.O_RDWR | int(getattr(os, "O_BINARY", 0) or 0)
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(reservation.temporary_path, flags)
        try:
            if _object_identity(os.fstat(descriptor)) != reservation.temporary_identity:
                raise BackupError("backup_temporary_replaced", "logically_verified", recovery_status="failed_cleanup_unproven")
            expected_size = int(os.fstat(descriptor).st_size)
            digest = hashlib.sha256()
            total = 0
            chunks = 0
            while True:
                self._check_backup_deadline(deadline, "hashing")
                chunk = self._read_hash_chunk(descriptor, self._hash_chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                chunks += 1
                self._check_backup_deadline(deadline, "hashing")
            if total != expected_size or int(os.fstat(descriptor).st_size) != expected_size:
                raise BackupError("backup_size_changed_during_hash", "logically_verified", recovery_status="failed_cleanup_proven")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self._revalidate_backup_reservation(reservation)
        directory_fsync = self._fsync_backup_directory(reservation.parent)
        return {"sha256": digest.hexdigest(), "size_bytes": total, "hash_chunks": chunks, "directory_fsync": directory_fsync}

    @staticmethod
    def _fsync_backup_directory(parent: Path) -> str:
        try:
            directory_descriptor = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
                return "supported"
            finally:
                os.close(directory_descriptor)
        except OSError:
            return "unsupported"

    def _publish_backup(self, reservation: _BackupReservation, hash_evidence: dict[str, Any]) -> dict[str, Any]:
        self._revalidate_backup_reservation(reservation)
        try:
            os.link(reservation.temporary_path, reservation.final_path, follow_symlinks=False)
        except FileExistsError as exc:
            raise BackupError("backup_destination_collision", "hashed", recovery_status="failed_cleanup_proven") from exc
        except OSError as exc:
            raise BackupError("backup_publication_failed", "hashed", recovery_status="failed_cleanup_proven") from exc
        final_identity = _object_identity(os.lstat(reservation.final_path))
        if final_identity != reservation.temporary_identity:
            raise BackupError("backup_published_identity_mismatch", "hashed", recovery_status="failed_cleanup_unproven")
        directory_fsync = self._fsync_backup_directory(reservation.parent)
        try:
            reservation.temporary_path.unlink()
        except OSError:
            # The final hard link is verified.  A retained owned temporary is
            # recoverable debris, not a reason to misclassify publication.
            pass
        return {
            "backup_state": "published_verified",
            "name": reservation.final_path.name,
            "sha256": hash_evidence["sha256"],
            "size_bytes": hash_evidence["size_bytes"],
            "logical_verification": hash_evidence["logical_verification"],
            "directory_fsync": directory_fsync,
        }

    def _create_verified_backup(self, source: Path, descriptor: dict[str, Any], facts: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        reservation: _BackupReservation | None = None
        state = "not_started"
        try:
            directory = Path(descriptor["backup_parent"]["lexical_absolute_parent"])
            reservation = self._reserve_backup_destination(source, directory)
            state = "temporary_created"
            try:
                source_identity = capture_registration_database_identity(
                    source, deadline=deadline, clock=self._clock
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
            return self._publish_backup(reservation, hashed)
        except BackupError as exc:
            cleanup = self._cleanup_backup_temporary(reservation)
            evidence = dict(exc.evidence)
            evidence.setdefault("backup_state", state)
            raise BackupError(exc.classification, state, recovery_status=cleanup, evidence=evidence) from exc
        except BaseException as exc:
            cleanup = self._cleanup_backup_temporary(reservation)
            raise BackupError("backup_failed", state, recovery_status=cleanup) from exc

    def _rollback_blocked(self, conn: sqlite3.Connection, *, target: dict[str, Any], digest: str, facts: dict[str, Any], provenance: dict[str, Any], classification: str, backup: dict[str, Any]) -> dict[str, Any]:
        conn.rollback()
        return self._result(status="blocked", target_summary=registration_database_target_summary(target), preview_digest=digest, failure_classification=classification, schema_facts=facts, provenance=provenance, backup_created=True, backup_verified=True, backup=backup, recovery_status="rolled_back_backup_verified_restore_requires_separate_authorization")

    @staticmethod
    def _open_writer_connection(uri: str, *, timeout: float) -> sqlite3.Connection:
        """Small controlled seam for no-touch authorization regressions."""

        return sqlite3.connect(uri, uri=True, timeout=timeout)

    @staticmethod
    def _commit_writer(conn: sqlite3.Connection) -> None:
        """Controlled seam for proving a failed commit is never success."""

        conn.commit()
