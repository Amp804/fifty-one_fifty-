from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, Mapping


REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_ENV_VAR = "LIBRARY_MANAGER_CONFIG"
APP_DIR_NAME = "FiftyOneFifty"
REPO_LOCAL_CONFIG = REPO_ROOT / "config" / "library_manager.local.json"


def default_user_config_path(environ: Mapping[str, str] | None = None) -> Path:
    env = environ or os.environ
    local_app_data = str(env.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        return Path(local_app_data) / APP_DIR_NAME / "config.json"
    return Path.home() / ".fiftyonefifty" / "config.json"


def resolve_config_path(
    config_path: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    prefer_existing: bool = True,
) -> Path:
    env = environ or os.environ
    if config_path:
        return Path(config_path)
    env_path = str(env.get(CONFIG_ENV_VAR) or "").strip()
    if env_path:
        return Path(env_path)
    default_path = default_user_config_path(env)
    if prefer_existing:
        if default_path.exists():
            return default_path
        if REPO_LOCAL_CONFIG.exists():
            return REPO_LOCAL_CONFIG
    return default_path


def default_fixture_path() -> Path:
    return REPO_ROOT / "tests" / "fixtures" / "synthetic_library_fixture.sqlite"


def default_reports_dir() -> Path:
    return default_user_config_path().parent / "reports"


@dataclass(frozen=True)
class DatabaseConfig:
    production_path: Path = field(default_factory=lambda: default_user_config_path().parent / "library_index.sqlite")
    fixture_path: Path = field(default_factory=default_fixture_path)

    def to_dict(self) -> dict[str, str]:
        return {
            "production_path": str(self.production_path),
            "fixture_path": str(self.fixture_path),
        }


@dataclass(frozen=True)
class PathsConfig:
    reports_dir: Path = field(default_factory=default_reports_dir)
    ig_folder_index: Path | None = None
    legacy_scripts_dir: Path | None = None
    group_by_size_scripts_dir: Path | None = None
    move_and_rename_scripts_dir: Path | None = None
    fiftyone_python: Path | None = None
    fiftyone_plugin_dir: Path | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "reports_dir": str(self.reports_dir),
            "ig_folder_index": _path_to_text(self.ig_folder_index),
            "legacy_scripts_dir": _path_to_text(self.legacy_scripts_dir),
            "group_by_size_scripts_dir": _path_to_text(self.group_by_size_scripts_dir),
            "move_and_rename_scripts_dir": _path_to_text(self.move_and_rename_scripts_dir),
            "fiftyone_python": _path_to_text(self.fiftyone_python),
            "fiftyone_plugin_dir": _path_to_text(self.fiftyone_plugin_dir),
        }


@dataclass(frozen=True)
class LibraryRootConfig:
    root_id: str
    root_name: str
    path: Path
    database_root_name: str | None = None
    role: str = "library"
    enabled: bool = True
    notes: str | None = None
    order: int = 0

    @property
    def name(self) -> str:
        return self.root_name

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "root_id": self.root_id,
            "name": self.root_name,
            "path": str(self.path),
            "role": self.role,
            "enabled": self.enabled,
            "order": self.order,
        }
        if self.database_root_name:
            payload["database_root_name"] = self.database_root_name
        if self.notes:
            payload["notes"] = self.notes
        return payload


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    provider_type: str
    enabled: bool = False
    base_url: str | None = None
    api_key_env: str | None = None
    local: bool = True
    models: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider_id": self.provider_id,
            "provider_type": self.provider_type,
            "enabled": self.enabled,
            "local": self.local,
            "models": list(self.models),
        }
        if self.base_url:
            payload["base_url"] = self.base_url
        if self.api_key_env:
            payload["api_key_env"] = self.api_key_env
        return payload


