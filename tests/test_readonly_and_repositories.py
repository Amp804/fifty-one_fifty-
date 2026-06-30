from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite, ReadOnlyViolation
from library_manager.db.repositories import LibraryRepository, display_path
from library_manager.db.schema_catalog import schema_summary


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class ReadOnlySQLiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ReadOnlySQLite(FIXTURE)

    def test_fixture_adapter_is_query_only(self) -> None:
        self.assertIn("mode=ro", self.db.uri)
        self.assertTrue(self.db.is_query_only())

    def test_write_attempt_fails(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            self.db.execute_write_for_test("CREATE TABLE should_not_exist (id INTEGER)")

    def test_unsafe_pragma_is_rejected(self) -> None:
        with self.assertRaises(ReadOnlyViolation):
            self.db.fetch_all("PRAGMA query_only=OFF")

    def test_production_default_uses_read_only_uri(self) -> None:
        production = ReadOnlySQLite(load_config().database.production_path)
        self.assertTrue(production.uri.endswith("?mode=ro"))
        if production.db_path.exists() and os.environ.get("LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE") != "1":
            self.assertTrue(production.is_query_only())

    def test_schema_summary(self) -> None:
        summary = schema_summary(self.db)
        names = {item["name"] for item in summary["objects"]}
        self.assertIn("files", names)
        self.assertIn("v_current_locations", names)

    def test_root_relative_display_path(self) -> None:
        self.assertEqual(display_path("ig", "folder\\image.jpg", "G:\\ignored\\image.jpg"), "ig:folder\\image.jpg")


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = LibraryRepository(ReadOnlySQLite(FIXTURE))

    def test_roots_and_file_pagination(self) -> None:
        roots = self.repo.roots()
        self.assertEqual(roots[0]["root_name"], "ig")
        page = self.repo.files(limit=2, offset=1, root="ig")
        self.assertEqual(page["limit"], 2)
        self.assertEqual(page["offset"], 1)
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(page["items"][0]["display_path"].startswith("ig:"))

    def test_model_inventory(self) -> None:
        inventory = self.repo.model_inventory()
        self.assertIn("face_embeddings", inventory)
        statuses = {(row["model"], row["status"]) for row in inventory["face_embeddings"]}
        self.assertIn(("buffalo_l", "face_found"), statuses)

    def test_people_and_dataset_fallbacks(self) -> None:
        people = self.repo.people(limit=10)
        labels = {item["primary_display_name"] for item in people["items"]}
        self.assertIn("joialexandri", labels)
        datasets = self.repo.datasets()
        self.assertTrue(datasets["registry_exists"])
        self.assertEqual(datasets["items"][0]["name"], "fixture_training")

    def test_processing_gaps_uses_view(self) -> None:
        gaps = self.repo.processing_gaps(limit=20)
        ids = {row["file_id"] for row in gaps}
        self.assertIn(106, ids)
        self.assertIn(108, ids)


if __name__ == "__main__":
    unittest.main()
