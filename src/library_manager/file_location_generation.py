"""Exact SQLite foundation for current ``files`` location generations.

This additive schema deliberately owns only a monotonic generation.  It does
not resolve files, cache collision evidence, or change model execution.  Later
consumers can bind an in-memory proof to the generation while retaining all
ordinary current-location checks.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any, Mapping

from library_manager.guarded_operation_checkpoint_v2 import inspect_guarded_operation_checkpoint_schema_connection as inspect_checkpoint_v2
from library_manager.guarded_operation_checkpoint import (
    inspect_guarded_operation_checkpoint_schema_connection,
    inspect_guarded_operation_checkpoint_lookup_connection,
)


FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL = (
    "file_location_namespace_generation.v1"
)
FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION = 1
FILE_LOCATION_NAMESPACE_STATE_TABLE = "file_location_namespace_state"
SQLITE_INT64_MAX = 9_223_372_036_854_775_807

STATE_INSERT_TRIGGER = "trg_file_location_namespace_state_immutable_insert"
STATE_DELETE_TRIGGER = "trg_file_location_namespace_state_immutable_delete"
STATE_UPDATE_TRIGGER = "trg_file_location_namespace_state_advance_only"
FILES_INSERT_TRIGGER = "trg_files_location_namespace_after_insert"
FILES_DELETE_TRIGGER = "trg_files_location_namespace_after_delete"
FILES_UPDATE_TRIGGER = "trg_files_location_namespace_after_location_update"

FILES_LOCATION_NAMESPACE_TRIGGER_NAMES = (
    FILES_INSERT_TRIGGER,
    FILES_DELETE_TRIGGER,
    FILES_UPDATE_TRIGGER,
)

_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\Z")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_.-]{0,127}\Z")


class FileLocationNamespaceGenerationError(RuntimeError):
    """Raised when the exact generation foundation cannot be trusted."""


@dataclass(frozen=True)
class FileLocationNamespaceGeneration:
    """A snapshot-observed generation for a later private consumer."""

    database_identity_sha256: str
    generation: int
    schema_version: int


STATE_TABLE_SQL = f"""
CREATE TABLE {FILE_LOCATION_NAMESPACE_STATE_TABLE} (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    schema_label TEXT NOT NULL CHECK (schema_label = '{FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL}'),
    schema_version INTEGER NOT NULL CHECK (schema_version = {FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION}),
    database_identity_sha256 TEXT NOT NULL COLLATE BINARY CHECK (length(database_identity_sha256) = 64),
    generation INTEGER NOT NULL CHECK (
        typeof(generation) = 'integer'
        AND generation >= 1
        AND generation <= {SQLITE_INT64_MAX}
    ),
    installed_at TEXT NOT NULL,
    installer_implementation TEXT NOT NULL CHECK (
        length(installer_implementation) BETWEEN 1 AND 128
    ),
    definition_sha256 TEXT NOT NULL COLLATE BINARY CHECK (length(definition_sha256) = 64)
)
"""

STATE_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {STATE_INSERT_TRIGGER}
BEFORE INSERT ON {FILE_LOCATION_NAMESPACE_STATE_TABLE}
BEGIN
    SELECT RAISE(ABORT, 'file location namespace state is immutable after installation');
END
"""

STATE_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {STATE_DELETE_TRIGGER}
BEFORE DELETE ON {FILE_LOCATION_NAMESPACE_STATE_TABLE}
BEGIN
    SELECT RAISE(ABORT, 'file location namespace state cannot be deleted');
END
"""

STATE_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {STATE_UPDATE_TRIGGER}
BEFORE UPDATE ON {FILE_LOCATION_NAMESPACE_STATE_TABLE}
WHEN NEW.singleton IS NOT OLD.singleton
  OR NEW.schema_label IS NOT OLD.schema_label
  OR NEW.schema_version IS NOT OLD.schema_version
  OR NEW.database_identity_sha256 IS NOT OLD.database_identity_sha256
  OR NEW.installed_at IS NOT OLD.installed_at
  OR NEW.installer_implementation IS NOT OLD.installer_implementation
  OR NEW.definition_sha256 IS NOT OLD.definition_sha256
  OR typeof(NEW.generation) <> 'integer'
  OR OLD.generation >= {SQLITE_INT64_MAX}
  OR NEW.generation <> OLD.generation + 1
BEGIN
    SELECT RAISE(ABORT, 'file location namespace generation may advance only by one');
END
"""

