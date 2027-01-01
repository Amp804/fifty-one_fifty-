from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Any, BinaryIO, Callable, Mapping, Sequence

from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.path_identity import (
    PathIdentityError,
    RelativePathIdentity,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    filesystem_absolute_path_key,
    join_root_relative_exact,
    path_is_equal_or_beneath,
)
from library_manager.relocation_compare import (
    _filesystem_operation_path, _resolve_filesystem_path, inspect_comparison_root,
)
from library_manager.root_resolution import (
    LibraryRootResolutionError,
    LibraryRootResolver,
    ResolvedLibraryRoot,
)


def filesystem_io_path(path: Path) -> Path:
    """Use Win32 long-path spelling for I/O while keeping catalog paths ordinary."""
    if os.name == "nt" and len(str(path)) >= 248:
        return Path(_filesystem_operation_path(path))
    return path


def _resolve_io_path(path: Path) -> Path:
    if os.name == "nt" and len(str(path)) >= 248:
        return _resolve_filesystem_path(path)
    return path.resolve(strict=True)


class CurrentFileLocationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def operator_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class ResolvedCurrentFileLocation:
    file_id: int
    logical_root_id: str
    database_root_name: str
    stored_relative_path: str
    canonical_relative_path: str
    filesystem_root: Path
    path: Path
    size_bytes: int
    mtime_ns: int
    file_identity: tuple[int, int, int]


VerificationHook = Callable[[str, int, Path], None]


@dataclass(frozen=True)
class CurrentFileLocationBatch:
    locations: Mapping[int, ResolvedCurrentFileLocation]
    errors: Mapping[int, CurrentFileLocationError]


class VerifiedCurrentFileRead:
    """One resolver-owned descriptor whose pathname identity stays verified."""

    def __init__(
        self,
        location: ResolvedCurrentFileLocation,
        handle: BinaryIO,
        chain: tuple[tuple[Path, os.stat_result], ...],
        descriptor_stat: os.stat_result,
        verification_hook: VerificationHook | None,
    ):
        self.location = location
        self.handle = handle
        self._chain = chain
        self._descriptor_stat = descriptor_stat
        self._verification_hook = verification_hook
        self._closed = False

    @property
    def identity_token(self) -> tuple[int, int, int]:
        return _file_identity(self._descriptor_stat)

    @property
    def size_bytes(self) -> int:
        return int(self._descriptor_stat.st_size)

    @property
    def mtime_ns(self) -> int:
        return int(self._descriptor_stat.st_mtime_ns)

    def verify_current_identity(self) -> None:
        if self._closed:
            raise CurrentFileLocationError(
                "verified_read_closed",
                "The verified source descriptor is already closed.",
            )
        _call_verification_hook(
            self._verification_hook,
            "before_final_identity_check",
            self.location.file_id,
            self.location.path,
        )
        current_chain = _capture_path_chain(
            self.location.filesystem_root,
            self.location.path,
            file_id=self.location.file_id,
        )
        if not _same_chain(self._chain, current_chain):
            raise CurrentFileLocationError(
                "filesystem_identity_changed",
                "The configured root, a parent component, or the target changed during the verified read.",
            )
        try:
            descriptor_now = os.fstat(self.handle.fileno())
        except (OSError, ValueError) as exc:
            raise CurrentFileLocationError(
                "verified_descriptor_unavailable",
                "The verified source descriptor became unavailable.",
            ) from exc
        if (
            _is_reparse_stat(descriptor_now)
            or not stat.S_ISREG(descriptor_now.st_mode)
            or not _same_stat(self._descriptor_stat, descriptor_now)
            or _file_identity(current_chain[-1][1]) != _file_identity(descriptor_now)
        ):
            raise CurrentFileLocationError(
                "filesystem_identity_changed",
                "The open source descriptor no longer matches the authoritative current pathname.",
            )

    def close(self, *, verify: bool = True) -> None:
        if self._closed:
            return
        try:
            if verify:
                self.verify_current_identity()
        finally:
            self._closed = True
            self.handle.close()

    def __enter__(self) -> "VerifiedCurrentFileRead":
        if self._closed:
            raise CurrentFileLocationError(
                "verified_read_closed",
                "The verified source descriptor is already closed.",
            )
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self.close(verify=exc_type is None)
        return False


