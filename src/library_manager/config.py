from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class DatabaseConfig:
    production_path: Path = Path(r"G:\Programs\scripts\library_index\library_index.sqlite")
    fixture_path: Path = REPO_ROOT / "tests" / "fixtures" / "synthetic_library_fixture.sqlite"


@dataclass(frozen=True)
class PathsConfig:
    reports_dir: Path = REPO_ROOT / "reports"
    legacy_scripts_dir: Path = Path(r"G:\Programs\scripts\library_index")
    group_by_size_scripts_dir: Path = Path(r"G:\Programs\scripts\group by size")
    move_and_rename_scripts_dir: Path = Path(r"G:\Programs\scripts\move and rename")
    fiftyone_python: Path = Path(r"G:\Programs\fiftyone\venv\Scripts\python.exe")
    fiftyone_plugin_dir: Path = Path(r"C:\Users\ajone\fiftyone\__plugins__")


@dataclass(frozen=True)
class LibraryRootConfig:
    root_id: str
    root_name: str
    path: Path
    role: str


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    provider_type: str
    enabled: bool = False
    base_url: str | None = None
    api_key_env: str | None = None
    local: bool = True
    models: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AppConfig:
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    library_roots: list[LibraryRootConfig] = field(default_factory=list)
    optional_model_locations: list[Path] = field(default_factory=list)
    providers: list[ProviderConfig] = field(default_factory=list)

    @classmethod
    def defaults(cls) -> "AppConfig":
        roots = [
            LibraryRootConfig("ig", "ig", Path(r"G:\photo_data\working_sets\ig"), "identity_registry"),
            LibraryRootConfig("erome_new", "erome_new", Path(r"G:\photo_data\working_sets\new_set\1 erome new"), "raw_incoming"),
            LibraryRootConfig("erome2", "erome2", Path(r"G:\photo_data\working_sets\new_set\2 erome 2"), "active_candidate_mine"),
            LibraryRootConfig("decided_good", "decided_good", Path(r"G:\photo_data\working_sets\new_set\decided\good"), "curated_candidates"),
            LibraryRootConfig("decided_people", "decided_people", Path(r"G:\photo_data\working_sets\new_set\decided\people"), "curated_people"),
            LibraryRootConfig(
                "big_dataset_good_copy",
                "big_dataset_good_Copy",
                Path(r"G:\photo_data\working_sets\big_dataset_good_Copy"),
                "captioned_unembedded",
            ),
        ]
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
        return cls(library_roots=roots, providers=providers)


def _path(value: Any, fallback: Path) -> Path:
    if value in (None, ""):
        return fallback
    return Path(str(value))


def load_config(config_path: str | os.PathLike[str] | None = None) -> AppConfig:
    path_text = str(config_path or os.environ.get("LIBRARY_MANAGER_CONFIG", "")).strip()
    if not path_text:
        return AppConfig.defaults()

    path = Path(path_text)
    payload = json.loads(path.read_text(encoding="utf-8"))
    defaults = AppConfig.defaults()
    db_payload = payload.get("database", {})
    paths_payload = payload.get("paths", {})
    database = DatabaseConfig(
        production_path=_path(db_payload.get("production_path"), defaults.database.production_path),
        fixture_path=_path(db_payload.get("fixture_path"), defaults.database.fixture_path),
    )
    paths = PathsConfig(
        reports_dir=_path(paths_payload.get("reports_dir"), defaults.paths.reports_dir),
        legacy_scripts_dir=_path(paths_payload.get("legacy_scripts_dir"), defaults.paths.legacy_scripts_dir),
        group_by_size_scripts_dir=_path(
            paths_payload.get("group_by_size_scripts_dir"),
            defaults.paths.group_by_size_scripts_dir,
        ),
        move_and_rename_scripts_dir=_path(
            paths_payload.get("move_and_rename_scripts_dir"),
            defaults.paths.move_and_rename_scripts_dir,
        ),
        fiftyone_python=_path(paths_payload.get("fiftyone_python"), defaults.paths.fiftyone_python),
        fiftyone_plugin_dir=_path(paths_payload.get("fiftyone_plugin_dir"), defaults.paths.fiftyone_plugin_dir),
    )
    roots = [
        LibraryRootConfig(
            root_id=str(item["root_id"]),
            root_name=str(item.get("root_name") or item["root_id"]),
            path=Path(str(item["path"])),
            role=str(item.get("role") or "unknown"),
        )
        for item in payload.get("library_roots", [])
    ]
    model_locations = [Path(str(item)) for item in payload.get("optional_model_locations", [])]
    providers = [
        ProviderConfig(
            provider_id=str(item["provider_id"]),
            provider_type=str(item["provider_type"]),
            enabled=bool(item.get("enabled", False)),
            base_url=str(item["base_url"]) if item.get("base_url") else None,
            api_key_env=str(item["api_key_env"]) if item.get("api_key_env") else None,
            local=bool(item.get("local", True)),
            models=[str(model) for model in item.get("models", [])],
        )
        for item in payload.get("providers", [])
    ]
    return AppConfig(
        database=database,
        paths=paths,
        library_roots=roots or defaults.library_roots,
        optional_model_locations=model_locations,
        providers=providers or defaults.providers,
    )
