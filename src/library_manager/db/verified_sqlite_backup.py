"""Operation-neutral, fail-closed verified SQLite backup mechanics.

The engine performs no schema installation and knows no application data model.
Callers supply destination policy plus source and logical-verification callbacks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping

from library_manager.path_identity import canonical_absolute_path_key, path_is_equal_or_beneath


BACKUP_HASH_CHUNK_SIZE = 1024 * 1024
BACKUP_PAGE_BATCH_SIZE = 64
_OWNED_TEMPORARY_BACKUP_SUFFIXES = (
    ("database", ""),
    ("wal", "-wal"),
    ("shm", "-shm"),
    ("journal", "-journal"),
)


@dataclass(frozen=True)
class VerifiedSQLiteBackupPolicy:
    """Caller-selected artifact namespace for one backup operation."""

    temporary_prefix: str
    temporary_suffix: str
    published_prefix: str
    published_suffix: str
    cleanup_version: str = "verified-sqlite-backup-temporary-cleanup.v1"
    required_false_classification_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name in (
            "temporary_prefix", "temporary_suffix", "published_prefix",
            "published_suffix", "cleanup_version",
        ):
            value = getattr(self, field_name)
            if (
                type(value) is not str or not value or not value.isascii()
                or any(character in value for character in ("/", "\\", "\x00"))
                or value.endswith((" ", "."))
            ):
                raise ValueError(f"{field_name} is not a safe artifact-name component")
        if any(
            type(field_name) is not str or not field_name
            for field_name in self.required_false_classification_fields
        ):
            raise ValueError(
                "required_false_classification_fields must contain nonempty strings"
            )


DestinationClassifier = Callable[[Path, Path], Mapping[str, Any]]
SourceEvidenceCapture = Callable[[Path, Any, float], Any]
LogicalVerifier = Callable[[Any, float], Mapping[str, Any]]
class VerifiedSQLiteBackupError(RuntimeError):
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
    sidecar_observation_errors: list[dict[str, Any]] = field(default_factory=list)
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


def _artifact_evidence_matches(
    expected: dict[str, int], observed: dict[str, int],
) -> bool:
    # Reads can update last-access time asynchronously, even after the
    # reader has closed. It is recorded for diagnosis, but is not evidence
    # that the object or its contents changed.
    return (
        {key: value for key, value in expected.items() if key != "atime_ns"}
        == {key: value for key, value in observed.items() if key != "atime_ns"}
    )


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
        and _artifact_evidence_matches(
            observation.stat_evidence, _artifact_stat_evidence(details)
        )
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
        and _artifact_evidence_matches(
            seal.stat_evidence, _artifact_stat_evidence(details)
        )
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


def _windows_handle_identity(handle: Any) -> dict[str, int]:
    """Read the stable identity of an open Windows file handle."""
    import ctypes
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation_time", _FileTime),
            ("access_time", _FileTime),
            ("write_time", _FileTime),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("link_count", wintypes.DWORD),
            ("file_index_high", wintypes.DWORD),
            ("file_index_low", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_information = kernel32.GetFileInformationByHandle
    get_information.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    get_information.restype = wintypes.BOOL
    information = _ByHandleFileInformation()
    if not get_information(handle, ctypes.byref(information)):
        error = ctypes.get_last_error()
        raise OSError(error, "GetFileInformationByHandle failed")
    return {
        "device": int(information.volume_serial),
        "inode": int(
            (int(information.file_index_high) << 32)
            | int(information.file_index_low)
        ),
        "file_type": stat.S_IFREG,
        "file_attributes": int(information.attributes),
        "link_count": int(information.link_count),
    }


def _open_windows_delete_handle(path: Path) -> tuple[Any, dict[str, int]]:
    """Open one exact regular file with pathname replacement blocked."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    handle = create_file(
        str(path),
        0x00010000 | 0x00000080,  # DELETE | FILE_READ_ATTRIBUTES
        0x00000001,  # FILE_SHARE_READ (deny competing data writes and replacement)
        None,
        3,  # OPEN_EXISTING
        0x00000080 | 0x00200000,  # NORMAL | OPEN_REPARSE_POINT
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        error = ctypes.get_last_error()
        raise OSError(error, "CreateFileW failed")
    try:
        return handle, _windows_handle_identity(handle)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise


