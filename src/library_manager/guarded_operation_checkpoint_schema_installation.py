"""Guarded production composition for installing checkpoint schema v1.

The canonical DDL remains owned by :mod:`guarded_operation_checkpoint`.  This
module adds target, preview, backup, freshness, and commit-recovery policy.
"""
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
import uuid

from library_manager.asset_identity import (
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_coverage_connection,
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
from library_manager.guarded_operation_checkpoint import (
    CHECKPOINTS_TABLE,
    GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL,
    GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION,
    INSTALLATION_TABLE,
    OPERATIONS_TABLE,
    guarded_operation_checkpoint_schema_definition_fingerprint,
    inspect_guarded_operation_checkpoint_schema_connection,
    install_guarded_operation_checkpoint_schema_in_transaction,
)
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    _normalized_registration_profile,
    registration_database_target_summary,
)
from library_manager.path_identity import canonical_absolute_path_key


CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT = (
    "INSTALL_GUARDED_OPERATION_CHECKPOINT_SCHEMA"
)
PREVIEW_VERSION = "guarded-checkpoint-schema-install-preview.v1"
INSTALLER_IMPLEMENTATION_VERSION = "guarded-checkpoint-schema-installer.v1"
INSTALLER_IMPLEMENTATION = "library_manager.guarded_checkpoint_schema_installer"
DEFAULT_TIMEOUT_SECONDS = 900
MAX_TIMEOUT_SECONDS = 86_400
EXPECTED_OBJECT_COUNTS = {"table": 3, "index": 3, "trigger": 9}


def _source_journal_mode(conn: sqlite3.Connection) -> str:
    """Return the source connection's current journal mode as a descriptor fact."""

    row = conn.execute("PRAGMA journal_mode").fetchone()
    if (
        row is None
        or len(row) != 1
        or not isinstance(row[0], str)
        or not row[0].strip()
    ):
        raise SchemaInstallationError("source journal mode inspection failed")
    return row[0].strip().lower()


@dataclass(frozen=True)
class CheckpointSchemaInstallationRequest:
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


def _normalized_options(
    request: CheckpointSchemaInstallationRequest, *, apply: bool
) -> dict[str, Any]:
    profile = _normalized_registration_profile(request.profile)
    if type(request.timeout_seconds) is not int or not (
        1 <= request.timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}."
        )
    return {
        "profile": profile,
        "timeout_seconds": request.timeout_seconds,
        "preview_digest": _normalized_digest(
            request.preview_digest, required=apply
        ),
        "operation_id": _required_provenance(
            request.operation_id, "operation_id", OPERATION_ID_MAX_BYTES, apply
        ),
        "requested_by": _required_provenance(
            request.requested_by, "requested_by", REQUESTED_BY_MAX_BYTES, apply
        ),
        "reason": _required_provenance(
            request.reason, "reason", REASON_MAX_BYTES, apply
        ),
    }


def _checkpoint_source_classification(
    facts: Mapping[str, Any], object_counts: Mapping[str, int]
) -> str:
    if facts.get("schema_ready") is True and dict(object_counts) == EXPECTED_OBJECT_COUNTS:
        return "ready"
    if (
        sum(object_counts.values()) == 0
        and len(facts.get("missing_objects") or ()) == 15
        and not facts.get("altered_objects")
        and not facts.get("unexpected_protected_triggers")
        and facts.get("installation_singleton_ready") is False
    ):
        return "absent"
    return "partial"


