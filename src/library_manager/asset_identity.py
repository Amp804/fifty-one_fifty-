"""Compatibility storage for immutable per-file-record UUIDs.

The persisted and serialized name ``asset_id`` is retained for compatibility.
Its precise meaning is ``file_record_uuid``: one UUID for exactly one
``files.file_id``. It is not a logical-asset, source-photograph, byte-version,
decoded-pixel, derivative-family, person, or dataset-membership identity.
"""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Sequence
import uuid

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location_generation import (
    FILES_LOCATION_NAMESPACE_TRIGGER_NAMES,
    inspect_file_location_namespace_generation_connection,
)


ASSET_IDENTITY_SCHEMA_VERSION = 1
ASSET_IDENTITY_SCHEMA_LABEL = "asset_identity.v1"
ASSET_IDENTITY_TABLE = "asset_identities"
ASSET_IDENTITY_RETIREMENT_TABLE = "asset_identity_retirements"
ASSET_IDENTITY_INSERT_TRIGGER = "trg_asset_identities_immutable_insert"
ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER = (
    "trg_asset_identities_authorize_insert"
)
ASSET_IDENTITY_UPDATE_TRIGGER = "trg_asset_identities_immutable_update"
ASSET_IDENTITY_DELETE_TRIGGER = "trg_asset_identities_immutable_delete"
ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER = (
    "trg_asset_identity_retirements_validate_insert"
)
ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER = (
    "trg_asset_identity_retirements_apply_insert"
)
ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER = (
    "trg_asset_identity_retirements_immutable_update"
)
ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER = (
    "trg_asset_identity_retirements_immutable_delete"
)
FILES_ASSET_IDENTITY_DELETE_TRIGGER = "trg_files_asset_identity_delete_guard"
FILES_ASSET_IDENTITY_INSERT_TRIGGER = "trg_files_asset_identity_insert_guard"
FILES_ASSET_IDENTITY_RESERVATION_TRIGGER = (
    "trg_files_retired_file_id_insert_guard"
)
FILES_ASSET_IDENTITY_UPDATE_TRIGGER = (
    "trg_files_asset_identity_file_id_update_guard"
)
ASSET_IDENTITY_LOOKUP_BATCH_SIZE = 400
SCHEMA_DIAGNOSTIC_ITEM_LIMIT = 24
SCHEMA_DIAGNOSTIC_TEXT_LIMIT = 160
SQLITE_BUILTIN_COLLATIONS = frozenset({"binary", "nocase", "rtrim"})
FILES_REGISTRATION_INSERT_COLUMNS = (
    "path",
    "root_name",
    "role",
    "priority",
    "phase",
    "relative_path",
    "parent_folder",
    "top_folder",
    "filename",
    "stem",
    "extension",
    "size_bytes",
    "mtime_ns",
    "width",
    "height",
    "image_pixels",
    "ig_timestamp_ms",
    "first_seen",
    "last_seen",
    "last_changed",
    "missing",
    "needs_metadata",
    "needs_face_embedding",
    "needs_image_embedding",
    "needs_tag_normalization",
    "read_error",
    "face_status",
    "face_count",
    "primary_face_score",
    "primary_face_area_ratio",
    "primary_face_center_score",
    "extra_face_count",
    "face_processed_at",
)
_SQLITE_ASCII_NAME_TRANSLATION = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)
_RETIREMENT_FOREIGN_KEYS_PRAGMA = "pragma_foreign_keys"
_RETIREMENT_AUTHORIZATION_FUNCTION = (
    "_library_manager_asset_retirement_authorized"
)
_ASSET_IDENTITY_INSERT_AUTHORIZATION_FUNCTION = (
    "_library_manager_asset_identity_insert_authorized"
)

ASSET_IDENTITY_COLUMNS = {
    "file_id",
    "asset_id",
    "assigned_at",
    "assignment_source",
    "schema_version",
}
ASSET_IDENTITY_RETIREMENT_COLUMNS = {
    "retirement_id",
    "retired_file_id",
    "asset_id",
    "original_assigned_at",
    "original_assignment_source",
    "original_schema_version",
    "original_path",
    "retired_at",
    "retirement_source",
    "retirement_action",
    "retirement_reason",
}
ASSET_IDENTITY_RETIREMENT_ACTIONS = (
    "file_retirement",
    "orphan_repair",
)

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
    re.ASCII,
)
_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z",
    re.ASCII,
)
_SOURCE_RE = re.compile(r"[a-z][a-z0-9_.:-]{0,63}", re.ASCII)


def _uuid_sql_check(column: str) -> str:
    return f"""
typeof({column}) = 'text'
AND length({column}) = 36
AND length(CAST({column} AS BLOB)) = 36
AND instr({column}, char(0)) = 0
AND {column} GLOB (
    '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-' ||
    '[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-' ||
    '4[0-9a-f][0-9a-f][0-9a-f]-' ||
    '[89ab][0-9a-f][0-9a-f][0-9a-f]-' ||
    '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]' ||
    '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'
)
""".strip()


def _timestamp_sql_check(column: str) -> str:
    return f"""
typeof({column}) = 'text'
AND length({column}) = 24
AND length(CAST({column} AS BLOB)) = 24
AND instr({column}, char(0)) = 0
AND {column} GLOB (
    '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T' ||
    '[0-9][0-9]:[0-9][0-9]:[0-9][0-9].' ||
    '[0-9][0-9][0-9]Z'
)
AND CAST(substr({column}, 1, 4) AS INTEGER) BETWEEN 1 AND 9999
AND CAST(substr({column}, 6, 2) AS INTEGER) BETWEEN 1 AND 12
AND CAST(substr({column}, 9, 2) AS INTEGER) BETWEEN 1 AND (
    CASE CAST(substr({column}, 6, 2) AS INTEGER)
        WHEN 1 THEN 31
        WHEN 2 THEN (
            28 + CASE
                WHEN (
                    CAST(substr({column}, 1, 4) AS INTEGER) % 400 = 0
                    OR (
                        CAST(substr({column}, 1, 4) AS INTEGER) % 4 = 0
                        AND CAST(substr({column}, 1, 4) AS INTEGER) % 100 <> 0
                    )
                )
                THEN 1
                ELSE 0
            END
        )
        WHEN 3 THEN 31
        WHEN 4 THEN 30
        WHEN 5 THEN 31
        WHEN 6 THEN 30
        WHEN 7 THEN 31
        WHEN 8 THEN 31
        WHEN 9 THEN 30
        WHEN 10 THEN 31
        WHEN 11 THEN 30
        WHEN 12 THEN 31
        ELSE 0
    END
)
AND CAST(substr({column}, 12, 2) AS INTEGER) BETWEEN 0 AND 23
AND CAST(substr({column}, 15, 2) AS INTEGER) BETWEEN 0 AND 59
AND CAST(substr({column}, 18, 2) AS INTEGER) BETWEEN 0 AND 59
""".strip()


def _source_sql_check(column: str) -> str:
    return f"""
typeof({column}) = 'text'
AND length({column}) BETWEEN 1 AND 64
AND length(CAST({column} AS BLOB)) = length({column})
AND instr({column}, char(0)) = 0
AND {column} GLOB '[a-z]*'
AND {column} NOT GLOB '*[^a-z0-9_.:-]*'
""".strip()


def _reason_sql_check(column: str) -> str:
    return f"""
typeof({column}) = 'text'
AND length({column}) BETWEEN 1 AND 256
AND length(CAST({column} AS BLOB)) = length({column})
AND instr({column}, char(0)) = 0
AND {column} NOT GLOB '*[^ -~]*'
AND {column} = trim({column})
AND {column} <> ''
""".strip()


_UUID_SQL_CHECK = _uuid_sql_check("asset_id")
_ASSIGNED_AT_SQL_CHECK = _timestamp_sql_check("assigned_at")
_ASSIGNMENT_SOURCE_SQL_CHECK = _source_sql_check("assignment_source")
_RETIREMENT_ASSET_ID_SQL_CHECK = _uuid_sql_check("asset_id")
_ORIGINAL_ASSIGNED_AT_SQL_CHECK = _timestamp_sql_check("original_assigned_at")
_ORIGINAL_ASSIGNMENT_SOURCE_SQL_CHECK = _source_sql_check(
    "original_assignment_source"
)
_RETIRED_AT_SQL_CHECK = _timestamp_sql_check("retired_at")
_RETIREMENT_SOURCE_SQL_CHECK = _source_sql_check("retirement_source")
_RETIREMENT_REASON_SQL_CHECK = _reason_sql_check("retirement_reason")
_RETIREMENT_ACTION_SQL = ", ".join(
    f"'{action}'" for action in ASSET_IDENTITY_RETIREMENT_ACTIONS
)


ASSET_IDENTITY_TABLE_SQL = f"""
CREATE TABLE {ASSET_IDENTITY_TABLE} (
    file_id INTEGER PRIMARY KEY CHECK (file_id > 0),
    asset_id TEXT NOT NULL COLLATE BINARY UNIQUE,
    assigned_at TEXT NOT NULL,
    assignment_source TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT {ASSET_IDENTITY_SCHEMA_VERSION},
    FOREIGN KEY (file_id) REFERENCES files(file_id)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,
    CHECK ({_UUID_SQL_CHECK}),
    CHECK ({_ASSIGNED_AT_SQL_CHECK}),
    CHECK ({_ASSIGNMENT_SOURCE_SQL_CHECK}),
    CHECK (schema_version = {ASSET_IDENTITY_SCHEMA_VERSION})
)
"""

ASSET_IDENTITY_RETIREMENT_TABLE_SQL = f"""
CREATE TABLE {ASSET_IDENTITY_RETIREMENT_TABLE} (
    retirement_id INTEGER PRIMARY KEY,
    retired_file_id INTEGER NOT NULL UNIQUE CHECK (retired_file_id > 0),
    asset_id TEXT NOT NULL COLLATE BINARY UNIQUE,
    original_assigned_at TEXT NOT NULL,
    original_assignment_source TEXT NOT NULL,
    original_schema_version INTEGER NOT NULL,
    original_path TEXT,
    retired_at TEXT NOT NULL,
    retirement_source TEXT NOT NULL,
    retirement_action TEXT NOT NULL
        CHECK (retirement_action IN ({_RETIREMENT_ACTION_SQL})),
    retirement_reason TEXT NOT NULL,
    CHECK ({_RETIREMENT_ASSET_ID_SQL_CHECK}),
    CHECK ({_ORIGINAL_ASSIGNED_AT_SQL_CHECK}),
    CHECK ({_ORIGINAL_ASSIGNMENT_SOURCE_SQL_CHECK}),
    CHECK (original_schema_version = {ASSET_IDENTITY_SCHEMA_VERSION}),
    CHECK (
        CASE retirement_action
            WHEN 'orphan_repair' THEN original_path IS NULL
            ELSE typeof(original_path) = 'text'
        END
    ),
    CHECK ({_RETIRED_AT_SQL_CHECK}),
    CHECK ({_RETIREMENT_SOURCE_SQL_CHECK}),
    CHECK ({_RETIREMENT_REASON_SQL_CHECK})
)
"""

ASSET_IDENTITY_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_INSERT_TRIGGER}
BEFORE INSERT ON {ASSET_IDENTITY_TABLE}
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM files WHERE file_id = NEW.file_id
        )
        THEN RAISE(ABORT, 'asset identity requires an existing file parent')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM {ASSET_IDENTITY_TABLE}
            WHERE file_id = NEW.file_id OR asset_id = NEW.asset_id
        )
        THEN RAISE(ABORT, 'asset identity conflict cannot replace an existing mapping')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
            WHERE asset_id = NEW.asset_id
               OR retired_file_id = NEW.file_id
        )
        THEN RAISE(ABORT, 'retired asset identity or file_id cannot be reassigned')
    END;
END
"""

ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}
BEFORE INSERT ON {ASSET_IDENTITY_TABLE}
BEGIN
    SELECT CASE
        WHEN COALESCE(
            {_ASSET_IDENTITY_INSERT_AUTHORIZATION_FUNCTION}(
                NEW.file_id,
                NEW.asset_id,
                NEW.assigned_at,
                NEW.assignment_source,
                NEW.schema_version
            ),
            0
        ) <> 1
        THEN RAISE(ABORT, 'asset identity insert requires controlled helper authorization')
    END;
END
"""

ASSET_IDENTITY_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}
BEFORE UPDATE ON {ASSET_IDENTITY_TABLE}
BEGIN
    SELECT RAISE(ABORT, 'asset identity and assignment provenance are immutable');
END
"""

ASSET_IDENTITY_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_DELETE_TRIGGER}
BEFORE DELETE ON {ASSET_IDENTITY_TABLE}
WHEN NOT EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_RETIREMENT_TABLE} AS retirement
    WHERE retirement.retired_file_id = OLD.file_id
      AND retirement.asset_id = OLD.asset_id
      AND retirement.original_assigned_at = OLD.assigned_at
      AND retirement.original_assignment_source = OLD.assignment_source
      AND retirement.original_schema_version = OLD.schema_version
)
BEGIN
    SELECT RAISE(ABORT, 'asset identity retirement requires an audit record');
END
"""

ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER}
BEFORE INSERT ON {ASSET_IDENTITY_RETIREMENT_TABLE}
BEGIN
    SELECT CASE
        WHEN COALESCE(
            (
                SELECT foreign_keys
                FROM {_RETIREMENT_FOREIGN_KEYS_PRAGMA}()
            ),
            0
        ) <> 1
        THEN RAISE(ABORT, 'asset identity retirement requires foreign_keys=ON')
    END;
    SELECT CASE
        WHEN COALESCE({_RETIREMENT_AUTHORIZATION_FUNCTION}(), 0) <> 1
        THEN RAISE(ABORT, 'asset identity retirement requires controlled helper authorization')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
            WHERE retirement_id = NEW.retirement_id
               OR retired_file_id = NEW.retired_file_id
               OR asset_id = NEW.asset_id
        )
        THEN RAISE(ABORT, 'asset identity retirement history cannot be replaced')
    END;
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1
            FROM {ASSET_IDENTITY_TABLE} AS identity
            WHERE identity.file_id = NEW.retired_file_id
              AND identity.asset_id = NEW.asset_id
              AND identity.assigned_at = NEW.original_assigned_at
              AND identity.assignment_source = NEW.original_assignment_source
              AND identity.schema_version = NEW.original_schema_version
        )
        THEN RAISE(ABORT, 'retirement must match one active asset identity')
    END;
    SELECT CASE
        WHEN NEW.retirement_action = 'orphan_repair'
         AND EXISTS (
             SELECT 1 FROM files WHERE file_id = NEW.retired_file_id
         )
        THEN RAISE(ABORT, 'orphan repair requires a missing file parent')
    END;
    SELECT CASE
        WHEN NEW.retirement_action <> 'orphan_repair'
         AND NOT EXISTS (
             SELECT 1
             FROM files
             WHERE file_id = NEW.retired_file_id
               AND path COLLATE BINARY = NEW.original_path COLLATE BINARY
         )
        THEN RAISE(ABORT, 'identity retirement requires matching parent path evidence')
    END;
    SELECT CASE
        WHEN NEW.retirement_action = 'orphan_repair'
         AND NEW.original_path IS NOT NULL
        THEN RAISE(ABORT, 'orphan repair cannot invent parent path evidence')
    END;
END
"""

ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER}
AFTER INSERT ON {ASSET_IDENTITY_RETIREMENT_TABLE}
BEGIN
    DELETE FROM {ASSET_IDENTITY_TABLE}
    WHERE file_id = NEW.retired_file_id
      AND asset_id = NEW.asset_id
      AND assigned_at = NEW.original_assigned_at
      AND assignment_source = NEW.original_assignment_source
      AND schema_version = NEW.original_schema_version;
    SELECT CASE
        WHEN changes() <> 1
        THEN RAISE(ABORT, 'retirement did not remove exactly one active identity')
    END;
    DELETE FROM files
    WHERE file_id = NEW.retired_file_id
      AND NEW.retirement_action = 'file_retirement';
    SELECT CASE
        WHEN NEW.retirement_action = 'file_retirement'
         AND changes() <> 1
        THEN RAISE(ABORT, 'retirement did not remove exactly one file parent')
    END;
END
"""

ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER}
BEFORE UPDATE ON {ASSET_IDENTITY_RETIREMENT_TABLE}
BEGIN
    SELECT RAISE(ABORT, 'asset identity retirement history is immutable');
END
"""

ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER}
BEFORE DELETE ON {ASSET_IDENTITY_RETIREMENT_TABLE}
BEGIN
    SELECT RAISE(ABORT, 'asset identity retirement history is immutable');
END
"""

FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_ASSET_IDENTITY_DELETE_TRIGGER}
BEFORE DELETE ON files
WHEN EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_TABLE}
    WHERE file_id = OLD.file_id
)
BEGIN
    SELECT RAISE(ABORT, 'file with an active asset identity requires retirement');
END
"""

FILES_ASSET_IDENTITY_INSERT_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_ASSET_IDENTITY_INSERT_TRIGGER}
BEFORE INSERT ON files
WHEN EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_TABLE}
    WHERE file_id = NEW.file_id
)
 OR EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
    WHERE retired_file_id = NEW.file_id
)
 OR EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_TABLE} AS identity
    JOIN files AS existing
      ON existing.file_id = identity.file_id
    WHERE existing.path COLLATE BINARY = NEW.path COLLATE BINARY
)
BEGIN
    SELECT RAISE(ABORT, 'file conflict with an active asset identity cannot be replaced');
END
"""

FILES_ASSET_IDENTITY_RESERVATION_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_ASSET_IDENTITY_RESERVATION_TRIGGER}
AFTER INSERT ON files
WHEN EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
    WHERE retired_file_id = NEW.file_id
)
BEGIN
    SELECT RAISE(ABORT, 'retired file_id is permanently reserved');
END
"""

FILES_ASSET_IDENTITY_UPDATE_TRIGGER_SQL = f"""
CREATE TRIGGER {FILES_ASSET_IDENTITY_UPDATE_TRIGGER}
BEFORE UPDATE ON files
WHEN (
    NEW.file_id IS NOT OLD.file_id
    AND EXISTS (
        SELECT 1
        FROM {ASSET_IDENTITY_TABLE}
        WHERE file_id IN (OLD.file_id, NEW.file_id)
    )
)
 OR (
    NEW.file_id IS NOT OLD.file_id
    AND EXISTS (
        SELECT 1
        FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
        WHERE retired_file_id = NEW.file_id
    )
)
 OR EXISTS (
    SELECT 1
    FROM {ASSET_IDENTITY_TABLE} AS identity
    JOIN files AS existing
      ON existing.file_id = identity.file_id
    WHERE existing.file_id IS NOT OLD.file_id
      AND existing.path COLLATE BINARY = NEW.path COLLATE BINARY
)
BEGIN
    SELECT RAISE(ABORT, 'file update cannot replace an active identity parent');
