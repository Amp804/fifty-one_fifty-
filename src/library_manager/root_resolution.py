from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from library_manager.config import AppConfig, LibraryRootConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.root_config import normalize_path_key


class LibraryRootResolutionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ResolvedLibraryRoot:
    requested_root_id: str
    logical_root_id: str
    display_name: str
    database_root_name: str | None
    filesystem_root: Path
    enabled: bool
    role: str
    resolution_source: str
    configured_root: LibraryRootConfig = field(repr=False, compare=False)
    warnings: tuple[str, ...] = ()

    def operator_dict(self) -> dict[str, Any]:
        return {
            "requested_root_id": self.requested_root_id,
            "logical_root_id": self.logical_root_id,
            "display_name": self.display_name,
            "database_root_name": self.database_root_name,
            "filesystem_root": str(self.filesystem_root),
            "enabled": self.enabled,
            "role": self.role,
            "resolution_source": self.resolution_source,
            "warnings": list(self.warnings),
        }


class LibraryRootResolver:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig):
        self.db = db
        self.config = config
        self._database_roots: list[dict[str, Any]] | None = None
        self._file_root_names: set[str] | None = None

    def resolve(
        self,
        requested_root_id: str,
        *,
        require_database: bool = True,
        require_enabled: bool = False,
    ) -> ResolvedLibraryRoot:
        requested = str(requested_root_id or "").strip()
        root, source = self._configured_root(requested)
        if require_enabled and not root.enabled:
            raise LibraryRootResolutionError(
                "disabled_logical_root",
                f"Logical root {root.root_id!r} is disabled for ingestion operations.",
            )
        database_root_name, database_source, warnings = self._database_resolution(root)
        if require_database and database_root_name is None:
            raise LibraryRootResolutionError(
                "unresolved_database_root",
                f"Logical root {root.root_id!r} has no unambiguous configured SQLite root mapping.",
            )
        resolution_source = source
        if database_source:
            resolution_source = f"{source}+{database_source}"
        return ResolvedLibraryRoot(
            requested_root_id=requested,
            logical_root_id=root.root_id,
            display_name=root.root_name,
            database_root_name=database_root_name,
            filesystem_root=root.path,
            enabled=root.enabled,
            role=root.role,
            resolution_source=resolution_source,
            warnings=tuple(warnings),
            configured_root=root,
        )

    def inspect_configured(self, root: LibraryRootConfig) -> ResolvedLibraryRoot:
        try:
            database_root_name, database_source, warnings = self._database_resolution(root)
        except LibraryRootResolutionError as exc:
            database_root_name = None
            database_source = None
            warnings = [str(exc)]
        resolution_source = "configured_root_id"
        if database_source:
            resolution_source = f"configured_root_id+{database_source}"
        return ResolvedLibraryRoot(
            requested_root_id=root.root_id,
            logical_root_id=root.root_id,
            display_name=root.root_name,
            database_root_name=database_root_name,
            filesystem_root=root.path,
            enabled=root.enabled,
            role=root.role,
            resolution_source=resolution_source,
            warnings=tuple(warnings),
            configured_root=root,
        )

    def database_to_logical_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for root in self.config.library_roots:
            resolved = self.inspect_configured(root)
            if resolved.database_root_name is not None:
                mapping[resolved.database_root_name] = resolved.logical_root_id
        return mapping

    def observed_database_roots(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._load_database_roots()]

    def _configured_root(self, requested: str) -> tuple[LibraryRootConfig, str]:
        exact = [root for root in self.config.library_roots if root.root_id == requested]
        if len(exact) > 1:
            raise LibraryRootResolutionError(
                "ambiguous_logical_root",
                f"Logical root ID {requested!r} is configured more than once.",
            )
        if exact:
            return exact[0], "configured_root_id"
        aliases = [root for root in self.config.library_roots if root.root_name == requested]
        if len(aliases) > 1:
            raise LibraryRootResolutionError(
                "ambiguous_logical_root",
                f"Configured root alias {requested!r} is ambiguous.",
            )
        if aliases:
            return aliases[0], "configured_display_alias"
        raise LibraryRootResolutionError(
            "unknown_logical_root",
            f"Logical root {requested!r} is not configured.",
        )

    def _database_resolution(self, root: LibraryRootConfig) -> tuple[str | None, str | None, list[str]]:
        candidates = self._database_candidates(root)
        explicit = _clean_text(root.database_root_name)
        if explicit is not None:
            conflicts = sorted(name for name in candidates if name != explicit)
            if conflicts:
                raise LibraryRootResolutionError(
                    "ambiguous_database_root",
                    f"Logical root {root.root_id!r} has conflicting configured and SQLite root mappings.",
                )
            chosen = explicit
            source = "configured_database_root_name"
        elif len(candidates) == 1:
            chosen = next(iter(candidates))
            source = "+".join(sorted(candidates[chosen]))
        elif len(candidates) > 1:
            raise LibraryRootResolutionError(
                "ambiguous_database_root",
                f"Logical root {root.root_id!r} matches multiple SQLite root names.",
            )
        else:
            return None, None, [
                "No unambiguous SQLite root mapping is available; database-scoped operations must remain blocked."
            ]

        claims = [
            other.root_id
            for other in self.config.library_roots
            if other is not root and chosen in self._database_candidates(other)
        ]
        if claims:
            raise LibraryRootResolutionError(
                "ambiguous_database_root",
                f"SQLite root mapping for logical root {root.root_id!r} is also claimed by another configured root.",
            )

        warnings: list[str] = []
        if chosen not in self._known_database_root_names():
            warnings.append("The configured SQLite root name has no current roots/files evidence in this database.")
        return chosen, source, warnings

    def _database_candidates(self, root: LibraryRootConfig) -> dict[str, set[str]]:
        candidates: dict[str, set[str]] = {}

        def add(name: str | None, source: str) -> None:
            cleaned = _clean_text(name)
            if cleaned is not None:
                candidates.setdefault(cleaned, set()).add(source)

        explicit = _clean_text(root.database_root_name)
        if explicit is not None:
            add(explicit, "configured_database_root_name")
        known_names = self._known_database_root_names()
        if root.root_id in known_names:
            add(root.root_id, "sqlite_logical_root_id")
        if root.root_name in known_names:
            add(root.root_name, "sqlite_display_name")
        root_path_key = normalize_path_key(root.path)
        for row in self._load_database_roots():
            observed_path = _clean_text(row.get("path"))
            if observed_path and normalize_path_key(observed_path) == root_path_key:
                add(str(row.get("database_root_name") or ""), "sqlite_filesystem_path")
        return candidates

    def _known_database_root_names(self) -> set[str]:
        names = {
            str(row.get("database_root_name") or "")
            for row in self._load_database_roots()
            if row.get("database_root_name")
        }
        names.update(self._load_file_root_names())
        return names

    def _load_database_roots(self) -> list[dict[str, Any]]:
        if self._database_roots is not None:
            return self._database_roots
        if self.db.table_exists("roots"):
            rows = self.db.fetch_all(
                """
                SELECT root_name AS database_root_name, path, role, enabled
                FROM roots
                ORDER BY root_name
                """
            )
        elif self.db.table_exists("logical_roots"):
            rows = self.db.fetch_all(
                """
                SELECT root_id AS database_root_name, current_path AS path, role, enabled
                FROM logical_roots
                ORDER BY root_id
                """
            )
        else:
            rows = []
        self._database_roots = rows
        return rows

    def _load_file_root_names(self) -> set[str]:
        if self._file_root_names is not None:
            return self._file_root_names
        if not self.db.table_exists("files"):
            names: set[str] = set()
        else:
            names = {
                str(row["root_name"])
                for row in self.db.fetch_all(
                    """
                    SELECT DISTINCT root_name
                    FROM files
                    WHERE root_name IS NOT NULL AND TRIM(root_name) <> ''
                    ORDER BY root_name
                    """
                )
            }
        self._file_root_names = names
        return names


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
