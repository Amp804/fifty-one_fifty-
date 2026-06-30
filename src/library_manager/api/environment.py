from __future__ import annotations

from fastapi import APIRouter

from library_manager.config import load_config, resolve_config_path
from library_manager.root_config import root_runtime_status

from .envelope import envelope


router = APIRouter(tags=["environment"])


@router.get("/environment")
def environment():
    config = load_config()
    return envelope(
        {
            "production_database": str(config.database.production_path),
            "fixture_database": str(config.database.fixture_path),
            "config_path": str(config.config_path or resolve_config_path()),
            "config_exists": bool((config.config_path or resolve_config_path()).exists()),
            "reports_dir": str(config.paths.reports_dir),
            "legacy_scripts_dir": str(config.paths.legacy_scripts_dir) if config.paths.legacy_scripts_dir else None,
            "group_by_size_scripts_dir": str(config.paths.group_by_size_scripts_dir) if config.paths.group_by_size_scripts_dir else None,
            "move_and_rename_scripts_dir": str(config.paths.move_and_rename_scripts_dir) if config.paths.move_and_rename_scripts_dir else None,
            "fiftyone_python": str(config.paths.fiftyone_python) if config.paths.fiftyone_python else None,
            "fiftyone_plugin_dir": str(config.paths.fiftyone_plugin_dir) if config.paths.fiftyone_plugin_dir else None,
            "library_roots": [
                {
                    "root_id": root.root_id,
                    "root_name": root.root_name,
                    "path": str(root.path),
                    "role": root.role,
                    "enabled": root.enabled,
                    "notes": root.notes,
                    **root_runtime_status(root),
                }
                for root in config.library_roots
            ],
        }
    )
