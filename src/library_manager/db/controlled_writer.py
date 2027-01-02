from __future__ import annotations

from contextlib import closing, ExitStack
from datetime import datetime, timezone
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import stat
from time import perf_counter
from typing import Any, Callable, Sequence

from library_manager.asset_identity import (
    FILES_REGISTRATION_INSERT_COLUMNS,
    _insert_asset_identity_prevalidated,
    asset_identity_guarded_recovery_active,
    new_asset_id,
    require_asset_identity_write_ready,
)
from library_manager.image_io.formats import is_image_extension
from library_manager.source_registration import SourceRegistration, SourceHistoryConflict, apply_registration
from library_manager.file_location import (
    CurrentFileLocationError,
    VerifiedCurrentFileRead,
    open_verified_root_relative,
)
from library_manager.path_identity import (
    PathIdentityError,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    filesystem_absolute_path_key,
    join_root_relative_exact,
    path_is_equal_or_beneath,
)


WRITE_RECHECK_BATCH_SIZE = 300
SQLITE_MAX_INTEGER = 9_223_372_036_854_775_807
WINDOWS_REPARSE_ATTRIBUTE = 0x400
REGISTRATION_FILESYSTEM_EVIDENCE_KEYS = (
    "device",
    "inode",
    "file_type",
    "size_bytes",
    "mtime_ns",
    "ctime_ns",
    "file_attributes",
)
DATABASE_IDENTITY_VERSION = "registration-database-identity.v1"
SQLITE_HEADER = b"SQLite format 3\x00"
REGISTRATION_MAX_APPLY_CANDIDATES = 1_000
REGISTRATION_MAX_APPLY_BYTES = 10 * 1024 * 1024 * 1024
REGISTRATION_APPLY_DEADLINE_SECONDS = 15 * 60

FILE_INSERT_COLUMNS = list(FILES_REGISTRATION_INSERT_COLUMNS)

FILE_REQUIRED_DEFAULTS = {
    "missing": "0",
    "needs_metadata": "1",
    "needs_face_embedding": "0",
    "needs_image_embedding": "0",
    "needs_tag_normalization": "1",
}


class DatabaseIdentityChangedError(RuntimeError):
    """Raised when the previewed SQLite file or readiness state changed."""

    def __init__(self, stage: str, mismatches: Sequence[str]):
        self.stage = stage
        self.mismatches = tuple(mismatches)
        super().__init__(
            "Registration database identity changed at "
            f"{stage}: {', '.join(self.mismatches)}"
        )


class RegistrationDeadlineExceededError(TimeoutError):
    """Raised when the bounded registration apply deadline expires."""

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(
            "Controlled registration exceeded its non-bypassable 15-minute "
            f"apply deadline at {stage}."
        )


class RegistrationGuardedRecoveryActiveError(RuntimeError):
    """Registration cannot advance the v2 location namespace during recovery."""


