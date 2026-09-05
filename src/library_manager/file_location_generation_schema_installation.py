"""Preview-first installer for ``file_location_namespace_generation.v1``."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping

from library_manager.asset_identity import (
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_schema_connection,
)
from library_manager.asset_identity_schema_installation import (
    OPERATION_ID_MAX_BYTES,
    REASON_MAX_BYTES,
    REQUESTED_BY_MAX_BYTES,
    SchemaInstallationError,
    _backup_destination_classification,
    _canonical_sha256,
    _normalized_digest,
    _required_provenance,
    _target_summary_for_block,
)
from library_manager.config import AppConfig, load_config
from library_manager.db.controlled_writer import (
    capture_registration_database_identity,
    capture_registration_database_identity_connection,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.verified_sqlite_backup import (
    BACKUP_HASH_CHUNK_SIZE,
    BACKUP_PAGE_BATCH_SIZE,
    VerifiedSQLiteBackup,
    VerifiedSQLiteBackupError,
    VerifiedSQLiteBackupPolicy,
)
from library_manager.file_location_generation import (
    FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL,
    FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
    FileLocationNamespaceGenerationError,
    file_location_namespace_generation_definition_fingerprint,
    inspect_file_location_namespace_generation_connection,
    install_file_location_namespace_generation_in_transaction,
)
from library_manager.guarded_operation_checkpoint import (
    inspect_guarded_operation_checkpoint_schema_connection,
)
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    _normalized_registration_profile,
    registration_database_target_summary,
)
from library_manager.path_identity import canonical_absolute_path_key


FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT = (
    "INSTALL_FILE_LOCATION_NAMESPACE_GENERATION"
)
PREVIEW_VERSION = "file-location-namespace-generation-install-preview.v1"
INSTALLER_IMPLEMENTATION = "library_manager.file_location_namespace_generation"
DEFAULT_TIMEOUT_SECONDS = 900
MAX_TIMEOUT_SECONDS = 86_400


@dataclass(frozen=True)
class FileLocationNamespaceGenerationInstallationRequest:
    database_path: Path
    backup_directory: Path
    profile: str
    apply: bool = False
    preview_digest: str | None = None
    acknowledgement: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _options(
    request: FileLocationNamespaceGenerationInstallationRequest, *, apply: bool
) -> dict[str, Any]:
    if type(request.timeout_seconds) is not int or not 1 <= request.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError("timeout_seconds is outside the bounded installer range")
    return {
        "profile": _normalized_registration_profile(request.profile),
        "timeout_seconds": request.timeout_seconds,
        "preview_digest": _normalized_digest(request.preview_digest, required=apply),
        "operation_id": _required_provenance(request.operation_id, "operation_id", OPERATION_ID_MAX_BYTES, apply),
        "requested_by": _required_provenance(request.requested_by, "requested_by", REQUESTED_BY_MAX_BYTES, apply),
        "reason": _required_provenance(request.reason, "reason", REASON_MAX_BYTES, apply),
    }


def _source_journal_mode(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA journal_mode").fetchone()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise SchemaInstallationError("source journal mode inspection failed")
    return row[0].strip().lower()


def _backup_classification(source: Path, directory: Path, config: AppConfig) -> dict[str, Any]:
    result = _backup_destination_classification(source, directory, config)
    result["destination_policy"] = {
        "temporary_prefix": ".file_location_namespace_generation_",
        "final_prefix": "file_location_namespace_generation_preinstall_",
        "suffix": ".sqlite",
        "must_not_preexist": True,
    }
    return result


def _logical_state(conn: sqlite3.Connection) -> dict[str, Any]:
    files_row = conn.execute(
        "SELECT COUNT(*) AS row_count FROM main.files"
    ).fetchone()
    return {
        "sqlite": {"journal_mode": _source_journal_mode(conn)},
        "checkpoint": inspect_guarded_operation_checkpoint_schema_connection(conn),
        "asset_identity": inspect_asset_identity_schema_connection(conn),
        "generation": inspect_file_location_namespace_generation_connection(conn),
        "files_row_count": int(files_row[0]),
    }


def _backup_state_matches(
    source_state: Mapping[str, Any], backup_state: Mapping[str, Any]
) -> bool:
    # sqlite3_backup materializes committed WAL frames; journal mode itself is
    # source-side authorization evidence, not a copied logical assertion.
    return (
        {key: value for key, value in source_state.items() if key != "sqlite"}
        == {key: value for key, value in backup_state.items() if key != "sqlite"}
    )


class FileLocationNamespaceGenerationSchemaInstaller:
    """Install only the reviewed metadata-sized generation foundation."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        timestamp_factory: Callable[[], str] = _utc_now,
        backup_page_batch_size: int = BACKUP_PAGE_BATCH_SIZE,
        hash_chunk_size: int = BACKUP_HASH_CHUNK_SIZE,
    ) -> None:
        self.config = config or load_config()
        self._clock = clock
        self._timestamp_factory = timestamp_factory
        self._backup = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".file_location_namespace_generation_",
                temporary_suffix=".tmp",
                published_prefix="file_location_namespace_generation_preinstall_",
                published_suffix=".sqlite",
                cleanup_version="file-location-namespace-generation-backup-cleanup.v1",
                required_false_classification_fields=(
                    "repository_overlap",
                    "source_directory_overlap",
                    "configured_library_overlap",
                    "configured_database_or_sidecar_overlap",
                ),
            ),
            destination_classifier=lambda source, directory: _backup_classification(
                source, directory, self.config
            ),
            clock=clock,
            backup_page_batch_size=backup_page_batch_size,
            hash_chunk_size=hash_chunk_size,
        )

    @staticmethod
    def _open_reader(source: Path, *, timeout: float = 30.0) -> sqlite3.Connection:
        conn = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
        conn.execute("PRAGMA query_only=ON")
        return conn

    def _target(
        self,
        request: FileLocationNamespaceGenerationInstallationRequest,
        options: Mapping[str, Any],
        *,
        stage: str,
    ) -> tuple[Path, dict[str, Any]]:
        source = Path(request.database_path).resolve(strict=True)
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise SchemaInstallationError(f"target is not a regular SQLite file at {stage}")
        target = ControlledFileRegistrationService(
            ReadOnlySQLite(source), config=self.config
        )._registration_database_target(str(options["profile"]))
        if options["profile"] == "production":
            accepted = target["is_production_target"] and target["profile_database_match"]
        else:
            fixture = Path(self.config.database.fixture_path).resolve(strict=True)
            accepted = (
                not target["is_production_target"]
                and target["profile_database_match"]
                and canonical_absolute_path_key(source)
                == canonical_absolute_path_key(fixture)
            )
        if not accepted:
            raise SchemaInstallationError(f"target classification failed at {stage}")
        return source, target

    def _descriptor(
        self,
        request: FileLocationNamespaceGenerationInstallationRequest,
        options: Mapping[str, Any],
        *,
        stage: str,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, Any]]:
        source, target = self._target(request, options, stage=stage)
        backup = _backup_classification(source, request.backup_directory, self.config)
        if not backup["allowed"]:
            raise SchemaInstallationError("backup destination classification failed")
        if connection is None:
            with closing(self._open_reader(source)) as conn:
                logical = _logical_state(conn)
                identity = capture_registration_database_identity(
                    source, connection=conn, connection_progress_handler_managed=True
                )
        else:
            logical = _logical_state(connection)
            identity = capture_registration_database_identity(
                source, connection=connection, connection_progress_handler_managed=True
            )
        descriptor = {
            "descriptor_version": PREVIEW_VERSION,
            "installer_implementation": INSTALLER_IMPLEMENTATION,
            "schema": {
                "label": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL,
                "version": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
                "definition_fingerprint": file_location_namespace_generation_definition_fingerprint(),
            },
            "target_classification": target,
            "database_identity": identity,
            "source_state": logical,
            "backup_parent": backup,
            "provenance": {key: options[key] for key in ("operation_id", "requested_by", "reason")},
            "request_options": {"profile": options["profile"], "timeout_seconds": options["timeout_seconds"]},
        }
        return descriptor, source, target, logical

    @staticmethod
    def _installable(logical: Mapping[str, Any]) -> bool:
        return bool(
            logical["generation"].get("schema_status") == "absent"
            and logical["checkpoint"].get("schema_ready") is True
            and logical["asset_identity"].get("schema_ready") is True
        )

    @staticmethod
    def _result(
        *, status: str, target: Mapping[str, Any], preview_digest: str | None = None,
        failure_classification: str | None = None, **extra: Any,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": status,
            "database_written": False,
            "backup_created": False,
            "backup_verified": False,
            "generation_schema_installed": False,
            "preview_digest": preview_digest,
            "failure_classification": failure_classification,
            "recovery_status": "not_started",
            "target_summary": registration_database_target_summary(dict(target)),
        }
        result.update(extra)
        return result

    def preview(self, request: FileLocationNamespaceGenerationInstallationRequest) -> dict[str, Any]:
        try:
            options = _options(request, apply=False)
            descriptor, _source, target, logical = self._descriptor(request, options, stage="preview")
        except (OSError, ValueError, SchemaInstallationError, sqlite3.DatabaseError):
            return self._result(status="blocked", target=_target_summary_for_block(None), failure_classification="target_or_request_validation_failed")
        digest = _canonical_sha256(descriptor)
        generation_state = logical["generation"]["schema_status"]
        if generation_state == "ready":
            status, failure = "already_installed", None
        elif self._installable(logical):
            status, failure = "installable", None
        else:
            status, failure = "blocked", "generation_schema_partial_or_prerequisite_missing"
        return self._result(
            status=status, target=target, preview_digest=digest,
            failure_classification=failure, descriptor=descriptor,
            generation_source_classification=generation_state,
        )

    def _create_backup(
        self, source: Path, directory: Path, descriptor: Mapping[str, Any], *, deadline: float
    ) -> dict[str, Any]:
        expected = {"database_identity": descriptor["database_identity"], "logical_state": descriptor["source_state"]}

        def capture(path: Path, conn: sqlite3.Connection, remaining: float) -> dict[str, Any]:
            return {
                "database_identity": capture_registration_database_identity_connection(
                    path, conn, deadline=remaining, clock=self._clock, connection_progress_handler_managed=True
                ),
                "logical_state": _logical_state(conn),
            }

        def verify(conn: sqlite3.Connection, _remaining: float) -> Mapping[str, Any]:
            logical = _logical_state(conn)
            if not _backup_state_matches(descriptor["source_state"], logical):
                raise SchemaInstallationError("backup logical state differs from source")
            return {"logical_state_exact": True}

        mode = descriptor["source_state"]["sqlite"]["journal_mode"]
        return self._backup.create_verified_backup(
            source, directory, deadline=deadline, expected_source_evidence=expected,
            capture_source_evidence=capture, logical_verifier=verify,
            immutable_verification=mode == "wal",
        )

    def apply(self, request: FileLocationNamespaceGenerationInstallationRequest) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _options(request, apply=True)
        except ValueError:
            return self._result(status="blocked", target=_target_summary_for_block(None), failure_classification="invalid_request")
        if request.acknowledgement != FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT:
            return self._result(status="blocked", target=_target_summary_for_block(options["profile"]), preview_digest=options["preview_digest"], failure_classification="acknowledgement_invalid")
        try:
            descriptor, source, target, logical = self._descriptor(request, options, stage="apply_authorization")
        except (OSError, ValueError, SchemaInstallationError, sqlite3.DatabaseError):
            return self._result(status="blocked", target=_target_summary_for_block(options["profile"]), preview_digest=options["preview_digest"], failure_classification="target_or_request_validation_failed")
        digest = _canonical_sha256(descriptor)
        if digest != options["preview_digest"]:
            return self._result(status="blocked", target=target, preview_digest=digest, failure_classification="stale_preview")
        if logical["generation"]["schema_status"] == "ready":
            return self._result(status="already_installed", target=target, preview_digest=digest, generation_state=logical["generation"])
        if not self._installable(logical):
            return self._result(status="blocked", target=target, preview_digest=digest, failure_classification="generation_schema_partial_or_prerequisite_missing", generation_state=logical["generation"])

        deadline = self._clock() + int(options["timeout_seconds"])
        watcher: sqlite3.Connection | None = None
        commit_started = False
        try:
            watcher = self._open_reader(source)
            watched_version = int(watcher.execute("PRAGMA data_version").fetchone()[0])
            backup = self._create_backup(source, request.backup_directory, descriptor, deadline=deadline)
        except (OSError, sqlite3.DatabaseError, SchemaInstallationError, VerifiedSQLiteBackupError) as exc:
            if watcher is not None:
                watcher.close()
            return self._result(status="blocked", target=target, preview_digest=digest, failure_classification=getattr(exc, "classification", "backup_or_freshness_failed"))
        try:
            with closing(sqlite3.connect(source, timeout=max(0.0, deadline - self._clock()))) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE")
                if int(watcher.execute("PRAGMA data_version").fetchone()[0]) != watched_version:
                    conn.rollback()
                    return self._result(status="blocked", target=target, preview_digest=digest, failure_classification="source_changed_before_writer", backup_created=True, backup_verified=True, backup=backup)
                current_descriptor, _source, writer_target, current_logical = self._descriptor(request, options, stage="writer_held", connection=conn)
                if current_descriptor != descriptor or not self._installable(current_logical):
                    conn.rollback()
                    return self._result(status="blocked", target=writer_target, preview_digest=digest, failure_classification="source_changed_before_install", backup_created=True, backup_verified=True, backup=backup)
                before_count = int(conn.execute("SELECT COUNT(*) FROM main.files").fetchone()[0])
                before_identity_fingerprint = asset_identity_schema_definition_fingerprint()
                installed = install_file_location_namespace_generation_in_transaction(
                    conn, installed_at=self._timestamp_factory(), installer_implementation=INSTALLER_IMPLEMENTATION
                )
                asset = inspect_asset_identity_schema_connection(conn)
                after_count = int(conn.execute("SELECT COUNT(*) FROM main.files").fetchone()[0])
                if (
                    not installed["schema_ready"]
                    or installed["generation"] != 1
                    or not asset["schema_ready"]
                    or asset_identity_schema_definition_fingerprint() != before_identity_fingerprint
                    or before_count != after_count
                ):
                    raise FileLocationNamespaceGenerationError("writer-held generation installation postcondition failed")
                commit_started = True
                conn.commit()
        except Exception as exc:
            if commit_started:
                return self._result(status="recovery_required", target=target, preview_digest=digest, failure_classification="commit_outcome_indeterminate", backup_created=True, backup_verified=True, backup=backup, recovery_status="backup_verified_database_commit_requires_inspection")
            return self._result(status="blocked", target=target, preview_digest=digest, failure_classification=getattr(exc, "classification", "generation_schema_installation_failed"), backup_created=True, backup_verified=True, backup=backup, recovery_status="backup_verified_restore_requires_separate_authorization")
        finally:
            watcher.close()
        try:
            with closing(self._open_reader(source)) as reader:
                ready = inspect_file_location_namespace_generation_connection(reader)
                asset = inspect_asset_identity_schema_connection(reader)
                row_count = int(reader.execute("SELECT COUNT(*) FROM main.files").fetchone()[0])
            if not ready["schema_ready"] or ready["generation"] != 1 or not asset["schema_ready"] or row_count != before_count:
                raise FileLocationNamespaceGenerationError("post-commit generation verification failed")
        except (OSError, sqlite3.DatabaseError, FileLocationNamespaceGenerationError):
            return self._result(status="recovery_required", target=target, preview_digest=digest, failure_classification="postcommit_verification_indeterminate", backup_created=True, backup_verified=True, backup=backup, recovery_status="database_commit_requires_inspection")
        return self._result(status="installed", target=target, preview_digest=digest, database_written=True, backup_created=True, backup_verified=True, backup=backup, generation_schema_installed=True, generation_state=ready, files_rows_before=before_count, files_rows_after=row_count, recovery_status="committed")


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT",
    "FileLocationNamespaceGenerationInstallationRequest",
    "FileLocationNamespaceGenerationSchemaInstaller",
]
