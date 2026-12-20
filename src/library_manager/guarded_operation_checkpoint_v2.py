"""Database-owned durable checkpoints for future guarded write operations.

``guarded_operation_checkpoint.v2`` deliberately stores accepted recovery
material in SQLite.  Filesystem manifests may mirror a future operation, but
cannot be used to replace this append-only chain.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Iterator, Mapping
import uuid


GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL = "guarded_operation_checkpoint.v2"
GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION = 2
INSTALLATION_TABLE = "guarded_operation_checkpoint_installation"
OPERATIONS_TABLE = "guarded_operations"
CHECKPOINTS_TABLE = "guarded_operation_checkpoints"
MAX_PREPARED_PAYLOAD_BYTES = 64 * 1024 * 1024

INSTALLATION_INSERT_TRIGGER = "trg_guarded_checkpoint_installation_authorize_insert"
INSTALLATION_UPDATE_TRIGGER = "trg_guarded_checkpoint_installation_immutable_update"
INSTALLATION_DELETE_TRIGGER = "trg_guarded_checkpoint_installation_immutable_delete"
OPERATION_INSERT_TRIGGER = "trg_guarded_operations_authorize_insert"
OPERATION_UPDATE_TRIGGER = "trg_guarded_operations_authorize_update"
OPERATION_DELETE_TRIGGER = "trg_guarded_operations_immutable_delete"
CHECKPOINT_INSERT_TRIGGER = "trg_guarded_checkpoints_authorize_insert"
CHECKPOINT_UPDATE_TRIGGER = "trg_guarded_checkpoints_immutable_update"
CHECKPOINT_DELETE_TRIGGER = "trg_guarded_checkpoints_immutable_delete"

_INSTALL_FUNCTION = "_library_manager_guarded_checkpoint_install_authorized"
_INITIALIZE_FUNCTION = "_library_manager_guarded_checkpoint_initialize_authorized"
_CHECKPOINT_FUNCTION = "_library_manager_guarded_checkpoint_append_authorized"
_ADMIN_FUNCTION = "_library_manager_guarded_checkpoint_admin_authorized"
_HEAD_FUNCTION = "_library_manager_guarded_checkpoint_head_authorized"
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.ASCII)
_HASH_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", re.ASCII)
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_.:-]{0,127}", re.ASCII)
_SCOPE_RE = re.compile(r"[ -~]{1,256}", re.ASCII)


class GuardedOperationCheckpointError(RuntimeError):
    """A controlled checkpoint operation could not be proven safe."""


class GuardedOperationSchemaError(GuardedOperationCheckpointError):
    """The installed capability does not exactly match v2."""


class GuardedOperationTempTriggerError(GuardedOperationCheckpointError):
    """A caller-local TEMP trigger could change the protected program."""


class GuardedOperationCommitOutcomeError(GuardedOperationCheckpointError):
    """A commit raised and durable checkpoint state needs caller recovery."""

    def __init__(self, classification: str) -> None:
        super().__init__(classification)
        self.classification = classification


class GuardedOperationPreconditionError(GuardedOperationCheckpointError):
    """A writer-held caller predicate did not prove the transition safe."""


class GuardedOperationDeadlineError(GuardedOperationCheckpointError):
    """An absolute guarded-operation deadline expired before a safe stage."""


_TRANSACTION_CONTROL_TOKENS = {
    "BEGIN",
    "COMMIT",
    "END",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
}


def _first_sql_token(sql: str, *, purpose: str) -> str:
    if type(sql) is not str:
        raise TypeError(f"{purpose} SQL must be a string")
    index = 0
    while True:
        while index < len(sql) and (sql[index].isspace() or sql[index] == ";"):
            index += 1
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline == -1 else newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end == -1:
                raise ValueError(f"{purpose} SQL has an unterminated block comment")
            index = end + 2
            continue
        break
    if index == len(sql):
        raise ValueError(f"{purpose} SQL must not be empty")
    token_end = index
    while token_end < len(sql) and (
        sql[token_end].isalnum() or sql[token_end] == "_"
    ):
        token_end += 1
    return sql[index:token_end].upper()


class GuardedEffectConnection:
    """Restricted view of the helper-owned transaction for one exact effect.

    This is an application contract, not a sandbox.  It intentionally exposes
    the SQLite operations needed by repository-controlled effect helpers while
    withholding commit, rollback, executescript, and transaction-control SQL.
    """

    __slots__ = ("__connection",)

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.__connection = connection

    @property
    def in_transaction(self) -> bool:
        return self.__connection.in_transaction

    @property
    def total_changes(self) -> int:
        return self.__connection.total_changes

    @staticmethod
    def _require_effect_sql(sql: str) -> None:
        sql_keyword = _first_sql_token(sql, purpose="effect")
        if sql_keyword in _TRANSACTION_CONTROL_TOKENS:
            raise GuardedOperationCheckpointError(
                "mapping effect cannot control the helper-owned transaction"
            )

    def execute(
        self,
        sql: str,
        parameters: tuple[Any, ...] | list[Any] = (),
    ) -> sqlite3.Cursor:
        self._require_effect_sql(sql)
        return self.__connection.execute(sql, parameters)

    def executemany(
        self,
        sql: str,
        parameters: Any,
    ) -> sqlite3.Cursor:
        self._require_effect_sql(sql)
        return self.__connection.executemany(sql, parameters)

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        self.__connection.create_function(*args, **kwargs)


class GuardedReadConnection:
    """Read-only view used by writer-held repository preconditions.

    The facade deliberately exposes only single SELECT statements.  It is a
    narrow application callback contract, not a sandbox for hostile Python.
    """

    __slots__ = ("__connection",)

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.__connection = connection

    @property
    def in_transaction(self) -> bool:
        return self.__connection.in_transaction

    def execute(
        self,
        sql: str,
        parameters: tuple[Any, ...] | list[Any] = (),
    ) -> sqlite3.Cursor:
        sql_keyword = _first_sql_token(sql, purpose="precondition")
        if sql_keyword in _TRANSACTION_CONTROL_TOKENS:
            raise GuardedOperationCheckpointError(
                "precondition cannot control the helper-owned transaction"
            )
        if sql_keyword != "SELECT":
            raise GuardedOperationCheckpointError(
                "precondition connection permits SELECT statements only"
            )
        return self.__connection.execute(sql, parameters)


MappingEffect = Callable[[GuardedEffectConnection], Any]
MappingEffectPostcondition = Callable[[GuardedEffectConnection, Any], bool]
GuardedOperationPrecondition = Callable[[GuardedReadConnection], bool]


def _sql_uuid(column: str) -> str:
    return f"typeof({column}) = 'text' AND {column} GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'"


def _sql_hash(column: str) -> str:
    return f"typeof({column}) = 'text' AND {column} GLOB '[0-9a-f]*' AND length({column}) = 64"


def _sql_timestamp(column: str) -> str:
    return f"typeof({column}) = 'text' AND {column} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9]Z' AND length({column}) = 24"


INSTALLATION_TABLE_SQL = f"""
CREATE TABLE {INSTALLATION_TABLE} (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    schema_label TEXT NOT NULL CHECK (schema_label = '{GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL}'),
    schema_version INTEGER NOT NULL CHECK (schema_version = {GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION}),
    database_instance_id TEXT NOT NULL COLLATE BINARY,
    installed_at TEXT NOT NULL,
    installer_implementation TEXT NOT NULL,
    definition_sha256 TEXT NOT NULL COLLATE BINARY,
    CHECK ({_sql_uuid('database_instance_id')}),
    CHECK ({_sql_timestamp('installed_at')}),
    CHECK ({_sql_hash('definition_sha256')})
)
"""

OPERATIONS_TABLE_SQL = f"""
CREATE TABLE {OPERATIONS_TABLE} (
    operation_id TEXT PRIMARY KEY COLLATE BINARY,
    operation_kind TEXT NOT NULL,
    protected_scope TEXT NOT NULL COLLATE BINARY,
    descriptor_sha256 TEXT NOT NULL COLLATE BINARY,
    database_identity_sha256 TEXT NOT NULL COLLATE BINARY,
    operation_genesis_sha256 TEXT NOT NULL COLLATE BINARY,
    expected_batch_count INTEGER NOT NULL CHECK (expected_batch_count > 0),
    provenance TEXT NOT NULL,
    created_at TEXT NOT NULL,
    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('active', 'complete', 'partial', 'abandoned')),
    head_sequence INTEGER NOT NULL CHECK (head_sequence >= 0),
    head_checkpoint_type TEXT NOT NULL CHECK (head_checkpoint_type IN ('initialized', 'prepared', 'mapping_applied', 'committed', 'deferred', 'partial', 'complete', 'abandoned')),
    head_batch_number INTEGER NOT NULL CHECK (head_batch_number >= 0),
    head_checkpoint_sha256 TEXT NOT NULL COLLATE BINARY,
    terminal_at TEXT,
    schema_version INTEGER NOT NULL CHECK (schema_version IN (1, {GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION})),
    CHECK ({_sql_uuid('operation_id')}),
    CHECK ({_sql_hash('descriptor_sha256')}),
    CHECK ({_sql_hash('database_identity_sha256')}),
    CHECK ({_sql_hash('operation_genesis_sha256')}),
    CHECK ({_sql_hash('head_checkpoint_sha256')}),
    CHECK ({_sql_timestamp('created_at')}),
    CHECK (terminal_at IS NULL OR {_sql_timestamp('terminal_at')}),
    CHECK (length(operation_kind) BETWEEN 1 AND 128),
    CHECK (length(protected_scope) BETWEEN 1 AND 256),
    CHECK (length(provenance) BETWEEN 1 AND 256),
    CHECK ((lifecycle = 'active' AND terminal_at IS NULL) OR (lifecycle <> 'active' AND terminal_at IS NOT NULL)),
    CHECK ((head_sequence = 0 AND head_checkpoint_type = 'initialized' AND head_batch_number = 0) OR head_sequence > 0)
)
"""

CHECKPOINTS_TABLE_SQL = f"""
CREATE TABLE {CHECKPOINTS_TABLE} (
    operation_id TEXT NOT NULL COLLATE BINARY,
    sequence_number INTEGER NOT NULL CHECK (sequence_number > 0),
    checkpoint_type TEXT NOT NULL CHECK (checkpoint_type IN ('prepared', 'mapping_applied', 'committed', 'deferred', 'partial', 'complete', 'abandoned')),
    batch_number INTEGER NOT NULL CHECK (batch_number >= 0),
    previous_checkpoint_sha256 TEXT NOT NULL COLLATE BINARY,
    descriptor_sha256 TEXT NOT NULL COLLATE BINARY,
    database_identity_sha256 TEXT NOT NULL COLLATE BINARY,
    pair_count INTEGER CHECK (pair_count IS NULL OR pair_count > 0),
    range_start_file_id INTEGER CHECK (range_start_file_id IS NULL OR range_start_file_id > 0),
    range_end_file_id INTEGER CHECK (range_end_file_id IS NULL OR range_end_file_id > 0),
    prepared_payload_sha256 TEXT COLLATE BINARY,
    prepared_payload BLOB,
    prepared_payload_length INTEGER CHECK (prepared_payload_length IS NULL OR prepared_payload_length BETWEEN 1 AND {MAX_PREPARED_PAYLOAD_BYTES}),
    effect_sha256 TEXT NOT NULL COLLATE BINARY,
    confirmation_evidence_sha256 TEXT COLLATE BINARY,
    recovery_material BLOB,
    recovery_material_sha256 TEXT COLLATE BINARY,
    recovery_material_length INTEGER CHECK (recovery_material_length IS NULL OR recovery_material_length > 0),
    administrative_provenance TEXT,
    administrative_reason TEXT,
    recorded_at TEXT NOT NULL,
    canonical_body BLOB NOT NULL,
    checkpoint_sha256 TEXT NOT NULL COLLATE BINARY,
    schema_version INTEGER NOT NULL CHECK (schema_version IN (1, {GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION})),
    PRIMARY KEY (operation_id, sequence_number),
    FOREIGN KEY (operation_id) REFERENCES {OPERATIONS_TABLE}(operation_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CHECK ({_sql_uuid('operation_id')}),
    CHECK ({_sql_hash('previous_checkpoint_sha256')}),
    CHECK ({_sql_hash('descriptor_sha256')}),
    CHECK ({_sql_hash('database_identity_sha256')}),
    CHECK ({_sql_hash('effect_sha256')}),
    CHECK (prepared_payload_sha256 IS NULL OR {_sql_hash('prepared_payload_sha256')}),
    CHECK (confirmation_evidence_sha256 IS NULL OR {_sql_hash('confirmation_evidence_sha256')}),
    CHECK (recovery_material_sha256 IS NULL OR {_sql_hash('recovery_material_sha256')}),
    CHECK ({_sql_timestamp('recorded_at')}),
    CHECK ({_sql_hash('checkpoint_sha256')}),
    CHECK ((prepared_payload IS NULL AND prepared_payload_length IS NULL) OR (typeof(prepared_payload) = 'blob' AND length(prepared_payload) = prepared_payload_length)),
    CHECK ((recovery_material IS NULL AND recovery_material_length IS NULL) OR (typeof(recovery_material) = 'blob' AND length(recovery_material) = recovery_material_length)),
    CHECK ((checkpoint_type = 'abandoned' AND administrative_provenance IS NOT NULL AND administrative_reason IS NOT NULL AND length(administrative_provenance) BETWEEN 1 AND 128 AND length(administrative_reason) BETWEEN 1 AND 256) OR (checkpoint_type <> 'abandoned' AND administrative_provenance IS NULL AND administrative_reason IS NULL)),
    CHECK ((checkpoint_type = 'prepared' AND prepared_payload IS NOT NULL AND prepared_payload_sha256 IS NOT NULL AND pair_count IS NOT NULL AND range_start_file_id IS NOT NULL AND range_end_file_id IS NOT NULL AND range_start_file_id <= range_end_file_id) OR checkpoint_type <> 'prepared'),
    CHECK (checkpoint_type <> 'prepared' OR batch_number > 0),
    CHECK (checkpoint_type NOT IN ('complete', 'abandoned') OR batch_number >= 0)
)
"""

ACTIVE_SCOPE_INDEX_SQL = f"""
CREATE UNIQUE INDEX ux_guarded_operations_active_scope
ON {OPERATIONS_TABLE}(protected_scope COLLATE BINARY)
WHERE lifecycle = 'active'
"""
CHECKPOINT_HEAD_INDEX_SQL = f"""
CREATE INDEX ix_guarded_checkpoints_operation_sequence
ON {CHECKPOINTS_TABLE}(operation_id, sequence_number)
"""
PREPARED_BATCH_INDEX_SQL = f"""
CREATE UNIQUE INDEX ux_guarded_checkpoints_prepared_batch
ON {CHECKPOINTS_TABLE}(operation_id, batch_number)
WHERE checkpoint_type = 'prepared'
"""

INSTALLATION_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {INSTALLATION_INSERT_TRIGGER}
BEFORE INSERT ON {INSTALLATION_TABLE}
BEGIN
    SELECT CASE WHEN COALESCE({_INSTALL_FUNCTION}(NEW.singleton, NEW.schema_label, NEW.schema_version, NEW.database_instance_id, NEW.installed_at, NEW.installer_implementation, NEW.definition_sha256), 0) <> 1 THEN RAISE(ABORT, 'guarded checkpoint installation requires controlled authorization') END;
END
"""
INSTALLATION_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {INSTALLATION_UPDATE_TRIGGER}
BEFORE UPDATE ON {INSTALLATION_TABLE}
BEGIN SELECT RAISE(ABORT, 'guarded checkpoint installation is immutable'); END
"""
INSTALLATION_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {INSTALLATION_DELETE_TRIGGER}
BEFORE DELETE ON {INSTALLATION_TABLE}
BEGIN SELECT RAISE(ABORT, 'guarded checkpoint installation cannot be deleted'); END
"""
OPERATION_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {OPERATION_INSERT_TRIGGER}
BEFORE INSERT ON {OPERATIONS_TABLE}
BEGIN
    SELECT CASE WHEN COALESCE({_INITIALIZE_FUNCTION}(NEW.operation_id, NEW.operation_kind, NEW.protected_scope, NEW.descriptor_sha256, NEW.database_identity_sha256, NEW.operation_genesis_sha256, NEW.expected_batch_count, NEW.provenance, NEW.created_at, NEW.lifecycle, NEW.head_sequence, NEW.head_checkpoint_type, NEW.head_batch_number, NEW.head_checkpoint_sha256, NEW.terminal_at, NEW.schema_version), 0) <> 1 THEN RAISE(ABORT, 'guarded operation initialization requires controlled authorization') END;
END
"""
OPERATION_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {OPERATION_UPDATE_TRIGGER}
BEFORE UPDATE ON {OPERATIONS_TABLE}
BEGIN
    SELECT CASE WHEN COALESCE({_HEAD_FUNCTION}(OLD.operation_id, OLD.lifecycle, OLD.head_sequence, OLD.head_checkpoint_type, OLD.head_batch_number, OLD.head_checkpoint_sha256, OLD.terminal_at, NEW.operation_id, NEW.operation_kind, NEW.protected_scope, NEW.descriptor_sha256, NEW.database_identity_sha256, NEW.operation_genesis_sha256, NEW.expected_batch_count, NEW.provenance, NEW.created_at, NEW.lifecycle, NEW.head_sequence, NEW.head_checkpoint_type, NEW.head_batch_number, NEW.head_checkpoint_sha256, NEW.terminal_at, NEW.schema_version), 0) <> 1 THEN RAISE(ABORT, 'guarded operation head requires controlled authorization') END;
END
"""
OPERATION_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {OPERATION_DELETE_TRIGGER}
BEFORE DELETE ON {OPERATIONS_TABLE}
BEGIN SELECT RAISE(ABORT, 'guarded operations cannot be deleted'); END
"""
CHECKPOINT_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {CHECKPOINT_INSERT_TRIGGER}
BEFORE INSERT ON {CHECKPOINTS_TABLE}
BEGIN
    SELECT CASE WHEN COALESCE(CASE WHEN NEW.checkpoint_type = 'abandoned' THEN {_ADMIN_FUNCTION}(NEW.operation_id, NEW.sequence_number, NEW.checkpoint_type, NEW.batch_number, NEW.previous_checkpoint_sha256, NEW.descriptor_sha256, NEW.database_identity_sha256, NEW.pair_count, NEW.range_start_file_id, NEW.range_end_file_id, NEW.prepared_payload_sha256, NEW.prepared_payload, NEW.prepared_payload_length, NEW.effect_sha256, NEW.confirmation_evidence_sha256, NEW.recovery_material, NEW.recovery_material_sha256, NEW.recovery_material_length, NEW.administrative_provenance, NEW.administrative_reason, NEW.recorded_at, NEW.canonical_body, NEW.checkpoint_sha256, NEW.schema_version) ELSE {_CHECKPOINT_FUNCTION}(NEW.operation_id, NEW.sequence_number, NEW.checkpoint_type, NEW.batch_number, NEW.previous_checkpoint_sha256, NEW.descriptor_sha256, NEW.database_identity_sha256, NEW.pair_count, NEW.range_start_file_id, NEW.range_end_file_id, NEW.prepared_payload_sha256, NEW.prepared_payload, NEW.prepared_payload_length, NEW.effect_sha256, NEW.confirmation_evidence_sha256, NEW.recovery_material, NEW.recovery_material_sha256, NEW.recovery_material_length, NEW.administrative_provenance, NEW.administrative_reason, NEW.recorded_at, NEW.canonical_body, NEW.checkpoint_sha256, NEW.schema_version) END, 0) <> 1 THEN RAISE(ABORT, 'guarded operation checkpoint requires controlled authorization') END;
END
"""
CHECKPOINT_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {CHECKPOINT_UPDATE_TRIGGER}
BEFORE UPDATE ON {CHECKPOINTS_TABLE}
BEGIN SELECT RAISE(ABORT, 'guarded operation checkpoints are append-only'); END
"""
CHECKPOINT_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {CHECKPOINT_DELETE_TRIGGER}
BEFORE DELETE ON {CHECKPOINTS_TABLE}
BEGIN SELECT RAISE(ABORT, 'guarded operation checkpoints cannot be deleted'); END
"""

_TABLE_SQL = {INSTALLATION_TABLE: INSTALLATION_TABLE_SQL, OPERATIONS_TABLE: OPERATIONS_TABLE_SQL, CHECKPOINTS_TABLE: CHECKPOINTS_TABLE_SQL}
_INDEX_SQL = {
    "ux_guarded_operations_active_scope": ACTIVE_SCOPE_INDEX_SQL,
    "ix_guarded_checkpoints_operation_sequence": CHECKPOINT_HEAD_INDEX_SQL,
    "ux_guarded_checkpoints_prepared_batch": PREPARED_BATCH_INDEX_SQL,
}
_TRIGGER_SQL = {name: sql for name, sql in ((INSTALLATION_INSERT_TRIGGER, INSTALLATION_INSERT_TRIGGER_SQL), (INSTALLATION_UPDATE_TRIGGER, INSTALLATION_UPDATE_TRIGGER_SQL), (INSTALLATION_DELETE_TRIGGER, INSTALLATION_DELETE_TRIGGER_SQL), (OPERATION_INSERT_TRIGGER, OPERATION_INSERT_TRIGGER_SQL), (OPERATION_UPDATE_TRIGGER, OPERATION_UPDATE_TRIGGER_SQL), (OPERATION_DELETE_TRIGGER, OPERATION_DELETE_TRIGGER_SQL), (CHECKPOINT_INSERT_TRIGGER, CHECKPOINT_INSERT_TRIGGER_SQL), (CHECKPOINT_UPDATE_TRIGGER, CHECKPOINT_UPDATE_TRIGGER_SQL), (CHECKPOINT_DELETE_TRIGGER, CHECKPOINT_DELETE_TRIGGER_SQL))}
GUARDED_OPERATION_CHECKPOINT_SCHEMA_SQL = ";\n".join([*(item.strip() for item in _TABLE_SQL.values()), *(item.strip() for item in _INDEX_SQL.values()), *(item.strip() for item in _TRIGGER_SQL.values())]) + ";\n"


def _normal_sql(value: str) -> str:
    """Collapse whitespace outside quoted SQL tokens, preserving their bytes."""

    source = value.strip()
    if source.endswith(";"):
        source = source[:-1].rstrip()
    normalized: list[str] = []
    pending_space = False
    quote: str | None = None
    index = 0
    while index < len(source):
        character = source[index]
        if quote is not None:
            normalized.append(character)
            if quote == "[":
                if character == "]":
                    quote = None
            elif character == quote:
                if index + 1 < len(source) and source[index + 1] == quote:
                    index += 1
                    normalized.append(source[index])
                else:
                    quote = None
            index += 1
            continue
        if character.isspace():
            pending_space = bool(normalized)
            index += 1
            continue
        if pending_space:
            normalized.append(" ")
            pending_space = False
        normalized.append(character)
        if character in ("'", '"', "`", "["):
            quote = character
        index += 1
    return "".join(normalized)


def guarded_operation_checkpoint_schema_definition_fingerprint() -> str:
    body = json.dumps([GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL, GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION, GUARDED_OPERATION_CHECKPOINT_SCHEMA_SQL], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _validated_deadline(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("deadline must be a finite absolute monotonic time")
    return float(deadline)


def _check_deadline(deadline: float | None, stage: str) -> None:
    normalized = _validated_deadline(deadline)
    if normalized is not None and time.monotonic() >= normalized:
        raise GuardedOperationDeadlineError(
            f"guarded operation deadline exceeded before {stage}"
        )


@contextmanager
def _bounded_busy_timeout(
    conn: sqlite3.Connection,
    deadline: float | None,
) -> Iterator[None]:
    """Cap SQLite busy waiting to one absolute budget and restore the caller."""

    normalized = _validated_deadline(deadline)
    if normalized is None:
        yield
        return
    _check_deadline(normalized, "deadline setup")
    row = conn.execute("PRAGMA busy_timeout").fetchone()
    if row is None or type(row[0]) is not int or int(row[0]) < 0:
        raise GuardedOperationCheckpointError("could not read busy_timeout")
    original = int(row[0])
    remaining_ms = max(1, math.ceil((normalized - time.monotonic()) * 1000))
    bounded = min(original, remaining_ms)
    conn.execute(f"PRAGMA busy_timeout={bounded}")
    observed = conn.execute("PRAGMA busy_timeout").fetchone()
    if observed is None or int(observed[0]) != bounded:
        raise GuardedOperationCheckpointError("could not bound busy_timeout")
    primary_error: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            conn.execute(f"PRAGMA busy_timeout={original}")
            restored = conn.execute("PRAGMA busy_timeout").fetchone()
            if restored is None or int(restored[0]) != original:
                raise GuardedOperationCheckpointError(
                    "could not restore busy_timeout"
                )
        except BaseException:
            if primary_error is None:
                raise


def _refresh_busy_timeout(
    conn: sqlite3.Connection,
    deadline: float | None,
) -> None:
    """Shrink the active busy cap to the current remaining budget."""

    normalized = _validated_deadline(deadline)
    if normalized is None:
        return
    _check_deadline(normalized, "busy-time budget refresh")
    row = conn.execute("PRAGMA busy_timeout").fetchone()
    if row is None or type(row[0]) is not int or int(row[0]) < 0:
        raise GuardedOperationCheckpointError("could not read busy_timeout")
    current = int(row[0])
    now = time.monotonic()
    if now >= normalized:
        raise GuardedOperationDeadlineError(
            "guarded operation deadline exceeded refreshing busy-time budget"
        )
    remaining_ms = max(1, math.ceil((normalized - now) * 1000))
    bounded = min(current, remaining_ms)
    if bounded != current:
        conn.execute(f"PRAGMA busy_timeout={bounded}")
    observed = conn.execute("PRAGMA busy_timeout").fetchone()
    if observed is None or int(observed[0]) != bounded:
        raise GuardedOperationCheckpointError("could not refresh busy_timeout")


def _begin_immediate(conn: sqlite3.Connection, deadline: float | None) -> None:
    _check_deadline(deadline, "writer transaction acquisition")
    _refresh_busy_timeout(conn, deadline)
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if deadline is not None and time.monotonic() >= deadline:
            raise GuardedOperationDeadlineError(
                "guarded operation deadline exceeded acquiring writer transaction"
            ) from exc
        raise
    _check_deadline(deadline, "writer-held validation")


def _require_writer_held_precondition(
    conn: sqlite3.Connection,
    callback: GuardedOperationPrecondition | None,
    deadline: float | None,
    *,
    label: str,
) -> None:
    if callback is None:
        return
    if not callable(callback):
        raise ValueError(f"{label} must be callable")
    _check_deadline(deadline, label)
    accepted = callback(GuardedReadConnection(conn))
    if not conn.in_transaction:
        raise GuardedOperationCheckpointError(
            f"{label} changed helper transaction ownership"
        )
    _check_deadline(deadline, f"{label} result")
    if accepted is not True:
        raise GuardedOperationPreconditionError(f"{label} was not proven")


def _valid_uuid(value: Any) -> bool:
    return type(value) is str and _UUID_RE.fullmatch(value) is not None


def _hash(value: Any, name: str) -> str:
    if type(value) is not str or _HASH_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be 64 lowercase hexadecimal characters")
    return value


def _token(value: Any, name: str, *, max_length: int = 128) -> str:
    if type(value) is not str or len(value) > max_length or _TOKEN_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a normalized lowercase token")
    return value


def _scope(value: Any, name: str) -> str:
    if type(value) is not str or _SCOPE_RE.fullmatch(value) is None or value != value.strip():
        raise ValueError(f"{name} must be bounded printable ASCII without surrounding whitespace")
    return value


def _timestamp(value: Any, name: str) -> str:
    if type(value) is not str or _TIMESTAMP_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a canonical UTC millisecond timestamp")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        raise ValueError(f"{name} is not a real UTC timestamp") from exc
    return value


def database_identity_sha256(database_instance_id: str) -> str:
    """Return the path-independent logical identity digest for this DB."""
    if not _valid_uuid(database_instance_id):
        raise ValueError("database_instance_id must be a lowercase UUIDv4")
    canonical = json.dumps(["library-manager.sqlite-instance.v1", database_instance_id], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@contextmanager
def _trusted_schema(conn: sqlite3.Connection) -> Iterator[None]:
    row = conn.execute("PRAGMA trusted_schema").fetchone()
    if row is None or int(row[0]) not in (0, 1):
        raise GuardedOperationCheckpointError("could not read trusted_schema")
    original = int(row[0])
    if original == 0:
        conn.execute("PRAGMA trusted_schema=ON")
        if int(conn.execute("PRAGMA trusted_schema").fetchone()[0]) != 1:
            raise GuardedOperationCheckpointError("controlled checkpoint write requires trusted_schema=ON")
    try:
        yield
    finally:
        if original == 0:
            conn.execute("PRAGMA trusted_schema=OFF")
            restored = conn.execute("PRAGMA trusted_schema").fetchone()
            if restored is None or int(restored[0]) != 0:
                raise GuardedOperationCheckpointError("could not restore trusted_schema")


def _install_deny_functions(conn: sqlite3.Connection) -> None:
    conn.create_function(_INSTALL_FUNCTION, 7, lambda *_values: 0)
    conn.create_function(_INITIALIZE_FUNCTION, 16, lambda *_values: 0)
    conn.create_function(_CHECKPOINT_FUNCTION, 24, lambda *_values: 0)
    conn.create_function(_ADMIN_FUNCTION, 24, lambda *_values: 0)
    conn.create_function(_HEAD_FUNCTION, 23, lambda *_values: 0)


def _execute_exact(conn: sqlite3.Connection, function: str, arity: int, expected: tuple[Any, ...], sql: str, parameters: tuple[Any, ...]) -> None:
    state = {"active": True, "consumed": False}
    def authorize(*actual: Any) -> int:
        if not state["active"] or state["consumed"]:
            return 0
        state["consumed"] = True
        if actual != expected or any(type(a) is not type(e) for a, e in zip(actual, expected)):
            state["active"] = False
            return 0
        return 1
    conn.create_function(function, arity, authorize)
    try:
        with _trusted_schema(conn):
            conn.execute(sql, parameters)
    finally:
        state["active"] = False
        try:
            _install_deny_functions(conn)
        except sqlite3.DatabaseError:
            pass


def _assert_no_temp_trigger_conflicts(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT name FROM temp.sqlite_schema WHERE type = 'trigger' AND tbl_name COLLATE NOCASE IN (?, ?, ?) ORDER BY name COLLATE BINARY", (INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE)).fetchall()
    if rows:
        raise GuardedOperationTempTriggerError("caller-local TEMP trigger targets guarded checkpoint tables: " + ", ".join(str(row[0]) for row in rows))


def install_guarded_operation_checkpoint_schema_in_transaction(
    conn: sqlite3.Connection,
    *,
    installer_implementation: str = "library_manager.guarded_operation_checkpoint",
    database_instance_id: str | None = None,
    installed_at: str | None = None,
) -> Mapping[str, Any]:
    """Install exact v2 while preserving caller-owned transaction control."""

    _token(installer_implementation, "installer_implementation")
    if not conn.in_transaction:
        raise GuardedOperationCheckpointError(
            "in-transaction schema installation requires an active caller-owned transaction"
        )
    _assert_no_temp_trigger_conflicts(conn)
    facts = inspect_guarded_operation_checkpoint_schema_connection(conn)
    if facts["schema_ready"]:
        return facts
    expected_names = tuple({**_TABLE_SQL, **_INDEX_SQL, **_TRIGGER_SQL})
    placeholders = ", ".join("?" for _ in expected_names)
    existing = conn.execute(
        "SELECT COUNT(*) FROM main.sqlite_schema "
        f"WHERE name COLLATE NOCASE IN ({placeholders})",
        expected_names,
    ).fetchone()
    if existing is not None and int(existing[0]) != 0:
        raise GuardedOperationSchemaError("partial or incompatible guarded checkpoint schema requires reconciliation")
    instance_id = (
        str(uuid.uuid4())
        if database_instance_id is None
        else database_instance_id
    )
    if not _valid_uuid(instance_id):
        raise ValueError("database_instance_id must be a lowercase UUIDv4")
    installation_time = _utc_now() if installed_at is None else _timestamp(
        installed_at, "installed_at"
    )
    fingerprint = guarded_operation_checkpoint_schema_definition_fingerprint()
    expected = (1, GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL, GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION, instance_id, installation_time, installer_implementation, fingerprint)
    for sql in _TABLE_SQL.values(): conn.execute(sql)
    for sql in _INDEX_SQL.values(): conn.execute(sql)
    for sql in _TRIGGER_SQL.values(): conn.execute(sql)
    _execute_exact(conn, _INSTALL_FUNCTION, 7, expected, f"INSERT INTO main.{INSTALLATION_TABLE}(singleton, schema_label, schema_version, database_instance_id, installed_at, installer_implementation, definition_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)", expected)
    installed = inspect_guarded_operation_checkpoint_schema_connection(conn)
    if (
        not installed["schema_ready"]
        or installed["database_instance_id"] != instance_id
    ):
        raise GuardedOperationSchemaError(
            "guarded checkpoint schema post-install verification failed"
        )
    return installed


def install_guarded_operation_checkpoint_schema(conn: sqlite3.Connection, *, installer_implementation: str = "library_manager.guarded_operation_checkpoint") -> Mapping[str, Any]:
    """Install v2 into a disposable/new DB, or inspect an exact existing v2."""
    _token(installer_implementation, "installer_implementation")
    if conn.in_transaction:
        raise GuardedOperationCheckpointError("schema installation requires no caller-owned transaction")
    _assert_no_temp_trigger_conflicts(conn)
    facts = inspect_guarded_operation_checkpoint_schema_connection(conn)
    if facts["schema_ready"]:
        return facts
    try:
        conn.execute("BEGIN IMMEDIATE")
        install_guarded_operation_checkpoint_schema_in_transaction(
            conn,
            installer_implementation=installer_implementation,
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return inspect_guarded_operation_checkpoint_schema_connection(conn)


def inspect_guarded_operation_checkpoint_schema_connection(conn: sqlite3.Connection) -> dict[str, Any]:
    expected = {**_TABLE_SQL, **_INDEX_SQL, **_TRIGGER_SQL}
    placeholders = ", ".join("?" for _ in expected)
    rows = conn.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
        f"WHERE name COLLATE NOCASE IN ({placeholders})",
        tuple(expected),
    ).fetchall()
    observed = {str(row[1]): (str(row[0]), row[3]) for row in rows}
    missing, altered = [], []
    for name, sql in expected.items():
        row = observed.get(name)
        wanted_type = "table" if name in _TABLE_SQL else "index" if name in _INDEX_SQL else "trigger"
        if row is None: missing.append(name)
        elif row[0] != wanted_type or row[1] is None or _normal_sql(str(row[1])) != _normal_sql(sql): altered.append(name)
    protected = {INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE}
    unexpected = [str(row[0]) for row in conn.execute("SELECT name FROM main.sqlite_schema WHERE type = 'trigger' AND tbl_name COLLATE NOCASE IN (?, ?, ?) AND name COLLATE NOCASE NOT IN (?, ?, ?, ?, ?, ?, ?, ?, ?) ORDER BY name COLLATE BINARY", (*protected, *tuple(_TRIGGER_SQL))).fetchall()]
    installation = None
    if not missing and not altered:
        installation = conn.execute(f"SELECT singleton, schema_label, schema_version, database_instance_id, installed_at, installer_implementation, definition_sha256 FROM main.{INSTALLATION_TABLE}").fetchall()
    singleton_ready = False
    if (
        installation
        and len(installation) == 1
        and tuple(installation[0][:3])
        == (
            1,
            GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL,
            GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION,
        )
        and _valid_uuid(installation[0][3])
    ):
        try:
            singleton_ready = (
                _hash(installation[0][6], "definition_sha256")
                == guarded_operation_checkpoint_schema_definition_fingerprint()
            )
        except ValueError:
            singleton_ready = False
    return {"schema_label": GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL, "schema_version": GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION, "schema_ready": not missing and not altered and not unexpected and singleton_ready, "missing_objects": missing, "altered_objects": altered, "unexpected_protected_triggers": unexpected, "installation_singleton_ready": singleton_ready, "database_instance_id": str(installation[0][3]) if singleton_ready else None, "database_identity_sha256": database_identity_sha256(str(installation[0][3])) if singleton_ready else None}


def require_guarded_operation_checkpoint_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    facts = inspect_guarded_operation_checkpoint_schema_connection(conn)
    if not facts["schema_ready"]:
        raise GuardedOperationSchemaError("guarded_operation_checkpoint.v2 is not exactly installed")
    return facts


LEGACY_V1_DEFINITION_SHA256 = "c78a4df3b1e997a3f17bc4a0de45df424ea5b0e391cdd88743e117e26e40f831"


def _legacy_v1_definitions() -> dict[str, str]:
    """Reconstruct the frozen v1 DDL exactly; never use this to create new operations."""
    definitions = {**_TABLE_SQL, **_INDEX_SQL, **_TRIGGER_SQL}
    definitions[INSTALLATION_TABLE] = (definitions[INSTALLATION_TABLE]
        .replace("guarded_operation_checkpoint.v2", "guarded_operation_checkpoint.v1")
        .replace("schema_version = 2", "schema_version = 1"))
    definitions[OPERATIONS_TABLE] = (definitions[OPERATIONS_TABLE]
        .replace("'active', 'complete', 'partial', 'abandoned'", "'active', 'complete', 'abandoned'")
        .replace("'committed', 'deferred', 'partial', 'complete'", "'committed', 'complete'")
        .replace("schema_version IN (1, 2)", "schema_version = 1"))
    definitions[CHECKPOINTS_TABLE] = (definitions[CHECKPOINTS_TABLE]
        .replace("'committed', 'deferred', 'partial', 'complete'", "'committed', 'complete'")
        .replace("schema_version IN (1, 2)", "schema_version = 1"))
    sql = ";\n".join(definitions[name].strip() for name in definitions) + ";\n"
    body = json.dumps(["guarded_operation_checkpoint.v1", 1, sql], ensure_ascii=True,
                      separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(body).hexdigest() != LEGACY_V1_DEFINITION_SHA256:
        raise GuardedOperationSchemaError("frozen v1 DDL reconstruction differs")
    return definitions


def inspect_legacy_v1_checkpoint_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Exact, read-only v1 inspection before a separately authorized migration."""
    expected = _legacy_v1_definitions()
    rows = conn.execute("SELECT type, name, sql FROM main.sqlite_schema WHERE name IN ("
                        + ",".join("?" for _ in expected) + ")", tuple(expected)).fetchall()
    observed = {str(row[1]): (str(row[0]), row[2]) for row in rows}
    for name, sql in expected.items():
        kind = "table" if name in _TABLE_SQL else "index" if name in _INDEX_SQL else "trigger"
        actual = observed.get(name)
        if actual is None or actual[0] != kind or actual[1] is None or _normal_sql(str(actual[1])) != _normal_sql(sql):
            raise GuardedOperationSchemaError(f"legacy v1 guarded schema differs at {name}")
    unexpected = conn.execute(
        "SELECT name FROM main.sqlite_schema WHERE type='trigger' AND tbl_name IN (?,?,?) "
        "AND name NOT IN (" + ",".join("?" for _ in _TRIGGER_SQL) + ")",
        (INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE, *tuple(_TRIGGER_SQL)),
    ).fetchall()
    if unexpected:
        raise GuardedOperationSchemaError("unexpected trigger protects legacy v1 tables")
    unexpected_indexes = conn.execute(
        "SELECT name FROM main.sqlite_schema WHERE type='index' AND tbl_name IN (?,?,?) "
        "AND name NOT IN (" + ",".join("?" for _ in _INDEX_SQL) + ") "
        "AND name NOT LIKE 'sqlite_autoindex_%'",
        (INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE, *tuple(_INDEX_SQL)),
    ).fetchall()
    if unexpected_indexes:
        raise GuardedOperationSchemaError("unexpected index protects legacy v1 tables")
    row = conn.execute(f"SELECT * FROM main.{INSTALLATION_TABLE}").fetchall()
    if (len(row) != 1 or tuple(row[0][:3]) != (1, "guarded_operation_checkpoint.v1", 1)
            or str(row[0][6]) != LEGACY_V1_DEFINITION_SHA256 or not _valid_uuid(row[0][3])):
        raise GuardedOperationSchemaError("legacy v1 installation singleton differs")
    return {"schema_ready": True, "database_instance_id": str(row[0][3]),
            "installation": tuple(row[0])}


def migrate_guarded_operation_checkpoint_v1_to_v2(conn: sqlite3.Connection, *,
                                                    acknowledgement: str,
                                                    expected_operation_id: str | None = None,
                                                    expected_head_sha256: str | None = None,
                                                    expected_head_sequence: int | None = None) -> dict[str, Any]:
    """Transactionally widen exact v1 constraints without changing checkpoint evidence.

    This is an explicit deployment operation, never called by the writer or
    resume path. A verified database backup and an exclusive writer lock are
    deployment prerequisites; this function also takes SQLite's write lock.
    """
    if acknowledgement != "MIGRATE_GUARDED_CHECKPOINT_V1_TO_V2_WITH_VERIFIED_BACKUP":
        raise ValueError("migration requires its distinct acknowledgement")
    if conn.in_transaction:
        raise GuardedOperationCheckpointError("migration requires no caller transaction")
    if any(value is not None for value in (expected_operation_id, expected_head_sha256, expected_head_sequence)):
        if (not isinstance(expected_operation_id, str) or not _valid_uuid(expected_operation_id)
                or not isinstance(expected_head_sha256, str) or _hash(expected_head_sha256, "expected_head_sha256") != expected_head_sha256
                or type(expected_head_sequence) is not int or expected_head_sequence < 0):
            raise ValueError("migration requires a complete expected operation head")
    _assert_no_temp_trigger_conflicts(conn)
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    required_sync = "FULL" if journal_mode == "wal" else "EXTRA" if journal_mode == "delete" else None
    if required_sync is None:
        raise GuardedOperationSchemaError(f"migration rejects SQLite journal_mode={journal_mode}")
    conn.execute(f"PRAGMA synchronous={required_sync}")
    if int(conn.execute("PRAGMA synchronous").fetchone()[0]) != (2 if required_sync == "FULL" else 3):
        raise GuardedOperationSchemaError("migration could not enable durable SQLite synchronization")
    legacy = inspect_legacy_v1_checkpoint_schema(conn)
    instance_id = legacy["database_instance_id"]
    before = [(str(row[0]), str(row[1]), int(row[2])) for row in conn.execute(
        f"SELECT operation_id, head_checkpoint_sha256, head_sequence FROM main.{OPERATIONS_TABLE} ORDER BY operation_id")]
    for operation_id, _, _ in before:
        if not _verify_guarded_operation_chain(conn, operation_id,
                schema_facts={"database_identity_sha256": database_identity_sha256(instance_id)}):
            raise GuardedOperationSchemaError(f"legacy operation chain invalid: {operation_id}")
    protected = {INSTALLATION_TABLE, OPERATIONS_TABLE, CHECKPOINTS_TABLE}
    for (name,) in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'"):
        if name in protected or str(name).startswith("sqlite_"):
            continue
        for fk in conn.execute(f"PRAGMA main.foreign_key_list('{name}')"):
            if fk[2] in protected:
                raise GuardedOperationSchemaError(f"external foreign key references guarded table: {name}")
    shadows = {name: name + "_v2_migration" for name in protected}
    if any(conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=?", (name,)).fetchone()
           for name in shadows.values()):
        raise GuardedOperationSchemaError("migration shadow table name already exists")
    foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        inspect_legacy_v1_checkpoint_schema(conn)
        if expected_operation_id is not None:
            head = conn.execute(f"SELECT head_checkpoint_sha256, head_sequence FROM main.{OPERATIONS_TABLE} "
                                "WHERE operation_id=?", (expected_operation_id,)).fetchone()
            if head is None or tuple(head) != (expected_head_sha256, expected_head_sequence):
                raise GuardedOperationSchemaError("operation head changed before schema migration")
        for name, sql in _TABLE_SQL.items():
            shadow_sql = sql.replace(f"CREATE TABLE {name} (", f"CREATE TABLE {shadows[name]} (")
            if name == CHECKPOINTS_TABLE:
                shadow_sql = shadow_sql.replace(f"REFERENCES {OPERATIONS_TABLE}(",
                                                f"REFERENCES {shadows[OPERATIONS_TABLE]}(")
            conn.execute(shadow_sql)
        conn.execute(f"INSERT INTO main.{shadows[OPERATIONS_TABLE]} SELECT * FROM main.{OPERATIONS_TABLE}")
        conn.execute(f"INSERT INTO main.{shadows[CHECKPOINTS_TABLE]} SELECT * FROM main.{CHECKPOINTS_TABLE}")
        for name in _TRIGGER_SQL:
            conn.execute(f"DROP TRIGGER main.{name}")
        for name in (CHECKPOINTS_TABLE, OPERATIONS_TABLE, INSTALLATION_TABLE):
            conn.execute(f"DROP TABLE main.{name}")
        for sql in _TABLE_SQL.values():
            conn.execute(sql)
        conn.execute(f"INSERT INTO main.{OPERATIONS_TABLE} SELECT * FROM main.{shadows[OPERATIONS_TABLE]}")
        conn.execute(f"INSERT INTO main.{CHECKPOINTS_TABLE} SELECT * FROM main.{shadows[CHECKPOINTS_TABLE]}")
        for name in (CHECKPOINTS_TABLE, OPERATIONS_TABLE, INSTALLATION_TABLE):
            conn.execute(f"DROP TABLE main.{shadows[name]}")
        installation = (1, GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL,
                        GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION, instance_id,
                        _utc_now(), "library_manager.guarded_operation_checkpoint.v1_to_v2",
                        guarded_operation_checkpoint_schema_definition_fingerprint())
        conn.execute(f"INSERT INTO main.{INSTALLATION_TABLE} VALUES (?,?,?,?,?,?,?)", installation)
        for sql in _INDEX_SQL.values():
            conn.execute(sql)
        for sql in _TRIGGER_SQL.values():
            conn.execute(sql)
        installed = inspect_guarded_operation_checkpoint_schema_connection(conn)
        after = [(str(row[0]), str(row[1]), int(row[2])) for row in conn.execute(
            f"SELECT operation_id, head_checkpoint_sha256, head_sequence FROM main.{OPERATIONS_TABLE} ORDER BY operation_id")]
        if not installed["schema_ready"] or installed["database_instance_id"] != instance_id or before != after:
            raise GuardedOperationSchemaError(f"v2 migration changed schema/identity/heads: {installed}, {before == after}")
        if not all(_verify_guarded_operation_chain(conn, operation_id) for operation_id, _, _ in after):
            raise GuardedOperationSchemaError("v2 migration changed historical checkpoint validity")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise GuardedOperationSchemaError("v2 migration foreign-key check failed")
        conn.commit()
        return {"schema_ready": True, "schema_version": 2, "database_instance_id": instance_id,
                "preserved_operation_count": len(after), "legacy_definition_sha256": LEGACY_V1_DEFINITION_SHA256,
                "definition_sha256": guarded_operation_checkpoint_schema_definition_fingerprint()}
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")


def _genesis(operation_id: str, operation_kind: str, scope: str, descriptor: str, identity: str, expected_batches: int, provenance: str, created_at: str) -> str:
    return hashlib.sha256(json.dumps(["guarded-operation-genesis.v1", operation_id, operation_kind, scope, descriptor, identity, expected_batches, provenance, created_at], ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def initialize_guarded_operation(
    conn: sqlite3.Connection,
    *,
    operation_id: str,
    operation_kind: str,
    protected_scope: str,
    descriptor_sha256: str,
    expected_batch_count: int,
    provenance: str,
    created_at: str | None = None,
    precondition: GuardedOperationPrecondition | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Create an operation after an optional writer-held read precondition."""

    _check_deadline(deadline, "initialization validation")
    if conn.in_transaction:
        raise GuardedOperationCheckpointError(
            "initialization requires no caller-owned transaction"
        )
    if not _valid_uuid(operation_id):
        raise ValueError("operation_id must be a lowercase UUIDv4")
    kind = _token(operation_kind, "operation_kind")
    scope = _scope(protected_scope, "protected_scope")
    descriptor = _hash(descriptor_sha256, "descriptor_sha256")
    normalized_provenance = _scope(provenance, "provenance")
    if type(expected_batch_count) is not int or expected_batch_count <= 0:
        raise ValueError("expected_batch_count must be positive")
    if precondition is not None and not callable(precondition):
        raise ValueError("precondition must be callable")
    timestamp = (
        _timestamp(created_at, "created_at")
        if created_at is not None
        else _utc_now()
    )
    with _bounded_busy_timeout(conn, deadline):
        try:
            _begin_immediate(conn, deadline)
            _assert_no_temp_trigger_conflicts(conn)
            facts = require_guarded_operation_checkpoint_schema(conn)
            identity = str(facts["database_identity_sha256"])
            genesis = _genesis(
                operation_id,
                kind,
                scope,
                descriptor,
                identity,
                expected_batch_count,
                normalized_provenance,
                timestamp,
            )
            values = (
                operation_id,
                kind,
                scope,
                descriptor,
                identity,
                genesis,
                expected_batch_count,
                normalized_provenance,
                timestamp,
                "active",
                0,
                "initialized",
                0,
                genesis,
                None,
                GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION,
            )
            _require_writer_held_precondition(
                conn,
                precondition,
                deadline,
                label="initialization precondition",
            )
            _check_deadline(deadline, "operation initialization")
            _execute_exact(
                conn,
                _INITIALIZE_FUNCTION,
                16,
                values,
                f"INSERT INTO main.{OPERATIONS_TABLE}(operation_id, operation_kind, protected_scope, descriptor_sha256, database_identity_sha256, operation_genesis_sha256, expected_batch_count, provenance, created_at, lifecycle, head_sequence, head_checkpoint_type, head_batch_number, head_checkpoint_sha256, terminal_at, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            _check_deadline(deadline, "initialization postconditions")
            _verify_operation_head(conn, operation_id, 0, "initialized", 0, genesis)
            _check_deadline(deadline, "initialization commit")
            _refresh_busy_timeout(conn, deadline)
            _commit_with_recovery(
                conn,
                operation_id,
                expected_head=("active", 0, "initialized", 0, genesis, None),
                previous_head=None,
            )
        except BaseException:
            conn.rollback()
            raise
        return inspect_guarded_operation(conn, operation_id)


def _checkpoint_body(values: Mapping[str, Any]) -> bytes:
    body = ["guarded-operation-checkpoint-body.v1", values["operation_id"], values["sequence_number"], values["checkpoint_type"], values["batch_number"], values["previous_checkpoint_sha256"], values["descriptor_sha256"], values["database_identity_sha256"], values["pair_count"], values["range_start_file_id"], values["range_end_file_id"], values["prepared_payload_sha256"], values["prepared_payload_length"], values["effect_sha256"], values["confirmation_evidence_sha256"], values["recovery_material_sha256"], values["recovery_material_length"], values["administrative_provenance"], values["administrative_reason"], values["recorded_at"]]
    return json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def _previous_prepared(conn: sqlite3.Connection, operation_id: str, batch: int) -> tuple[str, int]:
    rows = conn.execute(
        f"SELECT prepared_payload_sha256, prepared_payload_length "
        f"FROM main.{CHECKPOINTS_TABLE} "
        "WHERE operation_id = ? AND checkpoint_type = 'prepared' "
        "AND batch_number = ? ORDER BY sequence_number",
        (operation_id, batch),
    ).fetchall()
    if len(rows) != 1:
        raise GuardedOperationCheckpointError(
            "matching prepared checkpoint cardinality must be exactly one"
        )
    return str(rows[0][0]), int(rows[0][1])


def _legal_transition(conn: sqlite3.Connection, operation: sqlite3.Row | tuple[Any, ...], kind: str, batch: int, prepared_hash: str | None) -> None:
    lifecycle = str(operation[9])
    previous_type = str(operation[11])
    previous_batch = int(operation[12])
    expected_batches = int(operation[6])
    if lifecycle != "active": raise GuardedOperationCheckpointError("terminal operations accept no operational checkpoint")
    if kind == "prepared":
        if batch <= 0 or batch > expected_batches:
            raise GuardedOperationCheckpointError(
                "prepared batch is outside expected operation coverage"
            )
        if batch == 1:
            legal = previous_type == "initialized" and previous_batch == 0
        else:
            legal = (
                previous_type in ("committed", "deferred")
                and previous_batch == batch - 1
            )
        if not legal:
            raise GuardedOperationCheckpointError(
                "prepared requires initialized batch 1 or resolved(N-1)"
            )
    elif kind == "mapping_applied":
        if previous_type != "prepared" or batch != previous_batch or prepared_hash != _previous_prepared(conn, str(operation[0]), batch)[0]: raise GuardedOperationCheckpointError("mapping_applied requires the matching prepared checkpoint")
    elif kind == "committed":
        if previous_type != "mapping_applied" or batch != previous_batch: raise GuardedOperationCheckpointError("committed requires matching mapping_applied")
    elif kind == "deferred":
        if previous_type != "prepared" or batch != previous_batch or prepared_hash != _previous_prepared(conn, str(operation[0]), batch)[0]:
            raise GuardedOperationCheckpointError("deferred requires the matching prepared checkpoint")
    elif kind == "complete":
        committed_batches = [
            int(row[0])
            for row in conn.execute(
                f"SELECT batch_number FROM main.{CHECKPOINTS_TABLE} "
                "WHERE operation_id = ? AND checkpoint_type = 'committed' "
                "ORDER BY batch_number",
                (str(operation[0]),),
            ).fetchall()
        ]
        if (
            previous_type != "committed"
            or previous_batch != expected_batches
            or batch != expected_batches
            or committed_batches != list(range(1, expected_batches + 1))
        ):
            raise GuardedOperationCheckpointError(
                "complete requires exact committed coverage for batches 1..N"
            )
    elif kind == "partial":
        resolved = [
            (int(row[0]), str(row[1])) for row in conn.execute(
                f"SELECT batch_number, checkpoint_type FROM main.{CHECKPOINTS_TABLE} "
                "WHERE operation_id=? AND checkpoint_type IN ('committed','deferred') ORDER BY batch_number",
                (str(operation[0]),),
            ).fetchall()
        ]
        if (previous_type not in ("committed", "deferred") or previous_batch != expected_batches
                or batch != expected_batches or [number for number, _ in resolved] != list(range(1, expected_batches + 1))
                or not any(kind == "deferred" for _, kind in resolved)):
            raise GuardedOperationCheckpointError("partial requires exact committed/deferred coverage and at least one deferral")
    elif kind == "abandoned":
        if previous_type not in ("initialized", "committed") or batch != previous_batch: raise GuardedOperationCheckpointError("abandonment is permitted only at initialized or committed boundaries")
    else: raise ValueError("unknown checkpoint type")


def _append_transaction(conn: sqlite3.Connection, *, operation_id: str, checkpoint_type: str, batch_number: int, effect_sha256: str, prepared_payload: bytes | None = None, pair_count: int | None = None, range_start_file_id: int | None = None, range_end_file_id: int | None = None, prepared_payload_sha256: str | None = None, confirmation_evidence_sha256: str | None = None, recovery_material: bytes | None = None, administrative_provenance: str | None = None, administrative_reason: str | None = None, recorded_at: str | None = None, administrative: bool = False, mapping_effect: MappingEffect | None = None, effect_postcondition: MappingEffectPostcondition | None = None, terminal_predicate: GuardedOperationPrecondition | None = None, deadline: float | None = None) -> dict[str, Any]:
    if conn.in_transaction: raise GuardedOperationCheckpointError("checkpoint append requires no caller-owned transaction")
    if not _valid_uuid(operation_id): raise ValueError("operation_id must be a lowercase UUIDv4")
    if type(batch_number) is not int or batch_number < 0: raise ValueError("batch_number must be nonnegative")
    effect = _hash(effect_sha256, "effect_sha256"); timestamp = _timestamp(recorded_at, "recorded_at") if recorded_at is not None else _utc_now()
    if prepared_payload is not None and type(prepared_payload) is not bytes: raise ValueError("prepared_payload must be bytes")
    if prepared_payload is not None and not 0 < len(prepared_payload) <= MAX_PREPARED_PAYLOAD_BYTES: raise ValueError("prepared_payload is outside the supported size limit")
    if recovery_material is not None and type(recovery_material) is not bytes: raise ValueError("recovery_material must be bytes")
    if checkpoint_type == "abandoned":
        if not administrative:
            raise GuardedOperationCheckpointError("abandonment requires the administrative authorization path")
        administrative_provenance = _token(administrative_provenance, "administrative_provenance")
        administrative_reason = _scope(administrative_reason, "administrative_reason")
    elif administrative_provenance is not None or administrative_reason is not None:
        raise ValueError("administrative provenance/reason are allowed only for abandonment")
    if checkpoint_type == "mapping_applied":
        if not callable(mapping_effect) or not callable(effect_postcondition):
            raise ValueError(
                "mapping_applied requires an effect callback and postcondition"
            )
    elif mapping_effect is not None or effect_postcondition is not None:
        raise ValueError(
            "transactional effects are allowed only for mapping_applied"
        )
    if checkpoint_type == "deferred":
        if (recovery_material is None or hashlib.sha256(recovery_material).hexdigest() != effect
                or confirmation_evidence_sha256 != effect or not callable(terminal_predicate)):
            raise GuardedOperationCheckpointError("deferred requires exact durable receipt and writer-held precondition")
    if checkpoint_type in ("complete", "partial"):
        if terminal_predicate is not None and not callable(terminal_predicate):
            raise ValueError("terminal_predicate must be callable")
    elif checkpoint_type != "deferred" and terminal_predicate is not None:
        raise ValueError("terminal_predicate is allowed only for deferred or terminal verification")
    try:
        _begin_immediate(conn, deadline)
        _assert_no_temp_trigger_conflicts(conn)
        # A resumed operation commonly arrives on a fresh connection.  Install
        # every trigger function in deny mode before temporarily authorizing
        # the one exact checkpoint statement below.
        _install_deny_functions(conn)
        require_guarded_operation_checkpoint_schema(conn)
        operation = conn.execute(f"SELECT operation_id, operation_kind, protected_scope, descriptor_sha256, database_identity_sha256, operation_genesis_sha256, expected_batch_count, provenance, created_at, lifecycle, head_sequence, head_checkpoint_type, head_batch_number, head_checkpoint_sha256, terminal_at, schema_version FROM main.{OPERATIONS_TABLE} WHERE operation_id = ?", (operation_id,)).fetchone()
        if operation is None: raise GuardedOperationCheckpointError("guarded operation does not exist")
        payload_hash = hashlib.sha256(prepared_payload).hexdigest() if prepared_payload is not None else prepared_payload_sha256
        if payload_hash is not None: payload_hash = _hash(payload_hash, "prepared_payload_sha256")
        if checkpoint_type == "prepared":
            if prepared_payload is None or pair_count is None or range_start_file_id is None or range_end_file_id is None: raise ValueError("prepared checkpoints require exact payload, pair count, and range")
        elif prepared_payload is not None: raise ValueError("only prepared checkpoints may introduce a payload")
        _legal_transition(conn, operation, checkpoint_type, batch_number, payload_hash)
        _require_writer_held_precondition(
            conn,
            terminal_predicate,
            deadline,
            label="terminal predicate",
        )
        _check_deadline(deadline, "checkpoint construction")
        sequence = int(operation[10]) + 1; previous = str(operation[13])
        recovery_hash = hashlib.sha256(recovery_material).hexdigest() if recovery_material is not None else None
        values: dict[str, Any] = {"operation_id": operation_id, "sequence_number": sequence, "checkpoint_type": checkpoint_type, "batch_number": batch_number, "previous_checkpoint_sha256": previous, "descriptor_sha256": str(operation[3]), "database_identity_sha256": str(operation[4]), "pair_count": pair_count, "range_start_file_id": range_start_file_id, "range_end_file_id": range_end_file_id, "prepared_payload_sha256": payload_hash, "prepared_payload": prepared_payload, "prepared_payload_length": len(prepared_payload) if prepared_payload is not None else None, "effect_sha256": effect, "confirmation_evidence_sha256": confirmation_evidence_sha256, "recovery_material": recovery_material, "recovery_material_sha256": recovery_hash, "recovery_material_length": len(recovery_material) if recovery_material is not None else None, "administrative_provenance": administrative_provenance, "administrative_reason": administrative_reason, "recorded_at": timestamp}
        if confirmation_evidence_sha256 is not None: values["confirmation_evidence_sha256"] = _hash(confirmation_evidence_sha256, "confirmation_evidence_sha256")
        values["canonical_body"] = _checkpoint_body(values); values["checkpoint_sha256"] = hashlib.sha256(values["canonical_body"]).hexdigest(); values["schema_version"] = GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION
        columns = tuple(values); checkpoint_values = tuple(values[column] for column in columns)
        placeholders = ", ".join("?" for _ in columns)
        effect_connection = GuardedEffectConnection(conn)
        effect_result: Any = None
        if checkpoint_type == "mapping_applied":
            assert mapping_effect is not None
            _check_deadline(deadline, "mapping effect")
            effect_result = mapping_effect(effect_connection)
            if not conn.in_transaction:
                raise GuardedOperationCheckpointError(
                    "mapping effect changed helper transaction ownership"
                )
            _check_deadline(deadline, "mapping effect result")
        _check_deadline(deadline, "checkpoint insert")
        _execute_exact(conn, _ADMIN_FUNCTION if administrative else _CHECKPOINT_FUNCTION, 24, checkpoint_values, f"INSERT INTO main.{CHECKPOINTS_TABLE}({', '.join(columns)}) VALUES ({placeholders})", checkpoint_values)
        terminal = timestamp if checkpoint_type in ("complete", "partial", "abandoned") else None
        lifecycle = "complete" if checkpoint_type == "complete" else "partial" if checkpoint_type == "partial" else "abandoned" if checkpoint_type == "abandoned" else "active"
        new_operation = tuple(operation[:9]) + (lifecycle, sequence, checkpoint_type, batch_number, values["checkpoint_sha256"], terminal, int(operation[15]))
        head_expected = (str(operation[0]), str(operation[9]), int(operation[10]), str(operation[11]), int(operation[12]), str(operation[13]), operation[14], *new_operation)
        _check_deadline(deadline, "operation head advance")
        _execute_exact(conn, _HEAD_FUNCTION, 23, head_expected, f"UPDATE main.{OPERATIONS_TABLE} SET lifecycle=?, head_sequence=?, head_checkpoint_type=?, head_batch_number=?, head_checkpoint_sha256=?, terminal_at=? WHERE operation_id=?", (lifecycle, sequence, checkpoint_type, batch_number, values["checkpoint_sha256"], terminal, operation_id))
        if checkpoint_type == "mapping_applied":
            assert effect_postcondition is not None
            _check_deadline(deadline, "mapping effect postcondition")
            if effect_postcondition(effect_connection, effect_result) is not True:
                raise GuardedOperationCheckpointError(
                    "mapping effect postcondition was not proven"
                )
            if not conn.in_transaction:
                raise GuardedOperationCheckpointError(
                    "mapping effect postcondition changed transaction ownership"
                )
            _check_deadline(deadline, "mapping effect postcondition result")
        _check_deadline(deadline, "checkpoint postconditions")
        _verify_operation_head(conn, operation_id, sequence, checkpoint_type, batch_number, values["checkpoint_sha256"])
        count = conn.execute(f"SELECT COUNT(*) FROM main.{CHECKPOINTS_TABLE} WHERE operation_id=? AND sequence_number=?", (operation_id, sequence)).fetchone()
        if count is None or int(count[0]) != 1: raise GuardedOperationCheckpointError("checkpoint postcondition mismatch")
        _check_deadline(deadline, "checkpoint commit")
        _refresh_busy_timeout(conn, deadline)
        _commit_with_recovery(
            conn,
            operation_id,
            expected_head=(
                lifecycle,
                sequence,
                checkpoint_type,
                batch_number,
                values["checkpoint_sha256"],
                terminal,
            ),
            previous_head=(
                str(operation[9]),
                int(operation[10]),
                str(operation[11]),
                int(operation[12]),
                str(operation[13]),
                operation[14],
            ),
        )
    except BaseException:
        conn.rollback(); raise
    return inspect_guarded_operation(conn, operation_id)


def _append(
    conn: sqlite3.Connection,
    *,
    deadline: float | None = None,
    **arguments: Any,
) -> dict[str, Any]:
    _check_deadline(deadline, "checkpoint validation")
    with _bounded_busy_timeout(conn, deadline):
        return _append_transaction(conn, deadline=deadline, **arguments)


def append_prepared_checkpoint(conn: sqlite3.Connection, *, operation_id: str, batch_number: int, payload: bytes, pair_count: int, range_start_file_id: int, range_end_file_id: int, effect_sha256: str, recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    return _append(conn, operation_id=operation_id, checkpoint_type="prepared", batch_number=batch_number, prepared_payload=payload, pair_count=pair_count, range_start_file_id=range_start_file_id, range_end_file_id=range_end_file_id, effect_sha256=effect_sha256, recorded_at=recorded_at, deadline=deadline)


def append_mapping_applied_checkpoint(conn: sqlite3.Connection, *, operation_id: str, batch_number: int, prepared_payload_sha256: str, effect_sha256: str, effect: MappingEffect, verify_effect: MappingEffectPostcondition, confirmation_evidence_sha256: str | None = None, recovery_material: bytes | None = None, recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    """Apply one exact caller effect and checkpoint it in one owned transaction."""

    return _append(
        conn,
        operation_id=operation_id,
        checkpoint_type="mapping_applied",
        batch_number=batch_number,
        prepared_payload_sha256=prepared_payload_sha256,
        effect_sha256=effect_sha256,
        confirmation_evidence_sha256=confirmation_evidence_sha256,
        recovery_material=recovery_material,
        recorded_at=recorded_at,
        mapping_effect=effect,
        effect_postcondition=verify_effect,
        deadline=deadline,
    )


def append_committed_checkpoint(conn: sqlite3.Connection, *, operation_id: str, batch_number: int, effect_sha256: str, recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    return _append(conn, operation_id=operation_id, checkpoint_type="committed", batch_number=batch_number, effect_sha256=effect_sha256, recorded_at=recorded_at, deadline=deadline)


def append_deferred_checkpoint(conn: sqlite3.Connection, *, operation_id: str, batch_number: int,
                               prepared_payload_sha256: str, receipt: bytes,
                               precondition: GuardedOperationPrecondition,
                               recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    """Resolve one prepared entry without a media or mapping effect."""
    digest = hashlib.sha256(receipt).hexdigest()
    return _append(conn, operation_id=operation_id, checkpoint_type="deferred", batch_number=batch_number,
                   prepared_payload_sha256=prepared_payload_sha256, effect_sha256=digest,
                   confirmation_evidence_sha256=digest, recovery_material=receipt,
                   terminal_predicate=precondition, recorded_at=recorded_at, deadline=deadline)


def partial_guarded_operation(conn: sqlite3.Connection, *, operation_id: str, effect_sha256: str,
                              terminal_predicate: GuardedOperationPrecondition,
                              recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
    return _append(conn, operation_id=operation_id, checkpoint_type="partial",
                   batch_number=int(operation["head_batch_number"]), effect_sha256=effect_sha256,
                   terminal_predicate=terminal_predicate, recorded_at=recorded_at, deadline=deadline)


def complete_guarded_operation(conn: sqlite3.Connection, *, operation_id: str, effect_sha256: str, recorded_at: str | None = None, terminal_predicate: GuardedOperationPrecondition | None = None, deadline: float | None = None) -> dict[str, Any]:
    operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
    return _append(conn, operation_id=operation_id, checkpoint_type="complete", batch_number=int(operation["head_batch_number"]), effect_sha256=effect_sha256, recorded_at=recorded_at, terminal_predicate=terminal_predicate, deadline=deadline)


def abandon_guarded_operation(conn: sqlite3.Connection, *, operation_id: str, administrative_provenance: str, administrative_reason: str, recorded_at: str | None = None, deadline: float | None = None) -> dict[str, Any]:
    operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
    reason = _scope(administrative_reason, "administrative_reason")
    return _append(conn, operation_id=operation_id, checkpoint_type="abandoned", batch_number=int(operation["head_batch_number"]), effect_sha256=hashlib.sha256(reason.encode("ascii")).hexdigest(), administrative_provenance=administrative_provenance, administrative_reason=reason, recorded_at=recorded_at, administrative=True, deadline=deadline)


def _verify_operation_head(conn: sqlite3.Connection, operation_id: str, sequence: int, checkpoint_type: str, batch: int, checkpoint_hash: str) -> None:
    row = conn.execute(f"SELECT head_sequence, head_checkpoint_type, head_batch_number, head_checkpoint_sha256 FROM main.{OPERATIONS_TABLE} WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None or tuple(row) != (sequence, checkpoint_type, batch, checkpoint_hash): raise GuardedOperationCheckpointError("operation head postcondition mismatch")


def _fresh_head_observation(
    conn: sqlite3.Connection,
    operation_id: str,
    *,
    expected_head: tuple[str, int, str, int, str, Any],
    previous_head: tuple[str, int, str, int, str, Any] | None,
) -> str:
    """Classify durable state without equating unavailable evidence to absence."""

    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        if row is None or not row[2]:
            return "inspection_failed"
        path = Path(str(row[2]))
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as fresh:
            fresh.execute("PRAGMA query_only=ON")
            require_guarded_operation_checkpoint_schema(fresh)
            observed = fresh.execute(
                f"SELECT lifecycle, head_sequence, head_checkpoint_type, "
                f"head_batch_number, head_checkpoint_sha256, terminal_at "
                f"FROM main.{OPERATIONS_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if observed is not None and tuple(observed) == expected_head:
                return (
                    "matched"
                    if verify_guarded_operation_chain(fresh, operation_id)
                    else "contradictory"
                )
            if previous_head is None:
                return "proven_not_applied" if observed is None else "contradictory"
            if observed is not None and tuple(observed) == previous_head:
                return (
                    "proven_not_applied"
                    if verify_guarded_operation_chain(fresh, operation_id)
                    else "contradictory"
                )
            return "contradictory"
    except BaseException:
        return "inspection_failed"


def _commit_with_recovery(
    conn: sqlite3.Connection,
    operation_id: str,
    *,
    expected_head: tuple[str, int, str, int, str, Any],
    previous_head: tuple[str, int, str, int, str, Any] | None,
) -> None:
    try:
        conn.commit()
    except BaseException as exc:
        try:
            conn.rollback()
        except BaseException:
            pass
        durable = _fresh_head_observation(
            conn,
            operation_id,
            expected_head=expected_head,
            previous_head=previous_head,
        )
        if durable == "matched":
            raise GuardedOperationCommitOutcomeError("commit_confirmed_after_error") from exc
        if durable == "proven_not_applied":
            raise GuardedOperationCommitOutcomeError("commit_not_applied") from exc
        raise GuardedOperationCommitOutcomeError("commit_outcome_indeterminate") from exc
    durable = _fresh_head_observation(
        conn,
        operation_id,
        expected_head=expected_head,
        previous_head=previous_head,
    )
    if durable != "matched":
        raise GuardedOperationCommitOutcomeError(
            "postcommit_verification_indeterminate"
        )


def inspect_guarded_operation(
    conn: sqlite3.Connection,
    operation_id: str,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    _check_deadline(deadline, "operation inspection")
    if not _valid_uuid(operation_id):
        raise ValueError("operation_id must be a lowercase UUIDv4")
    with _bounded_busy_timeout(conn, deadline):
        require_guarded_operation_checkpoint_schema(conn)
        _check_deadline(deadline, "operation row inspection")
        row = conn.execute(f"SELECT operation_id, operation_kind, protected_scope, descriptor_sha256, database_identity_sha256, operation_genesis_sha256, expected_batch_count, provenance, created_at, lifecycle, head_sequence, head_checkpoint_type, head_batch_number, head_checkpoint_sha256, terminal_at FROM main.{OPERATIONS_TABLE} WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None:
            raise GuardedOperationCheckpointError("guarded operation does not exist")
        columns = ("operation_id", "operation_kind", "protected_scope", "descriptor_sha256", "database_identity_sha256", "operation_genesis_sha256", "expected_batch_count", "provenance", "created_at", "lifecycle", "head_sequence", "head_checkpoint_type", "head_batch_number", "head_checkpoint_sha256", "terminal_at")
        result = dict(zip(columns, row))
        _check_deadline(deadline, "operation chain inspection")
        result["chain_valid"] = verify_guarded_operation_chain(
            conn, operation_id, deadline=deadline
        )
        _check_deadline(deadline, "operation inspection result")
        return result


def retrieve_prepared_payload(
    conn: sqlite3.Connection,
    *,
    operation_id: str,
    batch_number: int,
    deadline: float | None = None,
) -> bytes:
    _check_deadline(deadline, "prepared payload retrieval")
    with _bounded_busy_timeout(conn, deadline):
        payload = _retrieve_prepared_payload(
            conn, operation_id=operation_id, batch_number=batch_number
        )
        _check_deadline(deadline, "prepared payload retrieval result")
        return payload


def _retrieve_prepared_payload(conn: sqlite3.Connection, *, operation_id: str, batch_number: int) -> bytes:
    if type(batch_number) is not int or batch_number <= 0: raise ValueError("batch_number must be positive")
    require_guarded_operation_checkpoint_schema(conn)
    rows = conn.execute(
        f"SELECT prepared_payload, prepared_payload_sha256, "
        f"prepared_payload_length FROM main.{CHECKPOINTS_TABLE} "
        "WHERE operation_id=? AND checkpoint_type='prepared' "
        "AND batch_number=? ORDER BY sequence_number",
        (operation_id, batch_number),
    ).fetchall()
    if not rows:
        raise GuardedOperationCheckpointError(
            "authoritative prepared payload was not found"
        )
    if len(rows) != 1:
        raise GuardedOperationCheckpointError(
            "authoritative prepared payload cardinality is corrupt"
        )
    row = rows[0]
    if (
        type(row[0]) is not bytes
        or hashlib.sha256(row[0]).hexdigest() != row[1]
        or len(row[0]) != row[2]
    ):
        raise GuardedOperationCheckpointError(
            "stored prepared payload is missing or corrupt"
        )
    return bytes(row[0])


def verify_guarded_operation_chain(
    conn: sqlite3.Connection,
    operation_id: str,
    *,
    deadline: float | None = None,
) -> bool:
    _check_deadline(deadline, "guarded operation chain verification")
    with _bounded_busy_timeout(conn, deadline):
        verified = _verify_guarded_operation_chain(conn, operation_id)
        _check_deadline(deadline, "guarded operation chain verification result")
        return verified


def _verify_guarded_operation_chain(conn: sqlite3.Connection, operation_id: str,
                                    schema_facts: Mapping[str, Any] | None = None) -> bool:
    facts = schema_facts if schema_facts is not None else require_guarded_operation_checkpoint_schema(conn)
    op = conn.execute(
        f"SELECT operation_id, operation_kind, protected_scope, "
        f"descriptor_sha256, database_identity_sha256, "
        f"operation_genesis_sha256, expected_batch_count, provenance, "
        f"created_at, lifecycle, head_sequence, head_checkpoint_type, "
        f"head_batch_number, head_checkpoint_sha256, terminal_at, "
        f"schema_version FROM main.{OPERATIONS_TABLE} WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    if op is None:
        raise GuardedOperationCheckpointError("guarded operation does not exist")
    rows = conn.execute(
        f"SELECT sequence_number, checkpoint_type, batch_number, "
        f"previous_checkpoint_sha256, descriptor_sha256, "
        f"database_identity_sha256, pair_count, range_start_file_id, "
        f"range_end_file_id, prepared_payload_sha256, prepared_payload, "
        f"prepared_payload_length, effect_sha256, "
        f"confirmation_evidence_sha256, recovery_material, "
        f"recovery_material_sha256, recovery_material_length, "
        f"administrative_provenance, administrative_reason, recorded_at, "
        f"canonical_body, checkpoint_sha256, schema_version "
        f"FROM main.{CHECKPOINTS_TABLE} WHERE operation_id=? "
        f"ORDER BY sequence_number",
        (operation_id,),
    ).fetchall()
    try:
        if (
            str(op[0]) != operation_id
            or not _valid_uuid(operation_id)
            or _token(op[1], "operation_kind") != op[1]
            or _scope(op[2], "protected_scope") != op[2]
            or _hash(op[3], "descriptor_sha256") != op[3]
            or _hash(op[4], "database_identity_sha256") != op[4]
            or str(op[4]) != facts["database_identity_sha256"]
            or type(op[6]) is not int
            or int(op[6]) <= 0
            or _scope(op[7], "provenance") != op[7]
            or _timestamp(op[8], "created_at") != op[8]
            or int(op[15]) not in (1, GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION)
        ):
            return False
        expected_genesis = _genesis(
            operation_id,
            str(op[1]),
            str(op[2]),
            str(op[3]),
            str(op[4]),
            int(op[6]),
            str(op[7]),
            str(op[8]),
        )
        if str(op[5]) != expected_genesis:
            return False

        previous_hash = expected_genesis
        current_type = "initialized"
        current_batch = 0
        reconstructed_lifecycle = "active"
        terminal_at: str | None = None
        prepared_hashes: dict[int, str] = {}
        committed_batches: list[int] = []
        deferred_batches: list[int] = []

        for expected_sequence, row in enumerate(rows, start=1):
            checkpoint_type = str(row[1])
            batch = int(row[2])
            if reconstructed_lifecycle != "active":
                return False
            if (
                type(row[0]) is not int
                or int(row[0]) != expected_sequence
                or str(row[3]) != previous_hash
                or str(row[4]) != str(op[3])
                or str(row[5]) != str(op[4])
                or int(row[22]) not in (1, GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION)
                or (checkpoint_type in ("deferred", "partial") and int(row[22]) != GUARDED_OPERATION_CHECKPOINT_SCHEMA_VERSION)
                or _hash(row[12], "effect_sha256") != row[12]
                or _timestamp(row[19], "recorded_at") != row[19]
            ):
                return False
            if row[13] is not None:
                _hash(row[13], "confirmation_evidence_sha256")

            recovery = row[14]
            if recovery is None:
                if row[15] is not None or row[16] is not None:
                    return False
            elif (
                type(recovery) is not bytes
                or type(row[16]) is not int
                or len(recovery) != int(row[16])
                or hashlib.sha256(recovery).hexdigest() != row[15]
            ):
                return False

            payload = row[10]
            if checkpoint_type == "prepared":
                if batch in prepared_hashes or not 1 <= batch <= int(op[6]):
                    return False
                legal_predecessor = (
                    current_type == "initialized" and batch == 1
                ) or (
                    current_type in ("committed", "deferred")
                    and batch > 1
                    and current_batch == batch - 1
                )
                if not legal_predecessor:
                    return False
                if (
                    type(payload) is not bytes
                    or not 0 < len(payload) <= MAX_PREPARED_PAYLOAD_BYTES
                    or type(row[11]) is not int
                    or len(payload) != int(row[11])
                    or hashlib.sha256(payload).hexdigest() != row[9]
                    or type(row[6]) is not int
                    or int(row[6]) <= 0
                    or type(row[7]) is not int
                    or type(row[8]) is not int
                    or int(row[7]) <= 0
                    or int(row[8]) < int(row[7])
                    or row[17] is not None
                    or row[18] is not None
                ):
                    return False
                prepared_hashes[batch] = str(row[9])
            elif checkpoint_type == "mapping_applied":
                if (
                    current_type != "prepared"
                    or batch != current_batch
                    or row[9] != prepared_hashes.get(batch)
                    or payload is not None
                    or row[11] is not None
                    or any(row[index] is not None for index in (6, 7, 8, 17, 18))
                ):
                    return False
            elif checkpoint_type == "committed":
                if (
                    current_type != "mapping_applied"
                    or batch != current_batch
                    or any(row[index] is not None for index in (6, 7, 8, 9, 10, 11, 17, 18))
                ):
                    return False
                committed_batches.append(batch)
            elif checkpoint_type == "deferred":
                if (
                    current_type != "prepared" or batch != current_batch
                    or row[9] != prepared_hashes.get(batch)
                    or payload is not None or row[11] is not None
                    or recovery is None or row[15] != row[12] or row[13] != row[12]
                    or any(row[index] is not None for index in (6, 7, 8, 17, 18))
                ):
                    return False
                deferred_batches.append(batch)
            elif checkpoint_type == "partial":
                if (
                    current_type not in ("committed", "deferred")
                    or batch != int(op[6]) or current_batch != int(op[6])
                    or sorted(committed_batches + deferred_batches) != list(range(1, int(op[6]) + 1))
                    or not deferred_batches
                    or any(row[index] is not None for index in (6, 7, 8, 9, 10, 11, 17, 18))
                ):
                    return False
                reconstructed_lifecycle = "partial"
                terminal_at = str(row[19])
            elif checkpoint_type == "complete":
                if (
                    current_type != "committed"
                    or batch != int(op[6])
                    or current_batch != int(op[6])
                    or committed_batches != list(range(1, int(op[6]) + 1))
                    or any(row[index] is not None for index in (6, 7, 8, 9, 10, 11, 17, 18))
                ):
                    return False
                reconstructed_lifecycle = "complete"
                terminal_at = str(row[19])
            elif checkpoint_type == "abandoned":
                if (
                    current_type not in ("initialized", "committed")
                    or batch != current_batch
                    or any(row[index] is not None for index in (6, 7, 8, 9, 10, 11))
                    or _token(row[17], "administrative_provenance") != row[17]
                    or _scope(row[18], "administrative_reason") != row[18]
                    or hashlib.sha256(str(row[18]).encode("ascii")).hexdigest()
                    != row[12]
                ):
                    return False
                reconstructed_lifecycle = "abandoned"
                terminal_at = str(row[19])
            else:
                return False

            values = {
                "operation_id": operation_id,
                "sequence_number": row[0],
                "checkpoint_type": row[1],
                "batch_number": row[2],
                "previous_checkpoint_sha256": row[3],
                "descriptor_sha256": row[4],
                "database_identity_sha256": row[5],
                "pair_count": row[6],
                "range_start_file_id": row[7],
                "range_end_file_id": row[8],
                "prepared_payload_sha256": row[9],
                "prepared_payload_length": row[11],
                "effect_sha256": row[12],
                "confirmation_evidence_sha256": row[13],
                "recovery_material_sha256": row[15],
                "recovery_material_length": row[16],
                "administrative_provenance": row[17],
                "administrative_reason": row[18],
                "recorded_at": row[19],
            }
            body = _checkpoint_body(values)
            if (
                type(row[20]) is not bytes
                or bytes(row[20]) != body
                or hashlib.sha256(body).hexdigest() != row[21]
            ):
                return False
            previous_hash = str(row[21])
            current_type = checkpoint_type
            current_batch = batch

        expected_head = (
            len(rows),
            current_type,
            current_batch,
            previous_hash,
        )
        return (
            (int(op[10]), str(op[11]), int(op[12]), str(op[13]))
            == expected_head
            and str(op[9]) == reconstructed_lifecycle
            and op[14] == terminal_at
        )
    except (TypeError, ValueError, UnicodeError):
        return False