def _delete_windows_handle(handle: Any) -> None:
    """Delete the object represented by one open Windows handle."""
    import ctypes
    from ctypes import wintypes

    class _FileDispositionInformation(ctypes.Structure):
        _fields_ = [("delete_file", wintypes.BOOLEAN)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_information = kernel32.SetFileInformationByHandle
    set_information.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    set_information.restype = wintypes.BOOL
    disposition = _FileDispositionInformation(1)
    if not set_information(
        handle,
        4,  # FileDispositionInfo
        ctypes.byref(disposition),
        ctypes.sizeof(disposition),
    ):
        error = ctypes.get_last_error()
        raise OSError(error, "SetFileInformationByHandle failed")


def _close_windows_handle(handle: Any) -> None:
    import ctypes

    if not ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(handle):
        error = ctypes.get_last_error()
        raise OSError(error, "CloseHandle failed")
class VerifiedSQLiteBackup:
    """Reusable SQLite copy, verification, publication, and cleanup engine."""

    def __init__(
        self,
        *,
        policy: VerifiedSQLiteBackupPolicy,
        destination_classifier: DestinationClassifier,
        clock: Callable[[], float] = time.monotonic,
        backup_page_batch_size: int = BACKUP_PAGE_BATCH_SIZE,
        hash_chunk_size: int = BACKUP_HASH_CHUNK_SIZE,
    ) -> None:
        self._policy = policy
        self._destination_classifier = destination_classifier
        self._clock = clock
        self._backup_page_batch_size = backup_page_batch_size
        self._hash_chunk_size = hash_chunk_size
    def _check_backup_deadline(self, deadline: float, stage: str) -> None:
        if self._clock() >= deadline:
            raise VerifiedSQLiteBackupError(
                "backup_deadline_exceeded", stage,
                recovery_status="failed_cleanup_proven",
            )

    @staticmethod
    def _delete_owned_artifact(
        path: Path,
        expected_identity: dict[str, int],
        expected_stat_evidence: dict[str, int] | None,
    ) -> bool:
        """Delete only the object bound to an open Windows file handle.

        Pathname deletion is deliberately unsupported here.  The handle is
        opened with write/delete sharing disabled, its identity and mutation
        evidence are rechecked after opening, and disposition uses that handle.
        This prevents a replacement at the candidate pathname from becoming
        the object removed by cleanup.
        """
        if os.name != "nt":
            return False
        handle: Any | None = None
        try:
            details = os.lstat(path)
            if (
                os.path.islink(path)
                or not stat.S_ISREG(details.st_mode)
                or int(getattr(details, "st_file_attributes", 0) or 0) & 0x400
                or int(getattr(details, "st_nlink", 0) or 0) < 1
                or (
                    expected_stat_evidence is not None
                    and "link_count" in expected_stat_evidence
                    and int(getattr(details, "st_nlink", 0) or 0)
                    != int(expected_stat_evidence["link_count"])
                )
                or (
                    expected_identity != _object_identity(details)
                    and expected_identity
                    != _stable_artifact_filesystem_identity(details)
                )
                or (
                    expected_stat_evidence is not None
                    and not _artifact_evidence_matches(
                        expected_stat_evidence, _artifact_stat_evidence(details)
                    )
                )
            ):
                return False
            bound_identity = {
                **_object_identity(details),
                "link_count": int(details.st_nlink),
            }
            handle, handle_identity = _open_windows_delete_handle(path)
            if handle_identity != bound_identity:
                return False
            # Recheck the pathname evidence while the handle excludes
            # replacement and other data writers, then bind the disposition to
            # that exact handle. Metadata/link-count changes still fail closed.
            current = os.lstat(path)
            if (
                _object_identity(current) != _object_identity(details)
                or int(current.st_nlink) != bound_identity["link_count"]
                or (
                    expected_stat_evidence is not None
                    and not _artifact_evidence_matches(
                        expected_stat_evidence, _artifact_stat_evidence(current)
                    )
                )
                or _windows_handle_identity(handle) != bound_identity
            ):
                return False
            _delete_windows_handle(handle)
            return True
        except BaseException:
            return False
        finally:
            if handle is not None:
                try:
                    _close_windows_handle(handle)
                except BaseException:
                    pass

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
        role = "reservation"
        try:
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity is not proven")
            for artifact in reservation.owned_temporary_artifacts[1:]:
                role = artifact.role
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
            reservation.runtime_state.sidecar_observation_errors.append(
                {"stage": "before_connection_close", "artifact_role": role,
                 "reason": "sidecar_observation_unproven"}
            )
            return ()
        return tuple(sealed)

    def _validate_sidecars_after_connection_close(
        self,
        reservation: _BackupReservation,
        sealed: tuple[_OwnedTemporarySidecarObservation, ...],
    ) -> None:
        """Accept close-time disappearance or the same sealed object."""

        role = "reservation"
        changed_fields: list[str] = []
        try:
            if not self._cleanup_parent_is_proven(reservation):
                raise OSError("backup parent identity is not proven")
            for observation in sealed:
                role = observation.role
                changed_fields = []
                try:
                    details = os.lstat(observation.path)
                except FileNotFoundError:
                    continue
                current_evidence = _artifact_stat_evidence(details)
                changed_fields = sorted(
                    key for key in current_evidence.keys() | observation.stat_evidence.keys()
                    if current_evidence.get(key) != observation.stat_evidence.get(key)
                )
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
            reservation.runtime_state.sidecar_observation_errors.append(
                {"stage": "after_connection_close", "artifact_role": role,
                 "reason": "sidecar_seal_unproven", "changed_fields": changed_fields}
            )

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
            reservation.runtime_state.sidecar_observation_errors.append(
                {"stage": "after_connection_close", "artifact_role": "database",
                 "reason": "temporary_database_identity_unproven"}
            )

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
            raise VerifiedSQLiteBackupError(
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
                    "sidecar_observation_errors": state.sidecar_observation_errors,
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
            except BaseException as exc:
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
            except BaseException as exc:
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
            raise VerifiedSQLiteBackupError(
                "backup_deadline_exceeded", stage, recovery_status="failed_cleanup_proven"
            ) from exc

    def _revalidate_backup_reservation(self, reservation: _BackupReservation) -> None:
        if not self._reservation_namespace_is_proven(reservation):
            raise VerifiedSQLiteBackupError(
                "backup_reservation_evidence_changed",
                "temporary_created",
                recovery_status="failed_cleanup_unproven",
            )
        if _has_reparse_component(reservation.parent):
            raise VerifiedSQLiteBackupError("backup_parent_reparse_detected", "temporary_created", recovery_status="failed_cleanup_proven")
        if reservation.parent.resolve(strict=True) != reservation.resolved_parent:
            raise VerifiedSQLiteBackupError("backup_parent_replaced", "temporary_created", recovery_status="failed_cleanup_proven")
        if _object_identity(os.lstat(reservation.parent)) != reservation.parent_identity:
            raise VerifiedSQLiteBackupError("backup_parent_replaced", "temporary_created", recovery_status="failed_cleanup_proven")
        if os.path.lexists(reservation.final_path):
            raise VerifiedSQLiteBackupError("backup_destination_collision", "temporary_created", recovery_status="failed_cleanup_proven")
        if (
            not os.path.lexists(reservation.temporary_path)
            or _object_identity(os.lstat(reservation.temporary_path)) != reservation.temporary_identity
        ):
            raise VerifiedSQLiteBackupError("backup_temporary_replaced", "temporary_created", recovery_status="failed_cleanup_unproven")

    @staticmethod
    def _owned_temporary_paths(temporary: Path) -> tuple[tuple[str, Path], ...]:
        return tuple(
            (role, Path(str(temporary) + suffix))
            for role, suffix in _OWNED_TEMPORARY_BACKUP_SUFFIXES
        )

    def _reservation_namespace_is_proven(
        self, reservation: _BackupReservation
    ) -> bool:
        nonce = reservation.artifact_nonce
        if (
            len(nonce) != 32
            or nonce != nonce.lower()
            or any(character not in "0123456789abcdef" for character in nonce)
        ):
            return False
        expected_parent = Path(os.path.abspath(reservation.parent))
        expected_temporary = expected_parent / (
            f"{self._policy.temporary_prefix}{nonce}{self._policy.temporary_suffix}"
        )
        expected_final = expected_parent / (
            f"{self._policy.published_prefix}{nonce}{self._policy.published_suffix}"
        )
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
                for key in self._policy.required_false_classification_fields
            )
        ):
            return False
        expected_artifacts = self._owned_temporary_paths(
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

    def _cleanup_parent_is_proven(
        self, reservation: _BackupReservation
    ) -> bool:
        try:
            if not self._reservation_namespace_is_proven(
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

    def _cleanup_unreserved_temporary(
        self,
        *,
        parent: Path,
        resolved_parent: Path,
        parent_identity: dict[str, int],
        temporary: Path,
        temporary_identity: dict[str, int] | None,
    ) -> tuple[str, dict[str, Any]]:
        """Clean a main file created before reservation construction finished."""
        evidence: dict[str, Any] = {
            "cleanup_version": self._policy.cleanup_version,
            "candidate_count": 1,
            "removed_roles": [],
            "proven_absent_roles": [],
            "failures": [],
            "diagnostics_truncated": False,
        }

        def fail(reason: str) -> None:
            evidence["failures"].append(
                {"artifact_role": "database", "reason": reason}
            )

        try:
            if (
                _has_reparse_component(parent)
                or parent.resolve(strict=True) != resolved_parent
                or _object_identity(os.lstat(parent)) != parent_identity
            ):
                fail("parent_or_namespace_evidence_unproven")
            elif not os.path.lexists(temporary):
                evidence["proven_absent_roles"].append("database")
            elif temporary_identity is None:
                fail("ownership_identity_unproven")
            elif not self._delete_owned_artifact(
                temporary, temporary_identity, None
            ):
                fail("identity_bound_remove_unavailable")
            elif os.path.lexists(temporary):
                fail("removal_not_proven")
            else:
                evidence["removed_roles"].append("database")
        except BaseException:
            fail("cleanup_internal_failure")

        status = (
            "failed_cleanup_proven"
            if not evidence["failures"]
            else "failed_cleanup_unproven"
        )
        evidence["status"] = status
        evidence["removed_count"] = len(evidence["removed_roles"])
        evidence["proven_absent_count"] = len(evidence["proven_absent_roles"])
        evidence["failure_count"] = len(evidence["failures"])
        return status, evidence

    def _reserve_backup_destination(
        self,
        source: Path,
        directory: Path,
        *,
        deadline: float | None = None,
        classification: Mapping[str, Any] | None = None,
    ) -> _BackupReservation:
        classification_supplied = classification is not None
        if deadline is not None:
            self._check_backup_deadline(
                deadline,
                "destination_classification"
                if classification is None
                else "destination_reservation",
            )
        if classification is None:
            classification = dict(self._destination_classifier(source, directory))
        else:
            classification = dict(classification)
        if deadline is not None:
            self._check_backup_deadline(
                deadline,
                "destination_reservation"
                if classification_supplied
                else "destination_classification",
            )
        parent = Path(classification["lexical_absolute_parent"])
        if deadline is not None:
            self._check_backup_deadline(deadline, "destination_validation")
        resolved_parent = parent.resolve(strict=True)
        parent_identity = _object_identity(os.lstat(parent))
        if deadline is not None:
            self._check_backup_deadline(deadline, "destination_validation")
        reservation: _BackupReservation | None = None
        temporary: Path | None = None
        temporary_identity: dict[str, int] | None = None
        for _ in range(32):
            if deadline is not None:
                self._check_backup_deadline(deadline, "destination_reservation")
            artifact_nonce = secrets.token_hex(16)
            temporary_identity = None
            temporary = parent / (
                f"{self._policy.temporary_prefix}{artifact_nonce}{self._policy.temporary_suffix}"
            )
            final = parent / (
                f"{self._policy.published_prefix}{artifact_nonce}{self._policy.published_suffix}"
            )
            owned_paths = self._owned_temporary_paths(temporary)
            if os.path.lexists(final) or any(
                os.path.lexists(path) for _role, path in owned_paths
            ):
                continue
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_BINARY", 0) or 0)
            flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
            try:
                try:
                    descriptor = os.open(temporary, flags, 0o600)
                except FileExistsError:
                    continue
                try:
                    temporary_identity = _object_identity(os.fstat(descriptor))
                finally:
                    os.close(descriptor)
                if deadline is not None:
                    self._check_backup_deadline(deadline, "destination_reservation")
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
                if deadline is not None:
                    self._check_backup_deadline(deadline, "destination_reservation")
                return reservation
            except BaseException as exc:
                if reservation is not None:
                    cleanup_evidence: dict[str, Any] = {}
                    cleanup = self._cleanup_backup_temporary(
                        reservation, diagnostics=cleanup_evidence
                    )
                    # Reservation construction acquired ownership before its
                    # final revalidation failed.  Preserve the cleanup
                    # evidence instead of letting the outer lifecycle treat
                    # the reservation as if no candidate had ever existed.
                    if isinstance(exc, VerifiedSQLiteBackupError):
                        evidence = dict(exc.evidence)
                        evidence["temporary_cleanup"] = cleanup_evidence
                        raise VerifiedSQLiteBackupError(
                            exc.classification,
                            exc.state,
                            recovery_status=cleanup,
                            evidence=evidence,
                        ) from exc
                    raise VerifiedSQLiteBackupError(
                        "backup_temporary_reservation_failed",
                        "preflight_validated",
                        recovery_status=cleanup,
                        evidence={"temporary_cleanup": cleanup_evidence},
                    ) from exc
                elif temporary is not None:
                    cleanup, evidence = self._cleanup_unreserved_temporary(
                        parent=parent,
                        resolved_parent=resolved_parent,
                        parent_identity=parent_identity,
                        temporary=temporary,
                        temporary_identity=temporary_identity,
                    )
                    if cleanup != "failed_cleanup_proven":
                        raise VerifiedSQLiteBackupError(
                            "backup_temporary_reservation_failed",
                            "preflight_validated",
                            recovery_status=cleanup,
                            evidence={"temporary_cleanup": evidence},
                        )
                raise
        raise VerifiedSQLiteBackupError("backup_name_reservation_exhausted", "not_started", recovery_status="failed_cleanup_proven")

    def _cleanup_backup_temporary(
        self,
        reservation: _BackupReservation | None,
        *,
        diagnostics: dict[str, Any] | None = None,
        published_stat_evidence: dict[str, int] | None = None,
    ) -> str:
        """Remove only containment- and ownership-proven temporary artifacts.

        Publication may explicitly supply the verified two-link seal to retire
        the temporary name. Failure cleanup cannot remove that name.
        """

        cleanup_evidence: dict[str, Any] = {
            "cleanup_version": self._policy.cleanup_version,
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
                if published_stat_evidence is not None:
                    if (
                        not published_identity_present
                        or published_stat_evidence.get("link_count") != 2
                        or not _artifact_evidence_matches(
                            published_stat_evidence,
                            _artifact_stat_evidence(os.lstat(reservation.final_path)),
                        )
                    ):
                        fail("reservation", "published_backup_identity_unproven")
                elif published_identity_present:
                    fail("reservation", "published_backup_identity_present")
                if not cleanup_evidence["failures"]:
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
                        published_database = (
                            artifact.role == "database"
                            and published_stat_evidence is not None
                        )
                        if (
                            os.path.islink(artifact.path)
                            or not stat.S_ISREG(details.st_mode)
                            or int(getattr(details, "st_file_attributes", 0) or 0)
                            & 0x400
                            or int(getattr(details, "st_nlink", 0) or 0)
                            != (2 if published_database else 1)
                        ):
                            fail(artifact.role, "artifact_identity_ambiguous")
                            continue
                        if artifact.role == "database":
                            observed_identity = _artifact_stat_evidence(details)
                            expected_identity = (
                                published_stat_evidence if published_database
                                else reservation.runtime_state.temporary_database_stat_evidence
                            )
                            if (
                                expected_identity is None
                                or artifact.reserved_identity
                                != _object_identity(details)
                                or not _artifact_evidence_matches(
                                    expected_identity, observed_identity
                                )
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
                        if published_database and not _artifact_evidence_matches(
                            published_stat_evidence,
                            _artifact_stat_evidence(os.lstat(reservation.final_path)),
                        ):
                            fail(artifact.role, "published_backup_identity_unproven")
                            continue
                        if (
                            not self._cleanup_parent_is_proven(reservation)
                            or artifact.path.parent != reservation.parent
                            or canonical_absolute_path_key(artifact.path)
                            != artifact.canonical_path_key
                        ):
                            fail(artifact.role, "containment_revalidation_failed")
                            continue
                        if not self._delete_owned_artifact(
                            artifact.path,
                            artifact.reserved_identity
                            if artifact.role == "database"
                            else sealed_observation.stable_filesystem_identity,
                            observed_identity,
                        ):
                            fail(artifact.role, "identity_bound_remove_unavailable")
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
                raise VerifiedSQLiteBackupError("backup_temporary_replaced", "temporary_created", recovery_status="failed_cleanup_unproven")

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

    def _capture_source_evidence(
        self,
        source: Path,
        reservation: _BackupReservation,
        deadline: float,
        capture: SourceEvidenceCapture,
    ) -> Any:
        connection = self._backup_connection(
            source, "ro", deadline, "source_identity", reservation=reservation
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            evidence = capture(source, connection, deadline)
        finally:
            self._close_backup_connection(connection, reservation)
        self._require_backup_retirement_proven(reservation, "source_identity")
        return evidence

    def _verify_backup(
        self,
        reservation: _BackupReservation,
        deadline: float,
        verifier: LogicalVerifier,
        *,
        immutable: bool = False,
    ) -> dict[str, Any]:
        """Verify generic SQLite mechanics, then invoke caller-owned checks."""

        self._check_backup_deadline(deadline, "logical_verification")
        self._revalidate_backup_reservation(reservation)
        flags = os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0)
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(reservation.temporary_path, flags)
        try:
            if _object_identity(os.fstat(descriptor)) != reservation.temporary_identity:
                raise VerifiedSQLiteBackupError(
                    "backup_temporary_replaced",
                    "copied",
                    recovery_status="failed_cleanup_unproven",
                )
            header = os.read(descriptor, 16)
        finally:
            os.close(descriptor)
        if header != b"SQLite format 3\x00":
            raise VerifiedSQLiteBackupError(
                "backup_header_invalid",
                "copied",
                recovery_status="failed_cleanup_proven",
            )

        connection = self._backup_connection(
            reservation.temporary_path,
            "ro",
            deadline,
            "logical_verification",
            reservation=reservation,
            immutable=immutable,
        )
        caller_evidence: Mapping[str, Any] | None = None
        try:
            connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise VerifiedSQLiteBackupError(
                    "backup_integrity_failed",
                    "copied",
                    recovery_status="failed_cleanup_proven",
                )
            caller_evidence = verifier(connection, deadline)
            if not isinstance(caller_evidence, Mapping):
                raise TypeError("logical verifier must return a mapping")
        except sqlite3.OperationalError as exc:
            self._raise_backup_sqlite_error_if_expired(
                exc, deadline, "logical_verification"
            )
            raise
        finally:
            self._close_backup_connection(
                connection, reservation, observe_temporary_sidecars=True
            )
        self._require_backup_retirement_proven(reservation, "logical_verification")
        self._check_backup_deadline(deadline, "logical_verification")

        reopen = self._backup_connection(
            reservation.temporary_path,
            "ro",
            deadline,
            "reopen_verification",
            reservation=reservation,
            immutable=immutable,
        )
        try:
            reopen.execute("SELECT 1").fetchone()
            self._check_backup_deadline(deadline, "reopen_verification")
        finally:
            self._close_backup_connection(
                reopen, reservation, observe_temporary_sidecars=True
            )
        self._require_backup_retirement_proven(reservation, "reopen_verification")
        return {
            "sqlite_header_valid": True,
            "integrity_check_ok": True,
            **dict(caller_evidence or {}),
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
                raise VerifiedSQLiteBackupError(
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
                raise VerifiedSQLiteBackupError(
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
            raise VerifiedSQLiteBackupError(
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
            raise VerifiedSQLiteBackupError(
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
            raise VerifiedSQLiteBackupError(
                "backup_publication_seal_mismatch",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        # Rehash immediately before publication and capture the final stat
        # seal. Read-access timestamps remain diagnostic; identity, mutation
        # metadata and the content hash bind the object.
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
            raise VerifiedSQLiteBackupError(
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
            raise VerifiedSQLiteBackupError(
                "backup_publication_seal_mismatch",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        try:
            os.link(reservation.temporary_path, reservation.final_path, follow_symlinks=False)
        except FileExistsError as exc:
            raise VerifiedSQLiteBackupError("backup_destination_collision", "hashed", recovery_status="failed_cleanup_proven") from exc
        except OSError as exc:
            raise VerifiedSQLiteBackupError("backup_publication_failed", "hashed", recovery_status="failed_cleanup_proven") from exc
        temporary_after_link = os.lstat(reservation.temporary_path)
        final_after_link = os.lstat(reservation.final_path)
        if (
            _object_identity(temporary_after_link) != reservation.temporary_identity
            or _object_identity(final_after_link) != reservation.temporary_identity
            or not _artifact_evidence_matches(
                _artifact_stat_evidence(temporary_after_link),
                _artifact_stat_evidence(final_after_link),
            )
        ):
            raise VerifiedSQLiteBackupError("backup_published_identity_mismatch", "hashed", recovery_status="failed_cleanup_unproven")
        post_link_temporary_evidence = _artifact_stat_evidence(
            temporary_after_link
        )
        post_link_final_evidence = _artifact_stat_evidence(final_after_link)
        directory_fsync = self._fsync_backup_directory(reservation.parent)
        self._require_backup_retirement_proven(reservation, "publication_unlink")
        if (
            not _artifact_evidence_matches(
                post_link_temporary_evidence,
                _artifact_stat_evidence(os.lstat(reservation.temporary_path)),
            )
            or not _artifact_evidence_matches(
                post_link_final_evidence,
                _artifact_stat_evidence(os.lstat(reservation.final_path)),
            )
        ):
            raise VerifiedSQLiteBackupError(
                "backup_published_evidence_changed",
                "hashed",
                recovery_status="failed_cleanup_unproven",
            )
        temporary_cleanup: dict[str, Any] = {}
        self._cleanup_backup_temporary(
            reservation,
            diagnostics=temporary_cleanup,
            published_stat_evidence=post_link_temporary_evidence,
        )
        temporary_cleanup["status"] = (
            "incomplete" if temporary_cleanup["failures"] else "complete"
        )
        return {
            "backup_state": "published_verified",
            "name": reservation.final_path.name,
            "sha256": hash_evidence["sha256"],
            "size_bytes": hash_evidence["size_bytes"],
            "logical_verification": hash_evidence["logical_verification"],
            "directory_fsync": directory_fsync,
            "connection_retirement_proven": True,
            "cleanup_complete": not temporary_cleanup["failures"],
            "cleanup_state": temporary_cleanup["status"],
            "temporary_cleanup": temporary_cleanup,
        }

    def validate_destination(
        self,
        source: Path,
        directory: Path,
        *,
        deadline: float | None = None,
        classification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run caller policy and generic structural checks without reserving."""

        if deadline is not None:
            self._check_backup_deadline(deadline, "destination_classification")
        if classification is None:
            classification = dict(self._destination_classifier(source, directory))
        else:
            classification = dict(classification)
        if deadline is not None:
            self._check_backup_deadline(deadline, "destination_classification")
        required = (
            "lexical_absolute_parent",
            "canonical_parent_key",
            "resolved_parent",
            "parent_filesystem_identity",
            "parent_reparse_free",
            "allowed",
        )
        if any(key not in classification for key in required):
            raise VerifiedSQLiteBackupError(
                "backup_preflight_rejected",
                "not_started",
                recovery_status="failed_cleanup_proven",
            )
        if (
            classification["allowed"] is not True
            or classification["parent_reparse_free"] is not True
            or any(
                classification.get(key) is not False
                for key in self._policy.required_false_classification_fields
            )
        ):
            raise VerifiedSQLiteBackupError(
                "backup_preflight_rejected",
                "not_started",
                recovery_status="failed_cleanup_proven",
            )
        if deadline is not None:
            self._check_backup_deadline(deadline, "destination_validation")
        return classification

    def _published_durable_state(
        self, reservation: _BackupReservation | None
    ) -> str:
        if reservation is None or not os.path.lexists(reservation.final_path):
            return "absent"
        try:
            details = os.lstat(reservation.final_path)
            if (
                stat.S_ISREG(details.st_mode)
                and not os.path.islink(reservation.final_path)
                and _object_identity(details) == reservation.temporary_identity
            ):
                return "published"
        except OSError:
            pass
        return "ambiguous"

    @staticmethod
    def _published_identity_observation(
        reservation: _BackupReservation,
    ) -> tuple[bool, dict[str, Any]]:
        expected = dict(reservation.temporary_identity)
        try:
            details = os.lstat(reservation.final_path)
            observed = _object_identity(details)
            matches = bool(
                stat.S_ISREG(details.st_mode)
                and not os.path.islink(reservation.final_path)
                and observed == expected
            )
            return matches, {
                "expected_published_identity": expected,
                "observed_published_identity": observed,
            }
        except OSError as exc:
            return False, {
                "expected_published_identity": expected,
                "published_identity_observation_error": type(exc).__name__,
            }

    def _raise_published_verification_failure(
        self,
        reservation: _BackupReservation,
        evidence: Mapping[str, Any],
    ) -> None:
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        merged = dict(evidence)
        merged.update(identity_evidence)
        merged["durable_backup_state"] = (
            "published" if matches else self._published_durable_state(reservation)
        )
        raise VerifiedSQLiteBackupError(
            "backup_postpublication_verification_failed",
            "published_verified",
            recovery_status="published_backup_retained",
            evidence=merged,
        )

    def _verify_published_backup(
        self,
        reservation: _BackupReservation,
        expected_sha256: str,
        deadline: float,
    ) -> None:
        """Reopen and hash the published name without mutating it."""

        self._check_backup_deadline(deadline, "postpublication_verification")
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        connection = self._open_published_backup(reservation, deadline)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("SELECT 1").fetchone()
        finally:
            self._close_backup_connection(connection)
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        observed_sha256 = self._capture_published_digest(reservation, deadline)
        if observed_sha256 != expected_sha256:
            self._raise_published_verification_failure(
                reservation,
                {
                    "observed_sha256": observed_sha256,
                    "expected_sha256": expected_sha256,
                },
            )

    def _open_published_backup(
        self, reservation: _BackupReservation, deadline: float
    ) -> Any:
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        connection = self._backup_connection(
            reservation.final_path,
            "ro",
            deadline,
            "postpublication_verification",
            immutable=True,
        )
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._close_backup_connection(connection)
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        return connection

    def _capture_published_digest(
        self, reservation: _BackupReservation, deadline: float
    ) -> str:
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        digest = hashlib.sha256()
        flags = os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0)
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(reservation.final_path, flags)
        try:
            if _object_identity(os.fstat(descriptor)) != reservation.temporary_identity:
                self._raise_published_verification_failure(
                    reservation,
                    {"published_descriptor_identity_mismatch": True},
                )
            while True:
                self._check_backup_deadline(deadline, "postpublication_verification")
                chunk = self._read_hash_chunk(descriptor, self._hash_chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
            if _object_identity(os.fstat(descriptor)) != reservation.temporary_identity:
                self._raise_published_verification_failure(
                    reservation,
                    {"published_descriptor_identity_changed": True},
                )
        finally:
            os.close(descriptor)
        matches, identity_evidence = self._published_identity_observation(
            reservation
        )
        if not matches:
            self._raise_published_verification_failure(
                reservation, identity_evidence
            )
        return digest.hexdigest()

    def create_verified_backup(
        self,
        source: Path,
        directory: Path,
        *,
        deadline: float,
        expected_source_evidence: Any,
        capture_source_evidence: SourceEvidenceCapture,
        logical_verifier: LogicalVerifier,
        immutable_verification: bool = False,
    ) -> dict[str, Any]:
        """Create one verified backup under an explicit absolute deadline."""

        reservation: _BackupReservation | None = None
        published: dict[str, Any] | None = None
        state = "not_started"
        try:
            classification = self.validate_destination(
                source, directory, deadline=deadline
            )
            state = "preflight_validated"
            self._check_backup_deadline(deadline, "destination_reservation")
            reservation = self._reserve_backup_destination(
                source,
                directory,
                deadline=deadline,
                classification=classification,
            )
            state = "temporary_created"
            self._check_backup_deadline(deadline, "backup_start")
            observed_source = self._capture_source_evidence(
                source, reservation, deadline, capture_source_evidence
            )
            if observed_source != expected_source_evidence:
                raise VerifiedSQLiteBackupError(
                    "source_changed_before_backup",
                    state,
                    recovery_status="failed_cleanup_proven",
                )
            state = "source_verified"
            self._copy_sqlite_backup(source, reservation, deadline)
            state = "copied"
            logical = self._verify_backup(
                reservation,
                deadline,
                logical_verifier,
                immutable=immutable_verification,
            )
            state = "logically_verified"
            hashed = self._hash_and_fsync_backup(reservation, deadline)
            hashed["logical_verification"] = logical
            state = "hashed"
            published = self._publish_backup(reservation, hashed, deadline)
            state = "published_verified"
            self._verify_published_backup(
                reservation, str(published["sha256"]), deadline
            )
            published["postpublication_verified"] = True
            return published
        except VerifiedSQLiteBackupError as exc:
            durable_state = self._published_durable_state(reservation)
            cleanup_evidence: dict[str, Any] = {}
            prior_cleanup = exc.evidence.get("temporary_cleanup")
            if (
                not isinstance(prior_cleanup, dict)
                and isinstance(published, dict)
                and isinstance(published.get("temporary_cleanup"), dict)
            ):
                prior_cleanup = published["temporary_cleanup"]
            if reservation is None and isinstance(prior_cleanup, dict):
                cleanup_evidence = dict(prior_cleanup)
                cleanup = exc.recovery_status
            else:
                cleanup = (
                    "published_backup_retained"
                    if durable_state == "published" and state == "published_verified"
                    else self._cleanup_backup_temporary(
                        reservation, diagnostics=cleanup_evidence
                    )
                )
            evidence = dict(exc.evidence)
            evidence.setdefault("backup_state", state)
            evidence["durable_backup_state"] = durable_state
            if durable_state == "published" and isinstance(published, dict):
                evidence.setdefault("name", published.get("name"))
                evidence.setdefault("published_name", published.get("name"))
                evidence.setdefault(
                    "cleanup_complete", published.get("cleanup_complete")
                )
                evidence.setdefault("cleanup_state", published.get("cleanup_state"))
            evidence["temporary_cleanup"] = cleanup_evidence
            raise VerifiedSQLiteBackupError(
                exc.classification,
                state,
                recovery_status=cleanup,
                evidence=evidence,
            ) from exc
        except BaseException as exc:
            durable_state = self._published_durable_state(reservation)
            cleanup_evidence: dict[str, Any] = {}
            if (
                durable_state == "published"
                and state == "published_verified"
                and isinstance(published, dict)
                and isinstance(published.get("temporary_cleanup"), dict)
            ):
                cleanup_evidence = dict(published["temporary_cleanup"])
                cleanup = "published_backup_retained"
            else:
                cleanup = self._cleanup_backup_temporary(
                    reservation, diagnostics=cleanup_evidence
                )
            evidence = {
                "backup_state": state,
                "durable_backup_state": durable_state,
                "temporary_cleanup": cleanup_evidence,
            }
            if durable_state == "published" and isinstance(published, dict):
                evidence["name"] = published.get("name")
                evidence["published_name"] = published.get("name")
                evidence["cleanup_complete"] = published.get("cleanup_complete")
                evidence["cleanup_state"] = published.get("cleanup_state")
            classification = {
                "not_started": "backup_preflight_rejected",
                "preflight_validated": "backup_temporary_reservation_failed",
                "temporary_created": "backup_source_open_failed",
                "source_verified": "backup_execution_failed",
                "copied": "backup_verification_failed",
                "logically_verified": "backup_hashing_failed",
                "hashed": "backup_publication_failed",
                "published_verified": "backup_postpublication_verification_failed",
            }[state]
            raise VerifiedSQLiteBackupError(
                classification,
                state,
                recovery_status=cleanup,
                evidence=evidence,
            ) from exc