END
"""

_EXPECTED_TABLE_SQL = {
    ASSET_IDENTITY_TABLE: ASSET_IDENTITY_TABLE_SQL,
    ASSET_IDENTITY_RETIREMENT_TABLE: ASSET_IDENTITY_RETIREMENT_TABLE_SQL,
}
_EXPECTED_TRIGGER_SQL = {
    ASSET_IDENTITY_INSERT_TRIGGER: (
        ASSET_IDENTITY_TABLE,
        ASSET_IDENTITY_INSERT_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER: (
        ASSET_IDENTITY_TABLE,
        ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_UPDATE_TRIGGER: (
        ASSET_IDENTITY_TABLE,
        ASSET_IDENTITY_UPDATE_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_DELETE_TRIGGER: (
        ASSET_IDENTITY_TABLE,
        ASSET_IDENTITY_DELETE_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER: (
        ASSET_IDENTITY_RETIREMENT_TABLE,
        ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER: (
        ASSET_IDENTITY_RETIREMENT_TABLE,
        ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER: (
        ASSET_IDENTITY_RETIREMENT_TABLE,
        ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER_SQL,
    ),
    ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER: (
        ASSET_IDENTITY_RETIREMENT_TABLE,
        ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER_SQL,
    ),
    FILES_ASSET_IDENTITY_DELETE_TRIGGER: (
        "files",
        FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL,
    ),
    FILES_ASSET_IDENTITY_INSERT_TRIGGER: (
        "files",
        FILES_ASSET_IDENTITY_INSERT_TRIGGER_SQL,
    ),
    FILES_ASSET_IDENTITY_RESERVATION_TRIGGER: (
        "files",
        FILES_ASSET_IDENTITY_RESERVATION_TRIGGER_SQL,
    ),
    FILES_ASSET_IDENTITY_UPDATE_TRIGGER: (
        "files",
        FILES_ASSET_IDENTITY_UPDATE_TRIGGER_SQL,
    ),
}
_EXPECTED_OBJECT_NAMES = (
    ASSET_IDENTITY_TABLE,
    ASSET_IDENTITY_RETIREMENT_TABLE,
    *_EXPECTED_TRIGGER_SQL,
)

ASSET_IDENTITY_SCHEMA_SQL = ";\n".join(
    (
        ASSET_IDENTITY_TABLE_SQL.strip(),
        ASSET_IDENTITY_RETIREMENT_TABLE_SQL.strip(),
        *(sql.strip() for _, sql in _EXPECTED_TRIGGER_SQL.values()),
    )
) + ";\n"


def asset_identity_schema_definition_fingerprint() -> str:
    """Return the deterministic fingerprint of the complete v1 DDL contract.

    Guarded installers bind this value into their authorization preview rather
    than authorizing object names alone.  Keep this beside the canonical DDL so
    an installer cannot silently grow a second schema definition.
    """

    definition = {
        "label": ASSET_IDENTITY_SCHEMA_LABEL,
        "version": ASSET_IDENTITY_SCHEMA_VERSION,
        "canonical_schema_sql": ASSET_IDENTITY_SCHEMA_SQL,
        "expected_objects": list(_EXPECTED_OBJECT_NAMES),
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

_EXPECTED_ACTIVE_COLUMNS = (
    ("file_id", "INTEGER", 0, None, 1, 0),
    ("asset_id", "TEXT", 1, None, 0, 0),
    ("assigned_at", "TEXT", 1, None, 0, 0),
    ("assignment_source", "TEXT", 1, None, 0, 0),
    ("schema_version", "INTEGER", 1, "1", 0, 0),
)
_EXPECTED_RETIREMENT_COLUMNS = (
    ("retirement_id", "INTEGER", 0, None, 1, 0),
    ("retired_file_id", "INTEGER", 1, None, 0, 0),
    ("asset_id", "TEXT", 1, None, 0, 0),
    ("original_assigned_at", "TEXT", 1, None, 0, 0),
    ("original_assignment_source", "TEXT", 1, None, 0, 0),
    ("original_schema_version", "INTEGER", 1, None, 0, 0),
    ("original_path", "TEXT", 0, None, 0, 0),
    ("retired_at", "TEXT", 1, None, 0, 0),
    ("retirement_source", "TEXT", 1, None, 0, 0),
    ("retirement_action", "TEXT", 1, None, 0, 0),
    ("retirement_reason", "TEXT", 1, None, 0, 0),
)


class AssetIdentityMigrationRequiredError(RuntimeError):
    """Raised when an identity-dependent writer sees an unmigrated schema."""


class AssetIdentityCallerLocalTriggerError(RuntimeError):
    """Raised when caller-local TEMP triggers can alter supported writes."""


class AssetIdentityInstallerRecoveryError(RuntimeError):
    """Raised when a failed installation cannot prove atomic recovery."""


def new_asset_id() -> str:
    """Return one lowercase canonical RFC 4122 UUIDv4 for a file record."""

    return str(uuid.uuid4())


def validate_asset_id(value: Any) -> str:
    """Validate and return an exact lowercase canonical UUIDv4 string."""

    if type(value) is not str or _UUID_RE.fullmatch(value) is None:
        raise ValueError("asset_id must be a lowercase canonical UUIDv4")
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("asset_id must be a lowercase canonical UUIDv4") from exc
    if parsed.version != 4 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise ValueError("asset_id must be a lowercase canonical UUIDv4")
    return value


def is_valid_asset_id(value: Any) -> bool:
    try:
        validate_asset_id(value)
    except ValueError:
        return False
    return True


def validate_assignment_timestamp(value: Any) -> str:
    if type(value) is not str or _TIMESTAMP_RE.fullmatch(value) is None:
        raise ValueError(
            "assignment timestamp must use YYYY-MM-DDTHH:MM:SS.mmmZ"
        )
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        raise ValueError(
            "assignment timestamp must use YYYY-MM-DDTHH:MM:SS.mmmZ"
        ) from exc
    if parsed.year == 0:
        raise ValueError(
            "assignment timestamp must use YYYY-MM-DDTHH:MM:SS.mmmZ"
        )
    return value


def validate_assignment_source(value: Any, *, field_name: str = "assignment_source") -> str:
    if type(value) is not str or _SOURCE_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field_name} must match [a-z][a-z0-9_.:-]{{0,63}}"
        )
    return value


def validate_retirement_reason(value: Any) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 256
        or value != value.strip(" ")
        or not value
        or any(ord(character) < 0x20 or ord(character) > 0x7E for character in value)
    ):
        raise ValueError(
            "retirement_reason must be 1-256 printable ASCII characters without surrounding spaces"
        )
    return value


def install_asset_identity_schema_in_transaction(
    conn: sqlite3.Connection,
) -> dict[str, Any]:
    """Install only canonical DDL inside an already-owned transaction.

    The caller owns BEGIN, validation boundaries, and COMMIT/ROLLBACK.
    """
    if not conn.in_transaction:
        raise RuntimeError("asset identity schema installation requires an active transaction")
    existing = inspect_asset_identity_schema_connection(conn)
    if existing["schema_ready"]:
        return existing
    if existing["schema_status"] != "absent":
        raise RuntimeError(
            "asset identity schema is not absent or ready; "
            f"status={existing['schema_status']}; an explicit reviewed migration is required"
        )
    conn.execute(ASSET_IDENTITY_TABLE_SQL)
    conn.execute(ASSET_IDENTITY_RETIREMENT_TABLE_SQL)
    for _, trigger_sql in _EXPECTED_TRIGGER_SQL.values():
        conn.execute(trigger_sql)
    result = inspect_asset_identity_schema_connection(conn)
    if not result["schema_ready"]:
        raise RuntimeError("asset identity installation failed exact contract verification")
    return result


def install_asset_identity_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Explicitly install the additive identity schema under one write lock."""

    if conn.in_transaction:
        raise RuntimeError(
            "asset identity schema installation requires a connection with no active transaction"
        )
    _require_no_reserved_attached_schema(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    if int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
        raise RuntimeError(
            "asset identity schema installation requires PRAGMA foreign_keys=ON"
        )
    temp_conflicts = _temporary_namespace_conflicts(conn)
    temp_write_trigger_conflicts = _temporary_main_files_trigger_conflicts(
        conn
    )
    temp_conflicts.extend(temp_write_trigger_conflicts)
    temp_identity_trigger_conflicts = (
        _temporary_identity_owned_trigger_conflicts(conn)
    )
    temp_conflicts.extend(temp_identity_trigger_conflicts)
    temp_conflicts = list(dict.fromkeys(temp_conflicts))
    if temp_conflicts:
        raise RuntimeError(
            "asset identity installation requires an unshadowed TEMP namespace; "
            f"conflict_count={len(temp_conflicts)}"
        )
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = install_asset_identity_schema_in_transaction(conn)
        if result["schema_ready"]:
            _install_asset_identity_insert_denial(conn)
            _install_retirement_denial(conn)
            conn.commit()
            return result
    except BaseException as original_error:
        _recover_failed_schema_install(conn, original_error)
        raise


def _recover_failed_schema_install(
    conn: sqlite3.Connection,
    original_error: BaseException,
) -> None:
    """Rollback installer-owned work after disabling persistent cancellation."""

    cancellation_disable_error: BaseException | None = None
    rollback_error: BaseException | None = None
    try:
        # Bypass a connection subclass override: emergency recovery must
        # disable the actual SQLite VM callback before issuing ROLLBACK.
        sqlite3.Connection.set_progress_handler(conn, None, 0)
    except BaseException as exc:
        cancellation_disable_error = exc
    try:
        if conn.in_transaction:
            conn.rollback()
    except BaseException as exc:
        rollback_error = exc
    if rollback_error is not None or conn.in_transaction:
        details: list[str] = []
        if cancellation_disable_error is not None:
            details.append("progress cancellation could not be disabled")
        if rollback_error is not None:
            details.append(
                f"rollback failed with {type(rollback_error).__name__}"
            )
        if conn.in_transaction:
            details.append("the installer transaction remains active")
        raise AssetIdentityInstallerRecoveryError(
            "asset identity installation failed and atomic recovery was not "
            "proven: " + "; ".join(details)
        ) from original_error


def _temporary_namespace_conflicts(
    conn: sqlite3.Connection,
) -> list[str]:
    expected_names = ("files", *_EXPECTED_OBJECT_NAMES)
    placeholders = ",".join("?" for _ in expected_names)
    rows = conn.execute(
        f"""
        SELECT name
        FROM temp.sqlite_schema
        WHERE name COLLATE NOCASE IN ({placeholders})
        ORDER BY name
        """,
        expected_names,
    ).fetchall()
    return [str(row[0]) for row in rows]


def _temporary_main_files_trigger_conflicts(
    conn: sqlite3.Connection,
) -> list[str]:
    """Return TEMP triggers that SQLite compiles for supported main.files writes."""

    rows = conn.execute(
        """
        SELECT name
        FROM temp.sqlite_schema
        WHERE type = 'trigger'
          AND tbl_name = 'files' COLLATE NOCASE
        ORDER BY name COLLATE BINARY
        """
    ).fetchall()
    candidates = [str(row[0]) for row in rows]
    if not candidates:
        return []
    candidate_keys = {
        _sqlite_name_key(name): name for name in candidates
    }
    activated: set[str] = set()
    for _, statement in _files_write_compile_units(conn):
        try:
            compiled_rows = [
                tuple(row)
                for row in conn.execute(statement).fetchall()
            ]
        except sqlite3.DatabaseError:
            # A candidate TEMP trigger prevented complete preparation.  The
            # caller-local write surface cannot be proven safe.
            return candidates
        for name in _compiled_trigger_names(compiled_rows):
            name_key = _sqlite_name_key(name)
            if name_key in candidate_keys:
                activated.add(candidate_keys[name_key])
    return sorted(
        activated,
        key=lambda name: (_sqlite_name_key(name), name),
    )


def _temporary_identity_owned_trigger_conflicts(
    conn: sqlite3.Connection,
) -> list[str]:
    """Return TEMP triggers compiled by supported identity lifecycle writes."""

    rows = conn.execute(
        """
        SELECT name
        FROM temp.sqlite_schema
        WHERE type = 'trigger'
          AND (
                tbl_name = ? COLLATE NOCASE
             OR tbl_name = ? COLLATE NOCASE
          )
        ORDER BY name COLLATE BINARY
        """,
        (
            ASSET_IDENTITY_TABLE,
            ASSET_IDENTITY_RETIREMENT_TABLE,
        ),
    ).fetchall()
    candidates = [str(row[0]) for row in rows]
    if not candidates:
        return []
    candidate_keys = {
        _sqlite_name_key(name): name for name in candidates
    }
    compile_units = _identity_owned_write_compile_units(conn)
    if any(
        operation == "retirement_insert"
        for operation, _, _ in compile_units
    ):
        # The canonical retirement validation trigger references this
        # connection-local function.  The deny implementation permits safe
        # preparation while granting no lifecycle authorization.
        _install_retirement_denial(conn)
    if any(
        operation == "identity_insert"
        for operation, _, _ in compile_units
    ):
        # The canonical insert-authorization trigger references this
        # connection-local function.  Its deny implementation allows the
        # candidate program to compile without granting an insert.
        _install_asset_identity_insert_denial(conn)

    activated: set[str] = set()
    canonical_main_trigger_keys = _canonical_main_trigger_name_keys(conn)
    with _temporarily_enable_trusted_schema(conn):
        for _, statement, expected_main_triggers in compile_units:
            try:
                compiled_rows = [
                    tuple(row)
                    for row in conn.execute(statement).fetchall()
                ]
            except sqlite3.DatabaseError as exc:
                if not _is_schema_definition_compile_error(exc):
                    raise
                # At least one candidate made the supported caller-local program
                # impossible to prepare.  No mutation is safe on this connection.
                return candidates
            compiled_names = _compiled_trigger_name_occurrences(compiled_rows)
            expected_main_keys = {
                _sqlite_name_key(name) for name in expected_main_triggers
            }
            for name_key, occurrences in compiled_names.items():
                if (
                    name_key in expected_main_keys
                    and name_key in canonical_main_trigger_keys
                ):
                    occurrences -= 1
                if occurrences <= 0:
                    continue
                if name_key in candidate_keys:
                    activated.add(candidate_keys[name_key])
    return sorted(
        activated,
        key=lambda name: (_sqlite_name_key(name), name),
    )


def _identity_owned_write_compile_units(
    conn: sqlite3.Connection,
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return exact helper-owned root writes for tables present in main."""

    table_rows = conn.execute(
        """
        SELECT name
        FROM main.sqlite_schema
        WHERE type = 'table'
          AND (
                name = ? COLLATE NOCASE
             OR name = ? COLLATE NOCASE
          )
        ORDER BY name COLLATE BINARY
        """,
        (
            ASSET_IDENTITY_TABLE,
            ASSET_IDENTITY_RETIREMENT_TABLE,
        ),
    ).fetchall()
    present = {
        _sqlite_name_key(str(row[0]))
        for row in table_rows
    }
    units: list[tuple[str, str, tuple[str, ...]]] = []
    if _sqlite_name_key(ASSET_IDENTITY_TABLE) in present:
        units.append(
            (
                "identity_insert",
                f"""
                EXPLAIN INSERT INTO main.{ASSET_IDENTITY_TABLE} (
                    file_id,
                    asset_id,
                    assigned_at,
                    assignment_source,
                    schema_version
                ) VALUES (NULL, NULL, NULL, NULL, NULL)
                """,
                (
                    ASSET_IDENTITY_INSERT_TRIGGER,
                    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                ),
            )
        )
    if _sqlite_name_key(ASSET_IDENTITY_RETIREMENT_TABLE) in present:
        units.append(
            (
                "retirement_insert",
                f"""
                EXPLAIN INSERT INTO main.{ASSET_IDENTITY_RETIREMENT_TABLE} (
                    retired_file_id,
                    asset_id,
                    original_assigned_at,
                    original_assignment_source,
                    original_schema_version,
                    original_path,
                    retired_at,
                    retirement_source,
                    retirement_action,
                    retirement_reason
                ) VALUES (
                    NULL, NULL, NULL, NULL, NULL,
                    NULL, NULL, NULL, NULL, NULL
                )
                """,
                (
                    ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER,
                    ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER,
                    ASSET_IDENTITY_DELETE_TRIGGER,
                    FILES_ASSET_IDENTITY_DELETE_TRIGGER,
                ),
            )
        )
    return units


def _canonical_main_trigger_name_keys(
    conn: sqlite3.Connection,
) -> set[str]:
    rows = conn.execute(
        """
        SELECT name, tbl_name, sql
        FROM main.sqlite_schema
        WHERE type = 'trigger'
        """
    ).fetchall()
    actual = {
        _sqlite_name_key(str(row[0])): (
            str(row[0]),
            str(row[1]),
            None if row[2] is None else str(row[2]),
        )
        for row in rows
    }
    canonical: set[str] = set()
    for name, (target, expected_sql) in _EXPECTED_TRIGGER_SQL.items():
        key = _sqlite_name_key(name)
        row = actual.get(key)
        if (
            row is not None
            and row[0] == name
            and row[1] == target
            and _canonical_owned_sql(row[2])
            == _canonical_owned_sql(expected_sql)
        ):
            canonical.add(key)
    return canonical


def _reserved_attached_schema_aliases(
    conn: sqlite3.Connection,
) -> list[str]:
    rows = conn.execute("PRAGMA database_list").fetchall()
    return sorted(
        str(row[1])
        for row in rows
        if len(row) >= 2
        and str(row[1]).casefold() == "pragma"
        and str(row[1]).casefold() not in {"main", "temp"}
    )


def _require_no_reserved_attached_schema(conn: sqlite3.Connection) -> None:
    aliases = _reserved_attached_schema_aliases(conn)
    if aliases:
        raise RuntimeError(
            "asset identity operations reject an attached database using the "
            f"reserved alias 'pragma'; conflict_count={len(aliases)}"
        )


def _public_schema_facts(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _public_schema_facts(item)
            for key, item in value.items()
            if not str(key).startswith("_")
        }
    if isinstance(value, list):
        return [_public_schema_facts(item) for item in value]
    if isinstance(value, tuple):
        return [_public_schema_facts(item) for item in value]
    return value


def _reserved_alias_schema_result(
    conn: sqlite3.Connection,
    aliases: Sequence[str],
) -> dict[str, Any]:
    """Return bounded incompatibility without invoking structural PRAGMA tables."""

    parent_rows = conn.execute(
        """
        SELECT type, name
        FROM main.sqlite_schema
        WHERE type IN ('table', 'view')
          AND name = 'files' COLLATE NOCASE
        ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name
        """
    ).fetchall()
    files_table_exists = bool(
        parent_rows and str(parent_rows[0][0]) == "table"
    )
    owned_rows = conn.execute(
        """
        SELECT type, name
        FROM main.sqlite_schema
        WHERE name COLLATE NOCASE IN (?, ?)
        """,
        (ASSET_IDENTITY_TABLE, ASSET_IDENTITY_RETIREMENT_TABLE),
    ).fetchall()
    owned_tables = {
        str(row[1]).casefold()
        for row in owned_rows
        if str(row[0]) == "table"
    }
    bounded_aliases = _bounded_strings(list(aliases))
    reason = (
        "an attached database uses the reserved schema alias 'pragma'; "
        "structural inspection was refused"
    )
    return {
        "schema_label": ASSET_IDENTITY_SCHEMA_LABEL,
        "expected_schema_version": ASSET_IDENTITY_SCHEMA_VERSION,
        "installed_schema_version": None,
        "schema_status": "incompatible",
        "files_table_exists": files_table_exists,
        "files_file_id_ready": False,
        "files_rowid_alias_ready": False,
        "files_without_rowid": None,
        "files_path_guard_ready": False,
        "files_index_collations_ready": False,
        "files_index_write_program_ready": False,
        "files_write_dependencies_ready": False,
        "files_index_key_term_count": 0,
        "files_unsupported_index_collations": [],
        "files_unsupported_index_collation_count": 0,
        "files_unsupported_index_collations_truncated": False,
        "files_index_write_program_errors": [],
        "files_index_write_program_error_count": 0,
        "files_index_write_program_errors_truncated": False,
        "unexpected_files_triggers": [],
        "unexpected_files_trigger_count": 0,
        "unexpected_files_triggers_truncated": False,
        "files_write_dependency_errors": [],
        "files_write_dependency_error_count": 0,
        "files_write_dependency_errors_truncated": False,
        "table_exists": ASSET_IDENTITY_TABLE.casefold() in owned_tables,
        "retirement_table_exists": (
            ASSET_IDENTITY_RETIREMENT_TABLE.casefold() in owned_tables
        ),
        "schema_ready": False,
        "lookup_ready": False,
        "migration_required": True,
        "missing_objects": [],
        "missing_object_count": 0,
        "missing_objects_truncated": False,
        "incompatible_reasons": [reason],
        "incompatible_reason_count": 1,
        "incompatible_reasons_truncated": False,
        "case_conflicting_objects": [],
        "case_conflicting_object_count": 0,
        "case_conflicting_objects_truncated": False,
        "runtime_namespace_conflicts": [],
        "runtime_namespace_conflict_count": 0,
        "runtime_namespace_conflicts_truncated": False,
        "attached_schema_alias_conflicts": bounded_aliases,
        "attached_schema_alias_conflict_count": len(aliases),
        "attached_schema_alias_conflicts_truncated": _values_truncated(
            aliases
        ),
        "inspection_errors": [
            {
                "phase": "structural_namespace",
                "error": reason,
            }
        ],
        "files_unique_index_names": [],
        "files_unique_index_count": 0,
        "files_unique_index_names_truncated": False,
        "active_column_names": [],
        "active_column_count": 0,
        "active_column_names_truncated": False,
        "retirement_column_names": [],
        "retirement_column_count": 0,
        "retirement_column_names_truncated": False,
        "active_index_names": [],
        "active_index_count": 0,
        "active_index_names_truncated": False,
        "retirement_index_names": [],
        "retirement_index_count": 0,
        "retirement_index_names_truncated": False,
        "unexpected_identity_triggers": [],
        "unexpected_identity_trigger_count": 0,
        "unexpected_identity_triggers_truncated": False,
        "exact_active_table_ready": False,
        "exact_retirement_table_ready": False,
        "unique_asset_id_ready": False,
        "retired_asset_id_reservation_ready": False,
        "retired_file_id_reservation_ready": False,
        "foreign_key_ready": False,
        "canonical_uuid_check_ready": False,
        "provenance_constraints_ready": False,
        "immutability_triggers_ready": False,
        "referential_integrity_triggers_ready": False,
        "retirement_lifecycle_ready": False,
        "_active_column_names_full": [],
        "_retirement_column_names_full": [],
        "_active_index_names_full": [],
        "_retirement_index_names_full": [],
        "_files_unique_index_names_full": [],
        "_files_index_key_facts_full": [],
        "_files_index_write_collation_facts_full": [],
        "_files_index_write_program_errors_full": [],
        "_files_unsupported_index_collations_full": [],
        "_files_trigger_facts_full": [],
        "_unexpected_files_triggers_full": [],
        "_files_write_program_facts_full": [],
        "_files_write_dependency_errors_full": [],
        "_unexpected_identity_triggers_full": [],
    }


def inspect_asset_identity_schema_connection(conn: sqlite3.Connection, *, checkpoint_version: int = 1) -> dict[str, Any]:
    """Inspect the complete versioned schema contract without changing it."""

    return _public_schema_facts(_inspect_asset_identity_schema_connection(conn, checkpoint_version=checkpoint_version))


def _inspect_asset_identity_schema_connection(
    conn: sqlite3.Connection,
    *, checkpoint_version: int = 1,
) -> dict[str, Any]:
    reserved_aliases = _reserved_attached_schema_aliases(conn)
    if reserved_aliases:
        return _reserved_alias_schema_result(conn, reserved_aliases)

    missing_objects: list[str] = []
    incompatible_reasons: list[str] = []
    inspection_errors: list[dict[str, str]] = []
    case_conflicting_objects: list[str] = []
    runtime_namespace_conflicts: list[str] = []
    contract_difference = False
    wrong_object_type = False

    # Inspect the optional generation extension exactly once.  An entirely
    # absent extension preserves the pre-foundation asset-identity contract;
    # any detected but non-ready fragment is incompatible and must not leave
    # current-location writers appearing ready.
    generation_facts = inspect_file_location_namespace_generation_connection(conn, checkpoint_version=checkpoint_version)
    generation_status = str(generation_facts.get("schema_status"))
    generation_detected = bool(generation_facts.get("extension_detected"))
    lookup_generation_status = generation_status
    if generation_detected and generation_status != "ready":
        lookup_generation_status = str(inspect_file_location_namespace_generation_connection(conn, lookup_only=True).get("schema_status"))
    if generation_detected and generation_status != "ready":
        contract_difference = True
        incompatible_reasons.append(
            "file_location_generation_incompatible: generation artifacts were "
            "detected but the exact complete foundation is not ready"
        )

    runtime_namespace_rows = conn.execute(
        """
        SELECT name
        FROM main.sqlite_schema
        WHERE type IN ('table', 'view')
          AND name = ? COLLATE NOCASE
        ORDER BY name
        """,
        (_RETIREMENT_FOREIGN_KEYS_PRAGMA,),
    ).fetchall()
    runtime_namespace_conflicts = [
        str(row[0]) for row in runtime_namespace_rows
    ]
    if runtime_namespace_conflicts:
        contract_difference = True
        incompatible_reasons.append(
            "a main-schema table or view shadows the retirement foreign-key guard"
        )

    files_objects = conn.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM main.sqlite_schema
        WHERE type IN ('table', 'view')
          AND name = 'files' COLLATE NOCASE
        ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name
        """
    ).fetchall()
    files_object = files_objects[0] if files_objects else None
    files_table_exists = bool(files_object and str(files_object[0]) == "table")
    files_name_ready = bool(files_object and str(files_object[1]) == "files")
    files_file_id_ready = False
    files_without_rowid: bool | None = None
    files_path_guard_ready = False
    files_unique_index_names: list[str] = []
    files_index_key_facts: list[dict[str, Any]] = []
    files_index_write_collation_facts: list[dict[str, str]] = []
    files_index_write_program_errors: list[dict[str, Any]] = []
    files_unsupported_index_collations: list[str] = []
    files_index_collations_ready = False
    files_index_write_program_ready = False
    files_trigger_facts: list[dict[str, Any]] = []
    unexpected_files_triggers: list[str] = []
    files_write_program_facts: list[dict[str, Any]] = []
    files_write_dependency_errors: list[dict[str, Any]] = []
    files_write_dependencies_ready = False
    if files_object is None:
        missing_objects.append("files")
    else:
        if not files_name_ready:
            case_conflicting_objects.append(str(files_object[1]))
            incompatible_reasons.append(
                "files has a case-variant SQLite namespace conflict"
            )
        if str(files_object[0]) != "table":
            wrong_object_type = True
            incompatible_reasons.append("files must be a table")
        else:
            files_columns = _table_xinfo(conn, "files")
            table_characteristics = conn.execute(
                """
                SELECT wr
                FROM pragma.pragma_table_list(?)
                WHERE schema = 'main'
                  AND name = ? COLLATE NOCASE
                  AND type = 'table'
                ORDER BY name
                """,
                ("files", "files"),
            ).fetchall()
            files_without_rowid = bool(
                table_characteristics
                and int(table_characteristics[0][0] or 0) == 1
            )
            primary_key_index_count = _connection_scalar_count(
                conn,
                """
                SELECT COUNT(*)
                FROM pragma.pragma_index_list('files', 'main')
                WHERE origin = 'pk'
                """,
            )
            files_unique_index_names = _index_names(
                conn,
                "files",
                unique_only=True,
            )
            (
                files_index_key_facts,
                files_unsupported_index_collations,
            ) = _files_index_collation_facts(conn)
            (
                files_index_write_collation_facts,
                files_index_write_program_errors,
            ) = _files_index_write_collation_facts(
                conn,
                {
                    str(fact["index_name"])
                    for fact in files_index_key_facts
                },
            )
            unsupported_key_collations = {
                (
                    _sqlite_name_key(str(fact["index_name"])),
                    _sqlite_name_key(str(fact["collation"])),
                )
                for fact in files_index_key_facts
                if type(fact["collation"]) is str
                and _sqlite_name_key(str(fact["collation"]))
                not in SQLITE_BUILTIN_COLLATIONS
            }
            for fact in files_index_write_collation_facts:
                key = (
                    _sqlite_name_key(fact["index_name"]),
                    _sqlite_name_key(fact["collation"]),
                )
                if key in unsupported_key_collations:
                    continue
                files_unsupported_index_collations.append(
                    f"{fact['index_name']!r} write program requires "
                    f"unsupported collation {fact['collation']!r}"
                )
            files_index_collations_ready = not (
                files_unsupported_index_collations
            )
            files_index_write_program_ready = not (
                files_index_write_collation_facts
                or files_index_write_program_errors
            )
            files_trigger_facts = _main_files_trigger_facts(conn)
            expected_files_trigger_names = {
                _sqlite_name_key(name)
                for name, (target, _) in _EXPECTED_TRIGGER_SQL.items()
                if target == "files"
            }
            # ``file_location_namespace_generation.v1`` is an independently
            # fingerprinted additive extension.  Its exact complete trigger
            # set is safe to compose with asset_identity.v1; partial or altered
            # state deliberately remains an unsupported files write contract.
            recognized_external_files_trigger_names: set[str] = set()
            if generation_status == "ready":
                recognized_external_files_trigger_names = {
                    _sqlite_name_key(name)
                    for name in FILES_LOCATION_NAMESPACE_TRIGGER_NAMES
                }
            unexpected_files_triggers = sorted(
                (
                    str(fact["name"])
                    for fact in files_trigger_facts
                    if _sqlite_name_key(str(fact["name"]))
                    not in expected_files_trigger_names
                    and _sqlite_name_key(str(fact["name"]))
                    not in recognized_external_files_trigger_names
                ),
                key=lambda name: (_sqlite_name_key(name), name),
            )
            (
                files_write_program_facts,
                files_write_dependency_errors,
            ) = _files_write_dependency_facts(conn)
            activated_by_trigger: dict[str, list[str]] = {}
            for program_fact in files_write_program_facts:
                operation = str(program_fact["operation"])
                for trigger_name in program_fact["activated_triggers"]:
                    activated_by_trigger.setdefault(
                        _sqlite_name_key(str(trigger_name)),
                        [],
                    ).append(operation)
            for trigger_fact in files_trigger_facts:
                trigger_fact["activated_by"] = list(
                    dict.fromkeys(
                        activated_by_trigger.get(
                            _sqlite_name_key(str(trigger_fact["name"])),
                            [],
                        )
                    )
                )
            files_write_dependencies_ready = not (
                unexpected_files_triggers
                or files_write_dependency_errors
            )
            visible_primary_key = [
                row
                for row in files_columns
                if int(row[4]) > 0 and int(row[5]) == 0
            ]
            file_id_rows = [
                row for row in files_columns if str(row[0]) == "file_id"
            ]
            files_file_id_ready = bool(
                len(file_id_rows) == 1
                and len(visible_primary_key) == 1
                and str(file_id_rows[0][1]).upper() == "INTEGER"
                and int(file_id_rows[0][4]) == 1
                and int(file_id_rows[0][5]) == 0
                and str(visible_primary_key[0][0]) == "file_id"
                and not files_without_rowid
                and primary_key_index_count == 0
            )
            if not files_file_id_ready:
                incompatible_reasons.append(
                    "files.file_id must be the sole declared INTEGER PRIMARY "
                    "KEY and a true rowid alias; WITHOUT ROWID and indexed "
                    "primary-key variants are unsupported"
                )
            path_rows = [
                row for row in files_columns if str(row[0]) == "path"
            ]
            files_path_guard_ready = bool(
                len(path_rows) == 1
                and str(path_rows[0][1]).upper() == "TEXT"
                and int(path_rows[0][2]) == 1
                and int(path_rows[0][5]) == 0
                and _files_unique_conflict_contract_ready(conn)
            )
            if not files_path_guard_ready:
                incompatible_reasons.append(
                    "files.path must be visible TEXT NOT NULL with a non-partial "
                    "single-column BINARY UNIQUE key and no unsafe UNIQUE conflict key"
                )
            if not files_index_collations_ready:
                contract_difference = True
                incompatible_reasons.append(
                    "files index keys or compiled maintenance programs require "
                    "application-defined or unavailable collations"
                )
            if files_index_write_program_errors:
                contract_difference = True
                incompatible_reasons.append(
                    "files indexes cannot be compiled for maintenance on a "
                    "fresh supported connection"
                )
            if unexpected_files_triggers:
                contract_difference = True
                incompatible_reasons.append(
                    "non-owned triggers target main.files and are outside the "
                    "supported write contract"
                )
            dependency_error_types = {
                str(item["dependency_type"])
                for item in files_write_dependency_errors
            }
            if "unavailable_function" in dependency_error_types:
                contract_difference = True
                incompatible_reasons.append(
                    "files write programs require unavailable "
                    "application-defined functions"
                )
            if "unavailable_collation" in dependency_error_types:
                contract_difference = True
                incompatible_reasons.append(
                    "files write programs require unavailable custom "
                    "collations"
                )
            if "malformed_definition" in dependency_error_types:
                contract_difference = True
                incompatible_reasons.append(
                    "a stored main.files write dependency is malformed"
                )
            if "other_compile_failure" in dependency_error_types:
                contract_difference = True
                incompatible_reasons.append(
                    "main.files write programs cannot be compiled on a fresh "
                    "supported connection"
                )

    placeholders = ",".join("?" for _ in _EXPECTED_OBJECT_NAMES)
    object_rows = conn.execute(
        f"""
        SELECT type, name, tbl_name, sql
        FROM main.sqlite_schema
        WHERE name COLLATE NOCASE IN ({placeholders})
        """,
        _EXPECTED_OBJECT_NAMES,
    ).fetchall()
    objects = {str(row[1]).casefold(): row for row in object_rows}

    table_contract: dict[str, bool] = {}
    table_column_names: dict[str, list[str]] = {
        ASSET_IDENTITY_TABLE: [],
        ASSET_IDENTITY_RETIREMENT_TABLE: [],
    }
    table_index_names: dict[str, list[str]] = {
        ASSET_IDENTITY_TABLE: [],
        ASSET_IDENTITY_RETIREMENT_TABLE: [],
    }
    index_contract: dict[str, bool] = {}
    foreign_key_contract: dict[str, bool] = {}

    expected_columns = {
        ASSET_IDENTITY_TABLE: _EXPECTED_ACTIVE_COLUMNS,
        ASSET_IDENTITY_RETIREMENT_TABLE: _EXPECTED_RETIREMENT_COLUMNS,
    }
    expected_unique_indexes = {
        ASSET_IDENTITY_TABLE: ((1, "asset_id", "BINARY"),),
        ASSET_IDENTITY_RETIREMENT_TABLE: (
            (1, "retired_file_id", "BINARY"),
            (2, "asset_id", "BINARY"),
        ),
    }
    for table_name, expected_sql in _EXPECTED_TABLE_SQL.items():
        row = objects.get(table_name.casefold())
        if row is None:
            missing_objects.append(table_name)
            table_contract[table_name] = False
            index_contract[table_name] = False
            foreign_key_contract[table_name] = False
            continue
        name_ready = str(row[1]) == table_name
        if not name_ready:
            contract_difference = True
            case_conflicting_objects.append(str(row[1]))
            incompatible_reasons.append(
                f"{table_name} has a case-variant SQLite namespace conflict"
            )
        if str(row[0]) != "table":
            wrong_object_type = True
            incompatible_reasons.append(
                f"{table_name} exists with the wrong SQLite object type"
            )
            table_contract[table_name] = False
            index_contract[table_name] = False
            foreign_key_contract[table_name] = False
            continue

        actual_columns = _table_xinfo(conn, table_name)
        table_column_names[table_name] = [str(column[0]) for column in actual_columns]
        table_index_names[table_name] = _index_names(conn, table_name)
        columns_ready = tuple(actual_columns) == expected_columns[table_name]
        ddl_ready = _canonical_owned_sql(row[3]) == _canonical_owned_sql(expected_sql)
        table_contract[table_name] = name_ready and columns_ready and ddl_ready
        if not columns_ready:
            contract_difference = True
            incompatible_reasons.append(
                f"{table_name} ordered column contract is incompatible"
            )
        if not ddl_ready:
            contract_difference = True
            incompatible_reasons.append(
                f"{table_name} canonical DDL contract is incompatible"
            )

        indexes_ready = _unique_index_contract_ready(
            conn,
            table_name,
            expected_columns=expected_unique_indexes[table_name],
        )
        index_contract[table_name] = indexes_ready
        if not indexes_ready:
            contract_difference = True
            incompatible_reasons.append(
                f"{table_name} inline UNIQUE index contract is incompatible"
            )

        foreign_keys = _foreign_key_rows(conn, table_name)
        if table_name == ASSET_IDENTITY_TABLE:
            expected_foreign_keys = (
                (0, 0, "files", "file_id", "file_id", "RESTRICT", "RESTRICT", "NONE"),
            )
        else:
            expected_foreign_keys = ()
        foreign_keys_ready = tuple(foreign_keys) == expected_foreign_keys
        foreign_key_contract[table_name] = foreign_keys_ready
        if not foreign_keys_ready:
            contract_difference = True
            incompatible_reasons.append(
                f"{table_name} foreign-key contract is incompatible"
            )

    trigger_contract: dict[str, bool] = {}
    for trigger_name, (target_table, expected_sql) in _EXPECTED_TRIGGER_SQL.items():
        row = objects.get(trigger_name.casefold())
        if row is None:
            missing_objects.append(trigger_name)
            trigger_contract[trigger_name] = False
            continue
        name_ready = str(row[1]) == trigger_name
        if not name_ready:
            contract_difference = True
            case_conflicting_objects.append(str(row[1]))
            incompatible_reasons.append(
                f"{trigger_name} has a case-variant SQLite namespace conflict"
            )
        if str(row[0]) != "trigger":
            wrong_object_type = True
            incompatible_reasons.append(
                f"{trigger_name} exists with the wrong SQLite object type"
            )
            trigger_contract[trigger_name] = False
            continue
        target_ready = str(row[2]) == target_table
        sql_ready = _canonical_owned_sql(row[3]) == _canonical_owned_sql(expected_sql)
        trigger_contract[trigger_name] = name_ready and target_ready and sql_ready
        if not name_ready or not target_ready or not sql_ready:
            contract_difference = True
            incompatible_reasons.append(f"{trigger_name} contract is incompatible")

    target_trigger_rows = conn.execute(
        """
        SELECT name
        FROM main.sqlite_schema
        WHERE type = 'trigger'
          AND tbl_name COLLATE NOCASE IN (?, ?)
        ORDER BY name
        """,
        (ASSET_IDENTITY_TABLE, ASSET_IDENTITY_RETIREMENT_TABLE),
    ).fetchall()
    expected_target_triggers = {
        name.casefold()
        for name, (target, _) in _EXPECTED_TRIGGER_SQL.items()
        if target in {ASSET_IDENTITY_TABLE, ASSET_IDENTITY_RETIREMENT_TABLE}
    }
    unexpected_target_triggers = sorted(
        str(row[0])
        for row in target_trigger_rows
        if str(row[0]).casefold() not in expected_target_triggers
    )
    if unexpected_target_triggers:
        contract_difference = True
        incompatible_reasons.append(
            "unexpected trigger targets an identity-owned table"
        )

    owned_present_count = len(objects)
    # Extra mutation triggers do not change SELECT semantics. Keep the
    # canonical mapping and lifecycle contracts mandatory for lookup.
    lookup_ready = bool(
        files_name_ready
        and files_file_id_ready
        and files_path_guard_ready
        and files_index_collations_ready
        and files_index_write_program_ready
        and not files_write_dependency_errors
        and (not generation_detected or lookup_generation_status == "ready")
        and all(table_contract.get(name, False) for name in _EXPECTED_TABLE_SQL)
        and all(index_contract.get(name, False) for name in _EXPECTED_TABLE_SQL)
        and all(foreign_key_contract.get(name, False) for name in _EXPECTED_TABLE_SQL)
        and all(trigger_contract.get(name, False) for name in _EXPECTED_TRIGGER_SQL)
        and not runtime_namespace_conflicts
        and not missing_objects
        and not wrong_object_type
    )
    all_contracts_ready = (
        lookup_ready
        and files_write_dependencies_ready
        and not unexpected_target_triggers
        and not contract_difference
    )
    if (
        wrong_object_type
        or not files_name_ready
        or not files_file_id_ready
        or not files_path_guard_ready
        or any(
            item["dependency_type"] == "malformed_definition"
            for item in files_write_dependency_errors
        )
    ):
        schema_status = "damaged"
    elif runtime_namespace_conflicts:
        schema_status = "incompatible"
    elif (
        not files_index_collations_ready
        or not files_index_write_program_ready
        or not files_write_dependencies_ready
    ):
        schema_status = "incompatible"
    elif all_contracts_ready:
        schema_status = "ready"
    elif owned_present_count == 0:
        schema_status = "absent"
    elif contract_difference:
        schema_status = "incompatible"
    else:
        schema_status = "partial"

    schema_ready = schema_status == "ready"
    active_table_ready = table_contract.get(ASSET_IDENTITY_TABLE, False)
    retirement_table_ready = table_contract.get(
        ASSET_IDENTITY_RETIREMENT_TABLE, False
    )
    return {
        "schema_label": ASSET_IDENTITY_SCHEMA_LABEL,
        "expected_schema_version": ASSET_IDENTITY_SCHEMA_VERSION,
        "installed_schema_version": (
            ASSET_IDENTITY_SCHEMA_VERSION if schema_ready else None
        ),
        "schema_status": schema_status,
        "files_table_exists": files_table_exists,
        "files_file_id_ready": files_file_id_ready,
        "files_rowid_alias_ready": files_file_id_ready,
        "files_without_rowid": files_without_rowid,
        "files_path_guard_ready": files_path_guard_ready,
        "files_index_collations_ready": files_index_collations_ready,
        "files_index_write_program_ready": files_index_write_program_ready,
        "files_write_dependencies_ready": files_write_dependencies_ready,
        "files_index_key_term_count": len(files_index_key_facts),
        "files_unsupported_index_collations": _bounded_strings(
            files_unsupported_index_collations
        ),
        "files_unsupported_index_collation_count": len(
            files_unsupported_index_collations
        ),
        "files_unsupported_index_collations_truncated": _values_truncated(
            files_unsupported_index_collations
        ),
        "files_index_write_program_errors": _bounded_strings(
            _render_files_index_write_program_errors(
                files_index_write_program_errors
            )
        ),
        "files_index_write_program_error_count": len(
            files_index_write_program_errors
        ),
        "files_index_write_program_errors_truncated": _values_truncated(
            _render_files_index_write_program_errors(
                files_index_write_program_errors
            )
        ),
        "unexpected_files_triggers": _bounded_strings(
            unexpected_files_triggers
        ),
        "unexpected_files_trigger_count": len(
            unexpected_files_triggers
        ),
        "unexpected_files_triggers_truncated": _values_truncated(
            unexpected_files_triggers
        ),
        "files_write_dependency_errors": _bounded_strings(
            _render_files_write_dependency_errors(
                files_write_dependency_errors
            )
        ),
        "files_write_dependency_error_count": len(
            files_write_dependency_errors
        ),
        "files_write_dependency_errors_truncated": _values_truncated(
            _render_files_write_dependency_errors(
                files_write_dependency_errors
            )
        ),
        "table_exists": ASSET_IDENTITY_TABLE.casefold() in objects
        and str(objects[ASSET_IDENTITY_TABLE.casefold()][0]) == "table",
        "retirement_table_exists": ASSET_IDENTITY_RETIREMENT_TABLE.casefold()
        in objects
        and str(objects[ASSET_IDENTITY_RETIREMENT_TABLE.casefold()][0]) == "table",
        "schema_ready": schema_ready,
        "lookup_ready": lookup_ready,
        "migration_required": not schema_ready,
        "missing_objects": _bounded_strings(missing_objects),
        "missing_object_count": len(missing_objects),
        "missing_objects_truncated": _values_truncated(missing_objects),
        "incompatible_reasons": _bounded_strings(incompatible_reasons),
        "incompatible_reason_count": len(incompatible_reasons),
        "incompatible_reasons_truncated": _values_truncated(
            incompatible_reasons
        ),
        "case_conflicting_objects": _bounded_strings(
            case_conflicting_objects
        ),
        "case_conflicting_object_count": len(case_conflicting_objects),
        "case_conflicting_objects_truncated": _values_truncated(
            case_conflicting_objects
        ),
        "runtime_namespace_conflicts": _bounded_strings(
            runtime_namespace_conflicts
        ),
        "runtime_namespace_conflict_count": len(
            runtime_namespace_conflicts
        ),
        "runtime_namespace_conflicts_truncated": _values_truncated(
            runtime_namespace_conflicts
        ),
        "attached_schema_alias_conflicts": [],
        "attached_schema_alias_conflict_count": 0,
        "attached_schema_alias_conflicts_truncated": False,
        "inspection_errors": inspection_errors,
        "files_unique_index_names": _bounded_strings(
            files_unique_index_names
        ),
        "files_unique_index_count": len(files_unique_index_names),
        "files_unique_index_names_truncated": _values_truncated(
            files_unique_index_names
        ),
        "active_column_names": _bounded_strings(
            table_column_names[ASSET_IDENTITY_TABLE]
        ),
        "active_column_count": len(
            table_column_names[ASSET_IDENTITY_TABLE]
        ),
        "active_column_names_truncated": _values_truncated(
            table_column_names[ASSET_IDENTITY_TABLE]
        ),
        "retirement_column_names": _bounded_strings(
            table_column_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "retirement_column_count": len(
            table_column_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "retirement_column_names_truncated": _values_truncated(
            table_column_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "active_index_names": _bounded_strings(
            table_index_names[ASSET_IDENTITY_TABLE]
        ),
        "active_index_count": len(
            table_index_names[ASSET_IDENTITY_TABLE]
        ),
        "active_index_names_truncated": _values_truncated(
            table_index_names[ASSET_IDENTITY_TABLE]
        ),
        "retirement_index_names": _bounded_strings(
            table_index_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "retirement_index_count": len(
            table_index_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "retirement_index_names_truncated": _values_truncated(
            table_index_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "unexpected_identity_triggers": _bounded_strings(
            unexpected_target_triggers
        ),
        "unexpected_identity_trigger_count": len(
            unexpected_target_triggers
        ),
        "unexpected_identity_triggers_truncated": _values_truncated(
            unexpected_target_triggers
        ),
        "exact_active_table_ready": active_table_ready,
        "exact_retirement_table_ready": retirement_table_ready,
        "unique_asset_id_ready": index_contract.get(
            ASSET_IDENTITY_TABLE, False
        ),
        "retired_asset_id_reservation_ready": index_contract.get(
            ASSET_IDENTITY_RETIREMENT_TABLE, False
        ),
        "retired_file_id_reservation_ready": bool(
            index_contract.get(ASSET_IDENTITY_RETIREMENT_TABLE, False)
            and trigger_contract.get(
                FILES_ASSET_IDENTITY_RESERVATION_TRIGGER,
                False,
            )
            and trigger_contract.get(
                FILES_ASSET_IDENTITY_UPDATE_TRIGGER,
                False,
            )
        ),
        "foreign_key_ready": foreign_key_contract.get(
            ASSET_IDENTITY_TABLE, False
        ),
        "canonical_uuid_check_ready": active_table_ready,
        "provenance_constraints_ready": active_table_ready,
        "immutability_triggers_ready": all(
            trigger_contract.get(name, False)
            for name in (
                ASSET_IDENTITY_UPDATE_TRIGGER,
                ASSET_IDENTITY_DELETE_TRIGGER,
                ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER,
                ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER,
            )
        ),
        "referential_integrity_triggers_ready": all(
            trigger_contract.get(name, False)
            for name in (
                ASSET_IDENTITY_INSERT_TRIGGER,
                FILES_ASSET_IDENTITY_DELETE_TRIGGER,
                FILES_ASSET_IDENTITY_INSERT_TRIGGER,
                FILES_ASSET_IDENTITY_RESERVATION_TRIGGER,
                FILES_ASSET_IDENTITY_UPDATE_TRIGGER,
            )
        ),
        "controlled_insert_authorization_ready": trigger_contract.get(
            ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
            False,
        ),
        "retirement_lifecycle_ready": bool(
            retirement_table_ready
            and index_contract.get(ASSET_IDENTITY_RETIREMENT_TABLE, False)
            and all(
                trigger_contract.get(name, False)
                for name in (
                    ASSET_IDENTITY_RETIREMENT_INSERT_TRIGGER,
                    ASSET_IDENTITY_RETIREMENT_APPLY_TRIGGER,
                    ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER,
                    ASSET_IDENTITY_RETIREMENT_DELETE_TRIGGER,
                    FILES_ASSET_IDENTITY_RESERVATION_TRIGGER,
                )
            )
        ),
        "_missing_objects_full": list(missing_objects),
        "_incompatible_reasons_full": list(incompatible_reasons),
        "_case_conflicting_objects_full": list(case_conflicting_objects),
        "_runtime_namespace_conflicts_full": list(
            runtime_namespace_conflicts
        ),
        "_files_unique_index_names_full": list(files_unique_index_names),
        "_files_index_key_facts_full": [
            dict(item) for item in files_index_key_facts
        ],
        "_files_index_write_collation_facts_full": [
            dict(item) for item in files_index_write_collation_facts
        ],
        "_files_index_write_program_errors_full": [
            dict(item) for item in files_index_write_program_errors
        ],
        "_files_unsupported_index_collations_full": list(
            files_unsupported_index_collations
        ),
        "_files_trigger_facts_full": [
            dict(item) for item in files_trigger_facts
        ],
        "_unexpected_files_triggers_full": list(
            unexpected_files_triggers
        ),
        "_files_write_program_facts_full": [
            dict(item) for item in files_write_program_facts
        ],
        "_files_write_dependency_errors_full": [
            dict(item) for item in files_write_dependency_errors
        ],
        "_active_column_names_full": list(
            table_column_names[ASSET_IDENTITY_TABLE]
        ),
        "_retirement_column_names_full": list(
            table_column_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "_active_index_names_full": list(
            table_index_names[ASSET_IDENTITY_TABLE]
        ),
        "_retirement_index_names_full": list(
            table_index_names[ASSET_IDENTITY_RETIREMENT_TABLE]
        ),
        "_unexpected_identity_triggers_full": list(
            unexpected_target_triggers
        ),
    }


def inspect_asset_identity_schema(
    db: ReadOnlySQLite, *, allow_checkpoint_v2: bool = False
) -> dict[str, Any]:
    with db.read_snapshot() as conn:
        db.check_snapshot_deadline(conn)
        result = inspect_asset_identity_schema_connection(conn)
        if allow_checkpoint_v2 and not result["schema_ready"]:
            db.check_snapshot_deadline(conn)
            result = inspect_asset_identity_schema_connection(conn, checkpoint_version=2)
        db.check_snapshot_deadline(conn)
        return result


def inspect_asset_identity_coverage_connection(
    conn: sqlite3.Connection,
    *,
    allow_checkpoint_v2: bool = False,
) -> dict[str, Any]:
    """Inspect schema and coverage using the caller's current snapshot."""

    schema_internal = _inspect_asset_identity_schema_connection(conn)
    checkpoint_validation_version = 1
    if allow_checkpoint_v2 and not schema_internal["schema_ready"]:
        candidate = _inspect_asset_identity_schema_connection(conn, checkpoint_version=2)
        if candidate["schema_ready"]:
            schema_internal = candidate
            checkpoint_validation_version = 2
    schema = _public_schema_facts(schema_internal)
    schema["checkpoint_validation_version"] = checkpoint_validation_version
    coverage_unavailable_reasons: list[str] = []
    if schema_internal["inspection_errors"]:
        coverage_unavailable_reasons.append(
            "coverage_inspection_unavailable"
        )
    if schema_internal["_files_unsupported_index_collations_full"]:
        # Even COUNT(*) may cause SQLite to open a maintained custom-collation
        # index.  Do not touch parent data from a fresh connection after the
        # complete structural inspection has already proved it incompatible.
        coverage_unavailable_reasons.append(
            "files_index_collation_incompatible"
        )
    if coverage_unavailable_reasons:
        return {
            "schema": schema,
            "schema_ready": False,
            "coverage_ready": False,
            "counts_available": False,
            "counts_consistent": False,
            "invariant_errors": coverage_unavailable_reasons,
            "total_registered_records": None,
            "records_with_asset_id": None,
            "records_missing_asset_id": None,
            "identity_row_count": None,
            "retirement_row_count": None,
            "malformed_asset_id_count": None,
            "malformed_assignment_provenance_count": None,
            "malformed_retirement_provenance_count": None,
            "duplicate_asset_id_count": None,
            "duplicate_asset_id_row_count": None,
            "duplicate_file_id_count": None,
            "duplicate_file_id_row_count": None,
            "orphaned_identity_link_count": None,
            "active_retired_asset_id_conflict_count": None,
            "active_retired_file_id_conflict_count": None,
            "duplicate_retired_file_id_count": None,
        }
    files_table_exists = bool(schema["files_table_exists"])
    files_file_id_ready = bool(schema["files_file_id_ready"])
    table_exists = bool(schema["table_exists"])
    retirement_table_exists = bool(schema["retirement_table_exists"])
    active_columns = set(schema_internal["_active_column_names_full"])
    retirement_columns = set(
        schema_internal["_retirement_column_names_full"]
    )

    total_files = (
        _connection_scalar_count(conn, "SELECT COUNT(*) FROM main.files")
        if files_table_exists
        else 0
    )
    identity_rows = (
        _connection_scalar_count(
            conn,
            f"SELECT COUNT(*) FROM main.{ASSET_IDENTITY_TABLE}",
        )
        if table_exists
        else 0
    )
    retirement_rows = (
        _connection_scalar_count(
            conn,
            f"SELECT COUNT(*) FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE}",
        )
        if retirement_table_exists
        else 0
    )

    linked_files = 0
    malformed_ids = 0
    malformed_provenance = 0
    malformed_retirement_provenance = 0
    duplicate_ids = 0
    duplicate_id_rows = 0
    duplicate_file_ids = 0
    duplicate_file_rows = 0
    orphaned = 0
    active_retired_conflicts = 0
    active_retired_file_id_conflicts = 0
    duplicate_retired_file_ids = 0

    if table_exists:
        if "asset_id" in active_columns:
            malformed_ids = _connection_scalar_count(
                conn,
                f"""
                SELECT COUNT(*)
                FROM main.{ASSET_IDENTITY_TABLE} AS ai
                WHERE NOT ({_uuid_sql_check("ai.asset_id")})
                """,
            )
            duplicate_summary = conn.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(row_count), 0)
                FROM (
                    SELECT asset_id, COUNT(*) AS row_count
                    FROM main.{ASSET_IDENTITY_TABLE}
                    GROUP BY asset_id
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()
            if duplicate_summary:
                duplicate_ids = int(duplicate_summary[0] or 0)
                duplicate_id_rows = int(duplicate_summary[1] or 0)
        else:
            malformed_ids = identity_rows

        provenance_columns = {
            "assigned_at",
            "assignment_source",
            "schema_version",
        }
        if provenance_columns.issubset(active_columns):
            malformed_provenance = _connection_scalar_count(
                conn,
                f"""
                SELECT COUNT(*)
                FROM main.{ASSET_IDENTITY_TABLE} AS ai
                WHERE NOT ({_timestamp_sql_check("ai.assigned_at")})
                   OR NOT ({_source_sql_check("ai.assignment_source")})
                   OR typeof(ai.schema_version) <> 'integer'
                   OR ai.schema_version <> {ASSET_IDENTITY_SCHEMA_VERSION}
                """,
            )
        else:
            malformed_provenance = identity_rows

        if "file_id" in active_columns:
            duplicate_file_summary = conn.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(row_count), 0)
                FROM (
                    SELECT file_id, COUNT(*) AS row_count
                    FROM main.{ASSET_IDENTITY_TABLE}
                    GROUP BY file_id
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()
            if duplicate_file_summary:
                duplicate_file_ids = int(duplicate_file_summary[0] or 0)
                duplicate_file_rows = int(duplicate_file_summary[1] or 0)

            if files_file_id_ready:
                linked_files = _connection_scalar_count(
                    conn,
                    f"""
                    SELECT COUNT(DISTINCT identity.file_id)
                    FROM main.{ASSET_IDENTITY_TABLE} AS identity
                    JOIN main.files AS file
                      ON file.file_id = identity.file_id
                    """,
                )
                orphaned = _connection_scalar_count(
                    conn,
                    f"""
                    SELECT COUNT(*)
                    FROM main.{ASSET_IDENTITY_TABLE} AS identity
                    LEFT JOIN main.files AS file
                      ON file.file_id = identity.file_id
                    WHERE file.file_id IS NULL
                    """,
                )
            elif identity_rows:
                orphaned = identity_rows
        elif identity_rows:
            orphaned = identity_rows

    retirement_provenance_columns = {
        "retired_file_id",
        "asset_id",
        "original_assigned_at",
        "original_assignment_source",
        "original_schema_version",
        "original_path",
        "retired_at",
        "retirement_source",
        "retirement_action",
        "retirement_reason",
    }
    if retirement_table_exists:
        if retirement_provenance_columns.issubset(retirement_columns):
            malformed_retirement_provenance = _connection_scalar_count(
                conn,
                f"""
                SELECT COUNT(*)
                FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE} AS retirement
                WHERE typeof(retirement.retired_file_id) <> 'integer'
                   OR retirement.retired_file_id <= 0
                   OR NOT ({_uuid_sql_check("retirement.asset_id")})
                   OR NOT ({_timestamp_sql_check("retirement.original_assigned_at")})
                   OR NOT ({_source_sql_check("retirement.original_assignment_source")})
                   OR typeof(retirement.original_schema_version) <> 'integer'
                   OR retirement.original_schema_version <> {ASSET_IDENTITY_SCHEMA_VERSION}
                   OR NOT ({_timestamp_sql_check("retirement.retired_at")})
                   OR NOT ({_source_sql_check("retirement.retirement_source")})
                   OR typeof(retirement.retirement_action) <> 'text'
                   OR retirement.retirement_action NOT IN ({_RETIREMENT_ACTION_SQL})
                   OR NOT ({_reason_sql_check("retirement.retirement_reason")})
                   OR (
                       retirement.retirement_action = 'orphan_repair'
                       AND retirement.original_path IS NOT NULL
                   )
                   OR (
                       retirement.retirement_action <> 'orphan_repair'
                       AND typeof(retirement.original_path) <> 'text'
                   )
                """,
            )
            duplicate_retired_file_ids = _connection_scalar_count(
                conn,
                f"""
                SELECT COUNT(*)
                FROM (
                    SELECT retired_file_id
                    FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE}
                    GROUP BY retired_file_id
                    HAVING COUNT(*) > 1
                )
                """,
            )
        else:
            malformed_retirement_provenance = retirement_rows

    if (
        table_exists
        and retirement_table_exists
        and "asset_id" in active_columns
        and "asset_id" in retirement_columns
    ):
        active_retired_conflicts = _connection_scalar_count(
            conn,
            f"""
            SELECT COUNT(*)
            FROM main.{ASSET_IDENTITY_TABLE} AS identity
            JOIN main.{ASSET_IDENTITY_RETIREMENT_TABLE} AS retirement
              ON retirement.asset_id = identity.asset_id
            """,
        )
    if (
        retirement_table_exists
        and "retired_file_id" in retirement_columns
    ):
        file_conflict_sql_parts: list[str] = []
        if files_file_id_ready:
            file_conflict_sql_parts.append(
                """
                EXISTS (
                    SELECT 1
                    FROM main.files AS file
                    WHERE file.file_id = retirement.retired_file_id
                )
                """
            )
        if table_exists and "file_id" in active_columns:
            file_conflict_sql_parts.append(
                f"""
                EXISTS (
                    SELECT 1
                    FROM main.{ASSET_IDENTITY_TABLE} AS identity
                    WHERE identity.file_id = retirement.retired_file_id
                )
                """
            )
        if file_conflict_sql_parts:
            active_retired_file_id_conflicts = _connection_scalar_count(
                conn,
                f"""
                SELECT COUNT(*)
                FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE} AS retirement
                WHERE {" OR ".join(file_conflict_sql_parts)}
                """,
            )

    missing = total_files - linked_files if files_file_id_ready else total_files
    invariant_errors: list[str] = []
    if linked_files > total_files:
        invariant_errors.append("linked_file_count_exceeds_total_files")
    if linked_files > identity_rows:
        invariant_errors.append("linked_file_count_exceeds_identity_rows")
    if files_file_id_ready and table_exists and identity_rows != linked_files + orphaned:
        invariant_errors.append("active_mapping_counts_do_not_reconcile")
    counts_consistent = not invariant_errors
    coverage_ready = bool(
        schema["schema_ready"]
        and counts_consistent
        and total_files == linked_files == identity_rows
        and missing == 0
        and malformed_ids == 0
        and malformed_provenance == 0
        and malformed_retirement_provenance == 0
        and duplicate_ids == 0
        and duplicate_file_ids == 0
        and orphaned == 0
        and active_retired_conflicts == 0
        and active_retired_file_id_conflicts == 0
        and duplicate_retired_file_ids == 0
    )
    return {
        "schema": schema,
        "schema_ready": schema["schema_ready"],
        "coverage_ready": coverage_ready,
        "counts_available": True,
        "counts_consistent": counts_consistent,
        "invariant_errors": invariant_errors,
        "total_registered_records": total_files,
        "records_with_asset_id": linked_files,
        "records_missing_asset_id": missing,
        "identity_row_count": identity_rows,
        "retirement_row_count": retirement_rows,
        "malformed_asset_id_count": malformed_ids,
        "malformed_assignment_provenance_count": malformed_provenance,
        "malformed_retirement_provenance_count": (
            malformed_retirement_provenance
        ),
        "duplicate_asset_id_count": duplicate_ids,
        "duplicate_asset_id_row_count": duplicate_id_rows,
        "duplicate_file_id_count": duplicate_file_ids,
        "duplicate_file_id_row_count": duplicate_file_rows,
        "orphaned_identity_link_count": orphaned,
        "active_retired_asset_id_conflict_count": active_retired_conflicts,
        "active_retired_file_id_conflict_count": (
            active_retired_file_id_conflicts
        ),
        "duplicate_retired_file_id_count": duplicate_retired_file_ids,
    }


def inspect_asset_identity_coverage(db: ReadOnlySQLite) -> dict[str, Any]:
    """Inspect schema and coverage without allocating IDs or writing."""

    with db.read_snapshot() as conn:
        db.check_snapshot_deadline(conn)
        result = inspect_asset_identity_coverage_connection(conn)
        db.check_snapshot_deadline(conn)
        return result


def asset_identity_guarded_recovery_active(conn: sqlite3.Connection) -> bool:
    """Observe active recovery only after exact v2 schema validation."""
    return conn.execute(
        "SELECT 1 FROM main.guarded_operations WHERE lifecycle='active' OR terminal_at IS NULL LIMIT 1"
    ).fetchone() is not None


def plan_asset_identity_backfill(db: ReadOnlySQLite, *, allow_checkpoint_v2: bool = False) -> dict[str, Any]:
    """Return one snapshot-consistent read-only migration/backfill plan."""

    with db.read_snapshot() as conn:
        db.check_snapshot_deadline(conn)
        coverage = inspect_asset_identity_coverage_connection(conn, allow_checkpoint_v2=allow_checkpoint_v2)
        recovery_active = (
            coverage["schema"]["checkpoint_validation_version"] == 2
            and asset_identity_guarded_recovery_active(conn)
        )
        db.check_snapshot_deadline(conn)
        query_only = int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
        db.check_snapshot_deadline(conn)
    schema = coverage["schema"]
    backfill_required = bool(
        not schema["schema_ready"] or not coverage["coverage_ready"]
    )
    return {
        "plan_type": "asset_identity_backfill_plan",
        "schema_label": ASSET_IDENTITY_SCHEMA_LABEL,
        "expected_schema_version": ASSET_IDENTITY_SCHEMA_VERSION,
        "schema_status": schema["schema_status"],
        "schema_ready": schema["schema_ready"],
        "guarded_recovery_active": recovery_active,
        "coverage_ready": coverage["coverage_ready"],
        "write_ready": bool(
            schema["schema_ready"] and coverage["coverage_ready"]
        ),
        "migration_required": not schema["schema_ready"],
        "backfill_required": backfill_required,
        "counts_consistent": coverage["counts_consistent"],
        "counts_available": coverage["counts_available"],
        "invariant_errors": coverage["invariant_errors"],
        "total_registered_records": coverage["total_registered_records"],
        "records_with_asset_id": coverage["records_with_asset_id"],
        "records_missing_asset_id": coverage["records_missing_asset_id"],
        "identity_row_count": coverage["identity_row_count"],
        "retirement_row_count": coverage["retirement_row_count"],
        "malformed_asset_id_count": coverage["malformed_asset_id_count"],
        "malformed_assignment_provenance_count": coverage[
            "malformed_assignment_provenance_count"
        ],
        "malformed_retirement_provenance_count": coverage[
            "malformed_retirement_provenance_count"
        ],
        "duplicate_asset_id_count": coverage["duplicate_asset_id_count"],
        "duplicate_asset_id_row_count": coverage[
            "duplicate_asset_id_row_count"
        ],
        "duplicate_file_id_count": coverage["duplicate_file_id_count"],
        "duplicate_file_id_row_count": coverage["duplicate_file_id_row_count"],
        "orphaned_identity_link_count": coverage[
            "orphaned_identity_link_count"
        ],
        "active_retired_asset_id_conflict_count": coverage[
            "active_retired_asset_id_conflict_count"
        ],
        "active_retired_file_id_conflict_count": coverage[
            "active_retired_file_id_conflict_count"
        ],
        "duplicate_retired_file_id_count": coverage[
            "duplicate_retired_file_id_count"
        ],
        "schema": schema,
        "query_only": query_only,
        "read_only": True,
        "database_written": False,
        "asset_ids_allocated": 0,
        "apply_available": False,
        "next_action": (
            "A separate authorized backup, schema migration, and resumable backfill is required."
            if backfill_required
            else "No identity migration or backfill is currently required."
        ),
    }


def read_asset_identities(
    db: ReadOnlySQLite,
    file_ids: Sequence[int],
    *,
    lookup_only: bool = False,
    allow_checkpoint_v2: bool = False,
) -> dict[int, str]:
    """Read mappings using either display lookup or strict identity validation.

    Strict readers can opt into the maintained v2 foundation without changing
    the readiness contract for existing callers or the registration writer.
    """
    schema = inspect_asset_identity_schema(db, allow_checkpoint_v2=allow_checkpoint_v2 and not lookup_only)
    readiness_key = "lookup_ready" if lookup_only else "schema_ready"
    if not schema[readiness_key]:
        return {}
    identities: dict[int, str] = {}
    unique_ids = sorted({_validate_file_id(file_id) for file_id in file_ids})
    for start in range(0, len(unique_ids), ASSET_IDENTITY_LOOKUP_BATCH_SIZE):
        batch = unique_ids[start : start + ASSET_IDENTITY_LOOKUP_BATCH_SIZE]
        if not batch:
            continue
        placeholders = ",".join("?" for _ in batch)
        for row in db.fetch_all(
            f"""
            SELECT file_id, asset_id
            FROM main.{ASSET_IDENTITY_TABLE}
            WHERE file_id IN ({placeholders})
            ORDER BY file_id
            """,
            batch,
        ):
            identities[int(row["file_id"])] = str(row["asset_id"])
    return identities


def insert_asset_identity(
    conn: sqlite3.Connection,
    file_id: int,
    *,
    asset_id_factory: Callable[[], str] = new_asset_id,
    assignment_source: str = "controlled_registration",
) -> str:
    """Assign one immutable file-record UUID to exactly one ``file_id``."""

    _require_identity_mutation_context(conn)
    require_asset_identity_schema(conn)
    return _insert_asset_identity_prevalidated(
        conn,
        file_id,
        asset_id_factory=asset_id_factory,
        assignment_source=assignment_source,
    )


def _insert_asset_identity_prevalidated(
    conn: sqlite3.Connection,
    file_id: int,
    *,
    asset_id_factory: Callable[[], str] = new_asset_id,
    assignment_source: str = "controlled_registration",
) -> str:
    """Insert after the caller has already proved the exact schema contract."""

    _require_identity_mutation_context(conn)
    normalized_file_id = _validate_file_id(file_id)
    asset_id = validate_asset_id(asset_id_factory())
    normalized_source = validate_assignment_source(assignment_source)
    assigned_at = _utc_timestamp()
    if (
        conn.execute(
            "SELECT 1 FROM main.files WHERE file_id = ?",
            (normalized_file_id,),
        ).fetchone()
        is None
    ):
        raise ValueError("asset identity requires an existing file parent")
    _execute_authorized_asset_identity_insert(
        conn,
        f"""
        INSERT INTO main.{ASSET_IDENTITY_TABLE}
            (file_id, asset_id, assigned_at, assignment_source, schema_version)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            normalized_file_id,
            asset_id,
            assigned_at,
            normalized_source,
            ASSET_IDENTITY_SCHEMA_VERSION,
        ),
        (
            normalized_file_id,
            asset_id,
            assigned_at,
            normalized_source,
            ASSET_IDENTITY_SCHEMA_VERSION,
        ),
    )
    return asset_id


@contextmanager
def _temporarily_enable_trusted_schema(
    conn: sqlite3.Connection,
) -> Any:
    """Enable trusted schema only while a canonical trigger needs a Python UDF."""

    row = conn.execute("PRAGMA trusted_schema").fetchone()
    if row is None or int(row[0]) not in (0, 1):
        raise RuntimeError("asset identity mutation could not read trusted_schema")
    original_value = int(row[0])
    changed = original_value == 0
    if changed:
        conn.execute("PRAGMA trusted_schema=ON")
        verified = conn.execute("PRAGMA trusted_schema").fetchone()
        if verified is None or int(verified[0]) != 1:
            raise RuntimeError(
                "asset identity mutation requires trusted_schema=ON "
                "while its controlled trigger executes"
            )
    try:
        yield
    finally:
        if changed:
            conn.execute("PRAGMA trusted_schema=OFF")
            restored = conn.execute("PRAGMA trusted_schema").fetchone()
            if restored is None or int(restored[0]) != original_value:
                raise RuntimeError(
                    "asset identity mutation could not restore trusted_schema"
                )


def _execute_authorized_asset_identity_insert(
    conn: sqlite3.Connection,
    sql: str,
    parameters: Sequence[Any],
    expected_mapping: tuple[int, str, str, str, int],
) -> sqlite3.Cursor:
    """Authorize one exact identity insert statement on this connection.

    The persistent schema trigger is the enforcement boundary.  This helper
    provides it a one-use, exact-value capability only for the row it has
    already validated and bound.  It intentionally supports one row at a
    time: callers performing a future backfill can invoke it once per mapping
    inside their one caller-owned transaction without receiving batch-wide
    authorization.
    """

    authorization = {"active": True, "consumed": False}

    def authorize_once(
        file_id: Any,
        asset_id: Any,
        assigned_at: Any,
        assignment_source: Any,
        schema_version: Any,
    ) -> int:
        if not authorization["active"] or authorization["consumed"]:
            return 0
        authorization["consumed"] = True
        actual_mapping = (
            file_id,
            asset_id,
            assigned_at,
            assignment_source,
            schema_version,
        )
        if (
            type(file_id) is not int
            or type(asset_id) is not str
            or type(assigned_at) is not str
            or type(assignment_source) is not str
            or type(schema_version) is not int
        ):
            return 0
        return int(actual_mapping == expected_mapping)

    conn.create_function(
        _ASSET_IDENTITY_INSERT_AUTHORIZATION_FUNCTION,
        5,
        authorize_once,
    )
    try:
        with _temporarily_enable_trusted_schema(conn):
            return conn.execute(sql, parameters)
    finally:
        # Invalidate before replacement so a cleanup failure cannot retain a
        # usable grant on this connection.
        authorization["active"] = False
        try:
            _install_asset_identity_insert_denial(conn)
        except Exception:
            # The retained closure has already become an always-deny function.
            pass


def _install_asset_identity_insert_denial(conn: sqlite3.Connection) -> None:
    """Install the normal connection-local denial for identity inserts."""

    conn.create_function(
        _ASSET_IDENTITY_INSERT_AUTHORIZATION_FUNCTION,
        5,
        lambda _file_id, _asset_id, _assigned_at, _source, _version: 0,
    )


def _execute_authorized_retirement_insert(
    conn: sqlite3.Connection,
    sql: str,
    parameters: Sequence[Any],
) -> sqlite3.Cursor:
    """Authorize exactly one helper-owned retirement statement on this connection."""

    authorization = {"active": True, "consumed": False}

    def authorize_once() -> int:
        if not authorization["active"] or authorization["consumed"]:
            return 0
        authorization["consumed"] = True
        return 1

    conn.create_function(
        _RETIREMENT_AUTHORIZATION_FUNCTION,
        0,
        authorize_once,
    )
    try:
        return conn.execute(sql, parameters)
    finally:
        # Invalidate the closure before attempting to replace it.  Even if
        # driver cleanup itself fails, the connection retains no usable grant.
        authorization["active"] = False
        try:
            _install_retirement_denial(conn)
        except Exception:
            # The previously installed closure is already inactive and can
            # only return zero.  Replacing it with the normal deny function is
            # defense in depth, not part of transaction success.
            pass


def _install_retirement_denial(conn: sqlite3.Connection) -> None:
    """Install a connection-local function that carries no authorization."""

    conn.create_function(
        _RETIREMENT_AUTHORIZATION_FUNCTION,
        0,
        lambda: 0,
    )


def retire_asset_identity(
    conn: sqlite3.Connection,
    file_id: int,
    *,
    expected_asset_id: str,
    retirement_action: str,
    retirement_source: str,
    retirement_reason: str,
) -> int:
    """Append one audited retirement event without committing the transaction."""

    _require_identity_mutation_context(conn)
    require_asset_identity_schema(conn)
    normalized_file_id = _validate_file_id(file_id)
    normalized_asset_id = validate_asset_id(expected_asset_id)
    if retirement_action not in ASSET_IDENTITY_RETIREMENT_ACTIONS:
        raise ValueError(
            "retirement_action must be one of "
            + ", ".join(ASSET_IDENTITY_RETIREMENT_ACTIONS)
        )
    normalized_source = validate_assignment_source(
        retirement_source,
        field_name="retirement_source",
    )
    normalized_reason = validate_retirement_reason(retirement_reason)
    active = conn.execute(
        f"""
        SELECT asset_id, assigned_at, assignment_source, schema_version
        FROM main.{ASSET_IDENTITY_TABLE}
        WHERE file_id = ?
        """,
        (normalized_file_id,),
    ).fetchone()
    if active is None:
        raise ValueError("no active asset identity exists for file_id")
    if str(active[0]) != normalized_asset_id:
        raise ValueError("expected_asset_id does not match the active mapping")

    parent = conn.execute(
        "SELECT path FROM main.files WHERE file_id = ?",
        (normalized_file_id,),
    ).fetchone()
    parent_exists = parent is not None
    if retirement_action == "orphan_repair" and parent_exists:
        raise ValueError("orphan_repair requires a missing file parent")
    if retirement_action != "orphan_repair" and not parent_exists:
        raise ValueError(
            f"{retirement_action} requires an existing file parent"
        )
    original_path: str | None = None
    if parent is not None:
        if type(parent[0]) is not str:
            raise ValueError(
                "identity retirement requires TEXT parent path evidence"
            )
        original_path = parent[0]

    cursor = _execute_authorized_retirement_insert(
        conn,
        f"""
        INSERT INTO main.{ASSET_IDENTITY_RETIREMENT_TABLE}
            (
                retired_file_id,
                asset_id,
                original_assigned_at,
                original_assignment_source,
                original_schema_version,
                original_path,
                retired_at,
                retirement_source,
                retirement_action,
                retirement_reason
            )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            normalized_file_id,
            normalized_asset_id,
            str(active[1]),
            str(active[2]),
            int(active[3]),
            original_path,
            _utc_timestamp(),
            normalized_source,
            retirement_action,
            normalized_reason,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("asset identity retirement did not return an audit id")
    return int(cursor.lastrowid)


def require_asset_identity_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    readiness = inspect_asset_identity_schema_connection(conn)
    if not readiness["schema_ready"]:
        reasons = [
            *readiness["missing_objects"],
            *readiness["incompatible_reasons"],
        ]
        raise AssetIdentityMigrationRequiredError(
            "asset identity schema migration is required before registration: "
            + "; ".join(reasons or [f"status={readiness['schema_status']}"])
        )
    return readiness


def require_asset_identity_write_ready(
    conn: sqlite3.Connection,
    *,
    allow_checkpoint_v2: bool = False,
) -> dict[str, Any]:
    """Fail closed unless the active transaction has complete identity coverage."""

    _require_identity_mutation_context(conn)
    coverage = inspect_asset_identity_coverage_connection(conn, allow_checkpoint_v2=allow_checkpoint_v2)
    if not coverage["schema_ready"]:
        reasons = [
            *coverage["schema"]["missing_objects"],
            *coverage["schema"]["incompatible_reasons"],
        ]
        raise AssetIdentityMigrationRequiredError(
            "asset identity schema migration is required before registration: "
            + "; ".join(
                reasons or [f"status={coverage['schema']['schema_status']}"]
            )
        )
    if not coverage["coverage_ready"]:
        raise AssetIdentityMigrationRequiredError(
            "asset identity backfill and verification are required before registration: "
            f"missing={coverage['records_missing_asset_id']}, "
            f"malformed_ids={coverage['malformed_asset_id_count']}, "
            "malformed_provenance="
            f"{coverage['malformed_assignment_provenance_count']}, "
            "malformed_retirements="
            f"{coverage['malformed_retirement_provenance_count']}, "
            f"duplicate_ids={coverage['duplicate_asset_id_count']}, "
            f"duplicate_file_ids={coverage['duplicate_file_id_count']}, "
            "duplicate_retired_file_ids="
            f"{coverage['duplicate_retired_file_id_count']}, "
            f"orphaned={coverage['orphaned_identity_link_count']}, "
            "active_retired_conflicts="
            f"{coverage['active_retired_asset_id_conflict_count']}, "
            "active_retired_file_id_conflicts="
            f"{coverage['active_retired_file_id_conflict_count']}"
        )
    return coverage


def _require_identity_mutation_context(conn: sqlite3.Connection) -> None:
    _require_no_reserved_attached_schema(conn)
    temp_trigger_conflicts = _temporary_main_files_trigger_conflicts(conn)
    if temp_trigger_conflicts:
        raise AssetIdentityCallerLocalTriggerError(
            "asset identity mutation requires main.files writes to be free "
            "of caller-local TEMP triggers; "
            f"conflict_count={len(temp_trigger_conflicts)}"
        )
    if not conn.in_transaction:
        raise RuntimeError(
            "asset identity mutation requires a caller-owned active transaction"
        )
    if int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
        raise RuntimeError(
            "asset identity mutation requires PRAGMA foreign_keys=ON"
        )
    _install_asset_identity_insert_denial(conn)
    _install_retirement_denial(conn)
    temp_identity_trigger_conflicts = (
        _temporary_identity_owned_trigger_conflicts(conn)
    )
    if temp_identity_trigger_conflicts:
        raise AssetIdentityCallerLocalTriggerError(
            "asset identity mutation requires identity-owned writes to be "
            "free of caller-local TEMP triggers; "
            f"conflict_count={len(temp_identity_trigger_conflicts)}"
        )


def _validate_file_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("file_id must be a positive integer")
    return value


def _utc_timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _connection_scalar_count(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return int(row[0] or 0) if row else 0


def _table_xinfo(
    conn: sqlite3.Connection,
    table_name: str,
) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        """
        SELECT name, type, "notnull", dflt_value, pk, hidden
        FROM pragma.pragma_table_xinfo(?, 'main')
        ORDER BY cid
        """,
        (table_name,),
    ).fetchall()
    return [
        (
            str(row[0]),
            str(row[1] or ""),
            int(row[2] or 0),
            None if row[3] is None else str(row[3]),
            int(row[4] or 0),
            int(row[5] or 0),
        )
        for row in rows
    ]


def _foreign_key_rows(
    conn: sqlite3.Connection,
    table_name: str,
) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        """
        SELECT id, seq, "table", "from", "to",
               on_update, on_delete, match
        FROM pragma.pragma_foreign_key_list(?, 'main')
        ORDER BY id, seq
        """,
        (table_name,),
    ).fetchall()
    return [
        (
            int(row[0]),
            int(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
            str(row[5]).upper(),
            str(row[6]).upper(),
            str(row[7]).upper(),
        )
        for row in rows
    ]


def _index_names(
    conn: sqlite3.Connection,
    table_name: str,
    *,
    unique_only: bool = False,
) -> list[str]:
    rows = conn.execute(
        """
        SELECT name, "unique"
        FROM pragma.pragma_index_list(?, 'main')
        ORDER BY seq
        """,
        (table_name,),
    ).fetchall()
    return [
        str(row[0])
        for row in rows
        if not unique_only or int(row[1] or 0) == 1
    ]


def _unique_index_contract_ready(
    conn: sqlite3.Connection,
    table_name: str,
    *,
    expected_columns: Sequence[tuple[int, str, str]],
) -> bool:
    index_rows = conn.execute(
        """
        SELECT seq, name, "unique", origin, partial
        FROM pragma.pragma_index_list(?, 'main')
        ORDER BY seq
        """,
        (table_name,),
    ).fetchall()
    actual_contracts: list[tuple[int, str, str]] = []
    for index_row in index_rows:
        if (
            int(index_row[2] or 0) != 1
            or str(index_row[3]) != "u"
            or int(index_row[4] or 0) != 0
        ):
            return False
        index_name = str(index_row[1])
        xinfo_rows = conn.execute(
            """
            SELECT seqno, cid, name, "desc", coll, "key"
            FROM pragma.pragma_index_xinfo(?, 'main')
            ORDER BY seqno
            """,
            (index_name,),
        ).fetchall()
        key_rows = [
            (
                int(row[1]),
                None if row[2] is None else str(row[2]),
                int(row[3] or 0),
                None if row[4] is None else str(row[4]).upper(),
            )
            for row in xinfo_rows
            if int(row[5] or 0) == 1
        ]
        if (
            len(key_rows) != 1
            or key_rows[0][1] is None
            or key_rows[0][2] != 0
            or key_rows[0][3] is None
        ):
            return False
        actual_contracts.append(
            (
                key_rows[0][0],
                str(key_rows[0][1]),
                str(key_rows[0][3]),
            )
        )
    return sorted(actual_contracts) == sorted(expected_columns)


def _files_unique_conflict_contract_ready(conn: sqlite3.Connection) -> bool:
    index_rows = conn.execute(
        """
        SELECT name, "unique", origin, partial
        FROM pragma.pragma_index_list('files', 'main')
        WHERE "unique" = 1
        ORDER BY seq
        """
    ).fetchall()
    if not index_rows:
        return False
    path_contract_count = 0
    for index_row in index_rows:
        if str(index_row[2]) == "pk":
            # Parent rowid-alias readiness is evaluated separately.  A
            # WITHOUT ROWID/composite PK index is not a path conflict key.
            continue
        if int(index_row[3] or 0) != 0:
            return False
        index_name = str(index_row[0])
        xinfo_rows = conn.execute(
            """
            SELECT seqno, cid, name, "desc", coll, "key"
            FROM pragma.pragma_index_xinfo(?, 'main')
            ORDER BY seqno
            """,
            (index_name,),
        ).fetchall()
        key_rows = [
            (
                int(row[0]),
                None if row[2] is None else str(row[2]),
                int(row[3] or 0),
                None if row[4] is None else str(row[4]).upper(),
            )
            for row in xinfo_rows
            if int(row[5] or 0) == 1
        ]
        if key_rows != [(0, "path", 0, "BINARY")]:
            return False
        path_contract_count += 1
    return path_contract_count >= 1


def _main_files_trigger_facts(
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """Return every persistent main-schema trigger targeting files."""

    expected_files_triggers = {
        _sqlite_name_key(name): (name, sql)
        for name, (target, sql) in _EXPECTED_TRIGGER_SQL.items()
        if target == "files"
    }
    rows = conn.execute(
        """
        SELECT name, tbl_name, sql
        FROM main.sqlite_schema
        WHERE type = 'trigger'
          AND tbl_name = 'files' COLLATE NOCASE
        ORDER BY name COLLATE BINARY
        """
    ).fetchall()
    facts: list[dict[str, Any]] = []
    for row in rows:
        name = str(row[0])
        target_table = str(row[1])
        sql = None if row[2] is None else str(row[2])
        expected = expected_files_triggers.get(_sqlite_name_key(name))
        facts.append(
            {
                "name": name,
                "target_table": target_table,
                "sql": sql,
                "owned_name": expected is not None,
                "canonical_owned_definition": bool(
                    expected is not None
                    and name == expected[0]
                    and target_table == "files"
                    and _canonical_owned_sql(sql)
                    == _canonical_owned_sql(expected[1])
                ),
                "activated_by": [],
            }
        )
    return facts


def _files_write_dependency_facts(
    conn: sqlite3.Connection,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compile supported main.files mutations on an isolated query-only clone."""

    _check_connection_deadline(conn)
    try:
        probe = _fresh_main_write_program_probe_connection(conn)
    except sqlite3.DatabaseError as exc:
        if not _is_schema_definition_compile_error(exc):
            raise
        return [], [
            _files_write_dependency_error_fact(
                operation="inspection",
                dependency_type=_classify_files_write_compile_error(exc),
                dependency_name=None,
                exc=exc,
            )
        ]

    program_facts: list[dict[str, Any]] = []
    dependency_errors: list[dict[str, Any]] = []
    try:
        for operation, statement in _files_write_compile_units(conn):
            _check_connection_deadline(conn)
            registered_collations: list[str] = []
            registered_functions: list[str] = []
            seen_collations: set[str] = set()
            seen_functions: set[str] = set()
            compiled_rows: list[tuple[Any, ...]] = []
            compile_succeeded = False
            primary_compile_error: BaseException | None = None
            try:
                while True:
                    _check_connection_deadline(conn)
                    try:
                        compiled_rows = [
                            tuple(row)
                            for row in probe.execute(statement).fetchall()
                        ]
                        _check_connection_deadline(conn)
                        compile_succeeded = True
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_schema_definition_compile_error(exc):
                            raise
                        parsed_collation, collation = (
                            _missing_collation_name(exc)
                        )
                        if (
                            parsed_collation
                            or getattr(exc, "sqlite_errorcode", None)
                            == sqlite3.SQLITE_ERROR_MISSING_COLLSEQ
                        ):
                            parsed = parsed_collation
                            if not parsed:
                                dependency_errors.append(
                                    _files_write_dependency_error_fact(
                                        operation=operation,
                                        dependency_type=(
                                            "unavailable_collation"
                                        ),
                                        dependency_name=None,
                                        exc=exc,
                                    )
                                )
                                break
                            collation_key = _sqlite_name_key(collation)
                            if collation_key in seen_collations:
                                dependency_errors.append(
                                    _files_write_dependency_error_fact(
                                        operation=operation,
                                        dependency_type=(
                                            "other_compile_failure"
                                        ),
                                        dependency_name=collation,
                                        exc=exc,
                                    )
                                )
                                break
                            seen_collations.add(collation_key)
                            registered_collations.append(collation)
                            dependency_errors.append(
                                _files_write_dependency_error_fact(
                                    operation=operation,
                                    dependency_type=(
                                        "unavailable_collation"
                                    ),
                                    dependency_name=collation,
                                    exc=exc,
                                )
                            )
                            probe.create_collation(
                                collation,
                                _probe_collation_compare,
                            )
                            continue

                        parsed, function_name = _missing_function_name(exc)
                        if parsed:
                            function_key = _sqlite_name_key(function_name)
                            if function_key in seen_functions:
                                dependency_errors.append(
                                    _files_write_dependency_error_fact(
                                        operation=operation,
                                        dependency_type=(
                                            "other_compile_failure"
                                        ),
                                        dependency_name=function_name,
                                        exc=exc,
                                    )
                                )
                                break
                            seen_functions.add(function_key)
                            registered_functions.append(function_name)
                            dependency_errors.append(
                                _files_write_dependency_error_fact(
                                    operation=operation,
                                    dependency_type=(
                                        "unavailable_function"
                                    ),
                                    dependency_name=function_name,
                                    exc=exc,
                                )
                            )
                            probe.create_function(
                                function_name,
                                -1,
                                _probe_index_function,
                                deterministic=True,
                            )
                            continue

                        dependency_errors.append(
                            _files_write_dependency_error_fact(
                                operation=operation,
                                dependency_type=(
                                    _classify_files_write_compile_error(exc)
                                ),
                                dependency_name=None,
                                exc=exc,
                            )
                        )
                        break
            except BaseException as exc:
                primary_compile_error = exc
                raise
            finally:
                cleanup_errors: list[BaseException] = []
                for collation in registered_collations:
                    try:
                        probe.create_collation(collation, None)
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                for function_name in registered_functions:
                    try:
                        probe.create_function(function_name, -1, None)
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                if primary_compile_error is None and cleanup_errors:
                    raise cleanup_errors[0]

            program_facts.append(
                {
                    "operation": operation,
                    "statement": statement,
                    "compile_succeeded": compile_succeeded,
                    "activated_triggers": _compiled_trigger_names(
                        compiled_rows
                    ),
                }
            )
    except BaseException:
        try:
            probe.close()
        except BaseException:
            pass
        raise
    else:
        probe.close()

    operation_order = {
        "inspection": 0,
        "insert": 1,
        "update": 2,
        "delete": 3,
    }
    dependency_errors.sort(
        key=lambda item: (
            operation_order.get(str(item["operation"]), 99),
            str(item["dependency_type"]),
            _sqlite_name_key(str(item["dependency_name"] or "")),
            str(item["dependency_name"] or ""),
            int(item["sqlite_errorcode"] or 0),
            str(item["error"]),
        )
    )
    return program_facts, dependency_errors


def _files_write_compile_units(
    conn: sqlite3.Connection,
) -> list[tuple[str, str]]:
    columns = _table_xinfo(conn, "files")
    writable_columns = [
        str(row[0]) for row in columns if int(row[5]) == 0
    ]
    columns_by_name = {
        _sqlite_name_key(str(row[0])): str(row[0])
        for row in columns
    }
    controlled_insert_columns = [
        columns_by_name[_sqlite_name_key(name)]
        for name in ("file_id", *FILES_REGISTRATION_INSERT_COLUMNS)
        if _sqlite_name_key(name) in columns_by_name
    ]
    if controlled_insert_columns:
        insert_names = ", ".join(
            _quote_sqlite_identifier(name)
            for name in controlled_insert_columns
        )
        insert_values = ", ".join(
            "NULL" for _ in controlled_insert_columns
        )
        insert_statement = (
            f"EXPLAIN INSERT INTO main.files ({insert_names}) "
            f"VALUES ({insert_values})"
        )
    else:
        insert_statement = "EXPLAIN INSERT INTO main.files DEFAULT VALUES"
    units = [
        (
            "insert",
            insert_statement,
        )
    ]
    if writable_columns:
        assignments = ", ".join(
            f"{_quote_sqlite_identifier(name)} = "
            f"{_quote_sqlite_identifier(name)}"
            for name in writable_columns
        )
        units.append(
            (
                "update",
                f"EXPLAIN UPDATE main.files SET {assignments}",
            )
        )
    units.append(
        (
            "delete",
            "EXPLAIN DELETE FROM main.files",
        )
    )
    return units


def _fresh_main_write_program_probe_connection(
    conn: sqlite3.Connection,
) -> sqlite3.Connection:
    """Build a data-free schema clone, then reopen it as a query-only probe."""

    _check_connection_deadline(conn)
    object_rows = conn.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM main.sqlite_schema
        WHERE (
                type IN ('table', 'view')
                AND name NOT LIKE 'sqlite_%'
              )
           OR (
                type = 'trigger'
                AND tbl_name = 'files' COLLATE NOCASE
              )
        ORDER BY
            CASE type
                WHEN 'table' THEN 0
                WHEN 'view' THEN 1
                WHEN 'trigger' THEN 2
                ELSE 3
            END,
            name COLLATE BINARY
        """
    ).fetchall()
    _check_connection_deadline(conn)
    files_rows = [
        row
        for row in object_rows
        if str(row[0]) == "table"
        and _sqlite_name_key(str(row[1])) == "files"
    ]
    if len(files_rows) != 1 or files_rows[0][3] is None:
        raise sqlite3.OperationalError(
            "malformed database schema: main.files has no usable table SQL"
        )

    builder: sqlite3.Connection | None = None
    probe: sqlite3.Connection | None = None
    try:
        builder = sqlite3.connect(":memory:")
        builder.execute("PRAGMA foreign_keys=ON")
        setup_collations: list[str] = []
        setup_functions: list[str] = []
        setup_seen_collations: set[str] = set()
        setup_seen_functions: set[str] = set()
        files_foreign_key_targets = {
            _sqlite_name_key(str(row[2]))
            for row in _foreign_key_rows(conn, "files")
        }
        exact_foreign_key_target_names: list[str] = []
        placeholder_rows = [
            row
            for row in object_rows
            if str(row[0]) in {"table", "view"}
            and _sqlite_name_key(str(row[1])) != "files"
        ]
        for row in placeholder_rows:
            _check_connection_deadline(conn)
            object_name = str(row[1])
            object_name_key = _sqlite_name_key(object_name)
            if object_name_key in files_foreign_key_targets:
                if str(row[0]) != "table" or row[3] is None:
                    # A files FK cannot use a view or missing parent as a
                    # valid target.  Leave it absent so the later write
                    # compile reports the real incompatibility.
                    continue
                _execute_probe_schema_ddl(
                    builder,
                    str(row[3]),
                    deadline_conn=conn,
                    registered_collations=setup_collations,
                    registered_functions=setup_functions,
                    seen_collations=setup_seen_collations,
                    seen_functions=setup_seen_functions,
                )
                exact_foreign_key_target_names.append(object_name)
                continue
            try:
                columns = _schema_object_column_names(conn, object_name)
            except sqlite3.DatabaseError as exc:
                if not _is_schema_definition_compile_error(exc):
                    raise
                # An unrelated malformed view must not taint main.files
                # readiness.  If a files trigger actually references it, the
                # later mutation compile still fails closed because no
                # placeholder exists.
                continue
            if not columns:
                columns = ["__library_manager_placeholder"]
            column_sql = ", ".join(
                f"{_quote_sqlite_identifier(name)} BLOB"
                for name in columns
            )
            builder.execute(
                f"CREATE TABLE {_quote_sqlite_identifier(object_name)} "
                f"({column_sql})"
            )

        for target_name in sorted(
            exact_foreign_key_target_names,
            key=lambda name: (_sqlite_name_key(name), name),
        ):
            _clone_probe_unique_indexes(
                conn,
                builder,
                target_name,
                registered_collations=setup_collations,
                registered_functions=setup_functions,
                seen_collations=setup_seen_collations,
                seen_functions=setup_seen_functions,
            )

        _execute_probe_schema_ddl(
            builder,
            str(files_rows[0][3]),
            deadline_conn=conn,
            registered_collations=setup_collations,
            registered_functions=setup_functions,
            seen_collations=setup_seen_collations,
            seen_functions=setup_seen_functions,
        )
        if "files" in files_foreign_key_targets:
            _clone_probe_unique_indexes(
                conn,
                builder,
                "files",
                registered_collations=setup_collations,
                registered_functions=setup_functions,
                seen_collations=setup_seen_collations,
                seen_functions=setup_seen_functions,
            )
        for row in object_rows:
            if str(row[0]) != "trigger":
                continue
            _check_connection_deadline(conn)
            if row[3] is None:
                raise sqlite3.OperationalError(
                    "malformed database schema: main.files trigger has no SQL"
                )
            _execute_probe_schema_ddl(
                builder,
                str(row[3]),
                deadline_conn=conn,
                registered_collations=setup_collations,
                registered_functions=setup_functions,
                seen_collations=setup_seen_collations,
                seen_functions=setup_seen_functions,
            )
        _check_connection_deadline(conn)
        serialized_schema = builder.serialize(name="main")
        builder.close()
        builder = None

        probe = sqlite3.connect(":memory:")
        sqlite3.Connection.deserialize(
            probe,
            serialized_schema,
            name="main",
        )
        probe.execute("PRAGMA foreign_keys=ON")
        probe.execute("PRAGMA query_only=ON")
        _check_connection_deadline(conn)
        return probe
    except BaseException:
        if builder is not None:
            try:
                builder.close()
            except BaseException:
                pass
        if probe is not None:
            try:
                probe.close()
            except BaseException:
                pass
        raise


def _schema_object_column_names(
    conn: sqlite3.Connection,
    object_name: str,
) -> list[str]:
    rows = conn.execute(
        """
        SELECT name
        FROM pragma.pragma_table_xinfo(?, 'main')
        ORDER BY cid
        """,
        (object_name,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _clone_probe_unique_indexes(
    source: sqlite3.Connection,
    builder: sqlite3.Connection,
    table_name: str,
    *,
    registered_collations: list[str],
    registered_functions: list[str],
    seen_collations: set[str],
    seen_functions: set[str],
) -> None:
    unique_index_names = _index_names(
        source,
        table_name,
        unique_only=True,
    )
    for index_name in sorted(
        unique_index_names,
        key=lambda name: (_sqlite_name_key(name), name),
    ):
        _check_connection_deadline(source)
        index_sql_row = source.execute(
            """
            SELECT sql
            FROM main.sqlite_schema
            WHERE type = 'index'
              AND name = ? COLLATE NOCASE
            ORDER BY name COLLATE BINARY
            LIMIT 1
            """,
            (index_name,),
        ).fetchone()
        if index_sql_row is None or index_sql_row[0] is None:
            # Inline UNIQUE/PRIMARY KEY autoindexes were created with the
            # exact table DDL.
            continue
        _execute_probe_schema_ddl(
            builder,
            str(index_sql_row[0]),
            deadline_conn=source,
            registered_collations=registered_collations,
            registered_functions=registered_functions,
            seen_collations=seen_collations,
            seen_functions=seen_functions,
        )


def _execute_probe_schema_ddl(
    builder: sqlite3.Connection,
    statement: str,
    *,
    deadline_conn: sqlite3.Connection,
    registered_collations: list[str],
    registered_functions: list[str],
    seen_collations: set[str],
    seen_functions: set[str],
) -> None:
    while True:
        _check_connection_deadline(deadline_conn)
        try:
            builder.execute(statement)
            return
        except sqlite3.OperationalError as exc:
            if not _is_schema_definition_compile_error(exc):
                raise
            parsed_collation, collation = _missing_collation_name(exc)
            if (
                parsed_collation
                or getattr(exc, "sqlite_errorcode", None)
                == sqlite3.SQLITE_ERROR_MISSING_COLLSEQ
            ):
                parsed = parsed_collation
                collation_key = _sqlite_name_key(collation)
                if not parsed or collation_key in seen_collations:
                    raise
                seen_collations.add(collation_key)
                registered_collations.append(collation)
                builder.create_collation(
                    collation,
                    _probe_collation_compare,
                )
                continue
            parsed, function_name = _missing_function_name(exc)
            function_key = _sqlite_name_key(function_name)
            if not parsed or function_key in seen_functions:
                raise
            seen_functions.add(function_key)
            registered_functions.append(function_name)
            builder.create_function(
                function_name,
                -1,
                _probe_index_function,
                deterministic=True,
            )


def _compiled_trigger_names(
    rows: Sequence[tuple[Any, ...]],
) -> list[str]:
    occurrences = _compiled_trigger_name_occurrences(rows)
    display_names: dict[str, str] = {}
    prefix = "-- TRIGGER "
    for row in rows:
        if len(row) <= 5 or type(row[5]) is not str:
            continue
        value = str(row[5])
        if not value.startswith(prefix):
            continue
        name = value[len(prefix) :]
        display_names.setdefault(_sqlite_name_key(name), name)
    return [
        display_names[name_key]
        for name_key in occurrences
    ]


def _compiled_trigger_name_occurrences(
    rows: Sequence[tuple[Any, ...]],
) -> dict[str, int]:
    prefix = "-- TRIGGER "
    counts: dict[str, int] = {}
    for row in rows:
        if len(row) <= 5 or type(row[5]) is not str:
            continue
        value = str(row[5])
        if not value.startswith(prefix):
            continue
        name = value[len(prefix) :]
        name_key = _sqlite_name_key(name)
        counts[name_key] = counts.get(name_key, 0) + 1
    return counts


def _classify_files_write_compile_error(
    exc: sqlite3.DatabaseError,
) -> str:
    message = str(exc).casefold()
    malformed_markers = (
        "malformed database schema",
        "malformed schema",
        "no such column:",
        "has no column named",
        "generated column loop",
    )
    if any(marker in message for marker in malformed_markers):
        return "malformed_definition"
    return "other_compile_failure"


def _is_schema_definition_compile_error(
    exc: sqlite3.DatabaseError,
) -> bool:
    error_code = getattr(exc, "sqlite_errorcode", None)
    return (
        type(error_code) is int
        and (error_code & 0xFF) == sqlite3.SQLITE_ERROR
    )


def _files_write_dependency_error_fact(
    *,
    operation: str,
    dependency_type: str,
    dependency_name: str | None,
    exc: sqlite3.DatabaseError,
) -> dict[str, Any]:
    return {
        "operation": operation,
        "dependency_type": dependency_type,
        "dependency_name": dependency_name,
        "sqlite_errorcode": getattr(exc, "sqlite_errorcode", None),
        "sqlite_errorname": getattr(exc, "sqlite_errorname", None),
        "error": str(exc),
    }


def _render_files_write_dependency_errors(
    values: Sequence[dict[str, Any]],
) -> list[str]:
    rendered: list[str] = []
    for value in values:
        dependency_name = value["dependency_name"]
        dependency = (
            ""
            if dependency_name is None
            else f" {dependency_name!r}"
        )
        rendered.append(
            f"{value['operation']} compile "
            f"{value['dependency_type']}{dependency}: "
            f"{value['sqlite_errorname'] or '<unknown>'}"
            f"({value['sqlite_errorcode']!r}): {value['error']!r}"
        )
    return rendered


def _files_index_collation_facts(
    conn: sqlite3.Connection,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return complete main.files index-key facts and unsupported collations."""

    index_rows = conn.execute(
        """
        SELECT seq, name, "unique", origin, partial
        FROM pragma.pragma_index_list('files', 'main')
        ORDER BY name COLLATE BINARY, seq
        """
    ).fetchall()
    facts: list[dict[str, Any]] = []
    for index_row in index_rows:
        index_name = str(index_row[1])
        key_rows = conn.execute(
            """
            SELECT seqno, cid, name, "desc", coll, "key"
            FROM pragma.pragma_index_xinfo(?, 'main')
            WHERE "key" = 1
            ORDER BY seqno
            """,
            (index_name,),
        ).fetchall()
        for key_row in key_rows:
            facts.append(
                {
                    "index_name": index_name,
                    "index_sequence": int(index_row[0]),
                    "unique": bool(int(index_row[2] or 0)),
                    "origin": str(index_row[3] or ""),
                    "partial": bool(int(index_row[4] or 0)),
                    "key_sequence": int(key_row[0]),
                    "column_id": int(key_row[1]),
                    "column_name": (
                        None if key_row[2] is None else str(key_row[2])
                    ),
                    "descending": bool(int(key_row[3] or 0)),
                    "collation": (
                        None if key_row[4] is None else str(key_row[4])
                    ),
                }
            )
    facts.sort(
        key=lambda item: (
            _sqlite_name_key(str(item["index_name"])),
            str(item["index_name"]),
            int(item["key_sequence"]),
        )
    )
    unsupported: list[str] = []
    for fact in facts:
        collation = fact["collation"]
        if (
            type(collation) is str
            and _sqlite_name_key(collation) in SQLITE_BUILTIN_COLLATIONS
        ):
            continue
        rendered_collation = "<missing>" if collation is None else repr(collation)
        unsupported.append(
            f"{fact['index_name']!r}[key={fact['key_sequence']}] "
            f"uses unsupported collation {rendered_collation}"
        )
    return facts, unsupported


def _files_index_write_collation_facts(
    conn: sqlite3.Connection,
    index_names: set[str],
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Compile each main.files index on a fresh snapshot without executing it."""

    _check_connection_deadline(conn)
    probe = _fresh_main_schema_probe_connection(conn)
    facts: list[dict[str, str]] = []
    errors: list[dict[str, Any]] = []
    try:
        _check_connection_deadline(conn)
        for index_name in sorted(
            index_names,
            key=lambda name: (_sqlite_name_key(name), name),
        ):
            _check_connection_deadline(conn)
            registered_for_probe: list[str] = []
            registered_functions: list[str] = []
            seen: set[str] = set()
            seen_functions: set[str] = set()
            statement = (
                "EXPLAIN REINDEX main."
                + _quote_sqlite_identifier(index_name)
            )
            compile_completed = False
            try:
                while True:
                    _check_connection_deadline(conn)
                    try:
                        probe.execute(statement).fetchall()
                        _check_connection_deadline(conn)
                        break
                    except sqlite3.OperationalError as exc:
                        if (
                            getattr(exc, "sqlite_errorcode", None)
                            != sqlite3.SQLITE_ERROR_MISSING_COLLSEQ
                        ):
                            parsed_function, function_name = (
                                _missing_function_name(exc)
                            )
                            function_key = _sqlite_name_key(
                                function_name
                            )
                            if (
                                not parsed_function
                                or function_key in seen_functions
                            ):
                                errors.append(
                                    _index_compile_error_fact(
                                        index_name,
                                        exc,
                                    )
                                )
                                break
                            seen_functions.add(function_key)
                            registered_functions.append(function_name)
                            errors.append(
                                _index_compile_error_fact(
                                    index_name,
                                    exc,
                                )
                            )
                            probe.create_function(
                                function_name,
                                -1,
                                _probe_index_function,
                                deterministic=True,
                            )
                            continue
                        parsed, collation = _missing_collation_name(exc)
                        if (
                            not parsed
                            or _sqlite_name_key(collation) in seen
                        ):
                            facts.append(
                                {
                                    "index_name": index_name,
                                    "collation": (
                                        "<unavailable:"
                                        "SQLITE_ERROR_MISSING_COLLSEQ>"
                                    ),
                                }
                            )
                            break
                        seen.add(_sqlite_name_key(collation))
                        registered_for_probe.append(collation)
                        facts.append(
                            {
                                "index_name": index_name,
                                "collation": collation,
                            }
                        )
                        probe.create_collation(
                            collation,
                            _probe_collation_compare,
                        )
                compile_completed = True
            finally:
                cleanup_errors: list[BaseException] = []
                for collation in registered_for_probe:
                    try:
                        probe.create_collation(collation, None)
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                for function_name in registered_functions:
                    try:
                        probe.create_function(function_name, -1, None)
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                if compile_completed and cleanup_errors:
                    raise cleanup_errors[0]
    except BaseException:
        try:
            probe.close()
        except BaseException:
            pass
        raise
    else:
        probe.close()
    return facts, errors


def _files_index_probe_schema(
    conn: sqlite3.Connection,
    signature: list[tuple[Any, ...]],
) -> bytes:
    """Build only the files table and its indexes from the pinned snapshot."""

    with closing(sqlite3.connect(":memory:")) as builder:
        collations: list[str] = []
        functions: list[str] = []
        seen_collations: set[str] = set()
        seen_functions: set[str] = set()
        # The signature sorts indexes first. Create the table (including
        # its implicit autoindexes) before replaying explicit index DDL.
        for kind, _name, _table, sql in sorted(signature, key=lambda row: row[0] != "table"):
            if kind == "index" and sql is None:
                continue
            prefixes = ("CREATE TABLE ",) if kind == "table" else (
                "CREATE INDEX ", "CREATE UNIQUE INDEX ",
            )
            if not isinstance(sql, str) or not sql.startswith(prefixes):
                raise sqlite3.OperationalError("unexpected files schema DDL")
            _execute_probe_schema_ddl(
                builder,
                sql,
                deadline_conn=conn,
                registered_collations=collations,
                registered_functions=functions,
                seen_collations=seen_collations,
                seen_functions=seen_functions,
            )
        # Reopen without any setup callbacks so EXPLAIN still detects every
        # missing function and collation. No source rows are serialized.
        return builder.serialize(name="main")


def _fresh_main_schema_probe_connection(
    conn: sqlite3.Connection,
) -> sqlite3.Connection:
    """Return a vanilla probe with the caller's current files schema signature."""

    _check_connection_deadline(conn)
    source_signature = _files_parent_schema_signature(conn)
    _check_connection_deadline(conn)
    main_rows = [
        row
        for row in conn.execute("PRAGMA database_list").fetchall()
        if len(row) >= 3 and str(row[1]).casefold() == "main"
    ]
    filename = str(main_rows[0][2]) if main_rows else ""
    probe: sqlite3.Connection | None = None
    try:
        if (
            filename
            and conn.in_transaction
            and conn.execute("PRAGMA query_only").fetchone()[0]
        ):
            # A pending rollback-journal commit excludes new readers while
            # waiting for this snapshot to end. Never open a second file
            # reader here, even briefly, or mix schema versions under WAL.
            schema = _files_index_probe_schema(conn, source_signature)
            probe = sqlite3.connect(":memory:")
            probe.deserialize(schema, name="main")
            probe.execute("PRAGMA query_only=ON")
            if _files_parent_schema_signature(probe) != source_signature:
                raise sqlite3.OperationalError("files index probe schema mismatch")
        elif filename:
            uri = f"{Path(filename).resolve().as_uri()}?mode=ro"
            probe = sqlite3.connect(uri, uri=True, timeout=0.0)
            probe.execute("PRAGMA query_only=ON")
            if _files_parent_schema_signature(probe) != source_signature:
                probe.close()
                probe = None
        if probe is None:
            serialized = sqlite3.Connection.serialize(conn, name="main")
            probe = sqlite3.connect(":memory:")
            sqlite3.Connection.deserialize(
                probe,
                serialized,
                name="main",
            )
            probe.execute("PRAGMA query_only=ON")
        _check_connection_deadline(conn)
        return probe
    except BaseException:
        if probe is not None:
            try:
                probe.close()
            except BaseException:
                pass
        raise


def _files_parent_schema_signature(
    conn: sqlite3.Connection,
) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM main.sqlite_schema
            WHERE (type = 'table' AND name = 'files' COLLATE NOCASE)
               OR (type = 'index' AND tbl_name = 'files' COLLATE NOCASE)
            ORDER BY type COLLATE BINARY, name COLLATE BINARY
            """
        ).fetchall()
    ]


def _missing_collation_name(
    exc: sqlite3.OperationalError,
) -> tuple[bool, str]:
    marker = "no such collation sequence:"
    message = str(exc)
    if not message.casefold().startswith(marker):
        return False, ""
    name = message[len(marker) :]
    if name.startswith(" "):
        name = name[1:]
    return True, name


def _missing_function_name(
    exc: sqlite3.OperationalError,
) -> tuple[bool, str]:
    message = str(exc)
    for marker in ("unknown function:", "no such function:"):
        if not message.casefold().startswith(marker):
            continue
        name = message[len(marker) :]
        if name.startswith(" "):
            name = name[1:]
        if name.endswith("()"):
            name = name[:-2]
        return bool(name), name
    return False, ""


def _quote_sqlite_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sqlite_name_key(value: str) -> str:
    """Match SQLite's ASCII-only case folding for names and collations."""

    return value.translate(_SQLITE_ASCII_NAME_TRANSLATION)


def _check_connection_deadline(conn: sqlite3.Connection) -> None:
    checker = getattr(conn, "check_deadline", None)
    if checker is not None:
        checker(update_busy_timeout=False)


def _probe_collation_compare(left: str, right: str) -> int:
    return (left > right) - (left < right)


def _probe_index_function(*_values: Any) -> None:
    return None


def _index_compile_error_fact(
    index_name: str,
    exc: sqlite3.OperationalError,
) -> dict[str, Any]:
    return {
        "index_name": index_name,
        "sqlite_errorcode": getattr(exc, "sqlite_errorcode", None),
        "sqlite_errorname": getattr(exc, "sqlite_errorname", None),
        "error": str(exc),
    }


def _render_files_index_write_program_errors(
    values: Sequence[dict[str, Any]],
) -> list[str]:
    return [
        f"{value['index_name']!r} fresh maintenance compile failed: "
        f"{value['sqlite_errorname'] or '<unknown>'}"
        f"({value['sqlite_errorcode']!r}): {value['error']!r}"
        for value in values
    ]


def _canonical_owned_sql(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if text.endswith(";"):
        text = text[:-1].rstrip()
    return text


def _bounded_strings(values: Sequence[str]) -> list[str]:
    return [
        str(value)[:SCHEMA_DIAGNOSTIC_TEXT_LIMIT]
        for value in values[:SCHEMA_DIAGNOSTIC_ITEM_LIMIT]
    ]


def _values_truncated(values: Sequence[str]) -> bool:
    return bool(
        len(values) > SCHEMA_DIAGNOSTIC_ITEM_LIMIT
        or any(
            len(str(value)) > SCHEMA_DIAGNOSTIC_TEXT_LIMIT
            for value in values[:SCHEMA_DIAGNOSTIC_ITEM_LIMIT]
        )
    )
