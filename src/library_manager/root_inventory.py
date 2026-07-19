from __future__ import annotations

from typing import Any

from library_manager.config import AppConfig, LibraryRootConfig
from library_manager.db.repositories import LibraryRepository
from library_manager.root_config import root_runtime_status
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver


class RootInventoryService:
    def __init__(self, repo: LibraryRepository, config: AppConfig):
        self.repo = repo
        self.config = config
        self.resolver = LibraryRootResolver(repo.db, config)

    def list_roots(self) -> list[dict[str, Any]]:
        observed_rows = self.repo.roots()
        observed_by_name = {str(row.get("root_name") or ""): row for row in observed_rows}
        configured = sorted(self.config.library_roots, key=lambda item: item.order)
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for root in configured:
            resolved = self.resolver.inspect_configured(root)
            observed = observed_by_name.get(resolved.database_root_name or "")
            if resolved.database_root_name:
                seen.add(resolved.database_root_name)
            items.append(self._merge_root(root, observed, resolved=resolved))
        for key in sorted(set(observed_by_name) - seen):
            items.append(self._merge_root(None, observed_by_name[key], resolved=None))
        return items

    def get_root(self, root_id: str) -> dict[str, Any] | None:
        try:
            logical_root_id = self.resolver.resolve(
                root_id,
                require_database=False,
                require_enabled=False,
            ).logical_root_id
        except LibraryRootResolutionError:
            return None
        for root in self.list_roots():
            if root.get("root_id") == logical_root_id:
                return root
        return None

    def _merge_root(self, configured: LibraryRootConfig | None, observed: dict[str, Any] | None, *, resolved) -> dict[str, Any]:
        root_id = configured.root_id if configured else None
        root_name = configured.root_name if configured else str((observed or {}).get("root_name") or "")
        database_root_name = resolved.database_root_name if resolved else str((observed or {}).get("root_name") or "") or None
        configured_database_root_name = resolved.configured_database_root_name if resolved else None
        database_mapping_proven = bool(resolved.database_mapping_proven) if resolved else False
        configured_path = str(configured.path) if configured else None
        sqlite_path = str((observed or {}).get("path") or "") or None
        status = root_runtime_status(configured) if configured else {}
        configured_enabled = configured.enabled if configured else None
        sqlite_enabled = _coerce_bool((observed or {}).get("enabled"))
        observed_in_sqlite = observed is not None
        source = _source(configured is not None, observed_in_sqlite)
        warnings: list[str] = list(resolved.warnings if resolved else ())
        if configured and status.get("path_status") != "available":
            warnings.append(f"Configured path is {status.get('path_status')}.")
        if observed and not configured:
            warnings.append("SQLite root has no current configured location.")
        mapping_status = "available" if database_mapping_proven else "partially_available"
        return {
            "root_id": root_id,
            "logical_root_id": root_id,
            "root_name": root_name,
            "name": root_name,
            "display_name": root_name if configured else None,
            "configured_database_root_name": configured_database_root_name,
            "database_root_name": database_root_name,
            "database_mapping_proven": database_mapping_proven,
            "status": mapping_status,
            "role": configured.role if configured else (observed or {}).get("role"),
            "enabled": configured_enabled if configured_enabled is not None else sqlite_enabled,
            "configured": configured is not None,
            "observed_in_sqlite": observed_in_sqlite,
            "source": source,
            "resolution_source": resolved.resolution_source if resolved else "sqlite_only",
            "path": configured_path or sqlite_path,
            "configured_path": configured_path,
            "sqlite_path": sqlite_path,
            "configured_enabled": configured_enabled,
            "sqlite_enabled": sqlite_enabled,
            "notes": configured.notes if configured else None,
            "order": configured.order if configured else None,
            "path_status": status.get("path_status") if configured else "unconfigured",
            "path_exists": status.get("path_exists") if configured else None,
            "path_readable": status.get("path_readable") if configured else None,
            "status_warnings": warnings,
            "sqlite": observed or None,
        }


def _root_key(row: dict[str, Any]) -> str:
    return str(row.get("root_id") or row.get("root_name") or "")


def _coerce_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _source(configured: bool, observed: bool) -> str:
    if configured and observed:
        return "configured_and_sqlite"
    if configured:
        return "configured_only"
    return "sqlite_only"