@dataclass(frozen=True)
class AppConfig:
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    library_roots: list[LibraryRootConfig] = field(default_factory=list)
    optional_model_locations: list[Path] = field(default_factory=list)
    providers: list[ProviderConfig] = field(default_factory=list)
    config_path: Path | None = None

    @classmethod
    def defaults(cls) -> "AppConfig":
        providers = [
            ProviderConfig(
                provider_id="local_ollama",
                provider_type="ollama",
                enabled=os.environ.get("LIBRARY_MANAGER_ENABLE_OLLAMA") == "1",
                base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
                local=True,
                models=[],
            ),
            ProviderConfig(
                provider_id="local_openai_compatible",
                provider_type="openai_compatible",
                enabled=os.environ.get("LIBRARY_MANAGER_ENABLE_LOCAL_OPENAI_COMPATIBLE") == "1",
                base_url=os.environ.get("LIBRARY_MANAGER_LOCAL_OPENAI_COMPATIBLE_BASE_URL"),
                api_key_env="LIBRARY_MANAGER_LOCAL_OPENAI_COMPATIBLE_API_KEY",
                local=True,
                models=[],
            ),
            ProviderConfig(
                provider_id="cloud_openai_compatible",
                provider_type="openai_compatible",
                enabled=os.environ.get("LIBRARY_MANAGER_ENABLE_CLOUD_OPENAI_COMPATIBLE") == "1",
                base_url=os.environ.get("LIBRARY_MANAGER_CLOUD_OPENAI_COMPATIBLE_BASE_URL"),
                api_key_env="LIBRARY_MANAGER_CLOUD_OPENAI_COMPATIBLE_API_KEY",
                local=False,
                models=[],
            ),
        ]
        return cls(providers=providers)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], *, config_path: Path | None = None) -> "AppConfig":
        defaults = cls.defaults()
        db_payload = _mapping(payload.get("database"))
        paths_payload = _mapping(payload.get("paths"))
        database = DatabaseConfig(
            production_path=_path(db_payload.get("production_path"), defaults.database.production_path),
            fixture_path=_path(db_payload.get("fixture_path"), defaults.database.fixture_path),
        )
        paths = PathsConfig(
            reports_dir=_path(paths_payload.get("reports_dir"), defaults.paths.reports_dir),
            ig_folder_index=_optional_path(paths_payload.get("ig_folder_index"), defaults.paths.ig_folder_index),
            legacy_scripts_dir=_optional_path(paths_payload.get("legacy_scripts_dir"), defaults.paths.legacy_scripts_dir),
            group_by_size_scripts_dir=_optional_path(
                paths_payload.get("group_by_size_scripts_dir"),
                defaults.paths.group_by_size_scripts_dir,
            ),
            move_and_rename_scripts_dir=_optional_path(
                paths_payload.get("move_and_rename_scripts_dir"),
                defaults.paths.move_and_rename_scripts_dir,
            ),
            fiftyone_python=_optional_path(paths_payload.get("fiftyone_python"), defaults.paths.fiftyone_python),
            fiftyone_plugin_dir=_optional_path(paths_payload.get("fiftyone_plugin_dir"), defaults.paths.fiftyone_plugin_dir),
        )
        roots = [_root_from_dict(item, index) for index, item in enumerate(payload.get("library_roots", []) or [])]
        model_locations = [Path(str(item)) for item in payload.get("optional_model_locations", []) or []]
        providers = [_provider_from_dict(item) for item in payload.get("providers", []) or []]
        return cls(
            database=database,
            paths=paths,
            library_roots=roots,
            optional_model_locations=model_locations,
            providers=providers or defaults.providers,
            config_path=config_path,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "database": self.database.to_dict(),
            "paths": self.paths.to_dict(),
            "library_roots": [root.to_dict() for root in sorted(self.library_roots, key=lambda item: item.order)],
            "optional_model_locations": [str(path) for path in self.optional_model_locations],
            "providers": [provider.to_dict() for provider in self.providers],
        }


def load_config(config_path: str | os.PathLike[str] | None = None) -> AppConfig:
    path = resolve_config_path(config_path)
    if not path.exists():
        defaults = AppConfig.defaults()
        return AppConfig(
            database=defaults.database,
            paths=defaults.paths,
            library_roots=defaults.library_roots,
            optional_model_locations=defaults.optional_model_locations,
            providers=defaults.providers,
            config_path=path,
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"Configuration root must be a JSON object: {path}")
    return AppConfig.from_dict(payload, config_path=path)


def _root_from_dict(item: Mapping[str, Any], index: int) -> LibraryRootConfig:
    root_id = str(item["root_id"]).strip()
    name = str(item.get("name") or item.get("root_name") or root_id).strip()
    return LibraryRootConfig(
        root_id=root_id,
        root_name=name,
        path=Path(str(item["path"])),
        database_root_name=str(item["database_root_name"]).strip() if item.get("database_root_name") else None,
        role=str(item.get("role") or "library"),
        enabled=bool(item.get("enabled", True)),
        notes=str(item["notes"]) if item.get("notes") else None,
        order=int(item.get("order", index)),
    )


def _provider_from_dict(item: Mapping[str, Any]) -> ProviderConfig:
    return ProviderConfig(
        provider_id=str(item["provider_id"]),
        provider_type=str(item["provider_type"]),
        enabled=bool(item.get("enabled", False)),
        base_url=str(item["base_url"]) if item.get("base_url") else None,
        api_key_env=str(item["api_key_env"]) if item.get("api_key_env") else None,
        local=bool(item.get("local", True)),
        models=[str(model) for model in item.get("models", [])],
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _path(value: Any, fallback: Path) -> Path:
    if value in (None, ""):
        return fallback
    return Path(str(value))


def _optional_path(value: Any, fallback: Path | None) -> Path | None:
    if value in (None, ""):
        return fallback
    return Path(str(value))


def _path_to_text(value: Path | None) -> str | None:
    return str(value) if value is not None else None
