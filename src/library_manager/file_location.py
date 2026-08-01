from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Any, Mapping, Sequence

from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.path_identity import (
    PathIdentityError,
    RelativePathIdentity,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    join_root_relative,
    path_is_equal_or_beneath,
    relative_path_query_variants,
)
from library_manager.relocation_compare import inspect_comparison_root
from library_manager.root_resolution import (
    LibraryRootResolutionError,
    LibraryRootResolver,
    ResolvedLibraryRoot,
)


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


class CurrentFileLocationResolver:
    """Resolve registered files from current configuration, never ``files.path``."""

    def __init__(self, db: ReadOnlySQLite, config: AppConfig):
        self.db = db
        self.config = config
        self.root_resolver = LibraryRootResolver(db, config)

    def resolve_file_id(self, file_id: int) -> ResolvedCurrentFileLocation:
        row = self.db.fetch_one(
            """
            SELECT file_id, root_name, relative_path
            FROM files
            WHERE file_id = ?
            """,
            (int(file_id),),
        )
        if row is None:
            raise CurrentFileLocationError(
                "unknown_file_id",
                f"No registered file exists for file_id {int(file_id)}.",
            )
        return self._resolve_stored_row(row)

    def resolve_file_ids(
        self,
        file_ids: Sequence[int],
    ) -> dict[int, ResolvedCurrentFileLocation]:
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        if not unique_ids:
            return {}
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
        resolved: dict[int, ResolvedCurrentFileLocation] = {}
        for file_id in unique_ids:
            row = by_id.get(file_id)
            if row is None:
                raise CurrentFileLocationError(
                    "unknown_file_id",
                    f"No registered file exists for file_id {file_id}.",
                )
            resolved[file_id] = self._resolve_stored_row(row)
        return resolved

    def resolve_row(self, row: Mapping[str, Any]) -> ResolvedCurrentFileLocation:
        """Resolve by authoritative ``file_id``; ignore caller-supplied path fields."""

        return self.resolve_file_id(_file_id(row.get("file_id")))

    def _resolve_stored_row(
        self,
        row: Mapping[str, Any],
    ) -> ResolvedCurrentFileLocation:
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

        root = self._root_for_database_name(database_root_name)
        self._reject_database_path_aliases(
            database_root_name,
            relative,
            expected_file_id=file_id,
        )
        filesystem_root = self._safe_filesystem_root(root)
        candidate = join_root_relative(filesystem_root, relative.canonical_path)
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

    def _reject_database_path_aliases(
        self,
        database_root_name: str,
        identity: RelativePathIdentity,
        *,
        expected_file_id: int,
    ) -> None:
        variants = relative_path_query_variants(identity.canonical_path)
        lengths = sorted({len(value) for value in variants})
        variant_placeholders = ",".join("?" for _ in variants)
        length_placeholders = ",".join("?" for _ in lengths)
        rows = self.db.fetch_all(
            f"""
            SELECT file_id, relative_path
            FROM files
            WHERE root_name = ?
              AND (
                    relative_path IN ({variant_placeholders})
                    OR lower(relative_path) IN ({variant_placeholders})
                    OR (
                        length(relative_path) IN ({length_placeholders})
                        AND relative_path GLOB '*[^ -~]*'
                    )
                  )
            ORDER BY file_id
            """,
            (
                database_root_name,
                *variants,
                *(variant.lower() for variant in variants),
                *lengths,
            ),
        )
        conflicting_ids: list[int] = []
        for row in rows:
            try:
                candidate = canonicalize_relative_path(row.get("relative_path"))
            except PathIdentityError:
                continue
            candidate_file_id = _file_id(row.get("file_id"))
            if candidate.identity_key == identity.identity_key and candidate_file_id != expected_file_id:
                conflicting_ids.append(candidate_file_id)
        if conflicting_ids:
            raise CurrentFileLocationError(
                "ambiguous_relative_path",
                "More than one registered file row has the same canonical root-relative identity.",
            )

    def _regular_file_details(
        self,
        root: Path,
        candidate: Path,
        *,
        file_id: int,
    ) -> os.stat_result:
        try:
            root_before = os.lstat(root)
            relative_parts = candidate.relative_to(root).parts
            current = root
            details = root_before
            for index, part in enumerate(relative_parts):
                current = current / part
                details = os.lstat(current)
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
            resolved_candidate = candidate.resolve(strict=True)
            if not path_is_equal_or_beneath(resolved_candidate, root):
                raise CurrentFileLocationError(
                    "containment_escape",
                    f"Registered file_id {file_id} resolves outside its configured root.",
                )
            if canonical_absolute_path_key(resolved_candidate) != canonical_absolute_path_key(candidate):
                raise CurrentFileLocationError(
                    "filesystem_path_alias",
                    f"Registered file_id {file_id} resolves through an alternate filesystem alias.",
                )
            root_after = os.lstat(root)
            candidate_after = os.lstat(candidate)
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
