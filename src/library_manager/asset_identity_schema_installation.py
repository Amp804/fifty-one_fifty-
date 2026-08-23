"""Guarded, schema-only installation for the canonical ``asset_identity.v1`` contract.

The preview descriptor is deliberately private: it binds path and filesystem
evidence needed to authorize a write, while every operator-facing result uses
the same bounded target projection as controlled registration.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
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
BACKUP_HASH_CHUNK_SIZE = 1024 * 1024
BACKUP_PAGE_BATCH_SIZE = 64
_OWNED_TEMPORARY_BACKUP_SUFFIXES = (
    ("database", ""),
    ("wal", "-wal"),
    ("shm", "-shm"),
    ("journal", "-journal"),
)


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
class _OwnedTemporaryBackupArtifact:
    role: str
    path: Path
    canonical_path_key: str
    reserved_identity: dict[str, int] | None
    proven_absent_at_reservation: bool


@dataclass(frozen=True)
class _OwnedTemporarySidecarObservation:
    role: str
    path: Path
    canonical_path_key: str
    parent_identity: dict[str, int]
    stable_filesystem_identity: dict[str, int]
    stat_evidence: dict[str, int]


@dataclass(frozen=True)
class _SealedTemporaryDatabaseEvidence:
    path: Path
    canonical_path_key: str
    parent_identity: dict[str, int]
    stable_filesystem_identity: dict[str, int]
    stat_evidence: dict[str, int]
    sha256: str


@dataclass
class _BackupRuntimeState:
    connection_retirement_failures: int = 0
    cursor_close_failures: int = 0
    sidecar_observation_failures: int = 0
    backup_connections_opened: int = 0
    backup_connections_retired: int = 0
    active_backup_connection_ids: set[int] = field(default_factory=set)
    backup_cursors_opened: int = 0
    backup_cursors_retired: int = 0
    active_backup_cursors: dict[int, tuple[int, Any | None]] = field(
        default_factory=dict
    )
    temporary_database_stat_evidence: dict[str, int] | None = None
    sidecar_observations: dict[
        str, list[_OwnedTemporarySidecarObservation]
    ] = field(default_factory=dict)


@dataclass(frozen=True)
class _BackupReservation:
    parent: Path
    resolved_parent: Path
    parent_identity: dict[str, int]
    artifact_nonce: str
    temporary_path: Path
    final_path: Path
    temporary_canonical_path_key: str
    final_canonical_path_key: str
    temporary_identity: dict[str, int]
    owned_temporary_artifacts: tuple[_OwnedTemporaryBackupArtifact, ...]
    runtime_state: _BackupRuntimeState
    classification: dict[str, Any]


class _TrackedTemporarySQLiteConnection:
    """Private connection view that registers every cursor it creates."""

    def __init__(
        self,
        connection: Any,
        reservation: _BackupReservation,
        cursor_tracker: Callable[[_BackupReservation, Any, Any], Any],
    ) -> None:
        self._connection = connection
        self._reservation = reservation
        self._cursor_tracker = cursor_tracker

    def _track(self, cursor: Any) -> Any:
        return self._cursor_tracker(self._reservation, self, cursor)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return self._track(self._connection.cursor(*args, **kwargs))

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._track(self._connection.execute(*args, **kwargs))

    def executemany(self, *args: Any, **kwargs: Any) -> Any:
        return self._track(self._connection.executemany(*args, **kwargs))

    def executescript(self, *args: Any, **kwargs: Any) -> Any:
        return self._track(self._connection.executescript(*args, **kwargs))

    def backup(self, target: Any, *args: Any, **kwargs: Any) -> Any:
        raw_target = (
            target._connection
            if isinstance(target, _TrackedTemporarySQLiteConnection)
            else target
        )
        return self._connection.backup(raw_target, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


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


def _artifact_stat_evidence(details: os.stat_result) -> dict[str, int]:
    """Return every reliably available stat field used to seal an artifact."""

    evidence = {
        **_object_identity(details),
        "mode": int(details.st_mode),
        "link_count": int(getattr(details, "st_nlink", 0) or 0),
        "size_bytes": int(details.st_size),
        "atime_ns": int(details.st_atime_ns),
        "mtime_ns": int(details.st_mtime_ns),
        "ctime_ns": int(details.st_ctime_ns),
    }
    birth_time_ns = getattr(details, "st_birthtime_ns", None)
    if birth_time_ns is not None:
        evidence["birth_time_ns"] = int(birth_time_ns)
    elif os.name == "nt":
        # Python 3.11 exposes Windows creation time through st_ctime_ns.
        evidence["creation_time_ns"] = int(details.st_ctime_ns)
    return evidence


def _stable_artifact_filesystem_identity(
    details: os.stat_result,
) -> dict[str, int]:
    """Return stable object identity, deliberately excluding mutable stat state."""

    evidence = _artifact_stat_evidence(details)
    return {
        key: evidence[key]
        for key in (
            "device",
            "inode",
            "file_type",
            "file_attributes",
            "link_count",
        )
    }


def _sidecar_complete_evidence_matches(
    observation: _OwnedTemporarySidecarObservation,
    *,
    path: Path,
    parent_identity: dict[str, int],
    details: os.stat_result,
) -> bool:
    return (
        observation.path == path
        and observation.canonical_path_key == canonical_absolute_path_key(path)
        and observation.parent_identity == parent_identity
        and observation.stable_filesystem_identity
        == _stable_artifact_filesystem_identity(details)
        and observation.stat_evidence == _artifact_stat_evidence(details)
    )


def _database_seal_matches(
    seal: _SealedTemporaryDatabaseEvidence,
    *,
    path: Path,
    parent_identity: dict[str, int],
    details: os.stat_result,
) -> bool:
    return (
        seal.path == path
        and seal.canonical_path_key == canonical_absolute_path_key(path)
        and seal.parent_identity == parent_identity
        and seal.stable_filesystem_identity
        == _stable_artifact_filesystem_identity(details)
        and seal.stat_evidence == _artifact_stat_evidence(details)
    )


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

    def _observe_owned_temporary_sidecars(
        self,
        reservation: _BackupReservation,
    ) -> tuple[_OwnedTemporarySidecarObservation, ...]:
        """Seal exact sidecars while the mutating SQLite connection remains open."""

        sealed: list[_OwnedTemporarySidecarObservation] = []
        try:
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity is not proven")
            for artifact in reservation.owned_temporary_artifacts[1:]:
                if (
                    artifact.path.parent != reservation.parent
                    or artifact.canonical_path_key
                    != canonical_absolute_path_key(artifact.path)
                ):
                    raise OSError("temporary sidecar path evidence changed")
                try:
                    details = os.lstat(artifact.path)
                except FileNotFoundError:
                    continue
                if (
                    os.path.islink(artifact.path)
                    or not stat.S_ISREG(details.st_mode)
                    or int(getattr(details, "st_file_attributes", 0) or 0)
                    & 0x400
                    or int(getattr(details, "st_nlink", 0) or 0) != 1
                    or not self._cleanup_parent_is_proven(reservation)
                ):
                    raise OSError("temporary sidecar identity is ambiguous")
                observation = _OwnedTemporarySidecarObservation(
                    role=artifact.role,
                    path=artifact.path,
                    canonical_path_key=artifact.canonical_path_key,
                    parent_identity=dict(reservation.parent_identity),
                    stable_filesystem_identity=(
                        _stable_artifact_filesystem_identity(details)
                    ),
                    stat_evidence=_artifact_stat_evidence(details),
                )
                prior = reservation.runtime_state.sidecar_observations.setdefault(
                    artifact.role, []
                )
                if any(
                    item.stable_filesystem_identity
                    != observation.stable_filesystem_identity
                    or item.path != observation.path
                    or item.canonical_path_key != observation.canonical_path_key
                    or item.parent_identity != observation.parent_identity
                    for item in prior
                ):
                    raise OSError("temporary sidecar identity changed")
                prior.append(observation)
                sealed.append(observation)
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity changed during observation")
        except BaseException:
            reservation.runtime_state.sidecar_observation_failures += 1
            return ()
        return tuple(sealed)

    def _validate_sidecars_after_connection_close(
        self,
        reservation: _BackupReservation,
        sealed: tuple[_OwnedTemporarySidecarObservation, ...],
    ) -> None:
        """Accept close-time disappearance; otherwise require the exact seal."""

        try:
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity is not proven")
            for observation in sealed:
                try:
                    details = os.lstat(observation.path)
                except FileNotFoundError:
                    continue
                if (
                    os.path.islink(observation.path)
                    or not stat.S_ISREG(details.st_mode)
                    or int(getattr(details, "st_file_attributes", 0) or 0)
                    & 0x400
                    or int(getattr(details, "st_nlink", 0) or 0) != 1
                    or not _sidecar_complete_evidence_matches(
                        observation,
                        path=observation.path,
                        parent_identity=reservation.parent_identity,
                        details=details,
                    )
                ):
                    raise OSError("temporary sidecar changed during close")
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity changed after close")
        except BaseException:
            reservation.runtime_state.sidecar_observation_failures += 1

    def _seal_temporary_database_after_connection_close(
        self,
        reservation: _BackupReservation,
    ) -> None:
        """Capture the mutable database only after a controlled handle retires."""

        try:
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity is not proven")
            details = os.lstat(reservation.temporary_path)
            if (
                not stat.S_ISREG(details.st_mode)
                or os.path.islink(reservation.temporary_path)
                or _object_identity(details) != reservation.temporary_identity
            ):
                raise OSError("temporary database identity is ambiguous")
            reservation.runtime_state.temporary_database_stat_evidence = (
                _artifact_stat_evidence(details)
            )
        except BaseException:
            reservation.runtime_state.sidecar_observation_failures += 1

    @staticmethod
    def _backup_retirement_is_proven(reservation: _BackupReservation) -> bool:
        state = reservation.runtime_state
        return bool(
            state.connection_retirement_failures == 0
            and state.cursor_close_failures == 0
            and state.sidecar_observation_failures == 0
            and not state.active_backup_connection_ids
            and not state.active_backup_cursors
            and state.backup_connections_opened
            == state.backup_connections_retired
            and state.backup_cursors_opened == state.backup_cursors_retired
        )

    def _require_backup_retirement_proven(
        self,
        reservation: _BackupReservation,
        stage: str,
    ) -> None:
        if not self._backup_retirement_is_proven(reservation):
            state = reservation.runtime_state
            raise BackupError(
                "backup_connection_retirement_unproven",
                stage,
                recovery_status="failed_cleanup_unproven",
                evidence={
                    "connection_retirement_failure_count": (
                        state.connection_retirement_failures
                    ),
                    "cursor_close_failure_count": state.cursor_close_failures,
                    "sidecar_observation_failure_count": (
                        state.sidecar_observation_failures
                    ),
                    "backup_connection_count": state.backup_connections_opened,
                    "retired_backup_connection_count": (
                        state.backup_connections_retired
                    ),
                    "active_backup_connection_count": len(
                        state.active_backup_connection_ids
                    ),
                    "backup_cursor_count": state.backup_cursors_opened,
                    "retired_backup_cursor_count": state.backup_cursors_retired,
                    "active_backup_cursor_count": len(
                        state.active_backup_cursors
                    ),
                },
            )

    @staticmethod
    def _register_backup_cursor(
        reservation: _BackupReservation,
        connection: Any,
        cursor: Any,
    ) -> Any:
        state = reservation.runtime_state
        state.backup_cursors_opened += 1
        cursor_handle_id = state.backup_cursors_opened
        state.active_backup_cursors[cursor_handle_id] = (id(connection), cursor)
        return cursor

    @staticmethod
    def _retire_backup_cursors(
        connection: Any,
        reservation: _BackupReservation,
    ) -> None:
        """Attempt each cursor close once without short-circuiting retirement."""

        state = reservation.runtime_state
        connection_id = id(connection)
        candidates = tuple(
            (cursor_handle_id, cursor)
            for cursor_handle_id, (owner_id, cursor) in state.active_backup_cursors.items()
            if owner_id == connection_id and cursor is not None
        )
        for cursor_handle_id, cursor in candidates:
            try:
                cursor.close()
            except BaseException:
                state.cursor_close_failures += 1
                continue
            current = state.active_backup_cursors.get(cursor_handle_id)
            if current is not None and current[0] == connection_id:
                del state.active_backup_cursors[cursor_handle_id]
                state.backup_cursors_retired += 1

    @staticmethod
    def _release_failed_backup_cursor_references(
        connection: Any,
        reservation: _BackupReservation,
    ) -> None:
        """Retain unresolved cursor tokens without retaining live OS handles."""

        state = reservation.runtime_state
        connection_id = id(connection)
        for cursor_handle_id, (owner_id, cursor) in tuple(
            state.active_backup_cursors.items()
        ):
            if owner_id == connection_id and cursor is not None:
                state.active_backup_cursors[cursor_handle_id] = (owner_id, None)

    def _close_backup_connection(
        self,
        connection: Any,
        reservation: _BackupReservation | None = None,
        *,
        observe_temporary_sidecars: bool = False,
    ) -> None:
        """Retire cursors/callbacks and close without replacing a primary error."""

        if reservation is not None:
            self._retire_backup_cursors(connection, reservation)
        sealed: tuple[_OwnedTemporarySidecarObservation, ...] = ()
        if observe_temporary_sidecars:
            if reservation is not None:
                try:
                    sealed = self._observe_owned_temporary_sidecars(reservation)
                except BaseException:
                    reservation.runtime_state.sidecar_observation_failures += 1
        progress_setter = getattr(connection, "set_progress_handler", None)
        if progress_setter is not None:
            try:
                progress_setter(None, 0)
            except BaseException:
                if reservation is not None:
                    reservation.runtime_state.connection_retirement_failures += 1
        trace_setter = getattr(connection, "set_trace_callback", None)
        if trace_setter is not None:
            try:
                trace_setter(None)
            except BaseException:
                if reservation is not None:
                    reservation.runtime_state.connection_retirement_failures += 1
        close_succeeded = False
        try:
            connection.close()
            close_succeeded = True
        except BaseException:
            if reservation is not None:
                reservation.runtime_state.connection_retirement_failures += 1
        finally:
            if reservation is not None and close_succeeded:
                connection_id = id(connection)
                if connection_id in reservation.runtime_state.active_backup_connection_ids:
                    reservation.runtime_state.active_backup_connection_ids.remove(
                        connection_id
                    )
                    reservation.runtime_state.backup_connections_retired += 1
            if reservation is not None:
                self._release_failed_backup_cursor_references(
                    connection, reservation
                )
        if observe_temporary_sidecars and reservation is not None and sealed:
            self._validate_sidecars_after_connection_close(reservation, sealed)
        if observe_temporary_sidecars and reservation is not None and close_succeeded:
            self._seal_temporary_database_after_connection_close(reservation)

    def _backup_connection(
        self,
        path: Path,
        mode: str,
        deadline: float,
        stage: str,
        *,
        reservation: _BackupReservation | None = None,
        immutable: bool = False,
    ) -> Any:
        """Open one backup handle with no wait beyond the absolute deadline."""

        conn: Any | None = None
        try:
            remaining = self._remaining_backup_seconds(deadline, stage)
            uri = path.resolve().as_uri() + f"?mode={mode}"
            if immutable:
                uri += "&immutable=1"
            raw_connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=remaining,
            )
            if reservation is not None:
                conn = _TrackedTemporarySQLiteConnection(
                    raw_connection,
                    reservation,
                    self._register_backup_cursor,
                )
                reservation.runtime_state.backup_connections_opened += 1
                reservation.runtime_state.active_backup_connection_ids.add(id(conn))
            else:
                conn = raw_connection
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
                self._close_backup_connection(
                    conn,
                    reservation,
                    observe_temporary_sidecars=bool(
                        reservation is not None
                        and canonical_absolute_path_key(path)
                        == reservation.temporary_canonical_path_key
                    ),
                )
            self._raise_backup_sqlite_error_if_expired(exc, deadline, stage)
            raise
        except BaseException:
            if conn is not None:
                self._close_backup_connection(
                    conn,
                    reservation,
                    observe_temporary_sidecars=bool(
                        reservation is not None
                        and canonical_absolute_path_key(path)
                        == reservation.temporary_canonical_path_key
                    ),
                )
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
        if not self._reservation_namespace_is_proven(reservation):
            raise BackupError(
                "backup_reservation_evidence_changed",
                "temporary_created",
                recovery_status="failed_cleanup_unproven",
            )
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

    @staticmethod
    def _owned_temporary_paths(temporary: Path) -> tuple[tuple[str, Path], ...]:
        return tuple(
            (role, Path(str(temporary) + suffix))
            for role, suffix in _OWNED_TEMPORARY_BACKUP_SUFFIXES
        )

    @staticmethod
    def _reservation_namespace_is_proven(reservation: _BackupReservation) -> bool:
        nonce = reservation.artifact_nonce
        if (
            len(nonce) != 32
            or nonce != nonce.lower()
            or any(character not in "0123456789abcdef" for character in nonce)
        ):
            return False
        expected_parent = Path(os.path.abspath(reservation.parent))
        expected_temporary = expected_parent / f".asset_identity_v1_{nonce}.tmp"
        expected_final = expected_parent / f"asset_identity_v1_preinstall_{nonce}.sqlite"
        if (
            reservation.parent != expected_parent
            or reservation.temporary_path != expected_temporary
            or reservation.final_path != expected_final
            or reservation.temporary_canonical_path_key
            != canonical_absolute_path_key(expected_temporary)
            or reservation.final_canonical_path_key
            != canonical_absolute_path_key(expected_final)
            or reservation.classification.get("lexical_absolute_parent")
            != str(expected_parent)
            or reservation.classification.get("canonical_parent_key")
            != canonical_absolute_path_key(expected_parent)
            or reservation.classification.get("resolved_parent")
            != str(reservation.resolved_parent)
            or reservation.classification.get("parent_filesystem_identity")
            != reservation.parent_identity
            or reservation.classification.get("allowed") is not True
            or reservation.classification.get("parent_reparse_free") is not True
            or any(
                reservation.classification.get(key) is not False
                for key in (
                    "repository_overlap",
                    "source_directory_overlap",
                    "configured_library_overlap",
                    "configured_database_or_sidecar_overlap",
                )
            )
        ):
            return False
        expected_artifacts = AssetIdentitySchemaInstaller._owned_temporary_paths(
            expected_temporary
        )
        if len(reservation.owned_temporary_artifacts) != len(expected_artifacts):
            return False
        for artifact, (role, expected_path) in zip(
            reservation.owned_temporary_artifacts, expected_artifacts
        ):
            if (
                artifact.role != role
                or artifact.path != expected_path
                or artifact.path.parent != expected_parent
                or artifact.canonical_path_key
                != canonical_absolute_path_key(expected_path)
                or not path_is_equal_or_beneath(expected_path, expected_parent)
                or canonical_absolute_path_key(expected_path)
                in {
                    reservation.final_canonical_path_key,
                    canonical_absolute_path_key(expected_parent),
                }
            ):
                return False
            if role == "database":
                if (
                    artifact.reserved_identity != reservation.temporary_identity
                    or artifact.proven_absent_at_reservation
                ):
                    return False
            elif artifact.reserved_identity is not None or not artifact.proven_absent_at_reservation:
                return False
        return True

    @staticmethod
    def _cleanup_parent_is_proven(reservation: _BackupReservation) -> bool:
        try:
            if not AssetIdentitySchemaInstaller._reservation_namespace_is_proven(
                reservation
            ):
                return False
            if _has_reparse_component(reservation.parent):
                return False
            if reservation.parent.resolve(strict=True) != reservation.resolved_parent:
                return False
            details = os.lstat(reservation.parent)
            return (
                stat.S_ISDIR(details.st_mode)
                and _object_identity(details) == reservation.parent_identity
                and canonical_absolute_path_key(reservation.parent)
                == reservation.classification["canonical_parent_key"]
            )
        except (OSError, KeyError, ValueError):
            return False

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
            owned_paths = self._owned_temporary_paths(temporary)
            if os.path.lexists(final) or any(
                os.path.lexists(path) for _role, path in owned_paths
            ):
                continue
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_BINARY", 0) or 0)
            flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
            try:
                descriptor = os.open(temporary, flags, 0o600)
            except FileExistsError:
                continue
            else:
                temporary_identity = _object_identity(os.fstat(descriptor))
                os.close(descriptor)
            try:
                reservation = _BackupReservation(
                    parent=parent,
                    resolved_parent=resolved_parent,
                    parent_identity=parent_identity,
                    artifact_nonce=artifact_nonce,
                    temporary_path=temporary,
                    final_path=final,
                    temporary_canonical_path_key=canonical_absolute_path_key(temporary),
                    final_canonical_path_key=canonical_absolute_path_key(final),
                    temporary_identity=temporary_identity,
                    owned_temporary_artifacts=tuple(
                        _OwnedTemporaryBackupArtifact(
                            role=role,
                            path=path,
                            canonical_path_key=canonical_absolute_path_key(path),
                            reserved_identity=(
                                temporary_identity
                                if role == "database"
                                else None
                            ),
                            proven_absent_at_reservation=role != "database",
                        )
                        for role, path in owned_paths
                    ),
                    runtime_state=_BackupRuntimeState(
                        temporary_database_stat_evidence=(
                            _artifact_stat_evidence(os.lstat(temporary))
                        )
                    ),
                    classification=classification,
                )
                self._revalidate_backup_reservation(reservation)
                return reservation
            except BaseException:
                self._cleanup_backup_temporary(reservation)
                raise
        raise BackupError("backup_name_reservation_exhausted", "not_started", recovery_status="failed_cleanup_proven")

    def _cleanup_backup_temporary(
        self,
        reservation: _BackupReservation | None,
        *,
        diagnostics: dict[str, Any] | None = None,
    ) -> str:
        """Remove only containment- and ownership-proven temporary artifacts."""

        cleanup_evidence: dict[str, Any] = {
            "cleanup_version": "asset-identity-backup-temporary-cleanup.v1",
            "candidate_count": len(_OWNED_TEMPORARY_BACKUP_SUFFIXES),
            "removed_roles": [],
            "proven_absent_roles": [],
            "failures": [],
            "diagnostics_truncated": False,
        }

        def fail(role: str, reason: str) -> None:
            if len(cleanup_evidence["failures"]) < len(
                _OWNED_TEMPORARY_BACKUP_SUFFIXES
            ):
                cleanup_evidence["failures"].append(
                    {"artifact_role": role, "reason": reason}
                )
            else:
                cleanup_evidence["diagnostics_truncated"] = True

        try:
            if reservation is None:
                cleanup_evidence["candidate_count"] = 0
            elif not self._backup_retirement_is_proven(reservation):
                if reservation.runtime_state.sidecar_observation_failures:
                    fail("reservation", "sidecar_observation_unproven")
                else:
                    fail("reservation", "connection_retirement_unproven")
            elif not self._cleanup_parent_is_proven(reservation):
                fail("reservation", "parent_or_namespace_evidence_unproven")
            else:
                published_identity_present = False
                if os.path.lexists(reservation.final_path) and os.path.lexists(
                    reservation.temporary_path
                ):
                    try:
                        published_identity_present = (
                            _object_identity(os.lstat(reservation.final_path))
                            == reservation.temporary_identity
                        )
                    except OSError:
                        fail("reservation", "published_identity_check_failed")
                        published_identity_present = True
                if published_identity_present:
                    fail("reservation", "published_backup_identity_present")
                elif not cleanup_evidence["failures"]:
                    # Sidecars are removed before the database.  Every candidate
                    # is a direct child derived from the exact reserved nonce;
                    # no directory scan or glob participates.
                    artifacts = tuple(reservation.owned_temporary_artifacts[1:]) + (
                        reservation.owned_temporary_artifacts[0],
                    )
                    for artifact in artifacts:
                        try:
                            details = os.lstat(artifact.path)
                        except FileNotFoundError:
                            cleanup_evidence["proven_absent_roles"].append(
                                artifact.role
                            )
                            continue
                        except OSError:
                            fail(artifact.role, "identity_read_failed")
                            continue
                        if (
                            os.path.islink(artifact.path)
                            or not stat.S_ISREG(details.st_mode)
                            or int(getattr(details, "st_file_attributes", 0) or 0)
                            & 0x400
                            or int(getattr(details, "st_nlink", 0) or 0) != 1
                        ):
                            fail(artifact.role, "artifact_identity_ambiguous")
                            continue
                        if artifact.role == "database":
                            observed_identity = _artifact_stat_evidence(details)
                            expected_identity = (
                                reservation.runtime_state.temporary_database_stat_evidence
                            )
                            if (
                                expected_identity is None
                                or artifact.reserved_identity
                                != _object_identity(details)
                                or observed_identity != expected_identity
                            ):
                                fail(artifact.role, "owned_identity_mismatch")
                                continue
                        else:
                            observations = reservation.runtime_state.sidecar_observations.get(
                                artifact.role, []
                            )
                            if not observations:
                                fail(artifact.role, "ownership_not_observed")
                                continue
                            sealed_observation = observations[-1]
                            if not _sidecar_complete_evidence_matches(
                                sealed_observation,
                                path=artifact.path,
                                parent_identity=reservation.parent_identity,
                                details=details,
                            ):
                                fail(artifact.role, "owned_identity_mismatch")
                                continue
                            observed_identity = _artifact_stat_evidence(details)
                        if (
                            not self._cleanup_parent_is_proven(reservation)
                            or artifact.path.parent != reservation.parent
                            or canonical_absolute_path_key(artifact.path)
                            != artifact.canonical_path_key
                        ):
                            fail(artifact.role, "containment_revalidation_failed")
                            continue
                        try:
                            current = os.lstat(artifact.path)
                            current_identity = _artifact_stat_evidence(current)
                            if current_identity != observed_identity:
                                fail(artifact.role, "identity_changed_before_remove")
                                continue
                            artifact.path.unlink()
                        except OSError:
                            fail(artifact.role, "remove_failed")
                            continue
                        if os.path.lexists(artifact.path):
                            fail(artifact.role, "removal_not_proven")
                        else:
                            cleanup_evidence["removed_roles"].append(artifact.role)
        except BaseException:
            fail("cleanup", "cleanup_internal_failure")

        status = (
            "failed_cleanup_proven"
            if not cleanup_evidence["failures"]
            else "failed_cleanup_unproven"
        )
        cleanup_evidence["status"] = status
        cleanup_evidence["removed_count"] = len(cleanup_evidence["removed_roles"])
        cleanup_evidence["proven_absent_count"] = len(
            cleanup_evidence["proven_absent_roles"]
        )
        cleanup_evidence["failure_count"] = len(cleanup_evidence["failures"])
        if diagnostics is not None:
            diagnostics.update(cleanup_evidence)
        return status

    @staticmethod
    def _read_hash_chunk(descriptor: int, size: int) -> bytes:
        return os.read(descriptor, size)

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

    def _copy_sqlite_backup(self, source: Path, reservation: _BackupReservation, deadline: float) -> None:
        self._check_backup_deadline(deadline, "temporary_created")
        self._revalidate_backup_reservation(reservation)
        source_conn: Any | None = None
        destination_conn: Any | None = None
        callback_count = 0
        try:
            source_conn = self._backup_connection(
                source,
                "ro",
                deadline,
                "copying",
                reservation=reservation,
            )
            destination_conn = self._backup_connection(
                reservation.temporary_path,
                "rw",
                deadline,
                "copying",
                reservation=reservation,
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
                self._close_backup_connection(
                    destination_conn,
                    reservation,
                    observe_temporary_sidecars=True,
                )
            if source_conn is not None:
                self._close_backup_connection(source_conn, reservation)
        self._require_backup_retirement_proven(reservation, "copying")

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

    def _stream_hash_and_seal_temporary_database(
        self,
        reservation: _BackupReservation,
        deadline: float,
        *,
        stage: str,
        fsync_file: bool,
    ) -> tuple[_SealedTemporaryDatabaseEvidence, int, int]:
        self._require_backup_retirement_proven(reservation, stage)
        self._revalidate_backup_reservation(reservation)
        # Windows requires a writable descriptor for fsync even though this
        # method never writes through it.
        flags = (os.O_RDWR if fsync_file else os.O_RDONLY) | int(
            getattr(os, "O_BINARY", 0) or 0
        )
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(reservation.temporary_path, flags)
        try:
            if _object_identity(os.fstat(descriptor)) != reservation.temporary_identity:
                raise BackupError(
                    "backup_temporary_replaced",
                    stage,
                    recovery_status="failed_cleanup_unproven",
                )
            expected_size = int(os.fstat(descriptor).st_size)
            digest = hashlib.sha256()
            total = 0
            chunks = 0
            while True:
                self._check_backup_deadline(deadline, stage)
                chunk = self._read_hash_chunk(descriptor, self._hash_chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                chunks += 1
                self._check_backup_deadline(deadline, stage)
            if total != expected_size or int(os.fstat(descriptor).st_size) != expected_size:
                raise BackupError(
                    "backup_size_changed_during_hash",
                    stage,
                    recovery_status="failed_cleanup_unproven",
                )
            if fsync_file:
                os.fsync(descriptor)
            final_details = os.fstat(descriptor)
            seal = _SealedTemporaryDatabaseEvidence(
                path=reservation.temporary_path,
                canonical_path_key=reservation.temporary_canonical_path_key,
                parent_identity=dict(reservation.parent_identity),
                stable_filesystem_identity=(
                    _stable_artifact_filesystem_identity(final_details)
                ),
                stat_evidence=_artifact_stat_evidence(final_details),
                sha256=digest.hexdigest(),
            )
        finally:
            os.close(descriptor)
        self._require_backup_retirement_proven(reservation, stage)
        self._revalidate_backup_reservation(reservation)
        current = os.lstat(reservation.temporary_path)
        if not _database_seal_matches(
            seal,
            path=reservation.temporary_path,
            parent_identity=reservation.parent_identity,
            details=current,
        ):
            raise BackupError(
                "backup_temporary_seal_mismatch",
                stage,
                recovery_status="failed_cleanup_unproven",
            )
        reservation.runtime_state.temporary_database_stat_evidence = dict(
            seal.stat_evidence
        )
        return seal, total, chunks

    def _hash_and_fsync_backup(self, reservation: _BackupReservation, deadline: float) -> dict[str, Any]:
        seal, total, chunks = self._stream_hash_and_seal_temporary_database(
            reservation,
            deadline,
            stage="hashing",
            fsync_file=True,
        )
        self._require_backup_retirement_proven(reservation, "hashing")
        directory_fsync = self._fsync_backup_directory(reservation.parent)
        return {
            "sha256": seal.sha256,
            "size_bytes": total,
            "hash_chunks": chunks,
            "directory_fsync": directory_fsync,
            "publication_seal": seal,
        }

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

    def _publish_backup(
        self,
        reservation: _BackupReservation,
        hash_evidence: dict[str, Any],
        deadline: float,
    ) -> dict[str, Any]:
        self._require_backup_retirement_proven(reservation, "publication")
        self._revalidate_backup_reservation(reservation)
        expected_seal = hash_evidence.get("publication_seal")
        if not isinstance(expected_seal, _SealedTemporaryDatabaseEvidence):
            raise BackupError(
                "backup_publication_seal_missing",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        current = os.lstat(reservation.temporary_path)
        if not _database_seal_matches(
            expected_seal,
            path=reservation.temporary_path,
            parent_identity=reservation.parent_identity,
            details=current,
        ):
            raise BackupError(
                "backup_publication_seal_mismatch",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        # Rehash immediately before publication.  The resulting complete stat
        # snapshot is the final seal, so atime changes caused by this read are
        # captured rather than ignored.
        final_seal, final_size, _chunks = (
            self._stream_hash_and_seal_temporary_database(
                reservation,
                deadline,
                stage="publication_sealing",
                fsync_file=False,
            )
        )
        if (
            final_seal.sha256 != hash_evidence.get("sha256")
            or final_size != hash_evidence.get("size_bytes")
        ):
            raise BackupError(
                "backup_publication_hash_mismatch",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        self._require_backup_retirement_proven(reservation, "publication")
        current = os.lstat(reservation.temporary_path)
        if not _database_seal_matches(
            final_seal,
            path=reservation.temporary_path,
            parent_identity=reservation.parent_identity,
            details=current,
        ):
            raise BackupError(
                "backup_publication_seal_mismatch",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        try:
            os.link(reservation.temporary_path, reservation.final_path, follow_symlinks=False)
        except FileExistsError as exc:
            raise BackupError("backup_destination_collision", "hashed", recovery_status="failed_cleanup_proven") from exc
        except OSError as exc:
            raise BackupError("backup_publication_failed", "hashed", recovery_status="failed_cleanup_proven") from exc
        temporary_after_link = os.lstat(reservation.temporary_path)
        final_after_link = os.lstat(reservation.final_path)
        if (
            _object_identity(temporary_after_link) != reservation.temporary_identity
            or _object_identity(final_after_link) != reservation.temporary_identity
            or _artifact_stat_evidence(temporary_after_link)
            != _artifact_stat_evidence(final_after_link)
        ):
            raise BackupError("backup_published_identity_mismatch", "hashed", recovery_status="failed_cleanup_unproven")
        post_link_temporary_evidence = _artifact_stat_evidence(
            temporary_after_link
        )
        post_link_final_evidence = _artifact_stat_evidence(final_after_link)
        directory_fsync = self._fsync_backup_directory(reservation.parent)
        self._require_backup_retirement_proven(reservation, "publication_unlink")
        if (
            _artifact_stat_evidence(os.lstat(reservation.temporary_path))
            != post_link_temporary_evidence
            or _artifact_stat_evidence(os.lstat(reservation.final_path))
            != post_link_final_evidence
        ):
            raise BackupError(
                "backup_published_evidence_changed",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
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
            "connection_retirement_proven": True,
        }

    def _create_verified_backup(self, source: Path, descriptor: dict[str, Any], facts: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        reservation: _BackupReservation | None = None
        state = "not_started"
        try:
            directory = Path(descriptor["backup_parent"]["lexical_absolute_parent"])
            reservation = self._reserve_backup_destination(source, directory)
            state = "temporary_created"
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
            return self._publish_backup(reservation, hashed, deadline)
        except BackupError as exc:
            cleanup_evidence: dict[str, Any] = {}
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
