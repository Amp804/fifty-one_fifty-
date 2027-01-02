"""Fixture-scoped, verified managed move extension for Studio."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import uuid
from typing import Any, Callable, Mapping

from library_manager import managed_file_move as base, studio_move_v2
from library_manager.config import AppConfig, default_user_config_path, load_config, REPO_LOCAL_CONFIG
from library_manager.file_location import filesystem_io_path
from library_manager.path_identity import canonical_absolute_path_key, join_root_relative, path_is_equal_or_beneath

ManagedFileMoveError = base.ManagedFileMoveError
_CHUNK = 1024 * 1024
_RECEIPTS = "studio_move_receipts"
_SIDECAR_EXTENSIONS = frozenset({
    ".xmp", ".aae", ".json", ".xml", ".dop", ".pp3", ".thm", ".srt",
    ".txt", ".nfo", ".cos", ".mie", ".sidecar",
})


def detect_move_sidecars(source: Path) -> tuple[Path, ...]:
    """Find related sidecars in the source directory without reading them."""
    names = {source.stem.casefold(), source.name.casefold()}
    return tuple(sorted(
        (
            source.parent / candidate.name for candidate in filesystem_io_path(source.parent).iterdir()
            if candidate.name.casefold() != source.name.casefold()
            and candidate.suffix.casefold() in _SIDECAR_EXTENSIONS
            and candidate.stem.casefold() in names
        ),
        key=lambda path: path.name.casefold(),
    ))


def _regular_details(path: Path) -> os.stat_result:
    details = os.lstat(filesystem_io_path(path))
    if base._is_reparse(details) or not stat.S_ISREG(details.st_mode):
        raise ManagedFileMoveError("fixture_regular_file_required")
    return details


def _check_sidecars(path: Path) -> None:
    if detect_move_sidecars(path):
        raise ManagedFileMoveError("sidecar_detected")


def _overlap(left: Path, right: Path) -> bool:
    return path_is_equal_or_beneath(left, right) or path_is_equal_or_beneath(right, left)


def _normal_production_config() -> AppConfig:
    # Explicitly ignore a Studio fixture server's configuration environment.
    path = default_user_config_path()
    if not path.exists() and REPO_LOCAL_CONFIG.exists():
        path = REPO_LOCAL_CONFIG
    return load_config(path)


def _read_fixture_marker(sandbox: Path, name: str) -> tuple[dict[str, Any], str]:
    path = sandbox / name
    base._safe_existing_parent(sandbox, path)
    details = _regular_details(path)
    if details.st_nlink != 1:
        raise ManagedFileMoveError("fixture_control_file_multiple_links")
    data = filesystem_io_path(path).read_bytes()
    try:
        marker = json.loads(data)
    except (ValueError, TypeError) as exc:
        raise ManagedFileMoveError("fixture_marker_invalid") from exc
    if not isinstance(marker, dict):
        raise ManagedFileMoveError("fixture_marker_invalid")
    return marker, hashlib.sha256(data).hexdigest()


def _fixture_marker_evidence(fixture_root: Path) -> tuple[dict[str, Path], list[dict[str, str]]]:
    """Validate intentionally registered media sandboxes and marker bindings."""
    fixture_root, _ = base._safe_root(fixture_root)
    marker, digest = _read_fixture_marker(fixture_root, "studio_fixture_operations.json")
    if marker.get("schema") != "studio.fixture-file-operations.v1":
        raise ManagedFileMoveError("fixture_marker_mismatch")
    production = _normal_production_config()
    sandboxes = [fixture_root]
    evidence = [{"role": "primary", "path": str(fixture_root), "sha256": digest}]
    roots: dict[str, Path] = {}
    local = marker.get("roots")
    external = marker.get("external_roots", {})
    if not isinstance(local, dict) or not isinstance(external, dict) or not (local or external):
        raise ManagedFileMoveError("fixture_marker_invalid")
    if set(local) & set(external):
        raise ManagedFileMoveError("fixture_duplicate_root_id")
    try:
        for root_id, relative in local.items():
            if not isinstance(root_id, str) or not root_id or not isinstance(relative, str):
                raise ManagedFileMoveError("fixture_marker_invalid")
            roots[root_id], _ = base._safe_root(join_root_relative(fixture_root, relative))
        if external:
            fixture_id = marker.get("fixture_id")
            if not isinstance(fixture_id, str) or str(uuid.UUID(fixture_id)) != fixture_id:
                raise ManagedFileMoveError("fixture_marker_identity_invalid")
            for root_id, entry in external.items():
                if (
                    not isinstance(root_id, str) or not root_id or not isinstance(entry, dict)
                    or set(entry) != {"sandbox", "media"} or not isinstance(entry["sandbox"], str)
                    or not isinstance(entry["media"], str)
                ):
                    raise ManagedFileMoveError("fixture_external_root_marker_invalid")
                declared = Path(entry["sandbox"])
                if not declared.is_absolute() or declared == declared.parent:
                    raise ManagedFileMoveError("fixture_external_sandbox_invalid")
                sandbox, _ = base._safe_root(declared)
                if any(_overlap(sandbox, other) for other in sandboxes):
                    raise ManagedFileMoveError("fixture_sandbox_overlap")
                secondary, secondary_digest = _read_fixture_marker(sandbox, "studio_fixture_media.json")
                if (
                    secondary != {
                        "schema": "studio.fixture-media-root.v1",
                        "fixture_id": fixture_id,
                        "primary_fixture_root": str(fixture_root),
                        "root_id": root_id, "media": entry["media"],
                    }
                ):
                    raise ManagedFileMoveError("fixture_external_marker_mismatch")
                roots[root_id], _ = base._safe_root(join_root_relative(sandbox, entry["media"]))
                sandboxes.append(sandbox)
                evidence.append({"role": root_id, "path": str(sandbox), "sha256": secondary_digest})
    except (KeyError, TypeError, ValueError) as exc:
        raise ManagedFileMoveError("fixture_marker_invalid") from exc
    for sandbox in sandboxes:
        if (
            path_is_equal_or_beneath(production.database.production_path, sandbox)
            or any(_overlap(sandbox, Path(real.path)) for real in production.library_roots)
        ):
            raise ManagedFileMoveError("fixture_production_media_overlap")
    protected = (fixture_root / _RECEIPTS, fixture_root / "studio_operations")
    for root_id, root in roots.items():
        if any(_overlap(root, area) for area in protected):
            raise ManagedFileMoveError("fixture_control_and_media_overlap")
        if any(_overlap(root, other) for other_id, other in roots.items() if root_id != other_id):
            raise ManagedFileMoveError("fixture_media_roots_overlap")
    return roots, sorted(evidence, key=lambda item: item["role"])


def validate_fixture_marker_roots(fixture_root: Path) -> dict[str, Path]:
    """Return the exact marker-authorized media roots for the API fixture gate."""
    roots, _evidence = _fixture_marker_evidence(fixture_root)
    return roots


def _hash_file(stream: Any) -> str:
    stream.seek(0)
    digest = hashlib.sha256()
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def _object_identity(details: os.stat_result) -> dict[str, int]:
    if base._is_reparse(details) or not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise ManagedFileMoveError("transfer_artifact_unsafe")
    return {
        "device": int(details.st_dev), "inode": int(details.st_ino),
        "created_ns": int(getattr(details, "st_birthtime_ns", details.st_ctime_ns)),
    }


def _present(path: Path) -> bool:
    return not base._destination_absent(path)


def _extended_path(path: Path) -> str:
    value = str(path)
    if value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


@contextmanager
def _directory_lease(path: Path, *, add_file: bool = False):
    """Deny directory deletion/rename while a verified directory is used."""
    details = os.lstat(filesystem_io_path(path))
    if base._is_reparse(details) or not stat.S_ISDIR(details.st_mode):
        raise ManagedFileMoveError("unsafe_destination_parent")
    access = base._FILE_TRAVERSE | base._FILE_READ_ATTRIBUTES | base._SYNCHRONIZE
    if add_file:
        access |= base._FILE_LIST_DIRECTORY | base._FILE_ADD_FILE
    handle = base._create_file_handle(
        Path(_extended_path(path)), access=access,
        share=base._FILE_SHARE_READ | base._FILE_SHARE_WRITE,
        flags=base._FILE_FLAG_BACKUP_SEMANTICS | base._FILE_FLAG_OPEN_REPARSE_POINT,
        classification="destination_parent_handle_acquisition_failed",
    )
    try:
        device, inode, attributes = base._windows_handle_identity(handle)
        if attributes & 0x400 or not attributes & 0x10 or (
            device, inode
        ) != (int(details.st_dev), int(details.st_ino)):
            raise ManagedFileMoveError("destination_parent_identity_changed")
        yield handle
    finally:
        base._close_windows_handle(handle)


def _lease_directory_chain(stack: ExitStack, path: Path, *, add_file: bool = False) -> int:
    # Pin ancestor objects before opening the requested directory.
    for ancestor in reversed(path.parents):
        stack.enter_context(_directory_lease(ancestor))
    return stack.enter_context(_directory_lease(path, add_file=add_file))


@contextmanager
def _file_lease(path: Path, *, writable: bool = False, new: bool = False):
    """Retain a no-share-write/delete file object; claim new files exclusively."""
    import msvcrt
    from ctypes import wintypes

    access = base._GENERIC_READ | base._DELETE | base._SYNCHRONIZE
    if writable:
        access |= 0x40000000  # GENERIC_WRITE
    share = base._FILE_SHARE_READ
    flags = base._FILE_ATTRIBUTE_NORMAL | base._FILE_FLAG_OPEN_REPARSE_POINT
    if new:
        create = base._kernel32().CreateFileW
        create.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        create.restype = wintypes.HANDLE
        handle = create(_extended_path(path), access, share, None, 1, flags, None)
        if handle == base._INVALID_HANDLE_VALUE:
            raise ManagedFileMoveError("transfer_stage_creation_failed") from OSError(
                ctypes.get_last_error(), "exclusive stage creation failed", str(path)
            )
        handle = int(handle)
    else:
        handle = base._create_file_handle(
            Path(_extended_path(path)), access=access, share=share, flags=flags,
            classification="transfer_file_handle_acquisition_failed",
        )
    try:
        descriptor = msvcrt.open_osfhandle(
            handle, (os.O_RDWR if writable else os.O_RDONLY) | os.O_BINARY
        )
    except BaseException:
        base._close_windows_handle(handle)
        raise
    with os.fdopen(descriptor, "r+b" if writable else "rb", buffering=0) as stream:
        _object_identity(os.fstat(stream.fileno()))
        yield stream, int(msvcrt.get_osfhandle(stream.fileno()))


def _set_file_time(handle: int, timestamp_ns: int, *, creation: bool = False) -> None:
    from ctypes import wintypes

    # FILETIME counts 100 ns ticks from 1601-01-01 UTC.
    ticks = timestamp_ns // 100 + 116444736000000000
    filetime = wintypes.FILETIME(ticks & 0xffffffff, ticks >> 32)
    setter = base._kernel32().SetFileTime
    setter.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    )
    setter.restype = wintypes.BOOL
    value = ctypes.byref(filetime)
    if not setter(handle, value if creation else None, None, None if creation else value):
        raise ManagedFileMoveError("transfer_creation_time_write_failed" if creation else "transfer_mtime_write_failed")


def _delete_verified_file(handle: int) -> None:
    """Mark the exact retained source object for removal on handle close."""
    from ctypes import wintypes

    class FileDispositionInfo(ctypes.Structure):
        _fields_ = [("delete_file", wintypes.BOOLEAN)]

    disposition = FileDispositionInfo(1)
    setter = base._kernel32().SetFileInformationByHandle
    setter.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    setter.restype = wintypes.BOOL
    if not setter(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
        raise ManagedFileMoveError("transfer_source_removal_failed")


class StudioManagedMoveExecutor(base.ManagedFileMoveExecutor):
    """Fixture executor using immutable catalog effects and exact v1/v2 checkpoints."""

    def __init__(
        self, fixture_root: Path, *,
        cancelled: Callable[[], bool] | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
        volume_check: Callable[[int, int], bool] | None = None,
        transfer_hook: Callable[[str, Path, Path], None] | None = None,
        inventory: studio_move_v2.ApprovedInventory | None = None,
        plan_sha256: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.fixture_root = Path(fixture_root).absolute()
        self.receipt_root = self.fixture_root / _RECEIPTS
        self.cancelled = cancelled
        self.progress = progress
        self._volume_check = volume_check or (lambda source, destination: source == destination)
        self._transfer_hook = transfer_hook
        self._inventory = inventory
        self._plan_sha256 = plan_sha256
        self._backup_receipt = None
        self._resume_generation = None

    def _cancel_boundary(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise ManagedFileMoveError("operation_cancelled")

    def _checkpoint_boundary(self, operation: Mapping[str, Any]) -> None:
        phase = str(operation["head_checkpoint_type"])
        batch = int(operation["head_batch_number"])
        if self.progress is not None:
            self.progress({
                "phase": phase, "batch_number": batch,
                "expected_batch_count": int(operation["expected_batch_count"]),
                "files_moved": batch if phase == "committed" else max(0, batch - 1),
            })
        self._cancel_boundary()

    def _transfer_boundary(self, stage: str, move: Mapping[str, Any]) -> None:
        if self.progress is not None:
            self.progress({"phase": stage, "file_id": int(move["file_id"])})
        if self._transfer_hook is not None:
            self._transfer_hook(
                stage, base._prepared_location_path(move, "source"),
                base._prepared_location_path(move, "destination")
            )
        self._cancel_boundary()

    def _safe_fixture_file(self, path: Path) -> None:
        if not path_is_equal_or_beneath(path, self.fixture_root):
            raise ManagedFileMoveError("fixture_path_outside_sandbox")
        base._safe_existing_parent(self.fixture_root, path)
        details = _regular_details(path)
        if details.st_nlink != 1:
            raise ManagedFileMoveError("fixture_control_file_multiple_links")

    def _fixture_config(self, db_path: Path, config: AppConfig) -> list[dict[str, str]]:
        base._safe_root(self.fixture_root)
        self._safe_fixture_file(db_path)
        if canonical_absolute_path_key(db_path) != canonical_absolute_path_key(config.database.fixture_path):
            raise ManagedFileMoveError("fixture_database_config_mismatch")
        production = _normal_production_config()
        if any(
            canonical_absolute_path_key(db_path) == canonical_absolute_path_key(candidate)
            for candidate in (config.database.production_path, production.database.production_path)
        ):
            raise ManagedFileMoveError("fixture_production_database_forbidden")
        roots, evidence = _fixture_marker_evidence(self.fixture_root)
        configured = {
            root.root_id: canonical_absolute_path_key(root.path) for root in config.library_roots
        }
        if configured != {root_id: canonical_absolute_path_key(path) for root_id, path in roots.items()}:
            raise ManagedFileMoveError("fixture_marker_root_mismatch")
        for root in roots.values():
            if (
                path_is_equal_or_beneath(db_path, root)
                or path_is_equal_or_beneath(config.database.production_path, root)
            ):
                raise ManagedFileMoveError("fixture_control_and_media_overlap")
        if _present(self.receipt_root):
            base._safe_root(self.receipt_root)
        return evidence

    def _request_allowed(self, request: base.ManagedFileMoveRequest) -> dict[str, Any] | None:
        try:
            if request.profile != "fixture" or request.config_path is None:
                raise ManagedFileMoveError("studio_fixture_profile_required")
            for path in (request.database_path, request.manifest_path, request.config_path):
                self._safe_fixture_file(Path(path))
            marker, _ = _read_fixture_marker(self.fixture_root, "studio_fixture_operations.json")
            config = load_config(request.config_path)
            if (
                marker.get("schema") != "studio.fixture-file-operations.v1"
                or canonical_absolute_path_key(join_root_relative(self.fixture_root, marker["config"]))
                != canonical_absolute_path_key(request.config_path)
                or canonical_absolute_path_key(join_root_relative(self.fixture_root, marker["database"]))
                != canonical_absolute_path_key(request.database_path)
            ):
                raise ManagedFileMoveError("fixture_marker_mismatch")
            self._fixture_config(Path(request.database_path), config)
        except (ManagedFileMoveError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return self._result(
                "blocked", failure_classification=base._classification(exc, "fixture_sandbox_invalid")
            )
        return None

    def preview(self, request: base.ManagedFileMoveRequest) -> dict[str, Any]:
        self._resume_generation = None
        self._backup_receipt = None
        return self._request_allowed(request) or super().preview(request)

    def apply(self, request: base.ManagedFileMoveRequest) -> dict[str, Any]:
        self._backup_receipt = None
        self._resume_generation = None
        result = self._request_allowed(request) or super().apply(request)
        if self._backup_receipt is not None:
            result.update(backup_created=True, backup=self._backup_receipt)
        return result

    def resume(self, request: base.ManagedFileMoveRequest) -> dict[str, Any]:
        self._backup_receipt = None
        self._resume_generation = None
        result = self._request_allowed(request) or super().resume(request)
        if self._backup_receipt is not None:
            result.update(backup=self._backup_receipt)
        return result

    def _checkpoint_module(self, conn: Any):
        return studio_move_v2.fixture_checkpoint_module(conn)

    def _verify_operation_evidence(self, conn):
        if self._inventory is not None:
            self._inventory.verify(conn)

    def _initialize_move_operation(self, conn, request, descriptor, config, **kwargs):
        if self._checkpoint_module(conn) is studio_move_v2.v1:
            if self._inventory is not None:
                raise ManagedFileMoveError("source_inventory_requires_checkpoint_v2")
            return super()._initialize_move_operation(conn, request, descriptor, config, **kwargs)
        self._backup_receipt = studio_move_v2.initialize_v2(
            conn, request, descriptor, config, self.fixture_root / "studio_move_backups",
            inventory=self._inventory, plan_sha256=self._plan_sha256, **kwargs)

    def _resume_move_operation(self, conn, request, authorized, deadline):
        if self._checkpoint_module(conn) is studio_move_v2.v1:
            if self._inventory is not None:
                raise ManagedFileMoveError("source_inventory_requires_checkpoint_v2")
            return super()._resume_move_operation(conn, request, authorized, deadline)
        operation, receipt = studio_move_v2.verify_resume(
            conn, request, authorized, self.fixture_root / "studio_move_backups", deadline,
            inventory=self._inventory, plan_sha256=self._plan_sha256)
        self._resume_generation = receipt["generation"]
        self._backup_receipt = receipt
        return operation

    def _descriptor(self, db_path: Path, manifest: Any, config: AppConfig, options: Mapping[str, Any], **kwargs: Any):
        if options["profile"] != "fixture":
            raise ManagedFileMoveError("studio_fixture_profile_required")
        marker_evidence = self._fixture_config(db_path, config)
        descriptor, checkpoint = super()._descriptor(db_path, manifest, config, options, **kwargs)
        if checkpoint["schema_version"] == 2:
            with closing(base._open_readonly(db_path)) as conn:
                guards = studio_move_v2.v2_guards(conn)
            if self._resume_generation is not None:
                guards["generation"] = self._resume_generation
            try:
                parent = studio_move_v2.backup_engine(config).validate_destination(
                    db_path, self.fixture_root / "studio_move_backups")
            except studio_move_v2.VerifiedSQLiteBackupError as exc:
                raise ManagedFileMoveError(exc.classification) from exc
            descriptor["v2_backup_authorization"] = {"guards": guards, "parent": parent}
        if not kwargs.get("prepared"):
            # A fresh batch must fit in aggregate on each destination volume.
            # On recovery, per-transfer checks account for an already-owned
            # staged/published copy and committed batches.
            required: dict[int, tuple[Path, int]] = {}
            for move in descriptor["moves"]:
                if move.get("transfer", {}).get("mode") != "cross_volume":
                    continue
                parent = base._prepared_location_path(move, "destination").parent
                device = int(move["destination"]["parent_identity"]["device"])
                total = required.get(device, (parent, 0))[1] + int(move["source"]["filesystem_identity"]["size_bytes"])
                required[device] = (parent, total)
            if any(shutil.disk_usage(filesystem_io_path(parent)).free < total
                   for parent, total in required.values()):
                raise ManagedFileMoveError("destination_insufficient_space")
        descriptor["filesystem_policy"] = (
            "studio fixture managed moves: same-volume atomic rename; cross-volume "
            "receipt-bound copy, verify, no-replace publication, source removal"
        )
        descriptor["fixture_root"] = str(self.fixture_root)
        descriptor["fixture_marker_evidence"] = marker_evidence
        return descriptor, checkpoint

    def _check_move_volume(self, source: Path, destination_parent: Path) -> None:
        if os.name != "nt" and not self._volume_check(
            int(os.lstat(filesystem_io_path(source)).st_dev), int(os.lstat(filesystem_io_path(destination_parent)).st_dev)
        ):
            raise ManagedFileMoveError("cross_volume_windows_required")

    def _inspect_move(self, db_path: Path, config: AppConfig, raw: Any, **kwargs: Any) -> dict[str, Any]:
        move = super()._inspect_move(db_path, config, raw, **kwargs)
        source = base._prepared_location_path(move, "source")
        destination = base._prepared_location_path(move, "destination")
        _check_sidecars(source)
        details = move["source"]["filesystem_identity"]
        # A prior batch can legitimately change directory size/mtime before
        # an unprepared batch is resumed. Pin its stable object identity.
        destination_parent = move["destination"]["parent_identity"]
        move["destination"]["parent_identity"] = destination_parent = {
            key: destination_parent[key] for key in ("device", "inode", "file_type")
        }
        cross_volume = not self._volume_check(int(details["device"]), int(destination_parent["device"]))
        if cross_volume:
            if os.name != "nt":
                raise ManagedFileMoveError("cross_volume_windows_required")
            if shutil.disk_usage(filesystem_io_path(destination.parent)).free < int(details["size_bytes"]):
                raise ManagedFileMoveError("destination_insufficient_space")
            token = base._digest({
                "version": "studio-transfer.v1", "database": canonical_absolute_path_key(db_path),
                "move": move,
            })
            move["transfer"] = {"mode": "cross_volume", "receipt_id": token}
            if _present(self._receipt_path(move)) or _present(self._stage_path(move)):
                raise ManagedFileMoveError("transfer_artifact_collision")
        else:
            move["transfer"] = {"mode": "same_volume"}
        return move

    def _stage_path(self, move: Mapping[str, Any]) -> Path:
        destination = base._prepared_location_path(move, "destination")
        return destination.parent / (".studio-move-" + self._receipt_id(move) + ".part")

    @staticmethod
    def _receipt_id(move: Mapping[str, Any]) -> str:
        return base._normalized_hash(move["transfer"]["receipt_id"])

    def _receipt_path(self, move: Mapping[str, Any]) -> Path:
        return self.receipt_root / (self._receipt_id(move) + ".json")

    def _read_receipt(self, move: Mapping[str, Any], leased_stream: Any = None) -> dict[str, int] | None:
        receipt = self._receipt_path(move)
        if not _present(receipt):
            return None
        self._safe_fixture_file(receipt)
        try:
            if leased_stream is None:
                with _file_lease(receipt) as (stream, _handle):
                    payload = json.load(stream)
            else:
                leased_stream.seek(0)
                payload = json.load(leased_stream)
            identity = payload["object"]
            if set(payload) != {"receipt_id", "object"} or payload["receipt_id"] != self._receipt_id(move):
                raise ValueError("receipt binding")
            if set(identity) != {"device", "inode", "created_ns"} or any(type(value) is not int for value in identity.values()):
                raise ValueError("receipt identity")
            return identity
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ManagedFileMoveError("transfer_receipt_invalid") from exc

    def _write_receipt(self, move: Mapping[str, Any], identity: dict[str, int], stream: Any) -> None:
        # Parent chain was pinned and the caller retains an exclusive file lease.
        data = base._canonical_bytes({"receipt_id": self._receipt_id(move), "object": identity})
        if stream.write(data) != len(data):
            raise ManagedFileMoveError("transfer_receipt_short_write")
        stream.flush()
        os.fsync(stream.fileno())

    @staticmethod
    def _verify_parent(move: Mapping[str, Any], parent: Path) -> None:
        expected = move["destination"]["parent_identity"]
        actual = os.lstat(filesystem_io_path(parent))
        if base._is_reparse(actual) or not stat.S_ISDIR(actual.st_mode) or (
            int(actual.st_dev), int(actual.st_ino)
        ) != (int(expected["device"]), int(expected["inode"])):
            raise ManagedFileMoveError("destination_parent_identity_changed")

    @staticmethod
    def _verify_source(move: Mapping[str, Any], stream: Any) -> None:
        expected = move["source"]["filesystem_identity"]
        if not base._stat_matches(expected, os.fstat(stream.fileno())) or (
            _hash_file(stream) != move["source"]["content_sha256"]
        ):
            raise ManagedFileMoveError("recovery_source_changed")

    @staticmethod
    def _verify_destination(move: Mapping[str, Any], stream: Any, identity: Mapping[str, int]) -> None:
        expected = move["source"]["filesystem_identity"]
        details = os.fstat(stream.fileno())
        if (
            _object_identity(details) != dict(identity)
            or int(details.st_size) != int(expected["size_bytes"])
            or int(details.st_mtime_ns) != int(expected["mtime_ns"])
            or _hash_file(stream) != move["source"]["content_sha256"]
        ):
            raise ManagedFileMoveError("transfer_destination_verification_failed")

    def _filesystem_state(self, move: Mapping[str, Any]) -> str:
        if move.get("transfer", {}).get("mode") != "cross_volume":
            state = super()._filesystem_state(move)
            if state == "source":
                _check_sidecars(base._prepared_location_path(move, "source"))
            return state
        source = base._prepared_location_path(move, "source")
        destination = base._prepared_location_path(move, "destination")
        stage = self._stage_path(move)
        base._safe_existing_parent(Path(move["destination"]["filesystem_root"]), destination)
        self._verify_parent(move, destination.parent)
        source_present, destination_present, stage_present = map(_present, (source, destination, stage))
        identity = self._read_receipt(move)
        if stage_present and destination_present:
            raise ManagedFileMoveError("transfer_stage_and_destination_both_exist")
        artifact = stage if stage_present else destination if destination_present else None
        if artifact is not None and (
            identity is None or _object_identity(_regular_details(artifact)) != identity
        ):
            raise ManagedFileMoveError("transfer_artifact_unowned")
        if artifact is None and identity is not None:
            raise ManagedFileMoveError("transfer_owned_artifact_missing")
        if source_present:
            base._safe_existing_parent(Path(move["source"]["filesystem_root"]), source)
            if not base._stat_matches(move["source"]["filesystem_identity"], _regular_details(source)):
                raise ManagedFileMoveError("recovery_source_changed")
            if base._prepared_content_sha256(move, "source") != move["source"]["content_sha256"]:
                raise ManagedFileMoveError("recovery_source_changed")
            _check_sidecars(source)
        if destination_present:
            with _file_lease(destination) as (stream, _handle):
                assert identity is not None
                self._verify_destination(move, stream, identity)
            return "source" if source_present else "destination"
        if source_present:
            return "source"
        raise ManagedFileMoveError("recovery_source_and_destination_both_absent")

    def _perform_physical_rename(self, move: Mapping[str, Any]) -> None:
        if move.get("transfer", {}).get("mode") == "cross_volume":
            self._transfer_file(move)
            return
        source = base._prepared_location_path(move, "source")
        _check_sidecars(source)
        if os.name == "nt" and self._rename_no_replace is None:
            def checked_boundary(source: Path, destination: Path) -> None:
                _check_sidecars(source)
                if self._critical_boundary_hook is not None:
                    self._critical_boundary_hook(source, destination)
            base._windows_handle_bound_rename(
                move, checked_boundary, self._physical_rename_completed_hook,
            )
        else:
            super()._perform_physical_rename(move)

    def _transfer_file(self, move: Mapping[str, Any]) -> None:
        source = base._prepared_location_path(move, "source")
        destination = base._prepared_location_path(move, "destination")
        stage = self._stage_path(move)
        expected = move["source"]["filesystem_identity"]
        with ExitStack() as parents:
            _lease_directory_chain(parents, source.parent)
            parent = _lease_directory_chain(parents, destination.parent, add_file=True)
            _lease_directory_chain(parents, self.fixture_root, add_file=True)
            self._verify_parent(move, destination.parent)
            self.receipt_root.mkdir(exist_ok=True)
            parents.enter_context(_directory_lease(self.receipt_root, add_file=True))
            destination_present = _present(destination)
            stage_present = _present(stage)
            receipt = self._receipt_path(move)
            receipt_stream = None
            if _present(receipt):
                receipt_stream, _ = parents.enter_context(_file_lease(receipt))
            identity = self._read_receipt(move, receipt_stream)
            if destination_present and stage_present:
                raise ManagedFileMoveError("transfer_stage_and_destination_both_exist")
            if identity is None and (destination_present or stage_present):
                raise ManagedFileMoveError("transfer_artifact_unowned")
            if identity is not None and not (destination_present or stage_present):
                raise ManagedFileMoveError("transfer_owned_artifact_missing")
            if self._critical_boundary_hook is not None:
                self._critical_boundary_hook(source, destination)
            with _file_lease(source) as (source_stream, source_handle):
                self._verify_source(move, source_stream)
                _check_sidecars(source)
                if destination_present:
                    with _file_lease(destination) as (destination_stream, _destination_handle):
                        assert identity is not None
                        self._verify_destination(move, destination_stream, identity)
                        self._transfer_boundary("transfer_published", move)
                        self._verify_source(move, source_stream)
                        _check_sidecars(source)
                        _delete_verified_file(source_handle)
                        # Complete source deletion before releasing destination's
                        # verified no-share-write/delete lease.
                        source_stream.close()
                else:
                    if shutil.disk_usage(filesystem_io_path(destination.parent)).free + (
                        int(_regular_details(stage).st_size) if stage_present else 0
                    ) < int(expected["size_bytes"]):
                        raise ManagedFileMoveError("destination_insufficient_space")
                    with _file_lease(stage, writable=True, new=not stage_present) as (staged, stage_handle):
                        actual_identity = _object_identity(os.fstat(staged.fileno()))
                        if identity is None:
                            receipt_stream, _ = parents.enter_context(
                                _file_lease(receipt, writable=True, new=True)
                            )
                            self._write_receipt(move, actual_identity, receipt_stream)
                            identity = actual_identity
                        elif actual_identity != identity:
                            raise ManagedFileMoveError("transfer_artifact_unowned")
                        self._transfer_boundary("transfer_owned", move)
                        source_stream.seek(0)
                        staged.seek(0)
                        staged.truncate()
                        while chunk := source_stream.read(_CHUNK):
                            if staged.write(chunk) != len(chunk):
                                raise ManagedFileMoveError("transfer_short_write")
                            self._cancel_boundary()
                        staged.flush()
                        os.fsync(staged.fileno())
                        _set_file_time(stage_handle, int(expected["mtime_ns"]))
                        os.fsync(staged.fileno())
                        self._verify_destination(move, staged, identity)
                        self._transfer_boundary("transfer_copied", move)
                        base._set_file_rename_relative(stage_handle, parent, destination.name)
                        # NTFS tunneling can give the renamed file a recently
                        # deleted competitor's creation time. Only this retained,
                        # verified stage handle proves continuity across rename.
                        # Never repair a reopened destination or change the receipt.
                        published = _object_identity(os.fstat(staged.fileno()))
                        if published["created_ns"] != identity["created_ns"]:
                            if (published["device"], published["inode"]) != (identity["device"], identity["inode"]):
                                raise ManagedFileMoveError("transfer_artifact_unowned")
                            _set_file_time(stage_handle, identity["created_ns"], creation=True)
                            os.fsync(staged.fileno())
                        self._verify_destination(move, staged, identity)
                        self._transfer_boundary("transfer_published", move)
                        self._verify_source(move, source_stream)
                        _check_sidecars(source)
                        _delete_verified_file(source_handle)
                        # Complete source deletion before releasing destination's
                        # verified no-share-write/delete lease.
                        source_stream.close()
            if _present(source):
                raise ManagedFileMoveError("transfer_source_removal_pending")
            self._transfer_boundary("source_removed", move)
            if self._physical_rename_completed_hook is not None:
                self._physical_rename_completed_hook(source, destination)