def _object_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = {
        INSTALLATION_TABLE,
        OPERATIONS_TABLE,
        CHECKPOINTS_TABLE,
        "ux_guarded_operations_active_scope",
        "ix_guarded_checkpoints_operation_sequence",
        "ux_guarded_checkpoints_prepared_batch",
        "trg_guarded_checkpoint_installation_authorize_insert",
        "trg_guarded_checkpoint_installation_immutable_update",
        "trg_guarded_checkpoint_installation_immutable_delete",
        "trg_guarded_operations_authorize_insert",
        "trg_guarded_operations_authorize_update",
        "trg_guarded_operations_immutable_delete",
        "trg_guarded_checkpoints_authorize_insert",
        "trg_guarded_checkpoints_immutable_update",
        "trg_guarded_checkpoints_immutable_delete",
    }
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        "SELECT type, COUNT(*) FROM main.sqlite_schema "
        f"WHERE (name COLLATE NOCASE IN ({placeholders}) "
        "OR tbl_name COLLATE NOCASE IN (?,?,?)) "
        "AND name NOT GLOB 'sqlite_autoindex_*' GROUP BY type",
        (*tuple(names), INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE),
    ).fetchall()
    counts = {"table": 0, "index": 0, "trigger": 0}
    counts.update({str(row[0]): int(row[1]) for row in rows})
    return counts


def _logical_state(conn: sqlite3.Connection) -> dict[str, Any]:
    checkpoint = inspect_guarded_operation_checkpoint_schema_connection(conn)
    asset = inspect_asset_identity_coverage_connection(conn)
    object_counts = _object_counts(conn)
    return {
        "sqlite": {"journal_mode": _source_journal_mode(conn)},
        "checkpoint": checkpoint,
        "checkpoint_classification": _checkpoint_source_classification(
            checkpoint, object_counts
        ),
        "checkpoint_object_counts": object_counts,
        "asset_identity": {
            "label": ASSET_IDENTITY_SCHEMA_LABEL,
            "version": ASSET_IDENTITY_SCHEMA_VERSION,
            "definition_fingerprint": asset_identity_schema_definition_fingerprint(),
            "schema_ready": asset["schema"]["schema_ready"],
            "schema_status": asset["schema"]["schema_status"],
            "files_rows": asset["total_registered_records"],
            "identity_rows": asset["identity_row_count"],
            "retirement_rows": asset["retirement_row_count"],
        },
    }


def _backup_logical_state_matches_source(
    backup_logical_state: Mapping[str, Any], source_logical_state: Mapping[str, Any]
) -> bool:
    """Compare copied content while excluding the source-only journal-mode fact.

    ``sqlite3_backup`` materializes committed WAL frames into the temporary
    destination database. Its post-copy journal mode is therefore not an
    assertion about the source connection's journal mode. The latter remains
    an authorization and writer-held source fact in the descriptor.
    """

    return (
        {
            key: value
            for key, value in backup_logical_state.items()
            if key != "sqlite"
        }
        == {
            key: value
            for key, value in source_logical_state.items()
            if key != "sqlite"
        }
    )


