from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from library_manager.asset_identity import (
    ASSET_IDENTITY_UPDATE_TRIGGER,
    AssetIdentityMigrationRequiredError,
    insert_asset_identity,
    inspect_asset_identity_schema,
    install_asset_identity_schema,
    read_asset_identities,
    require_asset_identity_schema,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location_generation import STATE_TABLE_SQL


KNOWN_UUID = "00000000-0000-4000-8000-000000000010"


class AssetIdentityLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db_path = self.root / "fixture.sqlite"
        self.image_path = self.root / "fixture.jpg"
        self.image_path.write_bytes(b"synthetic source file")
        self.db = ReadOnlySQLite(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "CREATE TABLE files (file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
            )
            conn.execute("INSERT INTO files VALUES (10, ?)", (str(self.image_path),))
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 10, asset_id_factory=lambda: KNOWN_UUID)
            conn.commit()

    def snapshot(self) -> dict[str, bytes]:
        return {item.name: item.read_bytes() for item in self.root.iterdir()}

    def test_lookup_works_with_extra_mutation_triggers_and_preserves_fixture(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TRIGGER extra_files_guard BEFORE UPDATE ON files
                BEGIN SELECT RAISE(ABORT, 'fixture files guard'); END;
                CREATE TRIGGER extra_identity_guard BEFORE UPDATE ON asset_identities
                BEGIN SELECT RAISE(ABORT, 'fixture identities guard'); END;
                """
            )
            with self.assertRaises(AssetIdentityMigrationRequiredError):
                require_asset_identity_schema(conn)

        before = self.snapshot()
        schema = inspect_asset_identity_schema(self.db)
        self.assertTrue(schema["lookup_ready"])
        self.assertFalse(schema["schema_ready"])
        self.assertTrue(schema["migration_required"])
        self.assertEqual(read_asset_identities(self.db, [10]), {})
        self.assertEqual(read_asset_identities(self.db, [10, 20], lookup_only=True), {10: KNOWN_UUID})
        self.assertEqual(read_asset_identities(self.db, [20], lookup_only=True), {})
        with self.assertRaises(ValueError):
            read_asset_identities(self.db, ["invalid"], lookup_only=True)
        self.assertEqual(self.snapshot(), before)

    def test_lookup_rejects_noncanonical_identity_trigger(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                f"""
                DROP TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER};
                CREATE TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}
                BEFORE UPDATE ON asset_identities BEGIN SELECT 1; END;
                """
            )

        before = self.snapshot()
        schema = inspect_asset_identity_schema(self.db)
        self.assertFalse(schema["lookup_ready"])
        self.assertFalse(schema["schema_ready"])
        self.assertEqual(read_asset_identities(self.db, [10], lookup_only=True), {})
        self.assertEqual(self.snapshot(), before)

    def test_lookup_rejects_unavailable_parent_trigger_dependency(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TRIGGER extra_files_dependency BEFORE UPDATE ON files
                BEGIN SELECT missing_fixture_function(); END;
                """
            )

        before = self.snapshot()
        schema = inspect_asset_identity_schema(self.db)
        self.assertFalse(schema["lookup_ready"])
        self.assertFalse(schema["schema_ready"])
        self.assertEqual(read_asset_identities(self.db, [10], lookup_only=True), {})
        self.assertEqual(self.snapshot(), before)

    def test_lookup_rejects_partial_file_location_generation_schema(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(STATE_TABLE_SQL)
            conn.commit()

        before = self.snapshot()
        schema = inspect_asset_identity_schema(self.db)
        self.assertFalse(schema["lookup_ready"])
        self.assertFalse(schema["schema_ready"])
        self.assertEqual(read_asset_identities(self.db, [10], lookup_only=True), {})
        self.assertEqual(self.snapshot(), before)
