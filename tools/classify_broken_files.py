from __future__ import annotations

import json

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.image_io.broken_files import write_broken_file_report


def main() -> None:
    config = load_config()
    db = ReadOnlySQLite(config.database.production_path, query_timeout_ms=120_000)
    paths = write_broken_file_report(
        db,
        config.paths.reports_dir / "broken_files",
        location_resolver=CurrentFileLocationResolver(db, config),
    )
    print(json.dumps({key: str(value) for key, value in paths.items()}, indent=2))


if __name__ == "__main__":
    main()
