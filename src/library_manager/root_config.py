from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
from typing import Any, Iterable

from library_manager.config import AppConfig, LibraryRootConfig, load_config, resolve_config_path
from library_manager.workflow_policy import validate_workflow_config


class RootConfigError(ValueError):
    pass


class DuplicateRootIdError(RootConfigError):
    pass


class DuplicateRootPathError(RootConfigError):
    pass


class DuplicateDatabaseRootNameError(RootConfigError):
    pass


class RootNotFoundError(RootConfigError):
    pass


class RootPathUnavailableError(RootConfigError):
    pass


def normalize_path_key(path: str | os.PathLike[str]) -> str:
    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    normalized = os.path.normpath(os.path.abspath(expanded))
    return os.path.normcase(normalized).rstrip("\\/")


def root_runtime_status(root: LibraryRootConfig) -> dict[str, Any]:
    exists = root.path.exists()
    readable = exists and os.access(root.path, os.R_OK)
    if not exists:
        status = "missing"
    elif not readable:
        status = "unreadable"
    elif not root.path.is_dir():
        status = "not_directory"
    else:
        status = "available"
    return {
        "path_exists": exists,
        "path_readable": readable,
        "path_is_directory": root.path.is_dir() if exists else False,
        "path_status": status,
    }


class LocalConfigStore:
    def __init__(self, config_path: str | os.PathLike[str] | None = None):
        self.path = resolve_config_path(config_path, prefer_existing=not bool(config_path))

    def load(self) -> AppConfig:
        return load_config(self.path)

    def save(self, config: AppConfig) -> None:
        self._validate(config.library_roots)
        validate_workflow_config(config)
        payload = config.to_dict()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f"{self.path.name}.tmp")
        backup_path = self.path.with_name(f"{self.path.name}.bak")
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        parsed = json.loads(text)
        AppConfig.from_dict(parsed, config_path=self.path)
        tmp_path.write_text(text, encoding="utf-8")
        if self.path.exists():
            backup_path.write_bytes(self.path.read_bytes())
        os.replace(tmp_path, self.path)

    def initialize(
        self,
        *,
        production_path: str | os.PathLike[str] | None = None,
        fixture_path: str | os.PathLike[str] | None = None,
    ) -> AppConfig:
        config = self.load()
        database = replace(
            config.database,
            production_path=Path(production_path) if production_path else config.database.production_path,
            fixture_path=Path(fixture_path) if fixture_path else config.database.fixture_path,
        )
        updated = replace(config, database=database, config_path=self.path)
        self.save(updated)
        return updated

    def list_roots(self) -> list[LibraryRootConfig]:
        return sorted(self.load().library_roots, key=lambda item: item.order)

    def add_root(
        self,
        *,
        root_id: str,
        path: str | os.PathLike[str],
        name: str | None = None,
        database_root_name: str | None = None,
        role: str = "library",
        enabled: bool = True,
        notes: str | None = None,
        allow_unavailable: bool = False,
    ) -> AppConfig:
        config = self.load()
        roots = sorted(config.library_roots, key=lambda item: item.order)
        root = LibraryRootConfig(
            root_id=_clean_root_id(root_id),
            root_name=str(name or root_id).strip(),
            path=Path(path),
            database_root_name=str(database_root_name).strip() if database_root_name else None,
            role=str(role or "library"),
            enabled=bool(enabled),
            notes=notes,
            order=_next_order(roots),
        )
        self._ensure_available_if_required(root, allow_unavailable)
        self._validate([*roots, root])
        updated = replace(config, library_roots=[*roots, root], config_path=self.path)
        self.save(updated)
        return updated

    def edit_root(
        self,
        root_id: str,
        *,
        name: str | None = None,
        database_root_name: str | None = None,
        role: str | None = None,
        notes: str | None = None,
        path: str | os.PathLike[str] | None = None,
        enabled: bool | None = None,
        allow_unavailable: bool = False,
    ) -> AppConfig:
        config = self.load()
        roots = []
        found = False
        for root in sorted(config.library_roots, key=lambda item: item.order):
            if root.root_id != root_id:
                roots.append(root)
                continue
            found = True
            updated_root = replace(
                root,
                root_name=str(name).strip() if name is not None else root.root_name,
                database_root_name=(
                    str(database_root_name).strip() if database_root_name is not None else root.database_root_name
                ),
                role=str(role).strip() if role is not None else root.role,
                notes=notes if notes is not None else root.notes,
                path=Path(path) if path is not None else root.path,
                enabled=bool(enabled) if enabled is not None else root.enabled,
            )
            self._ensure_available_if_required(updated_root, allow_unavailable)
            roots.append(updated_root)
        if not found:
            raise RootNotFoundError(f"Root not found: {root_id}")
        self._validate(roots)
        updated = replace(config, library_roots=roots, config_path=self.path)
        self.save(updated)
        return updated

    def change_location(self, root_id: str, path: str | os.PathLike[str], *, allow_unavailable: bool = False) -> AppConfig:
        return self.edit_root(root_id, path=path, allow_unavailable=allow_unavailable)

    def set_enabled(self, root_id: str, enabled: bool) -> AppConfig:
        return self.edit_root(root_id, enabled=enabled, allow_unavailable=True)

    def unregister(self, root_id: str) -> AppConfig:
        config = self.load()
        roots = [root for root in config.library_roots if root.root_id != root_id]
        if len(roots) == len(config.library_roots):
            raise RootNotFoundError(f"Root not found: {root_id}")
        updated = replace(config, library_roots=_reorder(roots), config_path=self.path)
        self.save(updated)
        return updated

    def reorder(self, root_ids: Iterable[str]) -> AppConfig:
        config = self.load()
        ordered_ids = list(root_ids)
        by_id = {root.root_id: root for root in config.library_roots}
        if set(ordered_ids) != set(by_id):
            raise RootConfigError("Reorder list must contain every configured root_id exactly once")
        roots = [replace(by_id[root_id], order=index) for index, root_id in enumerate(ordered_ids)]
        updated = replace(config, library_roots=roots, config_path=self.path)
        self.save(updated)
        return updated

    def _validate(self, roots: list[LibraryRootConfig]) -> None:
        seen_ids: set[str] = set()
        seen_paths: dict[str, str] = {}
        seen_database_names: dict[str, str] = {}
        for root in roots:
            root_id = _clean_root_id(root.root_id)
            if root_id in seen_ids:
                raise DuplicateRootIdError(f"Duplicate root_id: {root_id}")
            seen_ids.add(root_id)
            key = normalize_path_key(root.path)
            if key in seen_paths:
                raise DuplicateRootPathError(f"Duplicate root path for {root_id} and {seen_paths[key]}: {root.path}")
            seen_paths[key] = root_id
            database_root_name = str(root.database_root_name or "").strip()
            if database_root_name:
                if database_root_name in seen_database_names:
                    raise DuplicateDatabaseRootNameError(
                        f"Duplicate database_root_name for {root_id} and {seen_database_names[database_root_name]}: "
                        f"{database_root_name}"
                    )
                seen_database_names[database_root_name] = root_id

    def _ensure_available_if_required(self, root: LibraryRootConfig, allow_unavailable: bool) -> None:
        status = root_runtime_status(root)
        if allow_unavailable:
            return
        if status["path_status"] != "available":
            raise RootPathUnavailableError(
                f"Root path is {status['path_status']}; pass allow_unavailable=True to save it anyway: {root.path}"
            )


def _clean_root_id(value: str) -> str:
    root_id = str(value).strip()
    if not root_id:
        raise RootConfigError("root_id is required")
    if any(char in root_id for char in "\\/:*?\"<>|"):
        raise RootConfigError(f"root_id contains invalid path-like characters: {root_id}")
    return root_id


def _next_order(roots: list[LibraryRootConfig]) -> int:
    if not roots:
        return 0
    return max(root.order for root in roots) + 1


def _reorder(roots: list[LibraryRootConfig]) -> list[LibraryRootConfig]:
    return [replace(root, order=index) for index, root in enumerate(sorted(roots, key=lambda item: item.order))]