class CurrentFileLocationResolver:
    """Resolve registered files from current configuration, never ``files.path``."""

    def __init__(
        self,
        db: ReadOnlySQLite,
        config: AppConfig,
        *,
        verification_hook: VerificationHook | None = None,
    ):
        self.db = db
        self.config = config
        self.root_resolver = LibraryRootResolver(db, config)
        self.verification_hook = verification_hook

    def resolve_file_id(self, file_id: int) -> ResolvedCurrentFileLocation:
        normalized = _file_id(file_id)
        batch = self.resolve_file_ids_with_errors([normalized])
        if normalized in batch.errors:
            raise batch.errors[normalized]
        return batch.locations[normalized]

    def resolve_file_ids(
        self,
        file_ids: Sequence[int],
    ) -> dict[int, ResolvedCurrentFileLocation]:
        unique_ids = list(dict.fromkeys(_file_id(file_id) for file_id in file_ids))
        if not unique_ids:
            return {}
        batch = self.resolve_file_ids_with_errors(unique_ids)
        if batch.errors:
            first_id = next(file_id for file_id in unique_ids if file_id in batch.errors)
            raise batch.errors[first_id]
        return dict(batch.locations)

    def resolve_file_ids_with_errors(
        self,
        file_ids: Sequence[int],
    ) -> CurrentFileLocationBatch:
        unique_ids = list(dict.fromkeys(_file_id(file_id) for file_id in file_ids))
        if not unique_ids:
            return CurrentFileLocationBatch({}, {})
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self.db.fetch_all(
            f"""
            SELECT file_id, root_name, relative_path
            FROM files
            WHERE file_id IN ({placeholders})
            ORDER BY file_id
            """,
            unique_ids,
        )
        by_id = {int(row["file_id"]): row for row in rows}
        errors: dict[int, CurrentFileLocationError] = {}
        prepared: dict[int, tuple[Mapping[str, Any], RelativePathIdentity, ResolvedLibraryRoot]] = {}
        resolved_roots: dict[str, ResolvedLibraryRoot] = {}
        for file_id in unique_ids:
            row = by_id.get(file_id)
            if row is None:
                errors[file_id] = CurrentFileLocationError(
                    "unknown_file_id",
                    f"No registered file exists for file_id {file_id}.",
                )
                continue
            try:
                database_root_name = str(row.get("root_name") or "").strip()
                if not database_root_name:
                    raise CurrentFileLocationError(
                        "missing_database_root",
                        f"Registered file_id {file_id} has no database root identity.",
                    )
                root = resolved_roots.get(database_root_name)
                if root is None:
                    root = self._root_for_database_name(database_root_name)
                    resolved_roots[database_root_name] = root
                prepared[file_id] = self._prepare_stored_row(row, resolved_root=root)
            except CurrentFileLocationError as exc:
                errors[file_id] = exc

        requested_by_root: dict[str, dict[str, set[int]]] = {}
        for file_id, (_, relative, root) in prepared.items():
            database_root_name = str(by_id[file_id].get("root_name") or "").strip()
            requested_by_root.setdefault(database_root_name, {}).setdefault(
                relative.identity_key,
                set(),
            ).add(file_id)

        for database_root_name, requested_keys in requested_by_root.items():
            try:
                collisions = self._requested_identity_collisions(
                    database_root_name,
                    requested_keys,
                )
            except CurrentFileLocationError as exc:
                for requested_ids in requested_keys.values():
                    for file_id in requested_ids:
                        errors[file_id] = exc
                continue
            for identity_key in collisions:
                for file_id in requested_keys[identity_key]:
                    errors[file_id] = CurrentFileLocationError(
                        "ambiguous_relative_path",
                        "More than one registered file row has the same canonical root-relative identity.",
                    )

        resolved: dict[int, ResolvedCurrentFileLocation] = {}
        for file_id in unique_ids:
            if file_id in errors or file_id not in prepared:
                continue
            row, relative, root = prepared[file_id]
            try:
                resolved[file_id] = self._resolve_prepared_row(row, relative, root)
            except CurrentFileLocationError as exc:
                errors[file_id] = exc
        return CurrentFileLocationBatch(resolved, errors)

    def resolve_row(self, row: Mapping[str, Any]) -> ResolvedCurrentFileLocation:
        """Resolve by authoritative ``file_id``; ignore caller-supplied path fields."""

        return self.resolve_file_id(_file_id(row.get("file_id")))

    def open_file_id(self, file_id: int) -> VerifiedCurrentFileRead:
        return self.open_resolved(self.resolve_file_id(file_id))

    def open_resolved(
        self,
        location: ResolvedCurrentFileLocation,
    ) -> VerifiedCurrentFileRead:
        return open_verified_current_file(
            location,
            verification_hook=self.verification_hook,
        )

    def _prepare_stored_row(
        self,
        row: Mapping[str, Any],
        *,
        resolved_root: ResolvedLibraryRoot | None = None,
    ) -> tuple[Mapping[str, Any], RelativePathIdentity, ResolvedLibraryRoot]:
        file_id = _file_id(row.get("file_id"))
        database_root_name = str(row.get("root_name") or "").strip()
        if not database_root_name:
            raise CurrentFileLocationError(
                "missing_database_root",
                f"Registered file_id {file_id} has no database root identity.",
            )
        stored_relative_path = str(row.get("relative_path") or "")
        try:
            relative = canonicalize_relative_path(stored_relative_path)
        except PathIdentityError as exc:
            raise CurrentFileLocationError(
                "unsafe_relative_path",
                f"Registered file_id {file_id} has an unsafe relative path: {exc}",
            ) from exc

        root = resolved_root or self._root_for_database_name(database_root_name)
        return row, relative, root

    def _resolve_prepared_row(
        self,
        row: Mapping[str, Any],
        relative: RelativePathIdentity,
        root: ResolvedLibraryRoot,
    ) -> ResolvedCurrentFileLocation:
        file_id = _file_id(row.get("file_id"))
        database_root_name = str(row.get("root_name") or "").strip()
        stored_relative_path = str(row.get("relative_path") or "")
        filesystem_root = self._safe_filesystem_root(root)
        candidate = join_root_relative_exact(filesystem_root, relative.filesystem_path)
        if not path_is_equal_or_beneath(candidate, filesystem_root):
            raise CurrentFileLocationError(
                "containment_escape",
                f"Registered file_id {file_id} resolves outside its configured root.",
            )
        details = self._regular_file_details(filesystem_root, candidate, file_id=file_id)
        return ResolvedCurrentFileLocation(
            file_id=file_id,
            logical_root_id=root.logical_root_id,
            database_root_name=database_root_name,
            stored_relative_path=stored_relative_path,
            canonical_relative_path=relative.canonical_path,
            filesystem_root=filesystem_root,
            path=candidate,
            size_bytes=int(details.st_size),
            mtime_ns=int(details.st_mtime_ns),
            file_identity=_file_identity(details),
        )

    def _root_for_database_name(self, database_root_name: str) -> ResolvedLibraryRoot:
        matches: list[ResolvedLibraryRoot] = []
        ambiguous = False
        for configured in self.config.library_roots:
            try:
                resolved = self.root_resolver.resolve(
                    configured.root_id,
                    require_database=True,
                    require_enabled=False,
                )
            except LibraryRootResolutionError as exc:
                if exc.code in {"ambiguous_database_root", "ambiguous_logical_root"}:
                    if str(configured.database_root_name or "").strip() == database_root_name:
                        ambiguous = True
                continue
            if resolved.database_root_name == database_root_name:
                matches.append(resolved)
        if ambiguous or len(matches) > 1:
            raise CurrentFileLocationError(
                "ambiguous_database_root",
                f"Database root {database_root_name!r} maps to more than one configured logical root.",
            )
        if not matches:
            raise CurrentFileLocationError(
                "unresolved_database_root",
                f"Database root {database_root_name!r} has no proven configured logical-root mapping.",
            )
        return matches[0]

    def _safe_filesystem_root(self, root: ResolvedLibraryRoot) -> Path:
        safety = inspect_comparison_root(Path(root.filesystem_root))
        if not safety.get("containment_safe"):
            raise CurrentFileLocationError(
                "unsafe_filesystem_root",
                str(safety.get("blocked_reason") or "Configured root safety could not be proven."),
            )
        lexical = Path(str(safety["lexical_path"]))
        resolved = Path(str(safety["resolved_path"]))
        if canonical_absolute_path_key(lexical) != canonical_absolute_path_key(resolved):
            raise CurrentFileLocationError(
                "filesystem_root_alias",
                "The configured root resolves through an alternate filesystem alias.",
            )
        return lexical

    def _requested_identity_collisions(
        self,
        database_root_name: str,
        requested_keys: Mapping[str, set[int]],
    ) -> set[str]:
        counts = {identity_key: 0 for identity_key in requested_keys}
        seen_ids: dict[str, set[int]] = {identity_key: set() for identity_key in requested_keys}
        try:
            rows = self.db.iter_all(
                """
                SELECT file_id, relative_path
                FROM files
                WHERE root_name = ?
                ORDER BY file_id
                """,
                (database_root_name,),
            )
            for row in rows:
                try:
                    candidate = canonicalize_relative_path(row.get("relative_path"))
                except PathIdentityError:
                    continue
                if candidate.identity_key not in requested_keys:
                    continue
                counts[candidate.identity_key] += 1
                seen_ids[candidate.identity_key].add(_file_id(row.get("file_id")))
        except CurrentFileLocationError:
            raise
        except Exception as exc:
            raise CurrentFileLocationError(
                "collision_check_failed",
                f"Canonical path uniqueness could not be proven for database root {database_root_name!r}.",
            ) from exc
        return {
            identity_key
            for identity_key, requested_ids in requested_keys.items()
            if counts[identity_key] != 1 or seen_ids[identity_key] != requested_ids
        }

    def _regular_file_details(
        self,
        root: Path,
        candidate: Path,
        *,
        file_id: int,
    ) -> os.stat_result:
        try:
            root_before = os.lstat(filesystem_io_path(root))
            relative_parts = candidate.relative_to(root).parts
            current = root
            details = root_before
            for index, part in enumerate(relative_parts):
                current = current / part
                details = os.lstat(filesystem_io_path(current))
                if _is_reparse_stat(details):
                    raise CurrentFileLocationError(
                        "reparse_path",
                        f"Registered file_id {file_id} traverses or is a reparse point.",
                    )
                if index < len(relative_parts) - 1 and not stat.S_ISDIR(details.st_mode):
                    raise CurrentFileLocationError(
                        "non_directory_parent",
                        f"Registered file_id {file_id} has a non-directory parent component.",
                    )
            if not stat.S_ISREG(details.st_mode):
                raise CurrentFileLocationError(
                    "not_regular_file",
                    f"Registered file_id {file_id} does not resolve to a regular file.",
                )
            resolved_candidate = _resolve_io_path(candidate)
            if not path_is_equal_or_beneath(resolved_candidate, root):
                raise CurrentFileLocationError(
                    "containment_escape",
                    f"Registered file_id {file_id} resolves outside its configured root.",
                )
            if filesystem_absolute_path_key(resolved_candidate) != filesystem_absolute_path_key(candidate):
                raise CurrentFileLocationError(
                    "filesystem_path_alias",
                    f"Registered file_id {file_id} resolves through an alternate filesystem alias.",
                )
            root_after = os.lstat(filesystem_io_path(root))
            candidate_after = os.lstat(filesystem_io_path(candidate))
        except CurrentFileLocationError:
            raise
        except FileNotFoundError as exc:
            raise CurrentFileLocationError(
                "missing_file",
                f"Registered file_id {file_id} is missing from its configured current location.",
            ) from exc
        except (OSError, RuntimeError, ValueError) as exc:
            raise CurrentFileLocationError(
                "unreadable_file",
                f"Registered file_id {file_id} current-location safety could not be proven: {type(exc).__name__}.",
            ) from exc
        if _is_reparse_stat(root_after) or not _same_stat(root_before, root_after):
            raise CurrentFileLocationError(
                "unstable_filesystem_root",
                "The configured filesystem root changed during current-location resolution.",
            )
        if _is_reparse_stat(candidate_after) or not _same_stat(details, candidate_after):
            raise CurrentFileLocationError(
                "unstable_file",
                f"Registered file_id {file_id} changed during current-location resolution.",
            )
        return candidate_after


