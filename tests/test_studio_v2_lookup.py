"""Read-only Studio compatibility with the exact maintained v2 foundation."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from library_manager import guarded_operation_checkpoint as checkpoint
from library_manager.asset_identity import inspect_asset_identity_schema, read_asset_identities
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
from library_manager.studio import StudioRepository
from tools.create_studio_demo import create_demo


def install_synthetic_v2(conn):
    # Build the maintained v2 DDL from the reviewed v1/v2 contract delta. This
    # is fixture-only and deliberately does not migrate any real catalog.
    checkpoint.install_guarded_operation_checkpoint_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    install_file_location_namespace_generation_in_transaction(conn, installed_at="2026-12-19T00:00:00.000Z")
    conn.commit()
    row = conn.execute("SELECT * FROM guarded_operation_checkpoint_installation").fetchone()
    conn.execute("PRAGMA foreign_keys=OFF")
    for name in checkpoint._TRIGGER_SQL:
        conn.execute(f'DROP TRIGGER "{name}"')
    for name in (checkpoint.CHECKPOINTS_TABLE, checkpoint.OPERATIONS_TABLE, checkpoint.INSTALLATION_TABLE):
        conn.execute(f'DROP TABLE "{name}"')
    tables = checkpoint._TABLE_SQL.copy()
    tables[checkpoint.INSTALLATION_TABLE] = tables[checkpoint.INSTALLATION_TABLE].replace("guarded_operation_checkpoint.v1", "guarded_operation_checkpoint.v2").replace("schema_version = 1", "schema_version = 2")
    for name in (checkpoint.OPERATIONS_TABLE, checkpoint.CHECKPOINTS_TABLE):
        tables[name] = tables[name].replace("schema_version = 1", "schema_version IN (1, 2)")
        tables[name] = tables[name].replace("'committed', 'complete', 'abandoned'", "'committed', 'deferred', 'partial', 'complete', 'abandoned'")
    tables[checkpoint.OPERATIONS_TABLE] = tables[checkpoint.OPERATIONS_TABLE].replace("'active', 'complete', 'abandoned'", "'active', 'complete', 'partial', 'abandoned'")
    for sql in tables.values():
        conn.execute(sql)
    conn.execute("INSERT INTO guarded_operation_checkpoint_installation VALUES (?,?,?,?,?,?,?)", (row[0], "guarded_operation_checkpoint.v2", 2, *row[3:6], "be84c8dd3847e421f9979a4ec03fa5b532bc795713d5e0d8a0ef4f5656955de0"))
    for sql in (*checkpoint._INDEX_SQL.values(), *checkpoint._TRIGGER_SQL.values()):
        conn.execute(sql)
    conn.commit()


class StudioV2LookupTests(unittest.TestCase):
    def test_exact_v2_location_generation_allows_read_only_lookup_and_studio_resolution(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = load_config(create_demo(Path(temporary) / "demo", 5))
            path = config.database.fixture_path
            with closing(sqlite3.connect(path)) as conn:
                install_synthetic_v2(conn)
                expected = conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=1").fetchone()[0]
            db = ReadOnlySQLite(path)
            facts = inspect_asset_identity_schema(db)
            self.assertTrue(facts["lookup_ready"], facts["incompatible_reasons"])
            self.assertFalse(facts["schema_ready"])
            self.assertEqual(read_asset_identities(db, [1], lookup_only=True), {1: expected})
            self.assertEqual(read_asset_identities(db, [1]), {})
            row = StudioRepository(db, config).detail(1)
            self.assertEqual(row["asset_id"], expected)
            self.assertTrue(row["available"])
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("DROP INDEX ux_guarded_operations_active_scope")
                conn.commit()
            self.assertFalse(inspect_asset_identity_schema(db)["lookup_ready"])
            self.assertEqual(read_asset_identities(db, [1], lookup_only=True), {})
