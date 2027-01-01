"""Preview-first, checkpointed same-volume moves of registered library files.

SQLite supplies source locations and stable asset identity.  A manifest supplies
only a file_id and destination logical-root-relative identity.  One prepared
checkpoint is the durable authority for each filesystem rename and its exact
database location update.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import ctypes
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from library_manager import guarded_operation_checkpoint as checkpoint_v1, guarded_operation_checkpoint_v2 as checkpoint_v2
from library_manager.asset_identity import (
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    ASSET_IDENTITY_TABLE,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_schema_connection,
)
from library_manager.config import AppConfig, LibraryRootConfig, load_config, resolve_config_path
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import (
    CurrentFileLocationResolver,
    filesystem_io_path,
    open_verified_root_relative,
)
from library_manager.guarded_operation_checkpoint import (
    GuardedOperationCheckpointError,
    GuardedOperationCommitOutcomeError,
    GuardedOperationDeadlineError,
    GuardedOperationPreconditionError,
    append_committed_checkpoint,
    append_mapping_applied_checkpoint,
    append_prepared_checkpoint,
    complete_guarded_operation,
    initialize_guarded_operation,
    inspect_guarded_operation,
    inspect_guarded_operation_checkpoint_schema_connection,
    require_guarded_operation_checkpoint_schema,
    retrieve_prepared_payload,
    verify_guarded_operation_chain,
    _install_deny_functions,
)
from library_manager.ingestion_registration import (
    _normalized_registration_profile,
    registration_database_target_summary,
)
from library_manager.path_identity import (
    canonical_absolute_path_key,
    filesystem_absolute_path_key,
    canonicalize_relative_path,
    join_root_relative,
    join_root_relative_exact,
    path_is_equal_or_beneath,
)
from library_manager.relocation_compare import _resolve_filesystem_path, inspect_comparison_root
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver


MOVE_ACKNOWLEDGEMENT = "MOVE_MANAGED_FILES"
MOVE_OPERATION_KIND = "managed_file_move.v1"
MOVE_DESCRIPTOR_VERSION = "managed-file-move-descriptor.v3"
MOVE_PREPARED_PAYLOAD_VERSION = "managed-file-move-prepared-payload.v3"
MOVE_EFFECT_VERSION = "managed-file-location-effect.v1"
MAX_MOVE_COUNT = 1_000
DEFAULT_TIMEOUT_SECONDS = 3_600
MAX_TIMEOUT_SECONDS = 86_400
REQUIRED_FILES_COLUMNS = frozenset(
    {
        "file_id", "path", "root_name", "relative_path", "parent_folder",
        "top_folder", "filename", "stem", "extension",
    }
)


class ManagedFileMoveError(RuntimeError):
    def __init__(self, classification: str) -> None:
        self.classification = classification
        super().__init__(classification)


_PHYSICAL_ROOT_PROVEN = "proven_db_namespace"
_PHYSICAL_ROOT_CONTAINER_ONLY = "container_only"
_PHYSICAL_ROOT_UNPROVEN = "explicit_or_observed_unproven"


if os.name == "nt":
    from ctypes import wintypes

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _GENERIC_READ = 0x80000000
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_ADD_FILE = 0x0002
    _FILE_TRAVERSE = 0x0020
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_RENAME_INFORMATION_CLASS = 10


class _ConfigurationLease:
    """Retain the authoritative config object with OS-enforced stability."""

    def __init__(self, configured_path: Path | None) -> None:
        self.path = Path(resolve_config_path(configured_path)).absolute()
        self._file: Any | None = None
        self.config: AppConfig | None = None
        self.evidence: dict[str, Any] | None = None

    def __enter__(self) -> "_ConfigurationLease":
        if os.name != "nt":
            raise ManagedFileMoveError("configuration_lease_unavailable")
        handle = _create_file_handle(
            self.path,
            access=_GENERIC_READ,
            share=_FILE_SHARE_READ,
            flags=_FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
            classification="configuration_lease_unavailable",
        )
        try:
            import msvcrt

            descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY)
            handle = None
            self._file = os.fdopen(descriptor, "rb", closefd=True)
            details = os.fstat(self._file.fileno())
            if _is_reparse(details) or not stat.S_ISREG(details.st_mode):
                raise ManagedFileMoveError("configuration_lease_unsafe")
            content = self._file.read()
            content_sha256 = _sha256(content)
            self._file.seek(0)
            config = load_config(self.path)
            self._file.seek(0)
            if _sha256(self._file.read()) != content_sha256:
                raise ManagedFileMoveError("configuration_lease_changed")
            self._file.seek(0)
            self.config = config
            self.evidence = {
                "lease_version": "windows-createfile-deny-write-delete.v1",
                "canonical_path": canonical_absolute_path_key(self.path),
                "content_sha256": content_sha256,
                "filesystem_identity": _stat_evidence(details),
            }
            return self
        except BaseException:
            if self._file is not None:
                self._file.close()
                self._file = None
            if handle is not None:
                _close_windows_handle(handle)
            raise

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def _kernel32() -> Any:
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _create_file_handle(
    path: Path,
    *,
    access: int,
    share: int,
    flags: int,
    classification: str,
) -> int:
    kernel32 = _kernel32()
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    handle = create_file(str(filesystem_io_path(path)), access, share, None, _OPEN_EXISTING, flags, None)
    if handle == _INVALID_HANDLE_VALUE:
        error = ctypes.get_last_error()
        raise ManagedFileMoveError(classification) from OSError(error, os.strerror(error), str(path))
    return int(handle)


def _close_windows_handle(handle: int) -> None:
    kernel32 = _kernel32()
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    if not close_handle(handle):
        raise OSError(ctypes.get_last_error(), "CloseHandle failed")


@dataclass(frozen=True)
class ManagedFileMoveRequest:
    database_path: Path
    manifest_path: Path
    config_path: Path | None = None
    apply: bool = False
    resume: bool = False
    preview_digest: str | None = None
    acknowledgement: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    profile: str = "fixture"


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _digest(value: Any) -> str:
    return _sha256(_canonical_bytes(value))


def _classification(error: BaseException, fallback: str) -> str:
    value = getattr(error, "classification", None) or getattr(error, "code", None)
    return str(value) if isinstance(value, str) and value else fallback


def _normalized_hash(value: Any) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or value.lower() != value
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("preview_digest must be a lowercase SHA-256")
    return value


def _normalized_text(value: Any, field: str, maximum: int) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} must be text")
    normalized = " ".join(value.split())
    if not normalized or len(normalized.encode("utf-8")) > maximum:
        raise ValueError(f"{field} is invalid")
    return normalized


def _options(request: ManagedFileMoveRequest) -> dict[str, Any]:
    if type(request.timeout_seconds) is not int or not 1 <= request.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError("timeout_seconds is invalid")
    return {
        "profile": _normalized_registration_profile(request.profile),
        "requested_by": _normalized_text(request.requested_by, "requested_by", 128),
        "reason": _normalized_text(request.reason, "reason", 256),
        "timeout_seconds": request.timeout_seconds,
    }


def load_move_manifest(path: Path) -> tuple[dict[str, Any], ...]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or set(payload) != {"moves"} or not isinstance(payload["moves"], list):
        raise ValueError("manifest must contain only a moves array")
    if not 1 <= len(payload["moves"]) <= MAX_MOVE_COUNT:
        raise ValueError("manifest move count is invalid")
    moves: list[dict[str, Any]] = []
    file_ids: set[int] = set()
    destination_keys: set[tuple[str, str]] = set()
    for raw in payload["moves"]:
        if not isinstance(raw, dict) or set(raw) != {
            "file_id", "destination_root_id", "destination_relative_path"
        }:
            raise ValueError("each move must have exactly the documented fields")
        file_id = raw["file_id"]
        if type(file_id) is not int or file_id <= 0 or file_id in file_ids:
            raise ValueError("manifest file_id is invalid or duplicated")
        root_id = _normalized_text(raw["destination_root_id"], "destination_root_id", 128)
        relative = canonicalize_relative_path(raw["destination_relative_path"])
        destination_key = (root_id.casefold(), relative.identity_key)
        if destination_key in destination_keys:
            raise ValueError("manifest destination is duplicated")
        file_ids.add(file_id)
        destination_keys.add(destination_key)
        moves.append(
            {
                "file_id": file_id,
                "destination_root_id": root_id,
                "destination_relative_path": relative.canonical_path,
                "destination_relative_identity": relative.identity_key,
            }
        )
    return tuple(
        sorted(
            moves,
            key=lambda move: (
                int(move["file_id"]),
                str(move["destination_root_id"]).casefold(),
                str(move["destination_relative_identity"]),
            ),
        )
    )


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _open_writer(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _stat_evidence(details: os.stat_result) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "size_bytes": int(details.st_size),
        "mtime_ns": int(details.st_mtime_ns),
    }


def _stat_matches(expected: Mapping[str, Any], details: os.stat_result) -> bool:
    return _stat_evidence(details) == dict(expected)


def _sha256_verified(verified: Any) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = verified.handle.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    verified.verify_current_identity()
    return digest.hexdigest()


def _prepared_content_sha256(move: Mapping[str, Any], side: str) -> str:
    recorded = move[side]
    with open_verified_root_relative(
        Path(os.fspath(recorded["filesystem_root"])),
        recorded["relative_path"], file_id=int(move["file_id"]),
        database_root_name=str(recorded["database_root_name"]),
    ) as verified:
        return _sha256_verified(verified)


def _is_reparse(details: os.stat_result) -> bool:
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or 0x400)
    return stat.S_ISLNK(details.st_mode) or bool(attributes & flag)


def _safe_root(path: Path) -> tuple[Path, dict[str, Any]]:
    safety = inspect_comparison_root(path)
    if not safety.get("containment_safe"):
        raise ManagedFileMoveError("unsafe_destination_root")
    lexical = Path(str(safety["lexical_path"]))
    if canonical_absolute_path_key(lexical) != canonical_absolute_path_key(str(safety["resolved_path"])):
        raise ManagedFileMoveError("destination_root_alias")
    return lexical, safety


def _safe_existing_parent(root: Path, destination: Path) -> tuple[os.stat_result, ...]:
    if not path_is_equal_or_beneath(destination, root):
        raise ManagedFileMoveError("destination_containment_escape")
    try:
        parts = destination.parent.relative_to(root).parts
        current = root
        chain: list[os.stat_result] = []
        for part in ((), *parts):
            if part:
                current = current / str(part)
            details = os.lstat(filesystem_io_path(current))
            if _is_reparse(details) or not stat.S_ISDIR(details.st_mode):
                raise ManagedFileMoveError("unsafe_destination_parent")
            chain.append(details)
        if canonical_absolute_path_key(_resolve_filesystem_path(current)) != canonical_absolute_path_key(current):
            raise ManagedFileMoveError("destination_parent_alias")
        return tuple(chain)
    except ManagedFileMoveError:
        raise
    except FileNotFoundError as exc:
        raise ManagedFileMoveError("destination_parent_missing") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise ManagedFileMoveError("destination_parent_unproven") from exc


def _destination_absent(path: Path) -> bool:
    try:
        os.lstat(filesystem_io_path(path))
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise ManagedFileMoveError("destination_existence_unproven") from exc
    return False


def _database_target(path: Path, profile: str) -> dict[str, Any]:
    selected = canonical_absolute_path_key(Path(os.path.abspath(path)))
    # Target classification is anchored to the machine's normal configuration,
    # not the optional root-resolution fixture/config argument.
    configured = canonical_absolute_path_key(
        Path(os.path.abspath(load_config().database.production_path))
    )
    private = {
        "classification_version": "registration-database-target.v1",
        "requested_profile": profile,
        "target_kind": "production" if selected == configured else "fixture_or_other",
        "is_production_target": selected == configured,
        "profile_database_match": (selected == configured) == (profile == "production"),
        "match_basis": "canonical_path" if selected == configured else None,
    }
    return registration_database_target_summary(private)


def _asset_id(conn: sqlite3.Connection, file_id: int) -> str:
    row = conn.execute(
        f"SELECT asset_id FROM main.{ASSET_IDENTITY_TABLE} WHERE file_id=?", (file_id,)
    ).fetchone()
    if row is None:
        raise ManagedFileMoveError("asset_identity_missing")
    return str(row[0])


def _files_columns(conn: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in conn.execute("PRAGMA main.table_xinfo('files')")}


def _row_digest(rows: Any) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(_canonical_bytes(list(row)))
        digest.update(b"\n")
    return digest.hexdigest()


def _database_fact_digests(conn: Any) -> dict[str, str]:
    protected_tables = (
        "files", "asset_identities", "asset_identity_retirements",
        "guarded_operation_checkpoint_installation", "guarded_operations",
        "guarded_operation_checkpoints",
    )
    placeholders = ",".join("?" for _ in protected_tables)
    schema = _row_digest(
        conn.execute(
            "SELECT type,name,tbl_name,COALESCE(sql,'') FROM main.sqlite_schema "
            f"WHERE tbl_name IN ({placeholders}) OR name IN ({placeholders}) "
            "ORDER BY type COLLATE BINARY,name COLLATE BINARY",
            (*protected_tables, *protected_tables),
        )
    )
    tables = {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM main.sqlite_schema WHERE type='table' AND name IN ('roots','logical_roots') ORDER BY name"
        )
    }
    if "roots" in tables:
        roots = _row_digest(
            conn.execute("SELECT root_name,path,role,enabled FROM main.roots ORDER BY root_name COLLATE BINARY")
        )
    elif "logical_roots" in tables:
        roots = _row_digest(
            conn.execute("SELECT root_id,current_path,role,enabled FROM main.logical_roots ORDER BY root_id COLLATE BINARY")
        )
    else:
        roots = _sha256(b"")
    return {"relevant_schema_sha256": schema, "root_evidence_sha256": roots}


def encode_prepared_move(move: Mapping[str, Any]) -> bytes:
    return _canonical_bytes({"version": MOVE_PREPARED_PAYLOAD_VERSION, "move": dict(move)}) + b"\n"


def parse_prepared_move(payload: bytes) -> dict[str, Any]:
    if type(payload) is not bytes or not payload.endswith(b"\n"):
        raise ValueError("prepared move payload framing is invalid")
    decoded = json.loads(payload[:-1].decode("utf-8"))
    if not isinstance(decoded, dict) or set(decoded) != {"version", "move"}:
        raise ValueError("prepared move payload shape is invalid")
    if decoded["version"] != MOVE_PREPARED_PAYLOAD_VERSION or not isinstance(decoded["move"], dict):
        raise ValueError("prepared move payload version is invalid")
    if encode_prepared_move(decoded["move"]) != payload:
        raise ValueError("prepared move payload is not canonical")
    return dict(decoded["move"])


def move_effect_sha256(move: Mapping[str, Any]) -> str:
    return _digest([MOVE_EFFECT_VERSION, move["file_id"], move["destination"]])


def _prepared_location_path(move: Mapping[str, Any], side: str) -> Path:
    recorded = move[side]
    root = Path(os.fspath(recorded["filesystem_root"]))
    candidate = join_root_relative_exact(root, recorded["relative_path"])
    if filesystem_absolute_path_key(candidate) != filesystem_absolute_path_key(
        os.fspath(recorded["absolute_path"])
    ):
        raise ManagedFileMoveError("prepared_absolute_path_mismatch")
    return candidate


def _location_values(move: Mapping[str, Any]) -> tuple[Any, ...]:
    destination = move["destination"]
    relative = PureWindowsPath(str(destination["relative_path"]))
    parts = relative.parts
    return (
        destination["absolute_path"], destination["database_root_name"], destination["relative_path"],
        str(relative.parent) if str(relative.parent) != "." else "", parts[0] if len(parts) > 1 else "",
        relative.name, relative.stem, relative.suffix.lower(), move["file_id"],
        move["source"]["database_root_name"], move["source"]["relative_path"], move["source"]["stored_path"],
    )


def _classify_physical_root_database_namespace(
    resolver: LibraryRootResolver,
    configured: LibraryRootConfig,
) -> tuple[str, Any | None]:
    """Classify a configured physical root without inferring namespaces.

    A root with an explicit database declaration, or with ambiguous/conflicting
    SQLite evidence, remains unproven and must fail closed.  Only a root with
    neither declaration nor any current evidence is a physical container; it
    is intentionally omitted from database collision bindings.
    """

    explicit_database_name = bool(str(configured.database_root_name or "").strip())
    try:
        resolved = resolver.resolve(
            configured.root_id,
            require_database=explicit_database_name,
            require_enabled=False,
        )
    except LibraryRootResolutionError:
        return _PHYSICAL_ROOT_UNPROVEN, None
    if resolved.database_mapping_proven and resolved.database_root_name:
        return _PHYSICAL_ROOT_PROVEN, resolved
    if explicit_database_name:
        return _PHYSICAL_ROOT_UNPROVEN, None
    return _PHYSICAL_ROOT_CONTAINER_ONLY, None


def _physical_namespace_bindings(
    db_path: Path,
    config: AppConfig,
    moves: Sequence[Mapping[str, Any]],
    *,
    prepared_file_ids: set[int],
) -> tuple[tuple[int, str, str], ...]:
    """Bind each destination to every proven root that contains its pathname."""

    database = ReadOnlySQLite(db_path)
    resolver = LibraryRootResolver(database, config)
    configured_roots: list[tuple[str, Path, str, Any | None]] = []
    for configured in config.library_roots:
        try:
            safe_root, _evidence = _safe_root(Path(configured.path))
        except ManagedFileMoveError:
            continue
        classification, resolved = _classify_physical_root_database_namespace(
            resolver, configured
        )
        configured_roots.append((configured.root_id, safe_root, classification, resolved))

    requests: list[tuple[int, str, str]] = []
    physical_destinations: dict[str, int] = {}
    for move in moves:
        file_id = int(move["file_id"])
        destination = _prepared_location_path(move, "destination")
        destination_key = canonical_absolute_path_key(destination)
        prior_owner = physical_destinations.get(destination_key)
        if prior_owner is not None and prior_owner != file_id:
            raise ManagedFileMoveError("duplicate_physical_destination")
        physical_destinations[destination_key] = file_id
        bindings: list[dict[str, str]] = []
        for root_id, root_path, classification, resolved in configured_roots:
            if not path_is_equal_or_beneath(destination, root_path):
                continue
            if resolved is None:
                if classification == _PHYSICAL_ROOT_CONTAINER_ONLY:
                    continue
                raise ManagedFileMoveError("overlapping_database_root_unproven")
            relative_text = os.path.relpath(destination, root_path)
            relative = canonicalize_relative_path(relative_text)
            bindings.append(
                {
                    "logical_root_id": str(root_id),
                    "database_root_name": str(resolved.database_root_name),
                    "relative_identity": relative.identity_key,
                }
            )
        bindings.sort(
            key=lambda item: (
                item["database_root_name"].casefold(),
                item["relative_identity"],
                item["logical_root_id"].casefold(),
            )
        )
        if not any(
            item["database_root_name"] == str(move["destination"]["database_root_name"])
            and item["relative_identity"] == str(move["destination"]["relative_identity"])
            for item in bindings
        ):
            raise ManagedFileMoveError("destination_physical_namespace_unproven")
        recorded = move["destination"].get("physical_database_bindings")
        if file_id in prepared_file_ids:
            if recorded != bindings:
                raise ManagedFileMoveError("prepared_physical_namespace_drift")
        else:
            move["destination"]["physical_database_bindings"] = bindings
        requests.extend(
            (file_id, item["database_root_name"], item["relative_identity"])
            for item in bindings
        )
    return tuple(requests)


def _windows_handle_identity(handle: int) -> tuple[int, int, int]:
    class _FileTime(ctypes.Structure):
        _fields_ = (("low", wintypes.DWORD), ("high", wintypes.DWORD))

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = (
            ("attributes", wintypes.DWORD),
            ("creation_time", _FileTime),
            ("access_time", _FileTime),
            ("write_time", _FileTime),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("file_index_high", wintypes.DWORD),
            ("file_index_low", wintypes.DWORD),
        )

    information = _ByHandleFileInformation()
    kernel32 = _kernel32()
    get_information = kernel32.GetFileInformationByHandle
    get_information.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInformation))
    get_information.restype = wintypes.BOOL
    if not get_information(handle, ctypes.byref(information)):
        raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
    inode = (int(information.file_index_high) << 32) | int(information.file_index_low)
    return int(information.volume_serial), inode, int(information.attributes)


def _set_file_rename_relative(source_handle: int, parent_handle: int, name: str) -> None:
    if not name or PureWindowsPath(name).name != name:
        raise ManagedFileMoveError("destination_filename_invalid")

    class _FileRenameInformation(ctypes.Structure):
        _fields_ = (
            ("replace_if_exists", wintypes.BOOLEAN),
            ("root_directory", wintypes.HANDLE),
            ("file_name_length", wintypes.ULONG),
            ("file_name", wintypes.WCHAR * 1),
        )

    class _StatusOrPointer(ctypes.Union):
        _fields_ = (("status", ctypes.c_long), ("pointer", ctypes.c_void_p))

    class _IoStatusBlock(ctypes.Structure):
        _anonymous_ = ("result",)
        _fields_ = (("result", _StatusOrPointer), ("information", ctypes.c_size_t))

    encoded = name.encode("utf-16-le")
    name_offset = _FileRenameInformation.file_name.offset
    buffer = ctypes.create_string_buffer(name_offset + len(encoded))
    information = _FileRenameInformation.from_buffer(buffer)
    information.replace_if_exists = 0
    information.root_directory = parent_handle
    information.file_name_length = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + name_offset, encoded, len(encoded))
    io_status = _IoStatusBlock()
    ntdll = ctypes.WinDLL("ntdll")
    set_information = ntdll.NtSetInformationFile
    set_information.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_IoStatusBlock),
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.c_int,
    )
    set_information.restype = ctypes.c_long
    status = set_information(
        source_handle,
        ctypes.byref(io_status),
        ctypes.byref(buffer),
        len(buffer),
        _FILE_RENAME_INFORMATION_CLASS,
    )
    if status < 0:
        to_win32 = ntdll.RtlNtStatusToDosError
        to_win32.argtypes = (ctypes.c_long,)
        to_win32.restype = wintypes.ULONG
        error = int(to_win32(status))
        raise OSError(
            error,
            "NtSetInformationFile(FileRenameInformation) failed",
            name,
        )


def _windows_handle_bound_rename(
    move: Mapping[str, Any],
    critical_boundary_hook: Callable[[Path, Path], None] | None,
    physical_rename_completed_hook: Callable[[Path, Path], None] | None,
) -> None:
    source = _prepared_location_path(move, "source")
    destination = _prepared_location_path(move, "destination")
    expected = move["source"]["filesystem_identity"]
    expected_parent = move["destination"]["parent_identity"]
    source_handle: int | None = _create_file_handle(
        source,
        access=_GENERIC_READ | _DELETE | _SYNCHRONIZE,
        share=_FILE_SHARE_READ,
        flags=_FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
        classification="source_handle_acquisition_failed",
    )
    source_file: Any | None = None
    parent_handle: int | None = None
    try:
        import msvcrt

        descriptor = msvcrt.open_osfhandle(int(source_handle), os.O_RDONLY)
        source_handle = None
        source_file = os.fdopen(descriptor, "rb", closefd=True)
        details = os.fstat(source_file.fileno())
        if (
            _is_reparse(details)
            or not stat.S_ISREG(details.st_mode)
            or not _stat_matches(expected, details)
        ):
            raise ManagedFileMoveError("recovery_source_changed")
        digest = hashlib.sha256()
        while True:
            chunk = source_file.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        if digest.hexdigest() != str(move["source"]["content_sha256"]):
            raise ManagedFileMoveError("recovery_source_changed")
        source_os_handle = int(msvcrt.get_osfhandle(source_file.fileno()))
        source_identity = _windows_handle_identity(source_os_handle)
        if source_identity[:2] != (int(expected["device"]), int(expected["inode"])):
            raise ManagedFileMoveError("recovery_source_changed")

        parent_handle = _create_file_handle(
            destination.parent,
            access=(
                _FILE_LIST_DIRECTORY
                | _FILE_ADD_FILE
                | _FILE_TRAVERSE
                | _FILE_READ_ATTRIBUTES
                | _SYNCHRONIZE
            ),
            share=_FILE_SHARE_READ | _FILE_SHARE_WRITE,
            flags=_FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            classification="destination_parent_handle_acquisition_failed",
        )
        parent_device, parent_inode, parent_attributes = _windows_handle_identity(parent_handle)
        if (
            parent_attributes & 0x400
            or not parent_attributes & 0x10
            or (parent_device, parent_inode)
            != (int(expected_parent["device"]), int(expected_parent["inode"]))
        ):
            raise ManagedFileMoveError("destination_parent_identity_changed")
        if int(expected["device"]) != parent_device:
            raise ManagedFileMoveError("cross_volume_move")
        if not _destination_absent(destination):
            raise ManagedFileMoveError("recovery_destination_exists")
        if critical_boundary_hook is not None:
            critical_boundary_hook(source, destination)
        _set_file_rename_relative(source_os_handle, parent_handle, destination.name)
        if physical_rename_completed_hook is not None:
            physical_rename_completed_hook(source, destination)
    finally:
        close_error: BaseException | None = None
        if source_file is not None:
            try:
                source_file.close()
            except BaseException as exc:
                close_error = exc
        elif source_handle is not None:
            try:
                _close_windows_handle(source_handle)
            except BaseException as exc:
                close_error = exc
        if parent_handle is not None:
            try:
                _close_windows_handle(parent_handle)
            except BaseException as exc:
                close_error = close_error or exc
        if close_error is not None:
            raise close_error


class ManagedFileMoveExecutor:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        rename_no_replace: Callable[[Path, Path], None] | None = None,
        critical_boundary_hook: Callable[[Path, Path], None] | None = None,
        physical_rename_completed_hook: Callable[[Path, Path], None] | None = None,
    ) -> None:
        self._clock = clock
        self._rename_no_replace = rename_no_replace
        self._critical_boundary_hook = critical_boundary_hook
        self._physical_rename_completed_hook = physical_rename_completed_hook

    def _check_deadline(self, deadline: float | None, stage: str) -> None:
        if deadline is not None and self._clock() >= deadline:
            raise GuardedOperationDeadlineError(f"managed file move deadline exceeded before {stage}")

    def _check_move_volume(self, source: Path, destination_parent: Path) -> None:
        if int(os.lstat(filesystem_io_path(source)).st_dev) != int(os.lstat(filesystem_io_path(destination_parent)).st_dev):
            raise ManagedFileMoveError("cross_volume_move")

    def _checkpoint_boundary(self, operation: Mapping[str, Any]) -> None:
        """Allow explicitly scoped executors to pause at durable boundaries."""

    def _inspect_move(
        self,
        db_path: Path,
        config: AppConfig,
        raw: Mapping[str, Any],
        *,
        allow_self_destination: bool = False,
        source_location: Any | None = None,
        destination_root_resolution: Any | None = None,
        known_asset_id: str | None = None,
        collision_prechecked: bool = False,
    ) -> dict[str, Any]:
        database = ReadOnlySQLite(db_path)
        source = source_location or CurrentFileLocationResolver(database, config).resolve_file_id(int(raw["file_id"]))
        with closing(_open_readonly(db_path)) as conn:
            row = conn.execute(
                "SELECT f.path, ai.asset_id FROM main.files f "
                f"JOIN main.{ASSET_IDENTITY_TABLE} ai ON ai.file_id=f.file_id "
                "WHERE f.file_id=?",
                (source.file_id,),
            ).fetchone()
        if row is None:
            raise ManagedFileMoveError("asset_identity_missing")
        stored_path = str(row[0])
        asset_id = str(row[1]) if known_asset_id is None else known_asset_id
        root = destination_root_resolution or LibraryRootResolver(database, config).resolve(
            str(raw["destination_root_id"]), require_database=True, require_enabled=True)
        destination_root, root_safety = _safe_root(Path(root.filesystem_root))
        relative = canonicalize_relative_path(raw["destination_relative_path"])
        destination = join_root_relative(destination_root, relative.canonical_path)
        _safe_existing_parent(destination_root, destination)
        if not _destination_absent(destination):
            if not (allow_self_destination and canonical_absolute_path_key(destination) == canonical_absolute_path_key(source.path)):
                raise ManagedFileMoveError("destination_exists")
        self._check_move_volume(source.path, destination.parent)
        if not collision_prechecked:
            with closing(_open_readonly(db_path)) as conn:
                self._assert_database_destination_available(
                    conn, source.file_id, str(root.database_root_name), relative.identity_key)
        source_details = os.lstat(filesystem_io_path(source.path))
        with CurrentFileLocationResolver(database, config).open_resolved(source) as verified:
            content_sha256 = _sha256_verified(verified)
        return {
            "file_id": source.file_id,
            "asset_id": asset_id,
            "source": {
                "logical_root_id": source.logical_root_id,
                "database_root_name": source.database_root_name,
                "relative_path": canonicalize_relative_path(source.stored_relative_path).filesystem_path,
                # ``stored_path`` is the exact legacy/database compatibility
                # fact. It is distinct from ``absolute_path``, which is
                # reconstructed from the current configured root.
                "stored_path": stored_path,
                "absolute_path": str(source.path),
                "filesystem_root": str(source.filesystem_root),
                "filesystem_identity": _stat_evidence(source_details),
                "content_sha256": content_sha256,
            },
            "destination": {
                "logical_root_id": root.logical_root_id,
                "database_root_name": root.database_root_name,
                "relative_path": relative.canonical_path,
                "relative_identity": relative.identity_key,
                "absolute_path": str(destination),
                "filesystem_root": str(destination_root),
                "root_identity": root_safety["identity"],
                "parent_identity": _stat_evidence(os.lstat(filesystem_io_path(destination.parent))),
            },
        }

    def _checkpoint_module(self, conn: Any):
        # The legacy CLI keeps its original exact v1 writer contract. Only
        # the separately gated Studio fixture executor overrides this method.
        return checkpoint_v1

    def _initialize_move_operation(self, conn, request, descriptor, config, *,
                                   scope, operation_id, authorized, precondition, deadline):
        return checkpoint_v1.initialize_guarded_operation(
            conn, operation_id=operation_id, operation_kind=MOVE_OPERATION_KIND,
            protected_scope=scope, descriptor_sha256=authorized,
            expected_batch_count=descriptor["move_count"],
            provenance=f"{descriptor['provenance']['requested_by']} | {descriptor['provenance']['reason']}",
            precondition=precondition, deadline=deadline,
        )

    def _resume_move_operation(self, conn, request, authorized, deadline):
        operation = checkpoint_v1.inspect_guarded_operation(conn, request.operation_id, deadline=deadline)
        if operation["operation_kind"] != MOVE_OPERATION_KIND or operation["descriptor_sha256"] != authorized:
            raise ManagedFileMoveError("operation_authorization_mismatch")
        return operation

    def _descriptor(
        self,
        db_path: Path,
        manifest: Sequence[Mapping[str, Any]],
        config: AppConfig,
        options: Mapping[str, Any],
        *,
        configuration_evidence: Mapping[str, Any],
        prepared: Mapping[int, Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        prepared = prepared or {}
        with closing(_open_readonly(db_path)) as conn:
            checkpoint = self._checkpoint_module(conn).inspect_guarded_operation_checkpoint_schema_connection(conn)
            identity = inspect_asset_identity_schema_connection(conn, checkpoint_version=checkpoint["schema_version"])
            columns = _files_columns(conn)
            database_facts = _database_fact_digests(conn)
        if not REQUIRED_FILES_COLUMNS.issubset(columns):
            raise ManagedFileMoveError("files_location_schema_not_ready")
        moves: list[dict[str, Any]] = []
        source_keys: set[tuple[str, str]] = set()
        destination_keys: set[tuple[str, str]] = set()
        unprepared = [(index, raw) for index, raw in enumerate(manifest, 1) if index not in prepared]
        resolved_sources: dict[int, Any] = {}
        resolved_roots: dict[str, Any] = {}
        asset_ids: dict[int, str] = {}
        if unprepared:
            database = ReadOnlySQLite(db_path)
            resolved_sources = CurrentFileLocationResolver(database, config).resolve_file_ids(
                [int(raw["file_id"]) for _index, raw in unprepared]
            )
            root_resolver = LibraryRootResolver(database, config)
            for _index, raw in unprepared:
                root_id = str(raw["destination_root_id"])
                if root_id not in resolved_roots:
                    resolved_roots[root_id] = root_resolver.resolve(
                        root_id, require_database=True, require_enabled=True
                    )
            file_ids = [int(raw["file_id"]) for _index, raw in unprepared]
            placeholders = ",".join("?" for _ in file_ids)
            with closing(_open_readonly(db_path)) as conn:
                asset_ids = {
                    int(row[0]): str(row[1]) for row in conn.execute(
                        f"SELECT file_id,asset_id FROM main.{ASSET_IDENTITY_TABLE} WHERE file_id IN ({placeholders}) ORDER BY file_id",
                        tuple(file_ids),
                    )
                }
                requests = [
                    (
                        int(raw["file_id"]),
                        str(resolved_roots[str(raw["destination_root_id"])].database_root_name),
                        canonicalize_relative_path(raw["destination_relative_path"]).identity_key,
                    )
                    for _index, raw in unprepared
                ]
                conflicts = self._destination_conflicts(conn, requests)
            if conflicts:
                raise ManagedFileMoveError("destination_database_collision")
        for index, raw in enumerate(manifest, 1):
            if index in prepared:
                move = dict(prepared[index])
                if (
                    int(move.get("file_id", -1)) != int(raw["file_id"])
                    or str(move.get("destination", {}).get("logical_root_id")) != str(raw["destination_root_id"])
                    or canonicalize_relative_path(move.get("destination", {}).get("relative_path")).identity_key
                    != canonicalize_relative_path(raw["destination_relative_path"]).identity_key
                ):
                    raise ManagedFileMoveError("resume_manifest_mismatch")
            else:
                file_id = int(raw["file_id"])
                if file_id not in asset_ids:
                    raise ManagedFileMoveError("asset_identity_missing")
                move = self._inspect_move(
                    db_path, config, raw,
                    source_location=resolved_sources[file_id],
                    destination_root_resolution=resolved_roots[str(raw["destination_root_id"])],
                    known_asset_id=asset_ids[file_id], collision_prechecked=True,
                )
            moves.append(move)
            source_keys.add((str(move["source"]["database_root_name"]).casefold(), canonicalize_relative_path(move["source"]["relative_path"]).identity_key))
            destination_key = (str(move["destination"]["database_root_name"]).casefold(), str(move["destination"]["relative_identity"]))
            if destination_key in destination_keys:
                raise ManagedFileMoveError("duplicate_resolved_destination")
            destination_keys.add(destination_key)
        if prepared:
            self._validate_prepared_batch_environment(
                db_path, config, [moves[index - 1] for index in sorted(prepared)]
            )
        namespace_requests = _physical_namespace_bindings(
            db_path,
            config,
            moves,
            prepared_file_ids={
                int(moves[index - 1]["file_id"]) for index in prepared
            },
        )
        with closing(_open_readonly(db_path)) as conn:
            if self._destination_conflicts(conn, namespace_requests):
                raise ManagedFileMoveError("destination_database_collision")
        if source_keys & destination_keys:
            raise ManagedFileMoveError("manifest_chain_cycle_or_source_destination_overlap")
        descriptor = {
            "descriptor_version": MOVE_DESCRIPTOR_VERSION,
            "operation_kind": MOVE_OPERATION_KIND,
            "asset_identity_schema": {
                "label": ASSET_IDENTITY_SCHEMA_LABEL,
                "version": ASSET_IDENTITY_SCHEMA_VERSION,
                "definition_fingerprint": asset_identity_schema_definition_fingerprint(),
                "schema_ready": bool(identity.get("schema_ready")),
            },
            "checkpoint_schema": {
                "label": checkpoint["schema_label"],
                "version": checkpoint["schema_version"],
                "schema_ready": bool(checkpoint.get("schema_ready")),
                "database_identity_sha256": checkpoint.get("database_identity_sha256"),
                "definition_sha256": checkpoint.get("definition_sha256"),
            },
            "target": _database_target(db_path, str(options["profile"])),
            "configuration": dict(configuration_evidence),
            "database_facts": database_facts,
            "moves": moves,
            "move_count": len(moves),
            "batch_policy": "one prepared move per checkpoint batch; manifest order",
            "filesystem_policy": "same-volume atomic no-replace rename; existing safe parents only; reparse-free",
            "identity_policy": "file_id and asset_id immutable; no retirement",
            "timeout_seconds": options["timeout_seconds"],
            "provenance": {"requested_by": options["requested_by"], "reason": options["reason"]},
        }
        return descriptor, checkpoint

    def _validate_prepared_root_bindings(
        self, db_path: Path, config: AppConfig,
        moves: Sequence[Mapping[str, Any]],
    ) -> None:
        database = ReadOnlySQLite(db_path)
        roots = LibraryRootResolver(database, config)
        resolved_cache: dict[tuple[str, bool], Any] = {}
        for move in moves:
            for side in ("source", "destination"):
                recorded = move[side]
                root_id = str(recorded["logical_root_id"])
                key = (root_id, side == "destination")
                if key not in resolved_cache:
                    resolved_cache[key] = roots.resolve(
                        root_id, require_database=True,
                        require_enabled=side == "destination",
                    )
                resolved = resolved_cache[key]
                safe, _evidence = _safe_root(Path(resolved.filesystem_root))
                if (
                    resolved.database_root_name != recorded["database_root_name"]
                    or canonical_absolute_path_key(safe) != canonical_absolute_path_key(recorded["filesystem_root"])
                ):
                    raise ManagedFileMoveError("prepared_root_mapping_drift")

    def _validate_prepared_batch_environment(
        self, db_path: Path, config: AppConfig,
        moves: Sequence[Mapping[str, Any]],
    ) -> None:
        self._validate_prepared_root_bindings(db_path, config, moves)
        # If SQLite already reflects the destination, collision ownership is
        # necessarily this same file_id.  Other collision and containment
        # facts are rechecked by the explicit recovery state machine.
        with closing(_open_readonly(db_path)) as conn:
            requests: list[tuple[int, str, str]] = []
            for move in moves:
                self._database_state(conn, move)
                requests.append((
                    int(move["file_id"]),
                    str(move["destination"]["database_root_name"]),
                    str(move["destination"]["relative_identity"]),
                ))
            if self._destination_conflicts(conn, requests):
                raise ManagedFileMoveError("destination_database_collision")

    @staticmethod
    def _assert_database_destination_available(
        conn: sqlite3.Connection, file_id: int, database_root_name: str,
        destination_identity: str,
    ) -> None:
        if ManagedFileMoveExecutor._destination_conflicts(
            conn, [(file_id, database_root_name, destination_identity)]
        ):
            raise ManagedFileMoveError("destination_database_collision")

    @staticmethod
    def _destination_conflicts(
        conn: Any, requests: Sequence[tuple[int, str, str]]
    ) -> tuple[tuple[str, int, str], ...]:
        by_root: dict[str, dict[str, int]] = {}
        for file_id, root_name, identity in requests:
            owners = by_root.setdefault(root_name, {})
            existing = owners.get(identity)
            if existing is not None and existing != file_id:
                return ((root_name, file_id, identity),)
            owners[identity] = file_id
        conflicts: list[tuple[str, int, str]] = []
        for root_name, owners in by_root.items():
            for row in conn.execute(
                "SELECT file_id,relative_path FROM main.files WHERE root_name=? ORDER BY file_id",
                (root_name,),
            ):
                try:
                    identity = canonicalize_relative_path(str(row[1])).identity_key
                except ValueError:
                    # An invalid stored path in a target root has no safely
                    # comparable Windows identity, so destination freedom is
                    # not proven for this guarded operation.
                    conflicts.append((root_name, int(row[0]), "unproven"))
                    continue
                owner = owners.get(identity)
                if owner is not None and int(row[0]) != owner:
                    conflicts.append((root_name, int(row[0]), identity))
        return tuple(conflicts)

    @staticmethod
    def _result(status: str, *, descriptor: Mapping[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": status, "database_written": False, "files_moved": 0,
            "backup_created": False, "uuid_values_changed": 0,
        }
        if descriptor is not None:
            result.update(
                descriptor=dict(descriptor), preview_digest=_digest(descriptor),
                move_count=int(descriptor["move_count"]), expected_batch_count=int(descriptor["move_count"]),
            )
        result.update(extra)
        return result

    @staticmethod
    def _durably_committed_move_count(
        conn: sqlite3.Connection, operation_id: str
    ) -> int:
        row = conn.execute(
            "SELECT COUNT(*) FROM main.guarded_operation_checkpoints "
            "WHERE operation_id=? AND checkpoint_type='committed'",
            (operation_id,),
        ).fetchone()
        return 0 if row is None else int(row[0])

    def _durable_failure_result(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        descriptor: Mapping[str, Any],
        error: BaseException,
        fallback: str,
    ) -> dict[str, Any]:
        operation = self._checkpoint_module(conn).inspect_guarded_operation(conn, operation_id)
        committed = self._durably_committed_move_count(conn, operation_id)
        return self._result(
            "blocked",
            descriptor=descriptor,
            operation_id=operation_id,
            lifecycle=operation["lifecycle"],
            head_checkpoint_type=operation["head_checkpoint_type"],
            head_batch_number=operation["head_batch_number"],
            files_moved=committed,
            database_written=committed > 0,
            failure_classification=_classification(error, fallback),
        )

    def preview(self, request: ManagedFileMoveRequest) -> dict[str, Any]:
        try:
            options = _options(request)
            manifest = load_move_manifest(Path(request.manifest_path))
            with _ConfigurationLease(request.config_path) as lease:
                assert lease.config is not None and lease.evidence is not None
                descriptor, checkpoint = self._descriptor(
                    Path(request.database_path),
                    manifest,
                    lease.config,
                    options,
                    configuration_evidence=lease.evidence,
                )
                if not descriptor["asset_identity_schema"]["schema_ready"] or not descriptor["checkpoint_schema"]["schema_ready"]:
                    return self._result("blocked", descriptor=descriptor, failure_classification="schema_not_ready")
                if descriptor["target"]["profile_database_match"] is not True:
                    return self._result("blocked", descriptor=descriptor, failure_classification="target_profile_mismatch")
                return self._result("preview", descriptor=descriptor)
        except (OSError, sqlite3.Error, ValueError, ManagedFileMoveError, GuardedOperationCheckpointError, checkpoint_v2.GuardedOperationCheckpointError) as exc:
            return self._result("blocked", failure_classification=_classification(exc, "preview_inspection_failed"))

    @staticmethod
    def _scope(database_identity: str) -> str:
        return "managed_files:move:" + database_identity[:48]

    def _operation_for_scope(self, conn: sqlite3.Connection, scope: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT operation_id FROM main.guarded_operations WHERE protected_scope=? ORDER BY rowid DESC LIMIT 1",
            (scope,),
        ).fetchone()
        return None if row is None else self._checkpoint_module(conn).inspect_guarded_operation(conn, str(row[0]))

    def _prepared(self, conn: sqlite3.Connection, operation_id: str) -> dict[int, dict[str, Any]]:
        rows = conn.execute(
            "SELECT batch_number FROM main.guarded_operation_checkpoints WHERE operation_id=? AND checkpoint_type='prepared' ORDER BY batch_number",
            (operation_id,),
        ).fetchall()
        return {
            int(row[0]): parse_prepared_move(self._checkpoint_module(conn).retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=int(row[0])))
            for row in rows
        }

    def _filesystem_state(self, move: Mapping[str, Any]) -> str:
        source = _prepared_location_path(move, "source")
        destination = _prepared_location_path(move, "destination")
        source_details = None
        destination_details = None
        try:
            source_details = os.lstat(filesystem_io_path(source))
        except FileNotFoundError:
            pass
        try:
            destination_details = os.lstat(filesystem_io_path(destination))
        except FileNotFoundError:
            pass
        if source_details is not None and destination_details is not None:
            raise ManagedFileMoveError("recovery_source_and_destination_both_exist")
        if source_details is None and destination_details is None:
            raise ManagedFileMoveError("recovery_source_and_destination_both_absent")
        expected = move["source"]["filesystem_identity"]
        if source_details is not None:
            if _is_reparse(source_details) or not stat.S_ISREG(source_details.st_mode) or not _stat_matches(expected, source_details):
                raise ManagedFileMoveError("recovery_source_changed")
            _safe_existing_parent(Path(str(move["source"]["filesystem_root"])), source)
            if _prepared_content_sha256(move, "source") != move["source"]["content_sha256"]:
                raise ManagedFileMoveError("recovery_source_changed")
            if not _destination_absent(destination):
                raise ManagedFileMoveError("recovery_destination_exists")
            _safe_existing_parent(Path(str(move["destination"]["filesystem_root"])), destination)
            if int(source_details.st_dev) != int(os.lstat(filesystem_io_path(destination.parent)).st_dev):
                raise ManagedFileMoveError("cross_volume_move")
            return "source"
        assert destination_details is not None
        if _is_reparse(destination_details) or not stat.S_ISREG(destination_details.st_mode) or not _stat_matches(expected, destination_details):
            raise ManagedFileMoveError("recovery_destination_mismatch")
        _safe_existing_parent(Path(str(move["destination"]["filesystem_root"])), destination)
        if _prepared_content_sha256(move, "destination") != move["source"]["content_sha256"]:
            raise ManagedFileMoveError("recovery_destination_mismatch")
        return "destination"

    @staticmethod
    def _database_state(conn: sqlite3.Connection, move: Mapping[str, Any]) -> str:
        row = conn.execute(
            f"SELECT f.path,f.root_name,f.relative_path,ai.asset_id FROM main.files f JOIN main.{ASSET_IDENTITY_TABLE} ai ON ai.file_id=f.file_id WHERE f.file_id=?",
            (move["file_id"],),
        ).fetchone()
        if row is None or str(row[3]) != str(move["asset_id"]):
            raise ManagedFileMoveError("recovery_identity_mismatch")
        current = (str(row[0]), str(row[1]), str(row[2]))
        source = (str(move["source"]["stored_path"]), str(move["source"]["database_root_name"]), str(move["source"]["relative_path"]))
        destination = (str(move["destination"]["absolute_path"]), str(move["destination"]["database_root_name"]), str(move["destination"]["relative_path"]))
        if current == source:
            return "source"
        if current == destination:
            return "destination"
        raise ManagedFileMoveError("recovery_database_location_mismatch")

    def _perform_physical_rename(self, move: Mapping[str, Any]) -> None:
        source = _prepared_location_path(move, "source")
        destination = _prepared_location_path(move, "destination")
        if self._rename_no_replace is not None:
            self._rename_no_replace(source, destination)
        elif os.name == "nt":
            _windows_handle_bound_rename(
                move,
                self._critical_boundary_hook,
                self._physical_rename_completed_hook,
            )
        else:
            _rename_no_replace(source, destination)

    @staticmethod
    def _prepared_destination_requests(
        move: Mapping[str, Any],
    ) -> tuple[tuple[int, str, str], ...]:
        bindings = move["destination"].get("physical_database_bindings")
        if not isinstance(bindings, list) or not bindings:
            raise ManagedFileMoveError("prepared_physical_namespace_missing")
        return tuple(
            (
                int(move["file_id"]),
                str(binding["database_root_name"]),
                str(binding["relative_identity"]),
            )
            for binding in bindings
        )

    def _verify_operation_evidence(self, conn: Any) -> None:
        """Check any executor-specific evidence inside the checkpoint writer transaction."""

    def _apply_database_location(self, conn: sqlite3.Connection, operation_id: str, batch: int, move: Mapping[str, Any], *, deadline: float) -> int:
        payload = encode_prepared_move(move)
        effect_hash = move_effect_sha256(move)
        physical = {"moved": 0}
        def effect(effect_conn: Any) -> int:
            self._verify_operation_evidence(effect_conn)
            self._check_deadline(deadline, "mapping evidence verification")
            if self._database_state(effect_conn, move) != "source":
                raise ManagedFileMoveError("recovery_database_location_mismatch")
            if self._destination_conflicts(
                effect_conn,
                self._prepared_destination_requests(move),
            ):
                raise ManagedFileMoveError("destination_database_collision")
            filesystem_state = self._filesystem_state(move)
            if filesystem_state == "source":
                self._perform_physical_rename(move)
                if self._filesystem_state(move) != "destination":
                    raise ManagedFileMoveError("rename_postcondition_failed")
                physical["moved"] = 1
            elif filesystem_state != "destination":
                raise ManagedFileMoveError("recovery_state_contradiction")
            cursor = effect_conn.execute(
                "UPDATE main.files SET path=?,root_name=?,relative_path=?,parent_folder=?,top_folder=?,filename=?,stem=?,extension=? "
                "WHERE file_id=? AND root_name=? AND relative_path=? AND path=?",
                _location_values(move),
            )
            return int(cursor.rowcount)
        def verify(effect_conn: Any, changed: Any) -> bool:
            return changed == 1 and self._database_state(effect_conn, move) == "destination"
        checkpoint = self._checkpoint_module(conn)
        append_mapping = append_mapping_applied_checkpoint if checkpoint is checkpoint_v1 else checkpoint.append_mapping_applied_checkpoint
        append_mapping(
            conn, operation_id=operation_id, batch_number=batch,
            prepared_payload_sha256=_sha256(payload), effect_sha256=effect_hash,
            effect=effect, verify_effect=verify, deadline=deadline,
        )
        return physical["moved"]

    def _run_active(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        descriptor: Mapping[str, Any],
        *,
        db_path: Path,
        config: AppConfig,
        deadline: float,
    ) -> dict[str, Any]:
        try:
            return self._run_active_core(
                conn,
                operation_id,
                descriptor,
                db_path=db_path,
                config=config,
                deadline=deadline,
            )
        except (GuardedOperationCommitOutcomeError, checkpoint_v2.GuardedOperationCommitOutcomeError):
            raise
        except (GuardedOperationDeadlineError, checkpoint_v2.GuardedOperationDeadlineError) as exc:
            return self._durable_failure_result(
                conn,
                operation_id,
                descriptor,
                exc,
                "deadline_exceeded",
            )
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            ManagedFileMoveError,
            GuardedOperationCheckpointError,
            checkpoint_v2.GuardedOperationCheckpointError,
        ) as exc:
            return self._durable_failure_result(
                conn,
                operation_id,
                descriptor,
                exc,
                "move_apply_failed",
            )

    def _run_active_core(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        descriptor: Mapping[str, Any],
        *,
        db_path: Path,
        config: AppConfig,
        deadline: float,
    ) -> dict[str, Any]:
        operation = self._checkpoint_module(conn).inspect_guarded_operation(conn, operation_id, deadline=deadline)
        if not operation["chain_valid"]:
            raise ManagedFileMoveError("checkpoint_chain_invalid")
        expected = int(operation["expected_batch_count"])
        while operation["lifecycle"] == "active":
            self._check_deadline(deadline, "active stage")
            self._checkpoint_boundary(operation)
            head = str(operation["head_checkpoint_type"])
            batch = int(operation["head_batch_number"])
            if head in {"initialized", "committed"}:
                if head == "committed" and batch == expected:
                    def terminal(read_conn: Any) -> bool:
                        self._verify_operation_evidence(read_conn)
                        try:
                            if _database_fact_digests(read_conn) != descriptor["database_facts"]:
                                return False
                            self._validate_prepared_root_bindings(
                                db_path, config, descriptor["moves"]
                            )
                            destination_requests = _physical_namespace_bindings(
                                db_path,
                                config,
                                descriptor["moves"],
                                prepared_file_ids={
                                    int(move["file_id"]) for move in descriptor["moves"]
                                },
                            )
                            if self._destination_conflicts(read_conn, destination_requests):
                                return False
                            return all(
                                self._database_state(read_conn, move) == "destination"
                                and self._filesystem_state(move) == "destination"
                                for move in descriptor["moves"]
                            )
                        except (OSError, ValueError, ManagedFileMoveError, sqlite3.Error):
                            return False
                    try:
                        checkpoint = self._checkpoint_module(conn)
                        complete = complete_guarded_operation if checkpoint is checkpoint_v1 else checkpoint.complete_guarded_operation
                        complete(
                            conn, operation_id=operation_id,
                            effect_sha256=_sha256(b"managed-file-move-complete.v1"),
                            terminal_predicate=terminal, deadline=deadline,
                        )
                    except (GuardedOperationPreconditionError, checkpoint_v2.GuardedOperationPreconditionError) as exc:
                        return self._durable_failure_result(
                            conn,
                            operation_id,
                            descriptor,
                            exc,
                            "terminal_precondition_failed",
                        )
                    break
                next_batch = batch + 1
                move = descriptor["moves"][next_batch - 1]
                payload = encode_prepared_move(move)
                self._checkpoint_module(conn).append_prepared_checkpoint(
                    conn, operation_id=operation_id, batch_number=next_batch,
                    payload=payload, pair_count=1, range_start_file_id=int(move["file_id"]),
                    range_end_file_id=int(move["file_id"]), effect_sha256=move_effect_sha256(move),
                    deadline=deadline,
                )
            elif head == "prepared":
                move = parse_prepared_move(self._checkpoint_module(conn).retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=batch, deadline=deadline))
                filesystem_state = self._filesystem_state(move)
                database_state = self._database_state(conn, move)
                if database_state == "destination" and filesystem_state != "destination":
                    raise ManagedFileMoveError("recovery_database_ahead_of_filesystem")
                if database_state == "source":
                    self._apply_database_location(
                        conn, operation_id, batch, move, deadline=deadline
                    )
                else:
                    raise ManagedFileMoveError("checkpoint_database_state_contradiction")
            elif head == "mapping_applied":
                move = parse_prepared_move(self._checkpoint_module(conn).retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=batch, deadline=deadline))
                if self._filesystem_state(move) != "destination" or self._database_state(conn, move) != "destination":
                    raise ManagedFileMoveError("mapping_applied_effect_mismatch")
                self._checkpoint_module(conn).append_committed_checkpoint(
                    conn, operation_id=operation_id, batch_number=batch,
                    effect_sha256=move_effect_sha256(move), deadline=deadline,
                )
            else:
                raise ManagedFileMoveError("unexpected_operation_head")
            operation = self._checkpoint_module(conn).inspect_guarded_operation(conn, operation_id, deadline=deadline)
        operation = self._checkpoint_module(conn).inspect_guarded_operation(conn, operation_id, deadline=deadline)
        committed = self._durably_committed_move_count(conn, operation_id)
        return self._result(
            "complete" if operation["lifecycle"] == "complete" else "active",
            descriptor=descriptor, operation_id=operation_id, lifecycle=operation["lifecycle"],
            head_checkpoint_type=operation["head_checkpoint_type"], files_moved=committed,
            database_written=committed > 0,
        )

    def apply(self, request: ManagedFileMoveRequest) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _options(request)
            authorized = _normalized_hash(request.preview_digest)
            if request.acknowledgement != MOVE_ACKNOWLEDGEMENT:
                return self._result("blocked", failure_classification="acknowledgement_invalid")
            manifest = load_move_manifest(Path(request.manifest_path))
            with _ConfigurationLease(request.config_path) as lease:
                assert lease.config is not None and lease.evidence is not None
                descriptor, checkpoint = self._descriptor(
                    Path(request.database_path), manifest, lease.config, options,
                    configuration_evidence=lease.evidence,
                )
                if _digest(descriptor) != authorized:
                    return self._result("blocked", descriptor=descriptor, failure_classification="stale_preview")
                if descriptor["target"]["profile_database_match"] is not True:
                    return self._result("blocked", descriptor=descriptor, failure_classification="target_profile_mismatch")
                deadline = self._clock() + int(options["timeout_seconds"])
                with closing(_open_writer(Path(request.database_path))) as conn:
                    self._checkpoint_module(conn)._install_deny_functions(conn)
                    self._checkpoint_module(conn).require_guarded_operation_checkpoint_schema(conn)
                    scope = self._scope(str(checkpoint["database_identity_sha256"]))
                    existing = self._operation_for_scope(conn, scope)
                    if existing is not None and existing["lifecycle"] == "active":
                        return self._result("blocked", descriptor=descriptor, operation_id=existing["operation_id"], failure_classification="active_operation_requires_resume")
                    operation_id = request.operation_id or str(uuid.uuid4())
                    def initialization_precondition(read_conn: Any) -> bool:
                        try:
                            if _database_fact_digests(read_conn) != descriptor["database_facts"]:
                                return False
                            destination_requests: list[tuple[int, str, str]] = []
                            for move in descriptor["moves"]:
                                if self._database_state(read_conn, move) != "source":
                                    return False
                                destination_requests.extend(
                                    self._prepared_destination_requests(move)
                                )
                            return not self._destination_conflicts(read_conn, destination_requests)
                        except ManagedFileMoveError:
                            return False
                    self._initialize_move_operation(
                        conn, request, descriptor, lease.config,
                        scope=scope, operation_id=operation_id, authorized=authorized,
                        precondition=initialization_precondition, deadline=deadline,
                    )
                    return self._run_active(
                        conn,
                        operation_id,
                        descriptor,
                        db_path=Path(request.database_path),
                        config=lease.config,
                        deadline=deadline,
                    )
        except (GuardedOperationCommitOutcomeError, checkpoint_v2.GuardedOperationCommitOutcomeError) as exc:
            return self._result("indeterminate", failure_classification=exc.classification)
        except (GuardedOperationDeadlineError, checkpoint_v2.GuardedOperationDeadlineError):
            return self._result("blocked", failure_classification="deadline_exceeded")
        except (OSError, sqlite3.Error, ValueError, ManagedFileMoveError, GuardedOperationCheckpointError, checkpoint_v2.GuardedOperationCheckpointError) as exc:
            return self._result("blocked", failure_classification=_classification(exc, "move_apply_failed"))

    def resume(self, request: ManagedFileMoveRequest) -> dict[str, Any]:
        try:
            options = _options(request)
            authorized = _normalized_hash(request.preview_digest)
            if request.acknowledgement != MOVE_ACKNOWLEDGEMENT or type(request.operation_id) is not str:
                return self._result("blocked", failure_classification="invalid_resume_request")
            manifest = load_move_manifest(Path(request.manifest_path))
            deadline = self._clock() + int(options["timeout_seconds"])
            with _ConfigurationLease(request.config_path) as lease:
                assert lease.config is not None and lease.evidence is not None
                with closing(_open_writer(Path(request.database_path))) as conn:
                    self._checkpoint_module(conn)._install_deny_functions(conn)
                    operation = self._resume_move_operation(conn, request, authorized, deadline)
                    if int(operation["expected_batch_count"]) != len(manifest):
                        return self._result("blocked", operation_id=request.operation_id, failure_classification="resume_manifest_mismatch")
                    prepared = self._prepared(conn, request.operation_id)
                    descriptor, _checkpoint = self._descriptor(
                        Path(request.database_path), manifest, lease.config, options,
                        configuration_evidence=lease.evidence, prepared=prepared,
                    )
                    if _digest(descriptor) != authorized:
                        return self._result("blocked", descriptor=descriptor, operation_id=request.operation_id, failure_classification="relevant_state_drift")
                    if operation["lifecycle"] == "complete":
                        return self._result("already_complete", descriptor=descriptor, operation_id=request.operation_id, lifecycle="complete")
                    if operation["lifecycle"] != "active":
                        return self._result("blocked", descriptor=descriptor, operation_id=request.operation_id, failure_classification="operation_not_active")
                    return self._run_active(
                        conn,
                        request.operation_id,
                        descriptor,
                        db_path=Path(request.database_path),
                        config=lease.config,
                        deadline=deadline,
                    )
        except (GuardedOperationCommitOutcomeError, checkpoint_v2.GuardedOperationCommitOutcomeError) as exc:
            return self._result("indeterminate", operation_id=request.operation_id, failure_classification=exc.classification)
        except (GuardedOperationDeadlineError, checkpoint_v2.GuardedOperationDeadlineError):
            return self._result("blocked", operation_id=request.operation_id, failure_classification="deadline_exceeded")
        except (OSError, sqlite3.Error, ValueError, ManagedFileMoveError, GuardedOperationCheckpointError, checkpoint_v2.GuardedOperationCheckpointError) as exc:
            return self._result("blocked", operation_id=request.operation_id, failure_classification=_classification(exc, "move_resume_failed"))


def _rename_no_replace(source: Path, destination: Path) -> None:
    """Non-Windows atomic no-replace fallback; Windows uses retained handles."""
    if os.name == "nt":
        raise ManagedFileMoveError("handle_bound_rename_required")
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise ManagedFileMoveError("atomic_no_replace_rename_unavailable")
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