def _backup_classification(
    source: Path, directory: Path, config: AppConfig
) -> dict[str, Any]:
    result = _backup_destination_classification(source, directory, config)
    result["destination_policy"] = {
        "temporary_prefix": ".guarded_checkpoint_v1_",
        "final_prefix": "guarded_checkpoint_v1_preinstall_",
        "suffix": ".sqlite",
        "must_not_preexist": True,
        "same_directory_no_overwrite_publication": True,
    }
    return result


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class GuardedOperationCheckpointSchemaInstaller:
    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        uuid_factory: Callable[[], uuid.UUID] = uuid.uuid4,
        timestamp_factory: Callable[[], str] = _utc_now,
        backup_page_batch_size: int = BACKUP_PAGE_BATCH_SIZE,
        hash_chunk_size: int = BACKUP_HASH_CHUNK_SIZE,
    ) -> None:
        self.config = config or load_config()
        self._clock = clock
        self._uuid_factory = uuid_factory
        self._timestamp_factory = timestamp_factory
        self._verified_backup = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".guarded_checkpoint_v1_",
                temporary_suffix=".tmp",
                published_prefix="guarded_checkpoint_v1_preinstall_",
                published_suffix=".sqlite",
                cleanup_version="guarded-checkpoint-backup-cleanup.v1",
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

    def _revalidate_target(
        self,
        request: CheckpointSchemaInstallationRequest,
        options: Mapping[str, Any],
        *,
        stage: str,
    ) -> tuple[Path, dict[str, Any]]:
        source = Path(request.database_path).resolve(strict=True)
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise SchemaInstallationError(f"target classification failed at {stage}")
        target = ControlledFileRegistrationService(
            ReadOnlySQLite(source), config=self.config
        )._registration_database_target(str(options["profile"]))
        if options["profile"] == "production":
            accepted = target["is_production_target"] and target["profile_database_match"]
        elif options["profile"] == "fixture":
            fixture = Path(self.config.database.fixture_path).resolve(strict=True)
            accepted = (
                not target["is_production_target"]
                and target["profile_database_match"]
                and canonical_absolute_path_key(source)
                == canonical_absolute_path_key(fixture)
            )
        else:
            accepted = False
        if not accepted:
            raise SchemaInstallationError(f"target classification failed at {stage}")
        return source, target

    @staticmethod
    def _open_reader(source: Path, *, timeout: float = 30.0) -> sqlite3.Connection:
        conn = sqlite3.connect(
            source.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout
        )
        conn.execute("PRAGMA query_only=ON")
        return conn

    def _build_descriptor(
        self,
        request: CheckpointSchemaInstallationRequest,
        options: Mapping[str, Any],
        *,
        stage: str,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, Any]]:
        source, target = self._revalidate_target(request, options, stage=stage)
        backup = _backup_classification(source, request.backup_directory, self.config)
        if not backup["allowed"]:
            raise SchemaInstallationError("backup destination classification failed")
        if connection is None:
            with closing(self._open_reader(source)) as reader:
                logical = _logical_state(reader)
                identity = capture_registration_database_identity(
                    source,
                    connection=reader,
                    connection_progress_handler_managed=True,
                )
        else:
            logical = _logical_state(connection)
            identity = capture_registration_database_identity(
                source,
                connection=connection,
                connection_progress_handler_managed=True,
            )
        descriptor = {
            "descriptor_version": PREVIEW_VERSION,
            "installer_implementation_version": INSTALLER_IMPLEMENTATION_VERSION,
            "schema": {
                "label": GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL,
                "version": GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION,
                "definition_fingerprint": (
                    guarded_operation_checkpoint_schema_definition_fingerprint()
                ),
                "expected_object_counts": EXPECTED_OBJECT_COUNTS,
            },
            "target_classification": target,
            "database_identity": identity,
            "source_state": logical,
            "backup_parent": backup,
            "provenance": {
                key: options[key]
                for key in ("operation_id", "requested_by", "reason")
            },
            "request_options": {
                "profile": options["profile"],
                "timeout_seconds": options["timeout_seconds"],
            },
        }
        return descriptor, source, target, logical

    @staticmethod
    def _eligible(logical: Mapping[str, Any]) -> bool:
        return bool(
            logical["checkpoint_classification"] == "absent"
            and logical["asset_identity"]["schema_ready"]
            and logical["asset_identity"]["definition_fingerprint"]
            == asset_identity_schema_definition_fingerprint()
        )

    @staticmethod
    def _result(
        *,
        status: str,
        target: Mapping[str, Any],
        preview_digest: str | None = None,
        failure_classification: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": status,
            "database_written": False,
            "backup_created": False,
            "backup_verified": False,
            "checkpoint_schema_installed": False,
            "installation_uuid_generated": 0,
            "preview_digest": preview_digest,
            "failure_classification": failure_classification,
            "recovery_status": "not_started",
            "target_summary": registration_database_target_summary(dict(target)),
        }
        result.update(extra)
        return result

    def preview(self, request: CheckpointSchemaInstallationRequest) -> dict[str, Any]:
        try:
            options = _normalized_options(request, apply=False)
            descriptor, _source, target, logical = self._build_descriptor(
                request, options, stage="preview"
            )
        except (OSError, ValueError, SchemaInstallationError, sqlite3.DatabaseError):
            return self._result(
                status="blocked",
                target=_target_summary_for_block(None),
                failure_classification="target_or_request_validation_failed",
            )
        digest = _canonical_sha256(descriptor)
        classification = logical["checkpoint_classification"]
        if classification == "ready":
            status, failure = "already_installed", None
        elif self._eligible(logical):
            status, failure = "installable", None
        else:
            status, failure = "blocked", "checkpoint_schema_partial_or_prerequisite_missing"
        return self._result(
            status=status,
            target=target,
            preview_digest=digest,
            failure_classification=failure,
            checkpoint_source_classification=classification,
            descriptor=descriptor,
        )

    def _capture_source_evidence(
        self, source: Path, conn: sqlite3.Connection, *, deadline: float
    ) -> dict[str, Any]:
        return {
            "database_identity": capture_registration_database_identity_connection(
                source,
                conn,
                deadline=deadline,
                clock=self._clock,
                connection_progress_handler_managed=True,
            ),
            "logical_state": _logical_state(conn),
        }

    def _create_backup(
        self,
        source: Path,
        directory: Path,
        descriptor: Mapping[str, Any],
        *,
        deadline: float,
    ) -> dict[str, Any]:
        expected = {
            "database_identity": descriptor["database_identity"],
            "logical_state": descriptor["source_state"],
        }

        def capture(path: Path, conn: sqlite3.Connection, _deadline: float) -> Any:
            return self._capture_source_evidence(path, conn, deadline=_deadline)

        def verify(conn: sqlite3.Connection, _deadline: float) -> Mapping[str, Any]:
            logical = _logical_state(conn)
            if not _backup_logical_state_matches_source(
                logical, descriptor["source_state"]
            ):
                raise SchemaInstallationError("backup logical state differs from source")
            return {
                "logical_state_exact": True,
                "schema_fingerprint_exact": (
                    logical["asset_identity"]["definition_fingerprint"]
                    == descriptor["source_state"]["asset_identity"][
                        "definition_fingerprint"
                    ]
                ),
                "registration_state_exact": True,
            }

        source_journal_mode = descriptor["source_state"]["sqlite"]["journal_mode"]
        if not isinstance(source_journal_mode, str):
            raise SchemaInstallationError("source journal mode descriptor is invalid")
        return self._verified_backup.create_verified_backup(
            source,
            directory,
            deadline=deadline,
            expected_source_evidence=expected,
            capture_source_evidence=capture,
            logical_verifier=verify,
            # This applies only after sqlite3_backup has completed and its
            # destination connection has retired. It never affects the live
            # source copy or the retained source freshness observer.
            immutable_verification=source_journal_mode == "wal",
        )

    def _after_backup(self) -> None:
        """Test seam after publication and before writer acquisition."""

    def _after_writer_revalidation(self, conn: sqlite3.Connection) -> None:
        """Test seam after the writer-held freshness predicate."""

    @staticmethod
    def _commit_writer(conn: sqlite3.Connection) -> None:
        conn.commit()

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> dict[str, bool]:
        try:
            conn.rollback()
        except BaseException:
            return {"attempted": True, "completed": False}
        return {"attempted": True, "completed": not conn.in_transaction}

    def _durable_outcome(
        self,
        source: Path,
        before: Mapping[str, Any],
        expected_uuid: str,
    ) -> tuple[str, dict[str, Any] | None]:
        try:
            with closing(self._open_reader(source)) as conn:
                durable = _logical_state(conn)
        except BaseException:
            return "commit_outcome_indeterminate", None
        checkpoint = durable["checkpoint"]
        if (
            durable["checkpoint_classification"] == "ready"
            and checkpoint["database_instance_id"] == expected_uuid
            and durable["asset_identity"] == before["asset_identity"]
        ):
            return "commit_confirmed_after_error", durable
        if durable == before:
            return "commit_not_applied", durable
        return "commit_outcome_indeterminate", durable

    def apply(self, request: CheckpointSchemaInstallationRequest) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _normalized_options(request, apply=True)
        except ValueError:
            return self._result(
                status="blocked",
                target=_target_summary_for_block(None),
                failure_classification="invalid_request",
            )
        if request.acknowledgement != CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT:
            return self._result(
                status="blocked",
                target=_target_summary_for_block(options["profile"]),
                preview_digest=options["preview_digest"],
                failure_classification="acknowledgement_invalid",
            )
        try:
            descriptor, source, target, before = self._build_descriptor(
                request, options, stage="apply_authorization"
            )
        except (OSError, ValueError, SchemaInstallationError, sqlite3.DatabaseError):
            return self._result(
                status="blocked",
                target=_target_summary_for_block(options["profile"]),
                preview_digest=options["preview_digest"],
                failure_classification="target_or_request_validation_failed",
            )
        digest = _canonical_sha256(descriptor)
        if digest != options["preview_digest"]:
            return self._result(
                status="blocked", target=target, preview_digest=digest,
                failure_classification="stale_preview"
            )
        if before["checkpoint_classification"] == "ready":
            return self._result(
                status="already_installed", target=target, preview_digest=digest,
                database_instance_id=before["checkpoint"]["database_instance_id"],
            )
        if not self._eligible(before):
            return self._result(
                status="blocked", target=target, preview_digest=digest,
                failure_classification="checkpoint_schema_partial_or_prerequisite_missing"
            )

        deadline = self._clock() + options["timeout_seconds"]
        watcher: sqlite3.Connection | None = None
        backup: dict[str, Any] | None = None
        try:
            watcher = self._open_reader(source, timeout=options["timeout_seconds"])
            watcher_data_version = int(
                watcher.execute("PRAGMA data_version").fetchone()[0]
            )
            backup = self._create_backup(
                source, request.backup_directory, descriptor, deadline=deadline
            )
            self._after_backup()
        except VerifiedSQLiteBackupError as exc:
            if watcher is not None:
                watcher.close()
            return self._result(
                status="blocked", target=target, preview_digest=digest,
                failure_classification=exc.classification,
                backup_created=exc.state not in {"not_started", "preflight_validated"},
                backup_verified=exc.state == "published_verified",
                backup=exc.evidence,
                recovery_status=exc.recovery_status,
            )
        except BaseException:
            if watcher is not None:
                watcher.close()
            return self._result(
                status="blocked", target=target, preview_digest=digest,
                failure_classification="backup_or_observer_failed",
            )

        writer = sqlite3.connect(
            source.resolve().as_uri() + "?mode=rw",
            uri=True,
            timeout=max(0.0, deadline - self._clock()),
        )
        generated_uuid: str | None = None
        after: dict[str, Any] | None = None
        commit_error: BaseException | None = None
        rollback_evidence: dict[str, bool] | None = None
        failure: str | None = None
        try:
            writer.set_progress_handler(
                lambda: 1 if self._clock() >= deadline else 0, 1_000
            )
            writer.execute("PRAGMA foreign_keys=ON")
            writer.execute("BEGIN IMMEDIATE")
            current_descriptor, _source, current_target, current = (
                self._build_descriptor(
                    request, options, stage="writer_held", connection=writer
                )
            )
            data_version_fresh = int(
                watcher.execute("PRAGMA data_version").fetchone()[0]
            ) == watcher_data_version
            if current_descriptor != descriptor or not data_version_fresh:
                failure = "backup_stale_after_concurrent_commit"
                raise SchemaInstallationError(failure)
            self._after_writer_revalidation(writer)
            generated_uuid = str(self._uuid_factory())
            installed = install_guarded_operation_checkpoint_schema_in_transaction(
                writer,
                installer_implementation=INSTALLER_IMPLEMENTATION,
                database_instance_id=generated_uuid,
                installed_at=self._timestamp_factory(),
            )
            after = _logical_state(writer)
            if (
                not installed["schema_ready"]
                or installed["database_instance_id"] != generated_uuid
                or after["checkpoint_object_counts"] != EXPECTED_OBJECT_COUNTS
                or after["asset_identity"] != before["asset_identity"]
                or writer.execute(
                    f"SELECT COUNT(*) FROM main.{INSTALLATION_TABLE}"
                ).fetchone()[0] != 1
                or writer.execute(
                    f"SELECT COUNT(*) FROM main.{OPERATIONS_TABLE}"
                ).fetchone()[0] != 0
                or writer.execute(
                    f"SELECT COUNT(*) FROM main.{CHECKPOINTS_TABLE}"
                ).fetchone()[0] != 0
                or self._clock() >= deadline
            ):
                failure = "post_install_verification_failed"
                raise SchemaInstallationError(failure)
            try:
                self._commit_writer(writer)
            except BaseException as exc:
                commit_error = exc
                if writer.in_transaction:
                    rollback_evidence = self._rollback(writer)
        except BaseException:
            if commit_error is None:
                if failure is None:
                    failure = "schema_installation_failed"
                rollback_evidence = self._rollback(writer)
                if not rollback_evidence["completed"]:
                    failure = "rollback_outcome_indeterminate"
        finally:
            try:
                writer.set_progress_handler(None, 0)
            except BaseException:
                pass
            writer.close()
            watcher.close()

        assert backup is not None
        if commit_error is not None:
            assert generated_uuid is not None
            outcome, durable = self._durable_outcome(source, before, generated_uuid)
            return self._result(
                status=("recovery_required" if outcome != "commit_not_applied" else "blocked"),
                target=target,
                preview_digest=digest,
                failure_classification=outcome,
                database_written=(True if outcome == "commit_confirmed_after_error" else False if outcome == "commit_not_applied" else None),
                checkpoint_schema_installed=(True if outcome == "commit_confirmed_after_error" else False if outcome == "commit_not_applied" else None),
                installation_uuid_generated=1,
                database_instance_id=(generated_uuid if outcome == "commit_confirmed_after_error" else None),
                backup_created=True,
                backup_verified=True,
                backup=backup,
                recovery_status=outcome,
                rollback=rollback_evidence,
                durable_state=durable,
            )
        if failure is not None:
            return self._result(
                status=("recovery_required" if failure == "rollback_outcome_indeterminate" else "blocked"),
                target=target, preview_digest=digest,
                failure_classification=failure,
                installation_uuid_generated=1 if generated_uuid else 0,
                backup_created=True, backup_verified=True, backup=backup,
                recovery_status=("rollback_unproven_backup_retained" if failure == "rollback_outcome_indeterminate" else "rolled_back_backup_retained"),
                rollback=rollback_evidence,
            )

        assert generated_uuid is not None and after is not None
        outcome, durable = self._durable_outcome(source, before, generated_uuid)
        if outcome != "commit_confirmed_after_error":
            return self._result(
                status="recovery_required", target=target, preview_digest=digest,
                failure_classification="post_commit_verification_indeterminate",
                database_written=None, checkpoint_schema_installed=None,
                installation_uuid_generated=1, backup_created=True,
                backup_verified=True, backup=backup,
                recovery_status="post_commit_verification_indeterminate",
                durable_state=durable,
            )
        return self._result(
            status="installed", target=target, preview_digest=digest,
            database_written=True, checkpoint_schema_installed=True,
            installation_uuid_generated=1,
            database_instance_id=generated_uuid,
            backup_created=True, backup_verified=True, backup=backup,
            recovery_status="committed_and_durably_verified",
            checkpoint_object_counts=after["checkpoint_object_counts"],
        )
