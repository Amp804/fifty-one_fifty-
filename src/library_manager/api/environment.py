from __future__ import annotations

from fastapi import APIRouter

from library_manager.config import load_config

from .envelope import envelope


router = APIRouter(tags=["environment"])


@router.get("/environment")
def environment():
    config = load_config()
    return envelope(
        {
            "production_database": str(config.database.production_path),
            "fixture_database": str(config.database.fixture_path),
            "reports_dir": str(config.paths.reports_dir),
            "legacy_scripts_dir": str(config.paths.legacy_scripts_dir),
            "group_by_size_scripts_dir": str(config.paths.group_by_size_scripts_dir),
            "move_and_rename_scripts_dir": str(config.paths.move_and_rename_scripts_dir),
            "fiftyone_python": str(config.paths.fiftyone_python),
            "fiftyone_plugin_dir": str(config.paths.fiftyone_plugin_dir),
            "library_roots": [
                {"root_id": root.root_id, "root_name": root.root_name, "path": str(root.path), "role": root.role}
                for root in config.library_roots
            ],
        }
    )