def capture_registration_database_identity_connection(
    db_path: str | Path,
    connection: sqlite3.Connection,
    *,
    include_registration_state: bool = True,
    deadline: float | None = None,
    clock: Callable[[], float] = perf_counter,
    connection_progress_handler_managed: bool = False,
) -> dict[str, Any]:
    """Capture identity evidence through one caller-owned SQLite connection.

    Filesystem identity is evidence about the file currently named by the path;
    schema and registration facts come from the connected SQLite database.  The
    caller owns connection configuration and closure and must still recheck this
    evidence at every write boundary.
    """

    def check_deadline() -> None:
        if deadline is not None and clock() >= deadline:
            raise RegistrationDeadlineExceededError(
                "database_identity_scan"
            )

    check_deadline()
    path = Path(db_path)
    resolved = path.resolve(strict=True)
    before = os.lstat(path)
    regular_file = stat.S_ISREG(before.st_mode)
    header = _read_sqlite_header(path) if regular_file else b""
    if not regular_file or header != SQLITE_HEADER:
        raise DatabaseIdentityChangedError(
            "database_identity_capture",
            ["regular_file" if not regular_file else "sqlite_header_valid"],
        )

    conn = connection
    progress_handler_installed = False
    if deadline is not None and not connection_progress_handler_managed:
        conn.set_progress_handler(
            lambda: 1 if clock() >= deadline else 0,
            1000,
        )
        progress_handler_installed = True
    primary_error: BaseException | None = None
    try:
        check_deadline()
        database_rows = conn.execute("PRAGMA database_list").fetchall()
        main_paths = [
            str(row[2])
            for row in database_rows
            if str(row[1]).lower() == "main"
        ]
        if len(main_paths) != 1:
            raise DatabaseIdentityChangedError(
                "database_identity_capture", ["connected_main_database"]
            )
        connected_main = Path(main_paths[0]).resolve(strict=True)
        if canonical_absolute_path_key(connected_main) != canonical_absolute_path_key(resolved):
            raise DatabaseIdentityChangedError(
                "database_identity_capture", ["connected_main_database"]
            )

        schema_rows = conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_schema
            ORDER BY type COLLATE BINARY, name COLLATE BINARY,
                     tbl_name COLLATE BINARY, sql COLLATE BINARY
            """
        ).fetchall()
        schema_payload = [
            [row[0], row[1], row[2], row[3]] for row in schema_rows
        ]
        schema_facts = {
            "schema_version": int(conn.execute("PRAGMA schema_version").fetchone()[0]),
            "user_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
            "application_id": int(conn.execute("PRAGMA application_id").fetchone()[0]),
            "page_size": int(conn.execute("PRAGMA page_size").fetchone()[0]),
            # This is read from the same SQLite snapshot as the schema and
            # registration counts, so a WAL-backed reader binds the state it
            # can actually observe rather than only main-file bytes.
            "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
            "schema_object_count": len(schema_payload),
        }
        result: dict[str, Any] = {
            "version": DATABASE_IDENTITY_VERSION,
            "resolved_database_path": str(resolved),
            "canonical_database_path_key": canonical_absolute_path_key(resolved),
            "regular_file": regular_file,
            "sqlite_header_valid": header == SQLITE_HEADER,
            "filesystem_identity": _database_filesystem_identity(before),
            "filesystem_state": _database_filesystem_state(before),
            "schema_fingerprint": _canonical_sha256(schema_payload),
            "schema_facts": schema_facts,
        }
        if include_registration_state:
            result["registration_state_facts"] = (
                _registration_state_facts(conn)
            )
        check_deadline()
    except sqlite3.OperationalError as exc:
        primary_error = exc
        if deadline is not None and clock() >= deadline:
            deadline_error = RegistrationDeadlineExceededError(
                "database_identity_scan"
            )
            primary_error = deadline_error
            raise deadline_error from exc
        raise
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if progress_handler_installed:
            try:
                conn.set_progress_handler(None, 0)
            except BaseException:
                if primary_error is None:
                    raise

    check_deadline()
    after = os.lstat(path)
    if (
        _database_filesystem_identity(after)
        != result["filesystem_identity"]
        or _database_filesystem_state(after) != result["filesystem_state"]
        or _read_sqlite_header(path) != SQLITE_HEADER
    ):
        raise DatabaseIdentityChangedError(
            "database_identity_capture", ["filesystem_changed_during_capture"]
        )
    check_deadline()
    return result


def capture_registration_database_identity(
    db_path: str | Path,
    *,
    connection: sqlite3.Connection | None = None,
    include_registration_state: bool = True,
    deadline: float | None = None,
    clock: Callable[[], float] = perf_counter,
    connection_progress_handler_managed: bool = False,
) -> dict[str, Any]:
    """Capture deterministic SQLite identity/readiness evidence.

    Supplying ``connection`` preserves the existing caller-owned compatibility
    path.  Otherwise this wrapper owns the read-only connection and always
    attempts closure, even when callback retirement or scanning raises.
    """

    if connection is not None:
        return capture_registration_database_identity_connection(
            db_path,
            connection,
            include_registration_state=include_registration_state,
            deadline=deadline,
            clock=clock,
            connection_progress_handler_managed=(
                connection_progress_handler_managed
            ),
        )

    path = Path(db_path)
    resolved = path.resolve(strict=True)
    remaining = None if deadline is None else deadline - clock()
    if remaining is not None and remaining <= 0:
        raise RegistrationDeadlineExceededError("database_identity_scan")
    conn = sqlite3.connect(
        resolved.as_uri() + "?mode=ro",
        uri=True,
        timeout=5.0 if remaining is None else remaining,
    )
    primary_error: BaseException | None = None
    try:
        conn.row_factory = sqlite3.Row
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                raise RegistrationDeadlineExceededError(
                    "database_identity_scan"
                )
            conn.execute(
                f"PRAGMA busy_timeout={max(0, math.ceil(remaining * 1000.0))}"
            )
        conn.execute("PRAGMA query_only=ON")
        return capture_registration_database_identity_connection(
            path,
            conn,
            include_registration_state=include_registration_state,
            deadline=deadline,
            clock=clock,
            connection_progress_handler_managed=False,
        )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            conn.close()
        except BaseException:
            if primary_error is None:
                raise


def _registration_state_facts(conn: sqlite3.Connection) -> dict[str, Any]:
    table_names = {
        str(row[0]).casefold()
        for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'"
        ).fetchall()
    }
    if "files" in table_names:
        files_row = conn.execute(
            "SELECT COUNT(*), MIN(file_id), MAX(file_id) FROM main.files"
        ).fetchone()
        files_facts = {
            "row_count": int(files_row[0]),
            "minimum_file_id": None if files_row[1] is None else int(files_row[1]),
            "maximum_file_id": None if files_row[2] is None else int(files_row[2]),
        }
    else:
        files_facts = {
            "row_count": 0,
            "minimum_file_id": None,
            "maximum_file_id": None,
        }
    if "asset_identities" in table_names:
        identity_row = conn.execute(
            "SELECT COUNT(*), MIN(file_id), MAX(file_id) "
            "FROM main.asset_identities"
        ).fetchone()
        identity_facts = {
            "row_count": int(identity_row[0]),
            "minimum_file_id": (
                None if identity_row[1] is None else int(identity_row[1])
            ),
            "maximum_file_id": (
                None if identity_row[2] is None else int(identity_row[2])
            ),
        }
    else:
        identity_facts = {
            "row_count": 0,
            "minimum_file_id": None,
            "maximum_file_id": None,
        }
    return {
        "files": files_facts,
        "asset_identities": identity_facts,
        "allocation_state": _registration_allocation_state(conn),
    }


def _registration_allocation_state(
    conn: sqlite3.Connection,
) -> dict[str, Any]:
    """Return complete typed file-id allocation evidence visible to SQLite."""

    table_names = {
        str(row[0]).casefold()
        for row in conn.execute(
            "SELECT name FROM main.sqlite_schema WHERE type='table'"
        ).fetchall()
    }

    def high_water(table: str, column: str) -> dict[str, Any]:
        if table.casefold() not in table_names:
            return {
                "table_exists": False,
                "row_count": 0,
                "minimum_id": None,
                "maximum_id": None,
                "invalid_id_count": 0,
            }
        row = conn.execute(
            f"""
            SELECT COUNT(*), MIN({column}), MAX({column}),
                   COALESCE(SUM(
                       CASE WHEN typeof({column}) != 'integer' OR {column} < 0
                            THEN 1 ELSE 0 END
                   ), 0)
            FROM main.{table}
            """
        ).fetchone()
        return {
            "table_exists": True,
            "row_count": int(row[0]),
            "minimum_id": None if row[1] is None else int(row[1]),
            "maximum_id": None if row[2] is None else int(row[2]),
            "invalid_id_count": int(row[3]),
        }

    files = high_water("files", "file_id")
    identities = high_water("asset_identities", "file_id")
    retirements = high_water(
        "asset_identity_retirements", "retired_file_id"
    )
    sequence_exists = "sqlite_sequence" in table_names
    sequence_rows: list[dict[str, Any]] = []
    if sequence_exists:
        rows = conn.execute(
            """
            SELECT rowid, name, typeof(name), seq, typeof(seq)
            FROM main.sqlite_sequence
            WHERE name = 'files' COLLATE NOCASE
            ORDER BY name COLLATE BINARY, rowid
            """
        ).fetchall()
        for row in rows:
            sequence_rows.append(
                {
                    "rowid": int(row[0]),
                    "original_name": row[1],
                    "name_storage_class": str(row[2]),
                    "sequence_value": row[3] if type(row[3]) is int else None,
                    "sequence_storage_class": str(row[4]),
                }
            )
    invalid_sequence_count = sum(
        1
        for row in sequence_rows
        if row["name_storage_class"] != "text"
        or row["sequence_storage_class"] != "integer"
        or row["sequence_value"] is None
        or row["sequence_value"] < 0
    )
    return {
        "files": files,
        "asset_identities": identities,
        "retirements": retirements,
        "sqlite_sequence": {
            "table_exists": sequence_exists,
            "matching_row_count": len(sequence_rows),
            "matching_rows": sequence_rows,
            "invalid_row_count": invalid_sequence_count,
            "ambiguous": len(sequence_rows) > 1,
        },
    }


def _read_sqlite_header(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(len(SQLITE_HEADER))


def _database_filesystem_identity(details: os.stat_result) -> dict[str, int]:
    evidence = {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "file_attributes": int(
            getattr(details, "st_file_attributes", 0) or 0
        ),
    }
    if os.name == "nt":
        evidence["creation_time_ns"] = int(details.st_ctime_ns)
    else:
        evidence["metadata_change_time_ns"] = int(details.st_ctime_ns)
    return evidence


def _database_filesystem_state(details: os.stat_result) -> dict[str, int]:
    return {
        "size_bytes": int(details.st_size),
        "modification_time_ns": int(details.st_mtime_ns),
    }


def _canonical_sha256(value: Any) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


@dataclass(frozen=True)
class ControlledWriteResult:
    inserted_file_ids: list[int]
    inserted_rows: list[dict[str, Any]]
    inserted_count: int
    skipped_existing_count: int
    skipped_existing_rows: list[dict[str, Any]]
    conflict_count: int
    conflict_rows: list[dict[str, Any]]
    lookup_queries: int
    insert_queries: int
    transaction_ms: float
    inserted_asset_ids: list[str]
    identity_rows: list[dict[str, Any]]


HASH_INSERT_COLUMNS = [
    "file_id",
    "hash_algorithm",
    "content_hash",
    "size_bytes",
    "source_mtime_ns",
    "processed_at",
    "status",
    "error",
]


@dataclass(frozen=True)
class ControlledHashWriteResult:
    inserted_file_ids: list[int]
    inserted_hash_ids: list[int]
    inserted_rows: list[dict[str, Any]]
    inserted_count: int
    already_present_count: int
    conflict_count: int
    conflict_rows: list[dict[str, Any]]
    lookup_queries: int
    insert_queries: int
    lookup_ms: float
    insert_ms: float
    transaction_ms: float


class ControlledSQLiteWriter:
    def __init__(
        self,
        db_path: str | Path,
        *,
        asset_id_factory: Callable[[], str] = new_asset_id,
        clock: Callable[[], float] = perf_counter,
    ):
        self.db_path = Path(db_path)
        self.asset_id_factory = asset_id_factory
        self._clock = clock

    def apply_new_files(
        self,
        root_name: str,
        rows: Sequence[dict[str, Any]],
        *,
        root_path: str | Path | None = None,
        expected_database_identity: dict[str, Any] | None = None,
        deadline: float | None = None,
        source_plan: SourceRegistration | None = None,
        writer_precondition: Callable[[], None] | None = None,
    ) -> ControlledWriteResult:
        if not rows:
            return ControlledWriteResult([], [], 0, 0, [], 0, [], 0, 0, 0.0, [], [])

        start = self._clock()
        self._assert_apply_deadline(deadline, "writer_entry")
        if expected_database_identity is not None:
            self._assert_database_identity(
                expected_database_identity,
                stage="before_writer_connection",
                connection=None,
                include_mutable_state=True,
                deadline=deadline,
            )
        self._assert_apply_deadline(deadline, "before_writer_connection")
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_asset_ids: list[str] = []
        identity_rows: list[dict[str, Any]] = []
        inserted_rows: list[dict[str, Any]] = []
        skipped_existing_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []

        lookup_ms = 0.0
        sqlite_stage = "writer_connection"
        progress_handler_installed = deadline is not None
        primary_error: BaseException | None = None
        with closing(self._connect_with_deadline(deadline)) as conn:
            try:
                self._assert_apply_deadline(deadline, "after_writer_connection")
                sqlite_stage = "after_writer_connection"
                if expected_database_identity is not None:
                    self._assert_database_identity(
                        expected_database_identity,
                        stage="after_writer_connection",
                        connection=conn,
                        include_mutable_state=True,
                        deadline=deadline,
                    )
                sqlite_stage = "writer_lock_wait"
                conn.execute("BEGIN IMMEDIATE")
                self._assert_apply_deadline(deadline, "after_begin_immediate")
                sqlite_stage = "after_begin_immediate"
                if writer_precondition is not None:
                    writer_precondition()
                if expected_database_identity is not None:
                    self._assert_database_identity(
                        expected_database_identity,
                        stage="after_begin_immediate",
                        connection=conn,
                        include_mutable_state=True,
                        deadline=deadline,
                    )
                sqlite_stage = "schema_readiness"
                coverage = require_asset_identity_write_ready(conn, allow_checkpoint_v2=True)
                if (coverage["schema"]["checkpoint_validation_version"] == 2
                        and asset_identity_guarded_recovery_active(conn)):
                    raise RegistrationGuardedRecoveryActiveError(
                        "An active guarded operation must finish recovery before registration."
                    )
                prepared_rows, batch_conflicts = (
                    self._validate_registration_batch(
                        root_name,
                        rows,
                        root_path=root_path,
                    )
                )
                self._assert_apply_deadline(deadline, "after_batch_validation")
                if batch_conflicts:
                    conn.rollback()
                    return self._registration_conflict_result(
                        start=start,
                        conflict_rows=batch_conflicts,
                        skipped_existing_rows=[],
                        lookup_queries=0,
                        insert_queries=0,
                    )

                sqlite_stage = "database_registration_scan"
                (
                    existing_by_path,
                    existing_by_relative,
                    database_readiness_conflicts,
                    database_lookup_queries,
                ) = self._lookup_existing_registration_paths(
                    conn,
                    root_name,
                    prepared_rows,
                    enforce_path_readiness=root_path is not None,
                    deadline=deadline,
                )
                lookup_queries += database_lookup_queries
                if database_readiness_conflicts:
                    conn.rollback()
                    return self._registration_conflict_result(
                        start=start,
                        conflict_rows=database_readiness_conflicts,
                        skipped_existing_rows=[],
                        lookup_queries=lookup_queries,
                        insert_queries=0,
                    )

                planned_inserts: list[dict[str, Any]] = []
                for row in prepared_rows:
                    classification = self._classify_row(
                        root_name,
                        row,
                        existing_by_path=existing_by_path,
                        existing_by_relative=existing_by_relative,
                    )
                    if classification["status"] == "conflict":
                        conflict_rows.append(classification["row"])
                        continue
                    if classification["status"] == "skip_existing":
                        skipped_existing_rows.append(classification["row"])
                        continue
                    planned_inserts.append(classification["row"])

                if conflict_rows:
                    conn.rollback()
                    return self._registration_conflict_result(
                        start=start,
                        conflict_rows=conflict_rows,
                        skipped_existing_rows=skipped_existing_rows,
                        lookup_queries=lookup_queries,
                        insert_queries=0,
                    )

                if root_path is not None:
                    filesystem_conflicts = (
                        self._registration_filesystem_conflicts(
                            planned_inserts,
                            root_path=Path(root_path),
                            deadline=deadline,
                        )
                    )
                    if filesystem_conflicts:
                        conn.rollback()
                        return self._registration_conflict_result(
                            start=start,
                            conflict_rows=filesystem_conflicts,
                            skipped_existing_rows=skipped_existing_rows,
                            lookup_queries=lookup_queries,
                            insert_queries=0,
                        )

                self._assert_apply_deadline(deadline, "before_allocation")
                if expected_database_identity is not None:
                    self._assert_database_identity(
                        expected_database_identity,
                        stage="before_allocation",
                        connection=conn,
                        include_mutable_state=True,
                        deadline=deadline,
                    )
                sqlite_stage = "file_id_allocation"
                next_file_id = (
                    self._next_file_id(
                        conn,
                        requested_count=len(planned_inserts),
                    )
                    if planned_inserts
                    else 0
                )
                for row in planned_inserts:
                    self._assert_apply_deadline(deadline, "during_inserts")
                    sqlite_stage = "during_inserts"
                    file_id = next_file_id
                    next_file_id += 1
                    cursor = conn.execute(
                        self._insert_sql(),
                        (file_id, *self._registration_row_values(row)),
                    )
                    insert_queries += 1
                    if (
                        cursor.lastrowid is None
                        or int(cursor.lastrowid) != file_id
                    ):
                        raise RuntimeError(
                            "files insert did not preserve the reserved file_id"
                        )
                    asset_id = _insert_asset_identity_prevalidated(
                        conn,
                        file_id,
                        asset_id_factory=self.asset_id_factory,
                    )
                    insert_queries += 1
                    inserted_file_ids.append(file_id)
                    inserted_asset_ids.append(asset_id)
                    identity_rows.append({"file_id": file_id, "asset_id": asset_id})
                    inserted_row = _public_registration_row(row)
                    inserted_row["file_id"] = file_id
                    inserted_row["asset_id"] = asset_id
                    inserted_rows.append(inserted_row)

                if source_plan is not None:
                    sqlite_stage = "source_history"
                    self._assert_apply_deadline(deadline, sqlite_stage)
                    if root_path is None or expected_database_identity is None:
                        raise SourceHistoryConflict("Source history requires guarded registration.")
                    insert_queries += apply_registration(
                        conn, source_plan, root_name, planned_inserts, identity_rows,
                        check_deadline=lambda: self._assert_apply_deadline(deadline, "source_history"),
                    )
                    if source_plan.companion_checks and self._registration_filesystem_conflicts(
                        source_plan.companion_checks, root_path=Path(root_path), deadline=deadline
                    ):
                        raise SourceHistoryConflict("A reviewed source companion changed before commit.")

                if expected_database_identity is not None:
                    sqlite_stage = "before_commit_database_identity"
                    self._assert_database_identity(
                        expected_database_identity,
                        stage="before_commit",
                        connection=conn,
                        include_mutable_state=False,
                        deadline=deadline,
                    )
                self._assert_apply_deadline(
                    deadline, "before_final_filesystem_recheck"
                )

                if root_path is not None:
                    filesystem_conflicts = (
                        self._registration_filesystem_conflicts(
                            planned_inserts,
                            root_path=Path(root_path),
                            deadline=deadline,
                        )
                    )
                    if filesystem_conflicts:
                        conn.rollback()
                        return self._registration_conflict_result(
                            start=start,
                            conflict_rows=filesystem_conflicts,
                            skipped_existing_rows=skipped_existing_rows,
                            lookup_queries=lookup_queries,
                            insert_queries=insert_queries,
                        )

                self._assert_apply_deadline(deadline, "before_commit")
                sqlite_stage = "before_commit"
                conn.commit()
            except BaseException as caught_error:
                primary_error = self._translate_sqlite_deadline_error(
                    caught_error,
                    deadline=deadline,
                    stage=sqlite_stage,
                )
                if progress_handler_installed:
                    try:
                        conn.set_progress_handler(None, 0)
                    except BaseException as cleanup_error:
                        primary_error.add_note(
                            "SQLite progress-handler cleanup also failed: "
                            f"{type(cleanup_error).__name__}: {cleanup_error}"
                        )
                    else:
                        progress_handler_installed = False
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except BaseException as rollback_error:
                        setattr(primary_error, "rollback_failure", rollback_error)
                        setattr(primary_error, "rollback_proven", False)
                        primary_error.add_note(
                            "Registration rollback also failed; recovery is unproven. "
                            f"Secondary error: {type(rollback_error).__name__}: "
                            f"{rollback_error}"
                        )
                if primary_error is caught_error:
                    raise
                raise primary_error from caught_error
            finally:
                if progress_handler_installed:
                    try:
                        conn.set_progress_handler(None, 0)
                    except BaseException as cleanup_error:
                        if primary_error is None:
                            raise
                        primary_error.add_note(
                            "SQLite progress-handler cleanup also failed: "
                            f"{type(cleanup_error).__name__}: {cleanup_error}"
                        )

        transaction_ms = round((self._clock() - start) * 1000.0, 3)
        return ControlledWriteResult(
            inserted_file_ids=inserted_file_ids,
            inserted_rows=inserted_rows,
            inserted_count=len(inserted_file_ids),
            skipped_existing_count=len(skipped_existing_rows),
            skipped_existing_rows=[
                _public_registration_row(row)
                for row in skipped_existing_rows
            ],
            conflict_count=0,
            conflict_rows=[],
            lookup_queries=lookup_queries,
            insert_queries=insert_queries,
            transaction_ms=transaction_ms,
            inserted_asset_ids=inserted_asset_ids,
            identity_rows=identity_rows,
        )

    def _connect_with_deadline(
        self,
        deadline: float | None,
    ) -> sqlite3.Connection:
        self._connection_deadline = deadline
        try:
            return self._connect()
        finally:
            del self._connection_deadline

    def _connect(self) -> sqlite3.Connection:
        deadline = getattr(self, "_connection_deadline", None)
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        remaining = self._remaining_deadline_seconds(
            deadline,
            "writer_connection",
        )
        timeout = 5.0 if remaining is None else remaining
        conn: sqlite3.Connection | None = None
        progress_handler_installed = False
        try:
            conn = sqlite3.connect(self.db_path, timeout=timeout)
            conn.row_factory = sqlite3.Row
            if deadline is not None:
                remaining = self._remaining_deadline_seconds(
                    deadline,
                    "writer_connection",
                )
                assert remaining is not None
                conn.execute(
                    f"PRAGMA busy_timeout={max(0, math.ceil(remaining * 1000.0))}"
                )
                conn.set_progress_handler(
                    lambda: 1 if self._clock() >= deadline else 0,
                    1000,
                )
                progress_handler_installed = True
            conn.execute("PRAGMA foreign_keys=ON")
            self._assert_apply_deadline(deadline, "writer_connection")
            return conn
        except BaseException as caught_error:
            primary_error = self._translate_sqlite_deadline_error(
                caught_error,
                deadline=deadline,
                stage="writer_connection",
            )
            if progress_handler_installed and conn is not None:
                try:
                    conn.set_progress_handler(None, 0)
                except BaseException as cleanup_error:
                    primary_error.add_note(
                        "SQLite progress-handler cleanup also failed: "
                        f"{type(cleanup_error).__name__}: {cleanup_error}"
                    )
            if conn is not None:
                conn.close()
            if primary_error is caught_error:
                raise
            raise primary_error from caught_error

    def _assert_database_identity(
        self,
        expected: dict[str, Any],
        *,
        stage: str,
        connection: sqlite3.Connection | None,
        include_mutable_state: bool,
        deadline: float | None,
    ) -> None:
        self._database_identity_recheck_hook(stage)
        actual = capture_registration_database_identity(
            self.db_path,
            connection=connection,
            include_registration_state=include_mutable_state,
            deadline=deadline,
            clock=self._clock,
            connection_progress_handler_managed=(
                connection is not None and deadline is not None
            ),
        )
        required_keys = [
            "version",
            "resolved_database_path",
            "canonical_database_path_key",
            "regular_file",
            "sqlite_header_valid",
            "filesystem_identity",
            "schema_fingerprint",
            "schema_facts",
        ]
        if include_mutable_state:
            required_keys.extend(
                ["filesystem_state", "registration_state_facts"]
            )
        mismatches = [
            key for key in required_keys if actual.get(key) != expected.get(key)
        ]
        if mismatches:
            raise DatabaseIdentityChangedError(stage, mismatches)

    def _database_identity_recheck_hook(self, stage: str) -> None:
        return None

    def _assert_apply_deadline(
        self,
        deadline: float | None,
        stage: str,
    ) -> None:
        if deadline is not None and self._clock() >= deadline:
            raise RegistrationDeadlineExceededError(stage)

    def _remaining_deadline_seconds(
        self,
        deadline: float | None,
        stage: str,
    ) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise RegistrationDeadlineExceededError(stage)
        return remaining

    def _translate_sqlite_deadline_error(
        self,
        error: BaseException,
        *,
        deadline: float | None,
        stage: str,
    ) -> BaseException:
        if (
            deadline is None
            or not isinstance(error, sqlite3.OperationalError)
            or self._clock() < deadline
        ):
            return error
        sqlite_error_code = getattr(error, "sqlite_errorcode", None)
        deadline_codes = {
            getattr(sqlite3, "SQLITE_BUSY", 5),
            getattr(sqlite3, "SQLITE_LOCKED", 6),
            getattr(sqlite3, "SQLITE_INTERRUPT", 9),
        }
        message = str(error).casefold()
        if sqlite_error_code in deadline_codes or any(
            marker in message
            for marker in ("database is locked", "database table is locked", "interrupted")
        ):
            return RegistrationDeadlineExceededError(stage)
        return error

    def _registration_conflict_result(
        self,
        *,
        start: float,
        conflict_rows: Sequence[dict[str, Any]],
        skipped_existing_rows: Sequence[dict[str, Any]],
        lookup_queries: int,
        insert_queries: int,
    ) -> ControlledWriteResult:
        safe_conflicts = [
            _public_registration_row(row)
            for row in conflict_rows
        ]
        return ControlledWriteResult(
            inserted_file_ids=[],
            inserted_rows=[],
            inserted_count=0,
            skipped_existing_count=len(skipped_existing_rows),
            skipped_existing_rows=[
                _public_registration_row(row)
                for row in skipped_existing_rows
            ],
            conflict_count=len(safe_conflicts),
            conflict_rows=safe_conflicts,
            lookup_queries=lookup_queries,
            insert_queries=insert_queries,
            transaction_ms=round((self._clock() - start) * 1000.0, 3),
            inserted_asset_ids=[],
            identity_rows=[],
        )

    def _validate_registration_batch(
        self,
        root_name: str,
        rows: Sequence[dict[str, Any]],
        *,
        root_path: str | Path | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        prepared_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        relative_groups: dict[str, list[dict[str, Any]]] = {}
        absolute_groups: dict[str, list[dict[str, Any]]] = {}
        approved_root = Path(root_path) if root_path is not None else None

        if approved_root is not None and not approved_root.is_absolute():
            return [], [
                {
                    "conflict_reason": (
                        "The approved registration root must be an absolute path."
                    )
                }
            ]

        for source_row in rows:
            row = dict(source_row)
            if str(row.get("root_name") or "") != root_name:
                row["conflict_reason"] = (
                    "The proposed row root_name does not match the approved "
                    "database root."
                )
                conflict_rows.append(row)
                continue

            relative_path = str(row.get("relative_path") or "")
            try:
                relative_identity = canonicalize_relative_path(relative_path)
            except PathIdentityError as exc:
                row["conflict_reason"] = (
                    "The proposed row has no safe canonical Windows "
                    f"root-relative identity: {exc}"
                )
                conflict_rows.append(row)
                continue
            if relative_path != relative_identity.filesystem_path:
                row["conflict_reason"] = (
                    "The proposed row is not in literal Windows path form."
                )
                conflict_rows.append(row)
                continue
            if relative_path != relative_identity.canonical_path and (
                approved_root is None or not row.get("_expected_sha256")
            ):
                row["conflict_reason"] = (
                    "Registration of this Unicode spelling requires an approved "
                    "root and exact SHA-256 evidence."
                )
                conflict_rows.append(row)
                continue
            row["_registration_relative_identity_key"] = (
                relative_identity.identity_key
            )

            absolute_path = str(row.get("path") or "")
            if not absolute_path:
                row["conflict_reason"] = (
                    "The proposed row requires one filesystem path."
                )
                conflict_rows.append(row)
                continue
            if approved_root is not None and not Path(
                absolute_path
            ).is_absolute():
                row["conflict_reason"] = (
                    "Strict controlled registration requires an absolute "
                    "filesystem path."
                )
                conflict_rows.append(row)
                continue
            absolute_key = canonical_absolute_path_key(absolute_path)
            row["_registration_absolute_identity_key"] = absolute_key

            if approved_root is not None:
                retained_root = str(row.get("_approved_root_path") or "")
                if (
                    not retained_root
                    or canonical_absolute_path_key(retained_root)
                    != canonical_absolute_path_key(approved_root)
                ):
                    row["conflict_reason"] = (
                        "The retained preflight root does not match the "
                        "transaction's approved root."
                    )
                    conflict_rows.append(row)
                    continue
                expected_path = join_root_relative_exact(
                    approved_root,
                    relative_path,
                )
                if filesystem_absolute_path_key(expected_path) != filesystem_absolute_path_key(absolute_path):
                    row["conflict_reason"] = (
                        "The absolute path does not equal the approved root plus "
                        "the literal root-relative path."
                    )
                    conflict_rows.append(row)
                    continue

            relative_groups.setdefault(
                relative_identity.identity_key,
                [],
            ).append(row)
            absolute_groups.setdefault(absolute_key, []).append(row)
            prepared_rows.append(row)

        duplicate_reasons: dict[int, list[str]] = {}
        for grouped_rows, reason in (
            (
                relative_groups.values(),
                "More than one proposed row has the same canonical "
                "root-relative Windows path identity.",
            ),
            (
                absolute_groups.values(),
                "More than one proposed row has the same canonical absolute "
                "Windows path identity.",
            ),
        ):
            for group in grouped_rows:
                if len(group) <= 1:
                    continue
                for row in group:
                    duplicate_reasons.setdefault(id(row), []).append(reason)

        for row in prepared_rows:
            reasons = duplicate_reasons.get(id(row))
            if not reasons:
                continue
            duplicate = dict(row)
            duplicate["conflict_reason"] = " ".join(reasons)
            conflict_rows.append(duplicate)

        return prepared_rows, conflict_rows

    def _registration_filesystem_conflicts(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        root_path: Path,
        deadline: float | None,
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        for row in rows:
            self._assert_apply_deadline(deadline, "filesystem_revalidation")
            reason = self._registration_filesystem_conflict(
                row,
                root_path=root_path,
                deadline=deadline,
            )
            if reason is None:
                continue
            conflict = dict(row)
            conflict["conflict_reason"] = reason
            conflicts.append(conflict)
        return conflicts

    def _registration_filesystem_conflict(
        self,
        row: dict[str, Any],
        *,
        root_path: Path,
        deadline: float | None,
    ) -> str | None:
        try:
            if not root_path.is_absolute():
                return "The approved registration root is not absolute."
            root_before: os.stat_result | None = None
            absolute_root = Path(os.path.abspath(root_path))
            for component in (*reversed(absolute_root.parents), absolute_root):
                self._assert_apply_deadline(deadline, "filesystem_path_walk")
                component_details = os.lstat(component)
                if _is_reparse_stat(component_details):
                    return (
                        "The configured registration root traverses a symlink, "
                        "junction, mount point, or reparse point."
                    )
                root_before = component_details
            if root_before is None:
                return "The approved registration root could not be inspected."
            if _is_reparse_stat(root_before) or not stat.S_ISDIR(
                root_before.st_mode
            ):
                return (
                    "The approved registration root is no longer an ordinary "
                    "reparse-free directory."
                )

            candidate = join_root_relative_exact(root_path, row.get("relative_path"))
            if (
                filesystem_absolute_path_key(candidate)
                != filesystem_absolute_path_key(str(row.get("path") or ""))
            ):
                return (
                    "The candidate path no longer equals the approved root plus "
                    "its literal root-relative path."
                )
            if not path_is_equal_or_beneath(candidate, root_path):
                return "The candidate path is outside the approved root."

            current = root_path
            parts = candidate.relative_to(root_path).parts
            for index, part in enumerate(parts):
                self._assert_apply_deadline(deadline, "filesystem_path_walk")
                current = current / part
                details = os.lstat(current)
                if _is_reparse_stat(details):
                    return (
                        "The approved root-to-file path now contains a symlink, "
                        "junction, mount point, or reparse point."
                    )
                if index < len(parts) - 1 and not stat.S_ISDIR(
                    details.st_mode
                ):
                    return (
                        "A root-relative parent component is no longer a "
                        "directory."
                    )

            details = os.lstat(candidate)
            if _is_reparse_stat(details) or not stat.S_ISREG(details.st_mode):
                return (
                    "The registration candidate is no longer an ordinary "
                    "reparse-free regular file."
                )
            resolved_root = root_path.resolve(strict=True)
            resolved_candidate = candidate.resolve(strict=True)
            if not path_is_equal_or_beneath(
                resolved_candidate,
                resolved_root,
            ):
                return "The resolved candidate escapes the approved root."
            if filesystem_absolute_path_key(resolved_candidate) != filesystem_absolute_path_key(candidate):
                return "The candidate resolves through an alternate filesystem spelling."

            expected = row.get("_filesystem_evidence")
            if not isinstance(expected, dict):
                return (
                    "Complete retained preflight filesystem evidence is "
                    "unavailable."
                )
            if any(key not in expected for key in REGISTRATION_FILESYSTEM_EVIDENCE_KEYS):
                return (
                    "Retained preflight filesystem evidence is incomplete."
                )
            expected_values = {
                key: int(expected[key])
                for key in REGISTRATION_FILESYSTEM_EVIDENCE_KEYS
            }
            actual_values = _filesystem_evidence(details)
            if not expected_values["inode"] or not actual_values["inode"]:
                return (
                    "Stable filesystem object identity could not be proven."
                )
            if any(
                expected_values[key] != actual_values[key]
                for key in REGISTRATION_FILESYSTEM_EVIDENCE_KEYS
            ):
                return (
                    "The file's filesystem identity or retained metadata changed "
                    "after preflight."
                )
            if (
                int(row.get("size_bytes") or 0)
                != actual_values["size_bytes"]
                or int(row.get("mtime_ns") or 0)
                != actual_values["mtime_ns"]
            ):
                return (
                    "The registration row no longer matches current file size "
                    "and modification time."
                )

            expected_sha256 = row.get("_expected_sha256")
            if expected_sha256 is not None:
                if (
                    not isinstance(expected_sha256, str)
                    or len(expected_sha256) != 64
                    or any(
                        character not in "0123456789abcdef"
                        for character in expected_sha256
                    )
                ):
                    return "The retained SHA-256 evidence is invalid."
                descriptor = os.open(
                    candidate,
                    os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0),
                )
                try:
                    opened = os.fstat(descriptor)
                    if _filesystem_evidence(opened) != actual_values:
                        return (
                            "The hash candidate changed before its content was "
                            "opened."
                        )
                    hasher = hashlib.sha256()
                    while True:
                        self._assert_apply_deadline(
                            deadline, "filesystem_hash_read"
                        )
                        chunk = os.read(descriptor, 1024 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                    after_handle = os.fstat(descriptor)
                    if _filesystem_evidence(after_handle) != actual_values:
                        return (
                            "The hash candidate changed while its content was "
                            "read."
                        )
                finally:
                    os.close(descriptor)
                if hasher.hexdigest() != expected_sha256:
                    return (
                        "The file's SHA-256 changed after the reviewed preview."
                    )

            after = os.lstat(candidate)
            if _filesystem_evidence(after) != actual_values:
                return (
                    "The file changed during transaction-time filesystem "
                    "revalidation."
                )
            root_after = os.lstat(root_path)
            if _filesystem_evidence(root_after) != _filesystem_evidence(
                root_before
            ):
                return (
                    "The approved registration root changed during "
                    "transaction-time revalidation."
                )
        except RegistrationDeadlineExceededError:
            raise
        except (OSError, PathIdentityError, RuntimeError, ValueError) as exc:
            return (
                "Transaction-time filesystem revalidation failed closed: "
                f"{type(exc).__name__}: {exc}"
            )
        return None

    def _lookup_existing_registration_paths(
        self,
        conn: sqlite3.Connection,
        root_name: str,
        rows: Sequence[dict[str, Any]],
        *,
        enforce_path_readiness: bool,
        deadline: float | None,
    ) -> tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
        list[dict[str, Any]],
        int,
    ]:
        absolute_candidate_keys = {
            canonical_absolute_path_key(str(row.get("path") or ""))
            for row in rows
        }
        relative_candidate_keys = {
            canonicalize_relative_path(
                row.get("relative_path")
            ).identity_key
            for row in rows
        }
        by_absolute_key: dict[str, list[dict[str, Any]]] = {}
        by_relative_key: dict[str, list[dict[str, Any]]] = {}
        readiness_conflicts: list[dict[str, Any]] = []
        cursor = conn.execute(
            """
            SELECT
                f.file_id,
                ai.asset_id,
                f.path,
                f.root_name,
                f.relative_path,
                f.parent_folder,
                f.top_folder,
                f.filename,
                f.size_bytes,
                f.mtime_ns
            FROM main.files AS f
            LEFT JOIN main.asset_identities AS ai
              ON ai.file_id = f.file_id
            ORDER BY f.file_id
            """
        )
        for sqlite_row in cursor:
            self._assert_apply_deadline(
                deadline, "database_registration_scan"
            )
            payload = dict(sqlite_row)
            invalid_reason = (
                _existing_registration_path_invalid_reason(
                    payload,
                    approved_root_name=root_name,
                )
                if enforce_path_readiness
                else None
            )
            if invalid_reason is not None:
                conflict = dict(payload)
                conflict["conflict_reason"] = invalid_reason
                readiness_conflicts.append(conflict)
                break

            absolute_key = canonical_absolute_path_key(
                str(payload.get("path") or "")
            )
            if absolute_key in absolute_candidate_keys:
                by_absolute_key.setdefault(
                    absolute_key,
                    [],
                ).append(payload)

            if str(payload.get("root_name") or "") != root_name:
                continue
            try:
                relative_key = canonicalize_relative_path(
                    payload.get("relative_path")
                ).identity_key
            except PathIdentityError:
                continue
            if relative_key in relative_candidate_keys:
                by_relative_key.setdefault(
                    relative_key,
                    [],
                ).append(payload)
        return (
            by_absolute_key,
            by_relative_key,
            readiness_conflicts,
            1,
        )

    def _classify_row(
        self,
        root_name: str,
        row: dict[str, Any],
        *,
        existing_by_path: dict[str, list[dict[str, Any]]],
        existing_by_relative: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        path_key = canonical_absolute_path_key(str(row.get("path") or ""))
        relative_key = canonicalize_relative_path(
            row.get("relative_path")
        ).identity_key
        path_matches = existing_by_path.get(path_key, [])
        relative_matches = existing_by_relative.get(relative_key, [])
        payload = dict(row)

        if len(path_matches) > 1 or len(relative_matches) > 1:
            payload["conflict_reason"] = "More than one existing file row matched the same identity evidence."
            return {"status": "conflict", "row": payload}

        if path_matches:
            existing = path_matches[0]
            if str(existing.get("root_name") or "") != root_name:
                payload["conflict_reason"] = "The absolute path is already registered under another root."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            try:
                existing_relative_key = canonicalize_relative_path(
                    existing.get("relative_path")
                ).identity_key
            except PathIdentityError:
                existing_relative_key = ""
            if existing_relative_key != relative_key:
                payload["conflict_reason"] = "The same absolute path is already registered with a different root-relative path."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            payload["existing_row"] = existing
            payload["file_id"] = existing.get("file_id")
            payload["asset_id"] = existing.get("asset_id")
            return {"status": "skip_existing", "row": payload}

        if relative_matches:
            existing = relative_matches[0]
            if canonical_absolute_path_key(
                str(existing.get("path") or "")
            ) != path_key:
                payload["conflict_reason"] = "The same root-relative path is already registered at a different absolute path."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            payload["existing_row"] = existing
            payload["file_id"] = existing.get("file_id")
            payload["asset_id"] = existing.get("asset_id")
            return {"status": "skip_existing", "row": payload}

        return {"status": "insert", "row": payload}

    def _insert_sql(self) -> str:
        placeholders = ",".join("?" for _ in ("file_id", *FILE_INSERT_COLUMNS))
        columns = ", ".join(("file_id", *FILE_INSERT_COLUMNS))
        return f"INSERT INTO files ({columns}) VALUES ({placeholders})"

    def _registration_row_values(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in FILE_INSERT_COLUMNS)

    def _next_file_id(
        self,
        conn: sqlite3.Connection,
        *,
        requested_count: int,
    ) -> int:
        allocation = _registration_allocation_state(conn)
        sequence = allocation["sqlite_sequence"]
        invalid_counts = [
            allocation[name]["invalid_id_count"]
            for name in ("files", "asset_identities", "retirements")
        ]
        if any(invalid_counts) or sequence["invalid_row_count"]:
            raise DatabaseIdentityChangedError(
                "file_id_allocation",
                ["malformed_allocation_state"],
            )
        if sequence["ambiguous"]:
            raise DatabaseIdentityChangedError(
                "file_id_allocation",
                ["ambiguous_sqlite_sequence_files_rows"],
            )
        maxima = [
            allocation[name]["maximum_id"] or 0
            for name in ("files", "asset_identities", "retirements")
        ]
        maxima.extend(
            row["sequence_value"] or 0
            for row in sequence["matching_rows"]
        )
        maximum = max(maxima, default=0)
        count = max(0, int(requested_count))
        if maximum >= SQLITE_MAX_INTEGER or maximum + count > SQLITE_MAX_INTEGER:
            raise OverflowError(
                "no permanent SQLite file_id values remain for registration"
            )
        return maximum + 1

    def _restore_path_key(self, value: str) -> str:
        return value.replace("/", "\\")

class ControlledExactHashWriter:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def apply_sha256_hashes(
        self,
        root_name: str,
        scope: str,
        root_real: Path,
        rows: Sequence[dict[str, Any]],
    ) -> ControlledHashWriteResult:
        if not rows:
            return ControlledHashWriteResult([], [], [], 0, 0, 0, [], 0, 0, 0.0, 0.0, 0.0)

        start = perf_counter()
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_hash_ids: list[int] = []
        inserted_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        already_present_count = 0
        planned_inserts: list[dict[str, Any]] = []

        with closing(self._connect()) as conn, ExitStack() as verified_stack:
            try:
                conn.execute("BEGIN IMMEDIATE")
                lookup_start = perf_counter()
                existing_files, file_lookup_queries = self._lookup_files_by_id(conn, [int(row["file_id"]) for row in rows])
                existing_hashes, hash_lookup_queries = self._lookup_existing_hashes_by_file_id(
                    conn,
                    [int(row["file_id"]) for row in rows],
                )
                lookup_queries += file_lookup_queries + hash_lookup_queries
                transaction_collisions = self._transaction_identity_conflicts(conn, existing_files)
                lookup_queries += len({str(row.get("root_name") or "") for row in existing_files.values()})
                lookup_ms = round((perf_counter() - lookup_start) * 1000.0, 3)
                verified_reads: dict[int, VerifiedCurrentFileRead] = {}
                for row in rows:
                    payload = dict(row)
                    file_id = int(payload["file_id"])
                    existing_file = existing_files.get(file_id)
                    if not existing_file:
                        payload["reason"] = "The file disappeared before hash persistence could start."
                        conflict_rows.append(payload)
                        continue
                    if str(existing_file.get("root_name") or "") != root_name:
                        payload["reason"] = "The file is registered under a different root."
                        conflict_rows.append(payload)
                        continue
                    if not all(
                        str(payload.get(field) or "").strip()
                        for field in ("legacy_path", "hashed_path", "resolved_filesystem_root")
                    ):
                        payload["reason"] = "Current-location hash evidence is incomplete."
                        conflict_rows.append(payload)
                        continue
                    if self._normalize_path(existing_file.get("path")) != self._normalize_path(payload.get("legacy_path")):
                        payload["reason"] = "The stored legacy path changed between preview and transaction."
                        conflict_rows.append(payload)
                        continue
                    if not self._relative_path_in_scope(existing_file.get("relative_path"), scope):
                        payload["reason"] = "The file is outside the requested root-relative scope."
                        conflict_rows.append(payload)
                        continue
                    if not self._is_valid_current_file(existing_file):
                        payload["reason"] = "The registered file row is not stable enough for exact hash persistence."
                        conflict_rows.append(payload)
                        continue
                    if file_id in transaction_collisions:
                        payload["reason"] = "The transaction found a canonical root-relative path collision."
                        conflict_rows.append(payload)
                        continue
                    try:
                        current_path = self._authoritative_current_path(
                            Path(root_real),
                            existing_file,
                            payload,
                        )
                    except (OSError, RuntimeError, ValueError, PathIdentityError):
                        payload["reason"] = "Preview current-location evidence disagrees with the authoritative transaction location."
                        conflict_rows.append(payload)
                        continue
                    try:
                        verified = open_verified_root_relative(
                            Path(root_real),
                            existing_file.get("relative_path"),
                            file_id=file_id,
                            database_root_name=root_name,
                            verification_hook=self._verified_read_hook,
                        )
                        verified_stack.callback(verified.close, verify=False)
                    except CurrentFileLocationError as exc:
                        payload["reason"] = f"The authoritative transaction file could not be verified: {exc}"
                        conflict_rows.append(payload)
                        continue
                    preview_identity = payload.get("_verified_file_identity")
                    try:
                        preview_identity_tuple = tuple(int(value) for value in preview_identity)
                    except (TypeError, ValueError):
                        preview_identity_tuple = ()
                    if (
                        canonical_absolute_path_key(verified.location.path)
                        != canonical_absolute_path_key(current_path)
                        or verified.identity_token != preview_identity_tuple
                        or verified.size_bytes != int(payload.get("hashed_size_bytes") or -1)
                        or verified.mtime_ns != int(payload.get("hashed_mtime_ns") or -1)
                        or verified.size_bytes != int(existing_file.get("size_bytes") or -1)
                        or verified.mtime_ns != int(existing_file.get("mtime_ns") or -1)
                    ):
                        payload["reason"] = "Preview descriptor identity disagrees with the authoritative transaction descriptor."
                        conflict_rows.append(payload)
                        continue
                    self._run_verified_read_hook(
                        "before_transaction_hash",
                        file_id,
                        verified.location.path,
                    )
                    transaction_hash = self._sha256_verified_read(verified)
                    if transaction_hash != str(payload.get("content_hash") or "").lower():
                        payload["reason"] = "The authoritative transaction descriptor content disagrees with the preview digest."
                        conflict_rows.append(payload)
                        continue
                    try:
                        verified.verify_current_identity()
                    except CurrentFileLocationError as exc:
                        payload["reason"] = f"The file changed while transaction hashing: {exc}"
                        conflict_rows.append(payload)
                        continue
                    verified_reads[file_id] = verified
                    existing_hash = existing_hashes.get(file_id)
                    current_hash = str(payload.get("content_hash") or "").lower()
                    if existing_hash:
                        existing_content_hash = str(existing_hash.get("content_hash") or "").lower()
                        existing_status = str(existing_hash.get("status") or "").lower()
                        if self._is_acceptable_hash(existing_hash.get("hash_algorithm"), existing_content_hash, existing_status) and existing_content_hash == current_hash:
                            already_present_count += 1
                            continue
                        payload["existing_hash_row"] = existing_hash
                        payload["reason"] = "A SHA-256 row already occupies this file slot with different or invalid evidence."
                        conflict_rows.append(payload)
                        continue
                    if not self._is_valid_sha256(current_hash):
                        payload["reason"] = "The computed hash is not a valid SHA-256 value."
                        conflict_rows.append(payload)
                        continue
                    payload["status"] = "ok"
                    payload["processed_at"] = payload.get("processed_at") or datetime.now(timezone.utc).isoformat()
                    planned_inserts.append(payload)

                if conflict_rows:
                    conn.rollback()
                    return ControlledHashWriteResult(
                        inserted_file_ids=[],
                        inserted_hash_ids=[],
                        inserted_rows=[],
                        inserted_count=0,
                        already_present_count=already_present_count,
                        conflict_count=len(conflict_rows),
                        conflict_rows=conflict_rows,
                        lookup_queries=lookup_queries,
                        insert_queries=0,
                        lookup_ms=lookup_ms,
                        insert_ms=0.0,
                        transaction_ms=round((perf_counter() - start) * 1000.0, 3),
                    )

                insert_start = perf_counter()
                for row in planned_inserts:
                    file_id = int(row["file_id"])
                    verified = verified_reads[file_id]
                    self._run_verified_read_hook(
                        "before_transaction_insert",
                        file_id,
                        verified.location.path,
                    )
                    verified.verify_current_identity()
                    cursor = conn.execute(self._insert_sql(), self._row_values(row))
                    insert_queries += 1
                    if cursor.lastrowid is not None:
                        inserted_hash_ids.append(int(cursor.lastrowid))
                    inserted_file_ids.append(int(row["file_id"]))
                    inserted_row = dict(row)
                    inserted_row["inserted_hash_id"] = int(cursor.lastrowid) if cursor.lastrowid is not None else None
                    inserted_row["inserted_file_id"] = int(row["file_id"])
                    inserted_rows.append(inserted_row)
                for file_id, verified in verified_reads.items():
                    self._run_verified_read_hook(
                        "before_transaction_commit",
                        file_id,
                        verified.location.path,
                    )
                    verified.verify_current_identity()
                conn.commit()
            except CurrentFileLocationError as exc:
                conn.rollback()
                conflict = dict(rows[0]) if rows else {}
                conflict["reason"] = f"Verified transaction read failed closed: {exc}"
                return ControlledHashWriteResult(
                    inserted_file_ids=[],
                    inserted_hash_ids=[],
                    inserted_rows=[],
                    inserted_count=0,
                    already_present_count=already_present_count,
                    conflict_count=1,
                    conflict_rows=[conflict],
                    lookup_queries=lookup_queries,
                    insert_queries=0,
                    lookup_ms=lookup_ms,
                    insert_ms=0.0,
                    transaction_ms=round((perf_counter() - start) * 1000.0, 3),
                )
            except Exception:
                conn.rollback()
                raise

        transaction_ms = round((perf_counter() - start) * 1000.0, 3)
        return ControlledHashWriteResult(
            inserted_file_ids=inserted_file_ids,
            inserted_hash_ids=inserted_hash_ids,
            inserted_rows=inserted_rows,
            inserted_count=len(inserted_hash_ids),
            already_present_count=already_present_count,
            conflict_count=0,
            conflict_rows=[],
            lookup_queries=lookup_queries,
            insert_queries=insert_queries,
            lookup_ms=lookup_ms,
            insert_ms=round((perf_counter() - insert_start) * 1000.0, 3) if planned_inserts else 0.0,
            transaction_ms=transaction_ms,
        )

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _lookup_files_by_id(self, conn: sqlite3.Connection, file_ids: Sequence[int]) -> tuple[dict[int, dict[str, Any]], int]:
        result: dict[int, dict[str, Any]] = {}
        query_count = 0
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        for start in range(0, len(unique_ids), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_ids[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT file_id, root_name, relative_path, path, filename, extension, size_bytes, mtime_ns, missing, read_error
                FROM files
                WHERE file_id IN ({placeholders})
                ORDER BY file_id
                """,
                tuple(batch),
            ).fetchall()
            query_count += 1
            for row in rows:
                result[int(row["file_id"])] = dict(row)
        return result, query_count

    def _lookup_existing_hashes_by_file_id(
        self,
        conn: sqlite3.Connection,
        file_ids: Sequence[int],
    ) -> tuple[dict[int, dict[str, Any]], int]:
        result: dict[int, dict[str, Any]] = {}
        query_count = 0
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        for start in range(0, len(unique_ids), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_ids[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT hash_id, file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                FROM asset_hashes
                WHERE file_id IN ({placeholders})
                  AND hash_algorithm = 'sha256'
                ORDER BY file_id, hash_id
                """,
                tuple(batch),
            ).fetchall()
            query_count += 1
            for row in rows:
                result[int(row["file_id"])] = dict(row)
        return result, query_count

    def _transaction_identity_conflicts(
        self,
        conn: sqlite3.Connection,
        requested_rows: dict[int, dict[str, Any]],
    ) -> set[int]:
        requested_by_root: dict[str, dict[str, set[int]]] = {}
        for file_id, row in requested_rows.items():
            root_name = str(row.get("root_name") or "")
            try:
                identity = canonicalize_relative_path(row.get("relative_path"))
            except PathIdentityError:
                return set(requested_rows)
            requested_by_root.setdefault(root_name, {}).setdefault(identity.identity_key, set()).add(file_id)

        conflicts: set[int] = set()
        for root_name, requested_keys in requested_by_root.items():
            counts = {key: 0 for key in requested_keys}
            seen_ids = {key: set() for key in requested_keys}
            cursor = conn.execute(
                """
                SELECT file_id, relative_path
                FROM files
                WHERE root_name = ?
                ORDER BY file_id
                """,
                (root_name,),
            )
            while True:
                batch = cursor.fetchmany(2048)
                if not batch:
                    break
                for row in batch:
                    try:
                        identity = canonicalize_relative_path(row["relative_path"])
                    except PathIdentityError:
                        continue
                    if identity.identity_key not in requested_keys:
                        continue
                    counts[identity.identity_key] += 1
                    seen_ids[identity.identity_key].add(int(row["file_id"]))
            for identity_key, requested_ids in requested_keys.items():
                if counts[identity_key] != 1 or seen_ids[identity_key] != requested_ids:
                    conflicts.update(requested_ids)
        return conflicts

    def _normalize_path(self, value: Any) -> str:
        return str(value or "").replace("/", "\\").casefold()

    def _insert_sql(self) -> str:
        placeholders = ",".join("?" for _ in HASH_INSERT_COLUMNS)
        columns = ", ".join(HASH_INSERT_COLUMNS)
        return f"INSERT INTO asset_hashes ({columns}) VALUES ({placeholders})"

    def _row_values(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in HASH_INSERT_COLUMNS)

    def _relative_path_in_scope(self, relative_path: Any, scope: str) -> bool:
        path = str(relative_path or "").replace("/", "\\").casefold()
        scope_key = str(scope or "").replace("/", "\\").casefold()
        if not scope_key:
            return True
        return path == scope_key or path.startswith(scope_key.rstrip("\\") + "\\")

    def _is_valid_current_file(self, row: dict[str, Any]) -> bool:
        if row.get("missing"):
            return False
        if row.get("read_error") not in (None, ""):
            return False
        if not is_image_extension(str(row.get("extension") or "")):
            return False
        return True

    def _authoritative_current_path(
        self,
        root_real: Path,
        row: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> Path:
        if not root_real.is_absolute():
            raise ValueError("The authoritative root must be absolute.")
        stored_relative = canonicalize_relative_path(row.get("relative_path"))
        preview_relative = canonicalize_relative_path(snapshot.get("hashed_relative_path"))
        if stored_relative.filesystem_path != preview_relative.filesystem_path:
            raise ValueError("The preview relative path changed before the transaction.")

        expected_path = join_root_relative_exact(root_real, stored_relative.filesystem_path)
        if not path_is_equal_or_beneath(expected_path, root_real):
            raise ValueError("The transaction-derived path escapes the authoritative root.")

        preview_root = Path(str(snapshot.get("resolved_filesystem_root") or ""))
        preview_path = Path(str(snapshot.get("hashed_path") or ""))
        if canonical_absolute_path_key(preview_root) != canonical_absolute_path_key(root_real):
            raise ValueError("The preview root is not the authoritative root.")
        if filesystem_absolute_path_key(preview_path) != filesystem_absolute_path_key(expected_path):
            raise ValueError("The preview path is not the transaction-derived path.")
        return expected_path

    def _is_valid_sha256(self, content_hash: str) -> bool:
        return len(content_hash) == 64 and all(char in "0123456789abcdef" for char in content_hash.lower())

    def _is_acceptable_hash(self, algorithm: Any, content_hash: str, status: str) -> bool:
        return str(algorithm or "").lower() == "sha256" and self._is_valid_sha256(content_hash) and status in {"ok", "ready", "verified"}

    def _sha256_verified_read(self, verified: VerifiedCurrentFileRead) -> str:
        digest = hashlib.sha256()
        verified.handle.seek(0)
        while True:
            chunk = verified.handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()

    def _verified_read_hook(self, stage: str, file_id: int, path: Path) -> None:
        """Deterministic race-injection seam; production behavior is intentionally empty."""

        return None

    def _run_verified_read_hook(self, stage: str, file_id: int, path: Path) -> None:
        try:
            self._verified_read_hook(stage, file_id, path)
        except CurrentFileLocationError:
            raise
        except Exception as exc:
            raise CurrentFileLocationError(
                "verification_hook_failed",
                "Verified transaction-read coordination failed closed.",
            ) from exc


def _normalize_identity_key(value: Any) -> str:
    return str(value or "").replace("/", "\\").casefold()


def _existing_registration_path_invalid_reason(
    row: dict[str, Any],
    *,
    approved_root_name: str,
) -> str | None:
    path = str(row.get("path") or "")
    pure_path = PureWindowsPath(path)
    if not path or not pure_path.is_absolute() or not pure_path.anchor:
        return (
            "An existing main.files row has no absolute Windows path, so "
            "transaction-time canonical path identity is not provable."
        )
    try:
        path_parts = pure_path.parts[1:]
        canonicalize_relative_path(str(PureWindowsPath(*path_parts)))
    except PathIdentityError as exc:
        return (
            "An existing main.files row has an unsafe absolute Windows path "
            f"identity: {exc}"
        )

    if str(row.get("root_name") or "") != approved_root_name:
        return None
    try:
        canonicalize_relative_path(row.get("relative_path"))
    except PathIdentityError as exc:
        return (
            "An existing main.files row in the approved root has an unsafe "
            f"root-relative Windows path identity: {exc}"
        )
    return None


def _filesystem_evidence(details: os.stat_result) -> dict[str, int]:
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


def _is_reparse_stat(details: os.stat_result) -> bool:
    attributes = int(
        getattr(details, "st_file_attributes", 0) or 0
    )
    reparse_flag = int(
        getattr(
            stat,
            "FILE_ATTRIBUTE_REPARSE_POINT",
            WINDOWS_REPARSE_ATTRIBUTE,
        )
        or WINDOWS_REPARSE_ATTRIBUTE
    )
    return stat.S_ISLNK(details.st_mode) or bool(attributes & reparse_flag)


def _public_registration_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _public_registration_value(item)
            for key, item in value.items()
            if not str(key).startswith("_")
        }
    if isinstance(value, list):
        return [_public_registration_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_public_registration_value(item) for item in value)
    return value


def _public_registration_row(row: dict[str, Any]) -> dict[str, Any]:
    return _public_registration_value(row)
