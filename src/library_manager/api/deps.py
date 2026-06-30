from __future__ import annotations

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import LibraryRepository


def get_db(profile: str = "production") -> ReadOnlySQLite:
    config = load_config()
    if profile == "fixture":
        return ReadOnlySQLite(config.database.fixture_path)
    return ReadOnlySQLite(config.database.production_path)


def get_repo(profile: str = "production") -> LibraryRepository:
    return LibraryRepository(get_db(profile))

