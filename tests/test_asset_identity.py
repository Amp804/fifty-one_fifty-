from __future__ import annotations

from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.asset_identity import (
    ASSET_IDENTITY_DELETE_TRIGGER,
    ASSET_IDENTITY_INSERT_TRIGGER,
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL,
    ASSET_IDENTITY_INSERT_TRIGGER_SQL,
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_TABLE_SQL,
    ASSET_IDENTITY_TABLE,
    ASSET_IDENTITY_UPDATE_TRIGGER,
    ASSET_IDENTITY_UPDATE_TRIGGER_SQL,
    ASSET_IDENTITY_DELETE_TRIGGER_SQL,
    AssetIdentityMigrationRequiredError,
    insert_asset_identity,
    inspect_asset_identity_coverage_connection,
    inspect_asset_identity_schema,
    install_asset_identity_schema,
    is_valid_asset_id,
    new_asset_id,
    plan_asset_identity_backfill,
    read_asset_identities,
    require_asset_identity_schema,
    require_asset_identity_write_ready,
    validate_asset_id,
)
from library_manager.db.readonly import ReadOnlySQLite
from tools.plan_asset_identity import build_parser, main as plan_cli


class AssetIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "identity.sqlite"
        self._create_base_database()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_uuid4_generation_and_strict_canonical_validation(self) -> None:
        generated = {new_asset_id() for _ in range(50)}
        self.assertEqual(len(generated), 50)
        for value in generated:
            self.assertEqual(validate_asset_id(value), value)
            self.assertTrue(is_valid_asset_id(value))
            self.assertEqual(value, value.lower())
            self.assertEqual(uuid.UUID(value).version, 4)

        canonical = self._uuid(0xABCDEF)
        invalid_values = (
            None,
            "",
            " ",
            canonical.upper(),
            "{" + canonical + "}",
            canonical.replace("-", ""),
            " " + canonical,
            canonical + " ",
            str(uuid.uuid1()),
            "00000000-0000-4000-7000-000000000001",
            "not-an-asset-id",
        )
        for value in invalid_values:
            with self.subTest(value=value):
                self.assertFalse(is_valid_asset_id(value))
                with self.assertRaises(ValueError):
                    validate_asset_id(value)

    def test_explicit_install_preserves_file_ids_and_relationships(self) -> None:
        before_file_ids = self._file_ids()
        before_hash_rows = self._hash_rows()
        with closing(sqlite3.connect(self.db_path)) as conn:
            readiness = install_asset_identity_schema(conn)
            self.assertTrue(readiness["schema_ready"])
            self.assertTrue(readiness["canonical_uuid_check_ready"])
            self.assertTrue(readiness["immutability_triggers_ready"])
            self.assertTrue(readiness["unique_asset_id_ready"])
            self.assertTrue(readiness["foreign_key_ready"])

        self.assertEqual(self._file_ids(), before_file_ids)
        self.assertEqual(self._hash_rows(), before_hash_rows)
        self.assertEqual(self._count(ASSET_IDENTITY_TABLE), 0)

    def test_database_enforces_uuid_uniqueness_and_mapping_immutability(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            first_id = insert_asset_identity(
                conn,
                10,
                asset_id_factory=lambda: self._uuid(10),
            )
            conn.commit()
            self.assertEqual(first_id, self._uuid(10))

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("BEGIN IMMEDIATE")
                insert_asset_identity(
                    conn,
                    20,
                    asset_id_factory=lambda: self._uuid(10),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE {ASSET_IDENTITY_TABLE} SET asset_id=? WHERE file_id=10",
                    (self._uuid(11),),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE {ASSET_IDENTITY_TABLE} SET file_id=20 WHERE file_id=10"
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    f"DELETE FROM {ASSET_IDENTITY_TABLE} WHERE file_id=10"
                )
            conn.rollback()

            stored = conn.execute(
                f"SELECT file_id, asset_id FROM {ASSET_IDENTITY_TABLE}"
            ).fetchall()
            self.assertEqual(stored, [(10, self._uuid(10))])

            invalid_sql_values = (
                self._uuid(0xABCDEF).upper(),
                "00000000-0000-1000-8000-000000000020",
                "00000000-0000-4000-7000-000000000020",
                "not-a-canonical-uuid",
            )
            for invalid_value in invalid_sql_values:
                with self.subTest(invalid_value=invalid_value):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            f"""
                            INSERT INTO {ASSET_IDENTITY_TABLE} (
                                file_id, asset_id, assigned_at,
                                assignment_source, schema_version
                            ) VALUES (
                                20, ?, '2026-07-26T12:34:56.789Z',
                                'direct-sql-test', 1
                            )
                            """,
                            (invalid_value,),
                        )
                    conn.rollback()

    def test_insert_or_replace_cannot_replace_asset_id_for_existing_file_id(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute("PRAGMA recursive_triggers=OFF")
            self.assertEqual(conn.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                10,
                asset_id_factory=lambda: self._uuid(10),
            )
            conn.commit()

            with self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "controlled helper authorization",
            ):
                conn.execute(
                    f"""
                    INSERT OR REPLACE INTO {ASSET_IDENTITY_TABLE} (
                        file_id, asset_id, assigned_at,
                        assignment_source, schema_version
                    ) VALUES (10, ?, 'replacement', 'direct-sql-test', 1)
                    """,
                    (self._uuid(11),),
                )
            conn.rollback()

            self.assertEqual(
                conn.execute(
                    f"SELECT file_id, asset_id FROM {ASSET_IDENTITY_TABLE}"
                ).fetchall(),
                [(10, self._uuid(10))],
            )

    def test_insert_or_replace_cannot_move_asset_id_to_another_file_id(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute("PRAGMA recursive_triggers=OFF")
            self.assertEqual(conn.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                10,
                asset_id_factory=lambda: self._uuid(10),
            )
            conn.commit()

            with self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "controlled helper authorization",
            ):
                conn.execute(
                    f"""
                    INSERT OR REPLACE INTO {ASSET_IDENTITY_TABLE} (
                        file_id, asset_id, assigned_at,
                        assignment_source, schema_version
                    ) VALUES (20, ?, 'replacement', 'direct-sql-test', 1)
                    """,
                    (self._uuid(10),),
                )
            conn.rollback()

            self.assertEqual(
                conn.execute(
                    f"SELECT file_id, asset_id FROM {ASSET_IDENTITY_TABLE}"
                ).fetchall(),
                [(10, self._uuid(10))],
            )

    def test_insert_rejects_empty_assignment_source_before_sql(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "assignment_source"):
                insert_asset_identity(
                    conn,
                    10,
                    asset_id_factory=lambda: self._uuid(10),
                    assignment_source="  ",
                )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                0,
            )

    def test_absent_schema_plan_is_read_only_and_reports_all_legacy_rows(self) -> None:
        schema_before = self._schema_sql()
        bytes_before = self.db_path.read_bytes()
        db = ReadOnlySQLite(self.db_path)

        self.assertEqual(read_asset_identities(db, [10, 20]), {})
        plan = plan_asset_identity_backfill(db)

        self.assertFalse(plan["schema_ready"])
        self.assertFalse(plan["coverage_ready"])
        self.assertTrue(plan["migration_required"])
        self.assertTrue(plan["backfill_required"])
        self.assertEqual(plan["total_registered_records"], 3)
        self.assertEqual(plan["records_with_asset_id"], 0)
        self.assertEqual(plan["records_missing_asset_id"], 3)
        self.assertEqual(plan["asset_ids_allocated"], 0)
        self.assertTrue(plan["read_only"])
        self.assertFalse(plan["database_written"])
        self.assertFalse(plan["apply_available"])
        self.assertEqual(self._schema_sql(), schema_before)
        self.assertEqual(self.db_path.read_bytes(), bytes_before)
        self.assertFalse(self._table_exists(ASSET_IDENTITY_TABLE))

    def test_api_startup_and_health_do_not_install_identity_schema(self) -> None:
        config_path = Path(self.tmp.name) / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "library_roots": [],
                    "providers": [],
                }
            ),
            encoding="utf-8",
        )
        schema_before = self._schema_sql()
        bytes_before = self.db_path.read_bytes()
        with mock.patch.dict(
            os.environ,
            {"LIBRARY_MANAGER_CONFIG": str(config_path)},
        ):
            response = TestClient(create_app()).get("/health?profile=fixture")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["query_only"])
        self.assertEqual(self._schema_sql(), schema_before)
        self.assertEqual(self.db_path.read_bytes(), bytes_before)
        self.assertFalse(self._table_exists(ASSET_IDENTITY_TABLE))

    def test_schema_ready_and_coverage_ready_are_distinct(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                10,
                asset_id_factory=lambda: self._uuid(10),
            )
            insert_asset_identity(
                conn,
                20,
                asset_id_factory=lambda: self._uuid(20),
            )
            conn.commit()

            coverage = inspect_asset_identity_coverage_connection(conn)
            self.assertTrue(coverage["schema_ready"])
            self.assertFalse(coverage["coverage_ready"])
            self.assertEqual(coverage["records_missing_asset_id"], 1)
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(AssetIdentityMigrationRequiredError):
                require_asset_identity_write_ready(conn)
            self.assertTrue(require_asset_identity_schema(conn)["schema_ready"])

            insert_asset_identity(
                conn,
                30,
                asset_id_factory=lambda: self._uuid(30),
            )
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            complete = require_asset_identity_write_ready(conn)
            self.assertTrue(complete["schema_ready"])
            self.assertTrue(complete["coverage_ready"])

        plan = plan_asset_identity_backfill(ReadOnlySQLite(self.db_path))
        self.assertFalse(plan["migration_required"])
        self.assertFalse(plan["backfill_required"])
        self.assertTrue(plan["write_ready"])
        self.assertEqual(
            read_asset_identities(ReadOnlySQLite(self.db_path), [30, 10]),
            {10: self._uuid(10), 30: self._uuid(30)},
        )

    def test_partial_schema_is_reported_without_crashing_or_mutating(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER,
                    assigned_at TEXT
                )
                """
            )
            conn.execute(
                f"INSERT INTO {ASSET_IDENTITY_TABLE} VALUES (10, 'now')"
            )
            conn.commit()
        schema_before = self._schema_sql()

        plan = plan_asset_identity_backfill(ReadOnlySQLite(self.db_path))

        self.assertFalse(plan["schema_ready"])
        self.assertFalse(plan["coverage_ready"])
        self.assertTrue(plan["backfill_required"])
        self.assertEqual(plan["identity_row_count"], 1)
        self.assertEqual(plan["malformed_asset_id_count"], 1)
        self.assertIn(
            "asset_id",
            " ".join(plan["schema"]["incompatible_reasons"]),
        )
        self.assertEqual(self._schema_sql(), schema_before)

    def test_near_compatible_schema_without_checks_is_rejected(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER PRIMARY KEY,
                    asset_id TEXT NOT NULL UNIQUE,
                    assigned_at TEXT NOT NULL,
                    assignment_source TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    FOREIGN KEY (file_id) REFERENCES files(file_id)
                        ON UPDATE RESTRICT ON DELETE RESTRICT
                );
                CREATE TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}
                BEFORE UPDATE OF file_id, asset_id ON {ASSET_IDENTITY_TABLE}
                BEGIN
                    SELECT RAISE(ABORT, 'asset identity is immutable');
                END;
                CREATE TRIGGER {ASSET_IDENTITY_DELETE_TRIGGER}
                BEFORE DELETE ON {ASSET_IDENTITY_TABLE}
                BEGIN
                    SELECT RAISE(ABORT, 'asset identity cannot be deleted');
                END;
                """
            )

        readiness = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))

        self.assertFalse(readiness["schema_ready"])
        self.assertFalse(readiness["canonical_uuid_check_ready"])
        self.assertTrue(
            any("canonical DDL contract" in reason for reason in readiness["incompatible_reasons"])
        )

    def test_partial_unique_index_does_not_satisfy_identity_uniqueness(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                ASSET_IDENTITY_TABLE_SQL.replace(
                    "asset_id TEXT NOT NULL COLLATE BINARY UNIQUE",
                    "asset_id TEXT NOT NULL COLLATE BINARY",
                )
            )
            conn.execute(
                f"""
                CREATE UNIQUE INDEX ux_asset_id_partial
                ON {ASSET_IDENTITY_TABLE}(asset_id)
                WHERE file_id < 0
                """
            )
            conn.execute(ASSET_IDENTITY_INSERT_TRIGGER_SQL)
            conn.execute(ASSET_IDENTITY_UPDATE_TRIGGER_SQL)
            conn.execute(ASSET_IDENTITY_DELETE_TRIGGER_SQL)
            conn.commit()

        readiness = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))

        self.assertFalse(readiness["schema_ready"])
        self.assertFalse(readiness["unique_asset_id_ready"])
        self.assertTrue(
            any("UNIQUE" in reason for reason in readiness["incompatible_reasons"])
        )

    def test_ineffective_same_named_triggers_are_rejected(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(ASSET_IDENTITY_TABLE_SQL)
            conn.executescript(
                f"""
                CREATE TRIGGER {ASSET_IDENTITY_INSERT_TRIGGER}
                BEFORE INSERT ON {ASSET_IDENTITY_TABLE}
                WHEN 0
                BEGIN
                    SELECT RAISE(ABORT, 'asset identity conflict cannot replace an existing mapping');
                END;
                CREATE TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}
                BEFORE UPDATE OF file_id, asset_id ON {ASSET_IDENTITY_TABLE}
                WHEN 0
                BEGIN
                    SELECT RAISE(ABORT, 'asset identity is immutable');
                END;
                CREATE TRIGGER {ASSET_IDENTITY_DELETE_TRIGGER}
                BEFORE DELETE ON {ASSET_IDENTITY_TABLE}
                WHEN 0
                BEGIN
                    SELECT RAISE(ABORT, 'asset identity cannot be deleted');
                END;
                """
            )

        readiness = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))

        self.assertFalse(readiness["schema_ready"])
        self.assertFalse(readiness["immutability_triggers_ready"])
        self.assertTrue(
            any("contract is incompatible" in reason for reason in readiness["incompatible_reasons"])
        )

    def test_explicit_install_rejects_active_transaction_without_partial_schema(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("BEGIN")
            with self.assertRaisesRegex(RuntimeError, "no active transaction"):
                install_asset_identity_schema(conn)
            conn.rollback()
        self.assertFalse(self._table_exists(ASSET_IDENTITY_TABLE))

    def test_degraded_schema_reports_malformed_duplicate_and_orphan_rows(self) -> None:
        duplicate_id = self._uuid(99)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER,
                    asset_id TEXT,
                    assigned_at TEXT,
                    assignment_source TEXT,
                    schema_version INTEGER
                )
                """
            )
            conn.executemany(
                f"INSERT INTO {ASSET_IDENTITY_TABLE} VALUES (?, ?, 'now', 'test', 1)",
                (
                    (10, self._uuid(10)),
                    (20, "not-a-uuid"),
                    (30, None),
                    (999, duplicate_id),
                    (1000, duplicate_id),
                ),
            )
            conn.commit()

        plan = plan_asset_identity_backfill(ReadOnlySQLite(self.db_path))

        self.assertFalse(plan["schema_ready"])
        self.assertEqual(plan["identity_row_count"], 5)
        self.assertEqual(plan["records_with_asset_id"], 3)
        self.assertEqual(plan["records_missing_asset_id"], 0)
        self.assertEqual(plan["malformed_asset_id_count"], 2)
        self.assertEqual(plan["duplicate_asset_id_count"], 1)
        self.assertEqual(plan["duplicate_asset_id_row_count"], 2)
        self.assertEqual(plan["orphaned_identity_link_count"], 2)

    def test_declared_schema_with_orphan_is_not_write_ready(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for file_id in (10, 20, 30):
                insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=lambda file_id=file_id: self._uuid(file_id),
                )
            conn.commit()
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 0)
            conn.execute(
                f"DROP TRIGGER {ASSET_IDENTITY_INSERT_TRIGGER}"
            )
            conn.execute(
                f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}"
            )
            conn.execute(
                f"""
                INSERT INTO {ASSET_IDENTITY_TABLE}
                    (file_id, asset_id, assigned_at, assignment_source, schema_version)
                VALUES (
                    999, ?, '2026-07-26T12:34:56.789Z',
                    'degraded-fixture', 1
                )
                """,
                (self._uuid(999),),
            )
            conn.execute(ASSET_IDENTITY_INSERT_TRIGGER_SQL)
            conn.execute(ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL)
            conn.commit()

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            coverage = inspect_asset_identity_coverage_connection(conn)
            self.assertTrue(coverage["schema_ready"])
            self.assertFalse(coverage["coverage_ready"])
            self.assertEqual(coverage["orphaned_identity_link_count"], 1)
            with self.assertRaisesRegex(
                AssetIdentityMigrationRequiredError,
                "orphaned=1",
            ):
                require_asset_identity_write_ready(conn)

    def test_planner_cli_has_no_apply_or_output_and_leaves_database_unchanged(self) -> None:
        parser_dests = {action.dest for action in build_parser()._actions}
        self.assertNotIn("apply", parser_dests)
        self.assertNotIn("output", parser_dests)
        bytes_before = self.db_path.read_bytes()
        schema_before = self._schema_sql()
        stdout = io.StringIO()

        with redirect_stdout(stdout):
            exit_code = plan_cli(["--db-path", str(self.db_path)])

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 2)
        self.assertTrue(payload["query_only"])
        self.assertTrue(payload["read_only"])
        self.assertFalse(payload["database_written"])
        self.assertFalse(payload["apply_available"])
        self.assertEqual(payload["schema_label"], ASSET_IDENTITY_SCHEMA_LABEL)
        self.assertEqual(self.db_path.read_bytes(), bytes_before)
        self.assertEqual(self._schema_sql(), schema_before)
        self.assertFalse(self._table_exists(ASSET_IDENTITY_TABLE))

    def _create_base_database(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                );
                CREATE TABLE asset_hashes (
                    hash_id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    FOREIGN KEY (file_id) REFERENCES files(file_id)
                );
                """
            )
            conn.executemany(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                (
                    (10, "root/a.jpg"),
                    (20, "root/b.jpg"),
                    (30, "root/c.jpg"),
                ),
            )
            conn.executemany(
                "INSERT INTO asset_hashes(hash_id, file_id, content_hash) VALUES (?, ?, ?)",
                (
                    (1, 10, "hash-a"),
                    (2, 20, "hash-b"),
                ),
            )
            conn.commit()

    def _file_ids(self) -> list[int]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return [
                int(row[0])
                for row in conn.execute(
                    "SELECT file_id FROM files ORDER BY file_id"
                ).fetchall()
            ]

    def _hash_rows(self) -> list[tuple[int, int, str]]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return [
                (int(row[0]), int(row[1]), str(row[2]))
                for row in conn.execute(
                    "SELECT hash_id, file_id, content_hash FROM asset_hashes ORDER BY hash_id"
                ).fetchall()
            ]

    def _schema_sql(self) -> list[tuple[str, str, str]]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return [
                (str(row[0]), str(row[1]), str(row[2] or ""))
                for row in conn.execute(
                    """
                    SELECT type, name, sql
                    FROM sqlite_schema
                    WHERE name NOT LIKE 'sqlite_%'
                    ORDER BY type, name
                    """
                ).fetchall()
            ]

    def _table_exists(self, name: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
                    (name,),
                ).fetchone()
                is not None
            )

    def _count(self, table: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{int(value):012x}"


if __name__ == "__main__":
    unittest.main()