def open_verified_current_file(
    location: ResolvedCurrentFileLocation,
    *,
    verification_hook: VerificationHook | None = None,
) -> VerifiedCurrentFileRead:
    """Open and bind a registered current location to one verified descriptor."""

    descriptor: int | None = None
    handle: BinaryIO | None = None
    opened_successfully = False
    try:
        pre_chain = _capture_path_chain(
            location.filesystem_root,
            location.path,
            file_id=location.file_id,
        )
        pre_target = pre_chain[-1][1]
        if (
            _file_identity(pre_target) != location.file_identity
            or int(pre_target.st_size) != int(location.size_bytes)
            or int(pre_target.st_mtime_ns) != int(location.mtime_ns)
        ):
            raise CurrentFileLocationError(
                "filesystem_identity_changed",
                "The current file changed after location resolution and before opening.",
            )
        _call_verification_hook(
            verification_hook,
            "after_pre_open_validation",
            location.file_id,
            location.path,
        )
        flags = os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0)
        flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
        descriptor = os.open(filesystem_io_path(location.path), flags)
        descriptor_stat = os.fstat(descriptor)
        if _is_reparse_stat(descriptor_stat) or not stat.S_ISREG(descriptor_stat.st_mode):
            raise CurrentFileLocationError(
                "not_regular_file",
                "The opened current location is not a regular non-reparse file.",
            )
        if _file_identity(pre_target) != _file_identity(descriptor_stat):
            raise CurrentFileLocationError(
                "filesystem_identity_changed",
                "The opened descriptor does not identify the pre-open pathname target.",
            )
        _call_verification_hook(
            verification_hook,
            "after_descriptor_open",
            location.file_id,
            location.path,
        )
        post_chain = _capture_path_chain(
            location.filesystem_root,
            location.path,
            file_id=location.file_id,
        )
        if (
            not _same_chain(pre_chain, post_chain)
            or _file_identity(post_chain[-1][1]) != _file_identity(descriptor_stat)
        ):
            raise CurrentFileLocationError(
                "filesystem_identity_changed",
                "The authoritative pathname changed while its verified descriptor was opened.",
            )
        handle = os.fdopen(descriptor, "rb", closefd=True)
        descriptor = None
        verified = VerifiedCurrentFileRead(
            location,
            handle,
            pre_chain,
            descriptor_stat,
            verification_hook,
        )
        _call_verification_hook(
            verification_hook,
            "after_post_open_validation",
            location.file_id,
            location.path,
        )
        verified.verify_current_identity()
        opened_successfully = True
        return verified
    except CurrentFileLocationError:
        raise
    except FileNotFoundError as exc:
        raise CurrentFileLocationError(
            "missing_file",
            f"Registered file_id {location.file_id} is missing from its configured current location.",
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise CurrentFileLocationError(
            "unreadable_file",
            f"Registered file_id {location.file_id} could not be opened through the verified read boundary.",
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if handle is not None and not opened_successfully:
            handle.close()


def open_verified_root_relative(
    root: Path,
    relative_path: Any,
    *,
    file_id: int,
    database_root_name: str,
    verification_hook: VerificationHook | None = None,
) -> VerifiedCurrentFileRead:
    """Open transaction-authoritative root-relative evidence through the same boundary."""

    try:
        relative = canonicalize_relative_path(relative_path)
    except PathIdentityError as exc:
        raise CurrentFileLocationError(
            "unsafe_relative_path",
            f"Registered file_id {file_id} has an unsafe relative path: {exc}",
        ) from exc
    candidate = join_root_relative_exact(root, relative.filesystem_path)
    chain = _capture_path_chain(root, candidate, file_id=file_id)
    target = chain[-1][1]
    location = ResolvedCurrentFileLocation(
        file_id=_file_id(file_id),
        logical_root_id="",
        database_root_name=str(database_root_name),
        stored_relative_path=str(relative_path or ""),
        canonical_relative_path=relative.canonical_path,
        filesystem_root=Path(root),
        path=candidate,
        size_bytes=int(target.st_size),
        mtime_ns=int(target.st_mtime_ns),
        file_identity=_file_identity(target),
    )
    return open_verified_current_file(
        location,
        verification_hook=verification_hook,
    )


def _capture_path_chain(
    root: Path,
    candidate: Path,
    *,
    file_id: int,
) -> tuple[tuple[Path, os.stat_result], ...]:
    try:
        if not root.is_absolute() or not candidate.is_absolute():
            raise CurrentFileLocationError(
                "unsafe_filesystem_root",
                "The configured root and current location must be absolute.",
            )
        if not path_is_equal_or_beneath(candidate, root):
            raise CurrentFileLocationError(
                "containment_escape",
                f"Registered file_id {file_id} resolves outside its configured root.",
            )
        relative_parts = candidate.relative_to(root).parts
        snapshots: list[tuple[Path, os.stat_result]] = []
        current = root
        root_details = os.lstat(filesystem_io_path(root))
        if _is_reparse_stat(root_details) or not stat.S_ISDIR(root_details.st_mode):
            raise CurrentFileLocationError(
                "unsafe_filesystem_root",
                "The configured root is not a stable ordinary directory.",
            )
        resolved_root = _resolve_io_path(root)
        if canonical_absolute_path_key(resolved_root) != canonical_absolute_path_key(root):
            raise CurrentFileLocationError(
                "filesystem_root_alias",
                "The configured root resolves through an alternate filesystem alias.",
            )
        snapshots.append((root, root_details))
        for index, part in enumerate(relative_parts):
            current = current / part
            details = os.lstat(filesystem_io_path(current))
            if _is_reparse_stat(details):
                raise CurrentFileLocationError(
                    "reparse_path",
                    f"Registered file_id {file_id} traverses or is a reparse point.",
                )
            if index < len(relative_parts) - 1:
                if not stat.S_ISDIR(details.st_mode):
                    raise CurrentFileLocationError(
                        "non_directory_parent",
                        f"Registered file_id {file_id} has a non-directory parent component.",
                    )
            elif not stat.S_ISREG(details.st_mode):
                raise CurrentFileLocationError(
                    "not_regular_file",
                    f"Registered file_id {file_id} does not resolve to a regular file.",
                )
            snapshots.append((current, details))
        resolved_candidate = _resolve_io_path(candidate)
        if (
            not path_is_equal_or_beneath(resolved_candidate, root)
            or filesystem_absolute_path_key(resolved_candidate) != filesystem_absolute_path_key(candidate)
        ):
            raise CurrentFileLocationError(
                "filesystem_path_alias",
                f"Registered file_id {file_id} resolves through an alternate filesystem alias.",
            )
        return tuple(snapshots)
    except CurrentFileLocationError:
        raise
    except FileNotFoundError as exc:
        raise CurrentFileLocationError(
            "missing_file",
            f"Registered file_id {file_id} is missing from its configured current location.",
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise CurrentFileLocationError(
            "unreadable_file",
            f"Registered file_id {file_id} current-location safety could not be proven.",
        ) from exc


def _file_id(value: Any) -> int:
    if isinstance(value, bool):
        raise CurrentFileLocationError("invalid_file_id", "A valid integer file_id is required.")
    try:
        file_id = int(value)
    except (TypeError, ValueError) as exc:
        raise CurrentFileLocationError("invalid_file_id", "A valid integer file_id is required.") from exc
    if file_id < 0:
        raise CurrentFileLocationError("invalid_file_id", "A valid integer file_id is required.")
    return file_id


def _is_reparse_stat(details: os.stat_result) -> bool:
    if stat.S_ISLNK(details.st_mode):
        return True
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or 0x400)
    return bool(attributes & reparse_flag)


def _same_stat(first: os.stat_result, second: os.stat_result) -> bool:
    return (
        int(first.st_dev),
        int(first.st_ino),
        int(first.st_mode),
        int(first.st_size),
        int(first.st_mtime_ns),
    ) == (
        int(second.st_dev),
        int(second.st_ino),
        int(second.st_mode),
        int(second.st_size),
        int(second.st_mtime_ns),
    )


def _file_identity(details: os.stat_result) -> tuple[int, int, int]:
    return (
        int(details.st_dev),
        int(details.st_ino),
        int(stat.S_IFMT(details.st_mode)),
    )


def _same_chain(
    first: tuple[tuple[Path, os.stat_result], ...],
    second: tuple[tuple[Path, os.stat_result], ...],
) -> bool:
    return len(first) == len(second) and all(
        first_path == second_path and _same_stat(first_stat, second_stat)
        for (first_path, first_stat), (second_path, second_stat) in zip(first, second, strict=True)
    )


def _call_verification_hook(
    hook: VerificationHook | None,
    stage: str,
    file_id: int,
    path: Path,
) -> None:
    if hook is None:
        return
    try:
        hook(stage, file_id, path)
    except CurrentFileLocationError:
        raise
    except Exception as exc:
        raise CurrentFileLocationError(
            "verification_hook_failed",
            "Verified-read coordination failed closed.",
        ) from exc