_ADVANCE_GENERATION_SQL = f"""
    SELECT CASE
        WHEN (SELECT generation FROM {FILE_LOCATION_NAMESPACE_STATE_TABLE} WHERE singleton = 1) >= {SQLITE_INT64_MAX}
        THEN RAISE(ABORT, 'file location namespace generation overflow')
    END;
    UPDATE {FILE_LOCATION_NAMESPACE_STATE_TABLE}
       SET generation = generation + 1
     WHERE singleton = 1;
    SELECT CASE
        WHEN changes() <> 1
        THEN RAISE(ABORT, 'file location namespace singleton is unavailable')
    END;
"""

FILES_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_INSERT_TRIGGER}
AFTER INSERT ON files
BEGIN
{_ADVANCE_GENERATION_SQL}END
"""

FILES_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_DELETE_TRIGGER}
AFTER DELETE ON files
BEGIN
{_ADVANCE_GENERATION_SQL}END
"""

FILES_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_UPDATE_TRIGGER}
AFTER UPDATE OF file_id, root_name, relative_path ON files
WHEN NEW.file_id IS NOT OLD.file_id
  OR NEW.root_name IS NOT OLD.root_name
  OR NEW.relative_path IS NOT OLD.relative_path
BEGIN
{_ADVANCE_GENERATION_SQL}END
"""

_TRIGGER_SQL: dict[str, tuple[str, str]] = {
    STATE_INSERT_TRIGGER: (FILE_LOCATION_NAMESPACE_STATE_TABLE, STATE_INSERT_TRIGGER_SQL),
    STATE_DELETE_TRIGGER: (FILE_LOCATION_NAMESPACE_STATE_TABLE, STATE_DELETE_TRIGGER_SQL),
    STATE_UPDATE_TRIGGER: (FILE_LOCATION_NAMESPACE_STATE_TABLE, STATE_UPDATE_TRIGGER_SQL),
    FILES_INSERT_TRIGGER: ("files", FILES_INSERT_TRIGGER_SQL),
    FILES_DELETE_TRIGGER: ("files", FILES_DELETE_TRIGGER_SQL),
    FILES_UPDATE_TRIGGER: ("files", FILES_UPDATE_TRIGGER_SQL),
}


def _normal_sql(value: str | None) -> str:
    """Normalize insignificant SQL whitespace while preserving quoted content."""

    if value is None:
        return ""
    source = str(value).strip()
    if source.endswith(";"):
        source = source[:-1].rstrip()
    result: list[str] = []
    pending_space = False
    quote: str | None = None
    index = 0
    while index < len(source):
        character = source[index]
        if quote is not None:
            result.append(character)
            if quote == "[":
                if character == "]":
                    quote = None
            elif character == quote:
                if index + 1 < len(source) and source[index + 1] == quote:
                    index += 1
                    result.append(source[index])
                else:
                    quote = None
            index += 1
            continue
        if character in {"'", '"', "`"}:
            if pending_space and result:
                result.append(" ")
            pending_space = False
            result.append(character)
            quote = character
        elif character == "[":
            if pending_space and result:
                result.append(" ")
            pending_space = False
            result.append(character)
            quote = "["
        elif character.isspace():
            pending_space = True
        else:
            if pending_space and result:
                result.append(" ")
            pending_space = False
            result.append(character)
        index += 1
    return "".join(result)


def file_location_namespace_generation_definition_fingerprint() -> str:
    payload = {
        "label": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL,
        "version": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
        "state_table": _normal_sql(STATE_TABLE_SQL),
        "triggers": [
            [name, target, _normal_sql(sql)]
            for name, (target, sql) in _TRIGGER_SQL.items()
        ],
        "authoritative_files_columns": ["file_id", "root_name", "relative_path"],
    }
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or _TIMESTAMP_RE.fullmatch(value) is None:
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return False
    return True


def _valid_hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH_RE.fullmatch(value) is not None


def _schema_rows(conn: sqlite3.Connection) -> dict[str, tuple[str, str, str | None]]:
    names = (FILE_LOCATION_NAMESPACE_STATE_TABLE, *_TRIGGER_SQL)
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
        f"WHERE name COLLATE NOCASE IN ({placeholders})",
        names,
    ).fetchall()
    return {
        str(row[1]).casefold(): (str(row[0]), str(row[2]), None if row[3] is None else str(row[3]))
        for row in rows
    }


def inspect_file_location_namespace_generation_connection(
    conn: sqlite3.Connection,
    *, lookup_only: bool = False, checkpoint_version: int = 1,
) -> dict[str, Any]:
    """Strictly inspect the additive generation foundation without mutation."""

    if checkpoint_version == 2:
        checkpoint = inspect_checkpoint_v2(conn)
    elif checkpoint_version == 1:
        checkpoint = (inspect_guarded_operation_checkpoint_lookup_connection(conn)
                      if lookup_only else inspect_guarded_operation_checkpoint_schema_connection(conn))
    else:
        raise ValueError("Unsupported checkpoint schema version")
    observed = _schema_rows(conn)
    expected: dict[str, tuple[str, str, str]] = {
        FILE_LOCATION_NAMESPACE_STATE_TABLE: ("table", FILE_LOCATION_NAMESPACE_STATE_TABLE, STATE_TABLE_SQL),
        **{
            name: ("trigger", target, sql)
            for name, (target, sql) in _TRIGGER_SQL.items()
        },
    }
    missing: list[str] = []
    altered: list[str] = []
    for name, (kind, target, sql) in expected.items():
        row = observed.get(name.casefold())
        if row is None:
            missing.append(name)
        elif row[0] != kind or row[1] != target or _normal_sql(row[2]) != _normal_sql(sql):
            altered.append(name)

    unexpected_state_triggers = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM main.sqlite_schema WHERE type='trigger' "
            "AND tbl_name COLLATE NOCASE = ? "
            "AND name COLLATE NOCASE NOT IN (?,?,?) ORDER BY name COLLATE BINARY",
            (FILE_LOCATION_NAMESPACE_STATE_TABLE, STATE_INSERT_TRIGGER, STATE_DELETE_TRIGGER, STATE_UPDATE_TRIGGER),
        ).fetchall()
    ]
    column_rows = conn.execute("PRAGMA main.table_info(files)").fetchall()
    columns = {str(row[1]): row for row in column_rows}
    # ``file_id`` must remain the authoritative rowid alias.  The location
    # columns deliberately allow legacy NULL values; their exact ``IS NOT``
    # comparisons below still invalidate the namespace when a legacy value is
    # filled in or removed.
    files_columns_ready = bool(
        columns.get("file_id")
        and str(columns["file_id"][2]).upper() == "INTEGER"
        and int(columns["file_id"][5]) == 1
        and columns.get("root_name")
        and str(columns["root_name"][2]).upper() == "TEXT"
        and columns.get("relative_path")
        and str(columns["relative_path"][2]).upper() == "TEXT"
    )

    state_rows: list[sqlite3.Row] | list[tuple[Any, ...]] = []
    if FILE_LOCATION_NAMESPACE_STATE_TABLE.casefold() in observed:
        try:
            state_rows = conn.execute(
                f"SELECT singleton, schema_label, schema_version, database_identity_sha256, generation, installed_at, installer_implementation, definition_sha256 "
                f"FROM main.{FILE_LOCATION_NAMESPACE_STATE_TABLE}"
            ).fetchall()
        except sqlite3.DatabaseError:
            altered.append(FILE_LOCATION_NAMESPACE_STATE_TABLE)
    singleton_ready = False
    generation: int | None = None
    database_identity: str | None = None
    if len(state_rows) == 1:
        row = state_rows[0]
        values = tuple(row)
        if (
            values[0] == 1
            and values[1] == FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL
            and values[2] == FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION
            and type(values[4]) is int
            and 1 <= values[4] <= SQLITE_INT64_MAX
            and _valid_timestamp(values[5])
            and isinstance(values[6], str)
            and _TOKEN_RE.fullmatch(values[6]) is not None
            and _valid_hash(values[3])
            and values[7] == file_location_namespace_generation_definition_fingerprint()
            and checkpoint.get("schema_ready") is True
            and values[3] == checkpoint.get("database_identity_sha256")
        ):
            singleton_ready = True
            generation = int(values[4])
            database_identity = str(values[3])

    all_names_absent = not observed and not unexpected_state_triggers
    status = "ready" if (
        not missing
        and not altered
        and not unexpected_state_triggers
        and singleton_ready
        and files_columns_ready
        and checkpoint.get("schema_ready") is True
    ) else "absent" if all_names_absent else "partial"
    return {
        "schema_label": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL,
        "schema_version": FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
        "schema_status": status,
        "schema_ready": status == "ready",
        "definition_fingerprint": file_location_namespace_generation_definition_fingerprint(),
        "missing_objects": tuple(missing),
        "altered_objects": tuple(sorted(set(altered))),
        "unexpected_state_triggers": tuple(unexpected_state_triggers),
        "files_columns_ready": files_columns_ready,
        "checkpoint_schema_ready": checkpoint.get("schema_ready") is True,
        "database_identity_sha256": database_identity,
        "generation": generation,
        "singleton_ready": singleton_ready,
        "extension_detected": bool(observed or unexpected_state_triggers),
    }


def generation_files_trigger_contract_ready(conn: sqlite3.Connection) -> bool:
    """Whether exact external ``files`` triggers are safe for asset readiness."""

    try:
        return bool(inspect_file_location_namespace_generation_connection(conn)["schema_ready"])
    except sqlite3.DatabaseError:
        return False


def install_file_location_namespace_generation_in_transaction(
    conn: sqlite3.Connection,
    *,
    installed_at: str,
    checkpoint_version: int = 1,
    installer_implementation: str = "library_manager.file_location_namespace_generation",
) -> Mapping[str, Any]:
    """Install the complete additive foundation in a caller-owned transaction."""

    if not conn.in_transaction:
        raise FileLocationNamespaceGenerationError("installation requires an active transaction")
    if not _valid_timestamp(installed_at):
        raise ValueError("installed_at must be a canonical UTC millisecond timestamp")
    if not isinstance(installer_implementation, str) or _TOKEN_RE.fullmatch(installer_implementation) is None:
        raise ValueError("installer_implementation must be a bounded normalized token")
    current = inspect_file_location_namespace_generation_connection(conn, checkpoint_version=checkpoint_version)
    if current["schema_ready"]:
        return current
    if current["schema_status"] != "absent":
        raise FileLocationNamespaceGenerationError("partial generation foundation requires explicit remediation")
    checkpoint = (inspect_checkpoint_v2(conn) if checkpoint_version == 2 else
                  inspect_guarded_operation_checkpoint_schema_connection(conn))
    if checkpoint.get("schema_ready") is not True:
        raise FileLocationNamespaceGenerationError("guarded checkpoint identity is unavailable")
    identity = str(checkpoint["database_identity_sha256"])
    if not _valid_hash(identity):
        raise FileLocationNamespaceGenerationError("guarded checkpoint identity is invalid")
    fingerprint = file_location_namespace_generation_definition_fingerprint()
    conn.execute(STATE_TABLE_SQL)
    conn.execute(
        f"INSERT INTO main.{FILE_LOCATION_NAMESPACE_STATE_TABLE} "
        "(singleton, schema_label, schema_version, database_identity_sha256, generation, installed_at, installer_implementation, definition_sha256) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (1, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION, identity, 1, installed_at, installer_implementation, fingerprint),
    )
    for _name, (_target, sql) in _TRIGGER_SQL.items():
        conn.execute(sql)
    installed = inspect_file_location_namespace_generation_connection(conn, checkpoint_version=checkpoint_version)
    if not installed["schema_ready"]:
        raise FileLocationNamespaceGenerationError("generation foundation post-install verification failed")
    return installed


def require_file_location_namespace_generation(
    conn: sqlite3.Connection,
) -> FileLocationNamespaceGeneration:
    facts = inspect_file_location_namespace_generation_connection(conn)
    if not facts["schema_ready"]:
        raise FileLocationNamespaceGenerationError(
            "file_location_namespace_generation.v1 is not exactly installed"
        )
    schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    return FileLocationNamespaceGeneration(
        database_identity_sha256=str(facts["database_identity_sha256"]),
        generation=int(facts["generation"]),
        schema_version=schema_version,
    )


__all__ = [
    "FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL",
    "FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION",
    "FILE_LOCATION_NAMESPACE_STATE_TABLE",
    "FILES_LOCATION_NAMESPACE_TRIGGER_NAMES",
    "FileLocationNamespaceGeneration",
    "FileLocationNamespaceGenerationError",
    "SQLITE_INT64_MAX",
    "file_location_namespace_generation_definition_fingerprint",
    "generation_files_trigger_contract_ready",
    "inspect_file_location_namespace_generation_connection",
    "install_file_location_namespace_generation_in_transaction",
    "require_file_location_namespace_generation",
]
