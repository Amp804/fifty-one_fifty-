from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import uuid
from unittest import mock

from library_manager.asset_identity import (
    ASSET_IDENTITY_DELETE_TRIGGER,
    ASSET_IDENTITY_INSERT_TRIGGER,
    ASSET_IDENTITY_INSERT_TRIGGER_SQL,
    _execute_authorized_asset_identity_insert,
    ASSET_IDENTITY_RETIREMENT_TABLE,
    ASSET_IDENTITY_RETIREMENT_TABLE_SQL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    ASSET_IDENTITY_TABLE,
    ASSET_IDENTITY_TABLE_SQL,
    FILES_ASSET_IDENTITY_DELETE_TRIGGER,
    FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL,
    AssetIdentityMigrationRequiredError,
    insert_asset_identity,
    inspect_asset_identity_coverage_connection,
    inspect_asset_identity_schema,
    install_asset_identity_schema,
    is_valid_asset_id,
    plan_asset_identity_backfill,
    require_asset_identity_write_ready,
    retire_asset_identity,
    validate_asset_id,
    validate_assignment_source,
    validate_assignment_timestamp,
)
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
from tools.plan_asset_identity import main as plan_cli


CANONICAL_TIMESTAMP = "2026-07-26T12:34:56.789Z"
CANONICAL_SOURCE = "correction.test"


class AssetIdentityCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "identity.sqlite"
        self._create_base_database(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_python_and_sql_accept_the_same_canonical_uuid_domain(self) -> None:
        canonical = self._uuid(0xABCDEF)
        self.assertEqual(validate_asset_id(canonical), canonical)
        invalid_python_values = (
            None,
            b"00000000-0000-4000-8000-000000000001",
            sqlite3.Binary(canonical.encode("ascii")),
            1,
            1.0,
            uuid.UUID(canonical),
            canonical + "\x00",
            canonical + "suffix",
            canonical.upper(),
            canonical.replace("-", ""),
            " " + canonical,
            canonical + "\u00a0",
            canonical[:10] + "\t" + canonical[11:],
            str(uuid.uuid1()),
            "00000000-0000-4000-7000-000000000001",
        )
        for value in invalid_python_values:
            with self.subTest(value=repr(value)):
                self.assertFalse(is_valid_asset_id(value))
                with self.assertRaises(ValueError):
                    validate_asset_id(value)

        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            invalid_sql_values = (
                canonical + "\x00",
                sqlite3.Binary(canonical.encode("ascii")),
                1,
                1.0,
                canonical.upper(),
                " " + canonical,
                canonical + "\n",
                str(uuid.uuid1()),
                "00000000-0000-4000-7000-000000000001",
            )
            for invalid_value in invalid_sql_values:
                with self.subTest(sql_value=repr(invalid_value)):
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        with self.assertRaises(sqlite3.IntegrityError):
                            self._direct_identity_insert(
                                conn,
                                file_id=1,
                                asset_id=invalid_value,
                            )
                    finally:
                        conn.rollback()

            conn.execute("BEGIN IMMEDIATE")
            self._direct_identity_insert(
                conn,
                file_id=1,
                asset_id=canonical,
            )
            conn.rollback()

    def test_degraded_planner_detects_nul_blob_and_numeric_uuid_values(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER,
                    asset_id,
                    assigned_at TEXT,
                    assignment_source TEXT,
                    schema_version INTEGER
                )
                """
            )
            canonical = self._uuid(1)
            conn.executemany(
                f"""
                INSERT INTO {ASSET_IDENTITY_TABLE}
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (1, canonical + "\x00", CANONICAL_TIMESTAMP, CANONICAL_SOURCE, 1),
                    (2, sqlite3.Binary(canonical.encode("ascii")), CANONICAL_TIMESTAMP, CANONICAL_SOURCE, 1),
                    (3, 123, CANONICAL_TIMESTAMP, CANONICAL_SOURCE, 1),
                ),
            )
            conn.commit()
        plan = plan_asset_identity_backfill(ReadOnlySQLite(self.db_path))
        self.assertEqual(plan["malformed_asset_id_count"], 3)
        self.assertFalse(plan["coverage_ready"])
        self.assertFalse(plan["write_ready"])

    def test_provenance_is_strict_valid_and_immutable(self) -> None:
        self.assertEqual(
            validate_assignment_timestamp(CANONICAL_TIMESTAMP),
            CANONICAL_TIMESTAMP,
        )
        self.assertEqual(
            validate_assignment_source("source.v1:test-run"),
            "source.v1:test-run",
        )
        invalid_sources = (
            None,
            "",
            " ",
            "\t",
            " source",
            "source ",
            "Source",
            "source/name",
            "source\u00a0",
            "source\n",
            "a" * 65,
        )
        for value in invalid_sources:
            with self.subTest(source=repr(value)):
                with self.assertRaises(ValueError):
                    validate_assignment_source(value)

        invalid_timestamps = (
            None,
            "",
            "now",
            "2026-07-26T12:34:56Z",
            "2026-07-26T12:34:56.789+00:00",
            "2026-07-26T12:34:56.78Z",
            "2026-02-30T12:34:56.789Z",
            "2026-01-01T24:00:00.000Z",
            "0000-01-01T00:00:00.000Z",
            CANONICAL_TIMESTAMP + "\x00",
        )
        for value in invalid_timestamps:
            with self.subTest(timestamp=repr(value)):
                with self.assertRaises(ValueError):
                    validate_assignment_timestamp(value)

        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source=CANONICAL_SOURCE,
            )
            assigned_at = str(
                conn.execute(
                    f"SELECT assigned_at FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                ).fetchone()[0]
            )
            validate_assignment_timestamp(assigned_at)
            conn.commit()

            for sql in (
                f"UPDATE {ASSET_IDENTITY_TABLE} SET assigned_at='{CANONICAL_TIMESTAMP}' WHERE file_id=1",
                f"UPDATE {ASSET_IDENTITY_TABLE} SET assignment_source='other' WHERE file_id=1",
                f"UPDATE {ASSET_IDENTITY_TABLE} SET schema_version=1 WHERE file_id=1",
            ):
                with self.subTest(sql=sql):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql)
                    conn.rollback()

            invalid_sql_provenance = (
                ("now", CANONICAL_SOURCE),
                ("2026-02-30T12:34:56.789Z", CANONICAL_SOURCE),
                ("2026-01-01T24:00:00.000Z", CANONICAL_SOURCE),
                (CANONICAL_TIMESTAMP, "\t"),
                (CANONICAL_TIMESTAMP, "Source"),
                (CANONICAL_TIMESTAMP, "source\u00a0"),
            )
            for index, (assigned_at, source) in enumerate(
                invalid_sql_provenance,
                start=2,
            ):
                with self.subTest(assigned_at=assigned_at, source=repr(source)):
                    conn.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(sqlite3.IntegrityError):
                        self._direct_identity_insert(
                            conn,
                            file_id=2,
                            asset_id=self._uuid(index),
                            assigned_at=assigned_at,
                            source=source,
                        )
                    conn.rollback()

    def test_supported_mutations_require_transaction_foreign_keys_and_parent(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            with self.assertRaisesRegex(RuntimeError, "active transaction"):
                insert_asset_identity(
                    conn,
                    1,
                    asset_id_factory=lambda: self._uuid(1),
                )

            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(RuntimeError, "foreign_keys=ON"):
                insert_asset_identity(
                    conn,
                    1,
                    asset_id_factory=lambda: self._uuid(1),
                )
            with self.assertRaisesRegex(RuntimeError, "foreign_keys=ON"):
                require_asset_identity_write_ready(conn)
            conn.rollback()

            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "existing file parent"):
                insert_asset_identity(
                    conn,
                    999,
                    asset_id_factory=lambda: self._uuid(999),
                )
            conn.rollback()

    def test_fk_off_direct_dml_cannot_create_orphans_or_remove_parent(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "existing file parent"):
                self._direct_identity_insert(
                    conn,
                    file_id=999,
                    asset_id=self._uuid(999),
                )
            conn.rollback()

            self._direct_identity_insert(
                conn,
                file_id=1,
                asset_id=self._uuid(1),
            )
            conn.commit()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "requires retirement"):
                conn.execute("DELETE FROM files WHERE file_id=1")
            conn.rollback()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "file update"):
                conn.execute("UPDATE files SET file_id=99 WHERE file_id=1")
            conn.rollback()
            conn.execute("PRAGMA recursive_triggers=OFF")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot be replaced"):
                conn.execute(
                    "INSERT OR REPLACE INTO files(file_id, path) VALUES (1, 'replacement')"
                )
            conn.rollback()
            conn.execute("PRAGMA foreign_keys=ON")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM files WHERE file_id=1")
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE files SET file_id=99 WHERE file_id=1")
            conn.rollback()
            self.assertEqual(
                conn.execute("SELECT file_id FROM files WHERE file_id=1").fetchone(),
                (1,),
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT file_id FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                ).fetchone(),
                (1,),
            )

    def test_fk_off_replace_conflicts_cannot_delete_or_reattach_mapped_parent(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            self._install_and_assign(conn, (2,))
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA recursive_triggers=OFF")
            statements = (
                (
                    "INSERT OR REPLACE INTO files(file_id, path) VALUES (3, 'root/2.jpg')",
                    "insert path collision",
                ),
                (
                    "UPDATE OR REPLACE files SET path='root/2.jpg' WHERE file_id=1",
                    "update path collision",
                ),
                (
                    "UPDATE OR REPLACE files SET file_id=2, path='replacement' WHERE file_id=1",
                    "update primary-key collision",
                ),
            )
            for sql, label in statements:
                with self.subTest(case=label):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql)
                    conn.rollback()
            self.assertEqual(
                conn.execute(
                    "SELECT file_id, path FROM files ORDER BY file_id"
                ).fetchall(),
                [(1, "root/1.jpg"), (2, "root/2.jpg")],
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT file_id FROM {ASSET_IDENTITY_TABLE}"
                ).fetchall(),
                [(2,)],
            )

    def test_unproven_rollback_actions_are_disabled_atomically(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            self._install_and_assign(conn, (1,))
            for action in ("assignment_rollback", "registration_rollback"):
                with self.subTest(action=action):
                    conn.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(ValueError, "must be one of"):
                        retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=self._uuid(1),
                            retirement_action=action,
                            retirement_source="casual.caller",
                            retirement_reason="caller text is not authorization",
                        )
                    conn.rollback()
                    self.assertEqual(
                        conn.execute(
                            f"SELECT asset_id FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                        ).fetchone()[0],
                        self._uuid(1),
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM files WHERE file_id=1"
                        ).fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        conn.execute(
                            f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                        ).fetchone()[0],
                        0,
                    )

    def test_file_retirement_is_atomic_and_reserves_identity_and_file_id(self) -> None:
        path = self.tmp_path / "file_retirement.sqlite"
        self._create_base_database(path)
        with closing(sqlite3.connect(path)) as conn:
            self._install_and_assign(conn, (1,))
            conn.execute("BEGIN IMMEDIATE")
            retire_asset_identity(
                conn,
                1,
                expected_asset_id=self._uuid(1),
                retirement_action="file_retirement",
                retirement_source="correction.test",
                retirement_reason="exercise file retirement",
            )
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM files WHERE file_id=1"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    f"""
                    SELECT retired_file_id, original_path
                    FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                    """
                ).fetchone(),
                (1, "root/1.jpg"),
            )
            for foreign_keys in (0, 1):
                conn.execute(f"PRAGMA foreign_keys={foreign_keys}")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO files(file_id, path) VALUES (1, 'replacement')"
                    )
                conn.rollback()

    def test_ordinary_delete_update_upsert_and_replace_cannot_reassign_identity(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            self._install_and_assign(conn, (1,))
            statements = (
                (
                    f"DELETE FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1",
                    (),
                ),
                (
                    f"UPDATE {ASSET_IDENTITY_TABLE} SET asset_id=? WHERE file_id=1",
                    (self._uuid(2),),
                ),
                (
                    f"""
                    INSERT INTO {ASSET_IDENTITY_TABLE}
                        (
                            file_id, asset_id, assigned_at,
                            assignment_source, schema_version
                        )
                    VALUES (1, ?, ?, ?, 1)
                    ON CONFLICT(file_id) DO UPDATE SET asset_id=excluded.asset_id
                    """,
                    (self._uuid(2), CANONICAL_TIMESTAMP, CANONICAL_SOURCE),
                ),
                (
                    f"""
                    INSERT OR REPLACE INTO {ASSET_IDENTITY_TABLE}
                        (
                            file_id, asset_id, assigned_at,
                            assignment_source, schema_version
                        )
                    VALUES (1, ?, ?, ?, 1)
                    """,
                    (self._uuid(2), CANONICAL_TIMESTAMP, CANONICAL_SOURCE),
                ),
            )
            for sql, params in statements:
                with self.subTest(sql=" ".join(sql.split())[:80]):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql, params)
                    conn.rollback()
            self.assertEqual(
                conn.execute(
                    f"SELECT asset_id FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                ).fetchone()[0],
                self._uuid(1),
            )

    def test_downstream_foreign_key_failure_rolls_back_entire_retirement_statement(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                CREATE TABLE retention_blocker (
                    blocker_id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL,
                    FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE RESTRICT
                )
                """
            )
            conn.execute("INSERT INTO retention_blocker VALUES (1, 1)")
            conn.commit()
            self._install_and_assign(conn, (1,))
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.IntegrityError):
                retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=self._uuid(1),
                    retirement_action="file_retirement",
                    retirement_source="correction.test",
                    retirement_reason="must roll back on downstream restriction",
                )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files WHERE file_id=1").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchone()[0],
                0,
            )
            conn.rollback()

    def test_explicit_orphan_repair_records_and_removes_historical_damage(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            self._install_and_assign(conn, (1,))
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(f"DROP TRIGGER {FILES_ASSET_IDENTITY_DELETE_TRIGGER}")
            conn.execute("DELETE FROM files WHERE file_id=1")
            conn.execute(FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL)
            conn.commit()
            readiness = inspect_asset_identity_schema(
                ReadOnlySQLite(self.db_path)
            )
            self.assertTrue(readiness["schema_ready"])

            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot be replaced"):
                conn.execute(
                    "INSERT INTO files(file_id, path) VALUES (1, 'reattached')"
                )
            conn.rollback()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "file update"):
                conn.execute("UPDATE files SET file_id=1 WHERE file_id=2")
            conn.rollback()
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            retire_asset_identity(
                conn,
                1,
                expected_asset_id=self._uuid(1),
                retirement_action="orphan_repair",
                retirement_source="correction.test",
                retirement_reason="repair a historical foreign-key-off orphan",
            )
            conn.commit()
            self.assertEqual(
                conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    f"""
                    SELECT retirement_action
                    FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                    """
                ).fetchone()[0],
                "orphan_repair",
            )

    def test_exact_contract_reports_absent_partial_incompatible_damaged_ready(self) -> None:
        absent = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))
        self.assertEqual(absent["schema_status"], "absent")

        partial_path = self.tmp_path / "partial.sqlite"
        self._create_base_database(partial_path)
        with closing(sqlite3.connect(partial_path)) as conn:
            conn.execute(ASSET_IDENTITY_TABLE_SQL)
            conn.commit()
        partial = inspect_asset_identity_schema(ReadOnlySQLite(partial_path))
        self.assertEqual(partial["schema_status"], "partial")

        incompatible_path = self.tmp_path / "incompatible.sqlite"
        self._create_base_database(incompatible_path)
        with closing(sqlite3.connect(incompatible_path)) as conn:
            conn.execute(
                ASSET_IDENTITY_TABLE_SQL.replace(
                    "file_id INTEGER PRIMARY KEY CHECK (file_id > 0),",
                    "file_id INTEGER PRIMARY KEY CHECK (file_id > 0),\n"
                    "    extra_required TEXT NOT NULL,",
                )
            )
            conn.commit()
        incompatible = inspect_asset_identity_schema(
            ReadOnlySQLite(incompatible_path)
        )
        self.assertEqual(incompatible["schema_status"], "incompatible")

        damaged_path = self.tmp_path / "damaged.sqlite"
        with closing(sqlite3.connect(damaged_path)) as conn:
            conn.execute("CREATE TABLE files(path TEXT)")
            conn.commit()
        damaged = plan_asset_identity_backfill(ReadOnlySQLite(damaged_path))
        self.assertEqual(damaged["schema_status"], "damaged")
        self.assertFalse(damaged["schema_ready"])
        self.assertFalse(damaged["coverage_ready"])

        with closing(sqlite3.connect(self.db_path)) as conn:
            ready = install_asset_identity_schema(conn)
            self.assertEqual(ready["schema_status"], "ready")
            again = install_asset_identity_schema(conn)
            self.assertEqual(again["schema_status"], "ready")

    def test_each_uuid_contract_clause_and_comment_spoof_is_rejected(self) -> None:
        mutations = {
            "text_storage": "typeof(asset_id) = 'text'\nAND ",
            "text_length": "AND length(asset_id) = 36\n",
            "blob_length": "AND length(CAST(asset_id AS BLOB)) = 36\n",
            "nul_guard": "AND instr(asset_id, char(0)) = 0\n",
            "version": "4[0-9a-f][0-9a-f][0-9a-f]-",
            "variant": "[89ab][0-9a-f][0-9a-f][0-9a-f]-",
            "hyphenation": "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-' ||",
        }
        for name, fragment in mutations.items():
            with self.subTest(clause=name):
                path = self.tmp_path / f"mutant-{name}.sqlite"
                self._create_base_database(path)
                if name == "version":
                    replacement = "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
                elif name == "variant":
                    replacement = "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
                elif name == "hyphenation":
                    replacement = "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]x' ||"
                else:
                    replacement = ""
                mutated = ASSET_IDENTITY_TABLE_SQL.replace(
                    fragment,
                    replacement,
                    1,
                )
                self.assertNotEqual(mutated, ASSET_IDENTITY_TABLE_SQL)
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(mutated)
                    conn.commit()
                readiness = inspect_asset_identity_schema(ReadOnlySQLite(path))
                self.assertFalse(readiness["schema_ready"])
                self.assertEqual(readiness["schema_status"], "incompatible")

        spoof_path = self.tmp_path / "comment-spoof.sqlite"
        self._create_base_database(spoof_path)
        expected_clause = "AND length(CAST(asset_id AS BLOB)) = 36"
        spoofed = ASSET_IDENTITY_TABLE_SQL.replace(
            expected_clause,
            f"-- {expected_clause}",
            1,
        )
        with closing(sqlite3.connect(spoof_path)) as conn:
            conn.execute(spoofed)
            conn.commit()
        spoof_readiness = inspect_asset_identity_schema(
            ReadOnlySQLite(spoof_path)
        )
        self.assertFalse(spoof_readiness["schema_ready"])
        self.assertEqual(spoof_readiness["schema_status"], "incompatible")

    def test_each_structural_and_provenance_table_mutation_is_rejected(self) -> None:
        mutations = {
            "file_id_primary_key": (
                "file_id INTEGER PRIMARY KEY CHECK (file_id > 0)",
                "file_id INTEGER CHECK (file_id > 0)",
            ),
            "asset_not_null": (
                "asset_id TEXT NOT NULL COLLATE BINARY UNIQUE",
                "asset_id TEXT COLLATE BINARY UNIQUE",
            ),
            "asset_binary_collation": (
                "asset_id TEXT NOT NULL COLLATE BINARY UNIQUE",
                "asset_id TEXT NOT NULL COLLATE NOCASE UNIQUE",
            ),
            "asset_unique": (
                "asset_id TEXT NOT NULL COLLATE BINARY UNIQUE",
                "asset_id TEXT NOT NULL COLLATE BINARY",
            ),
            "assigned_at_not_null": (
                "assigned_at TEXT NOT NULL",
                "assigned_at TEXT",
            ),
            "assignment_source_not_null": (
                "assignment_source TEXT NOT NULL",
                "assignment_source TEXT",
            ),
            "schema_version_default": (
                "schema_version INTEGER NOT NULL DEFAULT 1",
                "schema_version INTEGER NOT NULL DEFAULT 2",
            ),
            "foreign_key_action": (
                "ON DELETE RESTRICT",
                "ON DELETE CASCADE",
            ),
            "timestamp_validation": (
                "AND CAST(substr(assigned_at, 6, 2) AS INTEGER) BETWEEN 1 AND 12",
                "",
            ),
            "source_validation": (
                "AND assignment_source NOT GLOB '*[^a-z0-9_.:-]*'",
                "",
            ),
            "schema_version_check": (
                "CHECK (schema_version = 1)",
                "CHECK (schema_version >= 1)",
            ),
            "unexpected_required_column": (
                "file_id INTEGER PRIMARY KEY CHECK (file_id > 0),",
                "file_id INTEGER PRIMARY KEY CHECK (file_id > 0),\n"
                "    extra_required TEXT NOT NULL,",
            ),
        }
        for name, (fragment, replacement) in mutations.items():
            with self.subTest(contract=name):
                path = self.tmp_path / f"structure-{name}.sqlite"
                self._create_base_database(path)
                mutated = ASSET_IDENTITY_TABLE_SQL.replace(
                    fragment,
                    replacement,
                    1,
                )
                self.assertNotEqual(mutated, ASSET_IDENTITY_TABLE_SQL)
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(mutated)
                    conn.commit()
                readiness = inspect_asset_identity_schema(ReadOnlySQLite(path))
                self.assertEqual(readiness["schema_status"], "incompatible")
                self.assertFalse(readiness["exact_active_table_ready"])

        retirement_path = self.tmp_path / "retirement-weakened.sqlite"
        self._create_base_database(retirement_path)
        weakened_retirement = ASSET_IDENTITY_RETIREMENT_TABLE_SQL.replace(
            "asset_id TEXT NOT NULL COLLATE BINARY UNIQUE",
            "asset_id TEXT NOT NULL COLLATE BINARY",
            1,
        )
        with closing(sqlite3.connect(retirement_path)) as conn:
            conn.execute(ASSET_IDENTITY_TABLE_SQL)
            conn.execute(weakened_retirement)
            conn.commit()
        retirement_readiness = inspect_asset_identity_schema(
            ReadOnlySQLite(retirement_path)
        )
        self.assertEqual(
            retirement_readiness["schema_status"],
            "incompatible",
        )
        self.assertFalse(
            retirement_readiness["exact_retirement_table_ready"]
        )

    def test_extra_constraints_and_quoted_index_or_trigger_names_fail_safely(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_asset_identity_schema(conn)
            conn.execute(
                f'CREATE INDEX "index""quoted" ON {ASSET_IDENTITY_TABLE}(assigned_at)'
            )
            conn.execute(
                f"""
                CREATE TRIGGER "trigger""quoted"
                BEFORE INSERT ON {ASSET_IDENTITY_TABLE}
                WHEN 0
                BEGIN
                    SELECT RAISE(ABORT, 'never');
                END
                """
            )
            conn.commit()
        readiness = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))
        self.assertEqual(readiness["schema_status"], "incompatible")
        self.assertFalse(readiness["schema_ready"])
        self.assertTrue(
            any(
                "UNIQUE index" in reason or "unexpected trigger" in reason
                for reason in readiness["incompatible_reasons"]
            )
        )

    def test_wrong_parent_shapes_never_execute_invalid_coverage_joins(self) -> None:
        variants = (
            "CREATE TABLE files(path TEXT)",
            "CREATE TABLE files(file_id TEXT PRIMARY KEY)",
            "CREATE VIEW files AS SELECT 1 AS file_id",
        )
        for index, ddl in enumerate(variants):
            with self.subTest(ddl=ddl):
                path = self.tmp_path / f"parent-{index}.sqlite"
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(ddl)
                    conn.commit()
                plan = plan_asset_identity_backfill(ReadOnlySQLite(path))
                self.assertEqual(plan["schema_status"], "damaged")
                self.assertFalse(plan["schema"]["files_file_id_ready"])
                self.assertFalse(plan["coverage_ready"])
                self.assertFalse(plan["write_ready"])

    def test_concurrent_installers_converge_in_delete_and_wal_modes(self) -> None:
        for journal_mode in ("DELETE", "WAL"):
            with self.subTest(journal_mode=journal_mode):
                path = self.tmp_path / f"install-{journal_mode}.sqlite"
                self._create_base_database(path)
                with closing(sqlite3.connect(path)) as conn:
                    actual_mode = str(
                        conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0]
                    ).upper()
                    self.assertEqual(actual_mode, journal_mode)
                barrier = threading.Barrier(2)

                def worker() -> str:
                    with closing(sqlite3.connect(path, timeout=10.0)) as conn:
                        barrier.wait(timeout=5.0)
                        return str(
                            install_asset_identity_schema(conn)["schema_status"]
                        )

                with ThreadPoolExecutor(max_workers=2) as executor:
                    statuses = list(executor.map(lambda _: worker(), range(2)))
                self.assertEqual(statuses, ["ready", "ready"])
                self.assertTrue(
                    inspect_asset_identity_schema(ReadOnlySQLite(path))[
                        "schema_ready"
                    ]
                )

    def test_waiting_installer_fails_closed_after_incompatible_race_wins(self) -> None:
        lock_acquired = threading.Event()
        allow_commit = threading.Event()

        def incompatible_writer() -> None:
            with closing(
                sqlite3.connect(self.db_path, timeout=10.0)
            ) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    f"""
                    CREATE TABLE {ASSET_IDENTITY_TABLE} (
                        file_id INTEGER PRIMARY KEY,
                        asset_id TEXT
                    )
                    """
                )
                lock_acquired.set()
                self.assertTrue(allow_commit.wait(timeout=5.0))
                conn.commit()

        with ThreadPoolExecutor(max_workers=2) as executor:
            writer_future = executor.submit(incompatible_writer)
            self.assertTrue(lock_acquired.wait(timeout=5.0))
            installer_future = executor.submit(self._run_installer, self.db_path)
            allow_commit.set()
            writer_future.result(timeout=10.0)
            with self.assertRaisesRegex(RuntimeError, "status=incompatible"):
                installer_future.result(timeout=10.0)
        readiness = inspect_asset_identity_schema(ReadOnlySQLite(self.db_path))
        self.assertEqual(readiness["schema_status"], "incompatible")

    def test_forced_install_failure_rolls_back_every_owned_object(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            def authorizer(
                action: int,
                _arg1: str | None,
                _arg2: str | None,
                _database: str | None,
                _source: str | None,
            ) -> int:
                if action == sqlite3.SQLITE_CREATE_TRIGGER:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorizer)
            with self.assertRaises(sqlite3.DatabaseError):
                install_asset_identity_schema(conn)
            conn.set_authorizer(None)
            self.assertFalse(conn.in_transaction)
            objects = conn.execute(
                """
                SELECT name
                FROM sqlite_schema
                WHERE name LIKE 'asset_identit%'
                   OR name LIKE 'trg_%asset_identit%'
                """
            ).fetchall()
            self.assertEqual(objects, [])

    def test_planner_uses_one_wal_snapshot_during_concurrent_registration(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._install_and_assign(conn, (1, 2))

        start_writer = threading.Event()
        writer_done = threading.Event()

        def writer() -> None:
            self.assertTrue(start_writer.wait(timeout=5.0))
            with closing(
                sqlite3.connect(self.db_path, timeout=10.0)
            ) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO files(file_id, path) VALUES (3, 'root/3.jpg')"
                )
                self._direct_identity_insert(
                    conn,
                    file_id=3,
                    asset_id=self._uuid(3),
                )
                conn.commit()
            writer_done.set()

        class InterleavedReadOnlySQLite(ReadOnlySQLite):
            def __init__(self, db_path: Path):
                super().__init__(db_path)
                self.connect_count = 0
                self.interleaved = False

            def connect(
                self,
                *,
                deadline: float | None = None,
            ) -> sqlite3.Connection:
                self.connect_count += 1
                return super().connect(deadline=deadline)

            @contextmanager
            def read_snapshot(self):
                with super().read_snapshot() as conn:
                    def trace(sql: str) -> None:
                        normalized = " ".join(sql.lower().split())
                        if (
                            not self.interleaved
                            and f"select count(*) from main.{ASSET_IDENTITY_TABLE}"
                            in normalized
                        ):
                            self.interleaved = True
                            start_writer.set()
                            if not writer_done.wait(timeout=5.0):
                                raise AssertionError(
                                    "concurrent writer did not complete"
                                )

                    conn.set_trace_callback(trace)
                    try:
                        yield conn
                    finally:
                        conn.set_trace_callback(None)

        db = InterleavedReadOnlySQLite(self.db_path)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(writer)
            plan = plan_asset_identity_backfill(db)
            future.result(timeout=10.0)
        self.assertTrue(db.interleaved)
        self.assertEqual(db.connect_count, 1)
        self.assertEqual(plan["total_registered_records"], 2)
        self.assertEqual(plan["records_with_asset_id"], 2)
        self.assertEqual(plan["identity_row_count"], 2)
        self.assertTrue(plan["counts_consistent"])
        self.assertTrue(plan["coverage_ready"])
        self.assertTrue(plan["write_ready"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 3)

    def test_planner_uses_one_wal_snapshot_during_concurrent_backfill(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._install_and_assign(conn, (1,))

        start_writer = threading.Event()
        writer_done = threading.Event()

        def writer() -> None:
            self.assertTrue(start_writer.wait(timeout=5.0))
            with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE")
                self._direct_identity_insert(
                    conn,
                    file_id=2,
                    asset_id=self._uuid(2),
                )
                conn.commit()
            writer_done.set()

        class InterleavedBackfillSQLite(ReadOnlySQLite):
            @contextmanager
            def read_snapshot(self):
                with super().read_snapshot() as conn:
                    interleaved = False

                    def trace(sql: str) -> None:
                        nonlocal interleaved
                        normalized = " ".join(sql.lower().split())
                        if (
                            not interleaved
                            and f"select count(*) from main.{ASSET_IDENTITY_TABLE}"
                            in normalized
                        ):
                            interleaved = True
                            start_writer.set()
                            if not writer_done.wait(timeout=5.0):
                                raise AssertionError(
                                    "concurrent backfill did not complete"
                                )

                    conn.set_trace_callback(trace)
                    try:
                        yield conn
                    finally:
                        conn.set_trace_callback(None)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(writer)
            plan = plan_asset_identity_backfill(
                InterleavedBackfillSQLite(self.db_path)
            )
            future.result(timeout=10.0)
        self.assertEqual(plan["total_registered_records"], 2)
        self.assertEqual(plan["records_with_asset_id"], 1)
        self.assertEqual(plan["identity_row_count"], 1)
        self.assertEqual(plan["records_missing_asset_id"], 1)
        self.assertTrue(plan["counts_consistent"])
        self.assertFalse(plan["coverage_ready"])
        self.assertFalse(plan["write_ready"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                2,
            )

    def test_snapshot_context_is_query_only_transactional_and_timeout_bounded(self) -> None:
        db = ReadOnlySQLite(self.db_path)
        with db.read_snapshot() as conn:
            self.assertTrue(conn.in_transaction)
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE forbidden(value INTEGER)")

        class ImmediateTimeoutSQLite(ReadOnlySQLite):
            def _install_progress_handler(
                self,
                conn: sqlite3.Connection,
                start: float,
            ) -> None:
                conn.set_progress_handler(lambda: 1, 1)

        with self.assertRaises(QueryTimeoutError):
            plan_asset_identity_backfill(ImmediateTimeoutSQLite(self.db_path))
        with self.assertRaises(QueryTimeoutError):
            plan_asset_identity_backfill(
                ReadOnlySQLite(self.db_path, query_timeout_ms=0)
            )
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)

    def test_planner_cli_exit_codes_and_bounded_errors(self) -> None:
        legacy_result = self._run_cli(self.db_path)
        self.assertEqual(legacy_result.returncode, 2)
        legacy_payload = json.loads(legacy_result.stdout)
        self.assertFalse(legacy_payload["write_ready"])
        self.assertEqual(legacy_result.stderr, "")

        ready_path = self.tmp_path / "ready.sqlite"
        self._create_base_database(ready_path)
        with closing(sqlite3.connect(ready_path)) as conn:
            self._install_and_assign(conn, (1, 2))
        ready_result = self._run_cli(ready_path)
        self.assertEqual(ready_result.returncode, 0)
        self.assertTrue(json.loads(ready_result.stdout)["write_ready"])

        damaged_path = self.tmp_path / "damaged-cli.sqlite"
        with closing(sqlite3.connect(damaged_path)) as conn:
            conn.execute("CREATE TABLE files(path TEXT)")
            conn.commit()
        damaged_result = self._run_cli(damaged_path)
        self.assertEqual(damaged_result.returncode, 2)
        damaged_payload = json.loads(damaged_result.stdout)
        self.assertEqual(damaged_payload["schema_status"], "damaged")

        missing_path = self.tmp_path / "missing.sqlite"
        missing_result = self._run_cli(missing_path)
        self.assertEqual(missing_result.returncode, 1)
        missing_payload = json.loads(missing_result.stdout)
        self.assertEqual(missing_payload["error_code"], "database_not_found")
        self.assertNotIn(str(missing_path), missing_result.stdout)
        self.assertNotIn("Traceback", missing_result.stdout + missing_result.stderr)

        corrupt_path = self.tmp_path / "corrupt.sqlite"
        corrupt_path.write_bytes(b"not a sqlite database")
        corrupt_result = self._run_cli(corrupt_path)
        self.assertEqual(corrupt_result.returncode, 1)
        corrupt_payload = json.loads(corrupt_result.stdout)
        self.assertEqual(corrupt_payload["error_code"], "database_unreadable")
        self.assertNotIn(str(corrupt_path), corrupt_result.stdout)
        self.assertNotIn("Traceback", corrupt_result.stdout + corrupt_result.stderr)

        timeout_result = self._run_cli(
            self.db_path,
            "--query-timeout-ms",
            "0",
        )
        self.assertEqual(timeout_result.returncode, 1)
        self.assertEqual(
            json.loads(timeout_result.stdout)["error_code"],
            "invalid_arguments",
        )
        self.assertNotIn("Traceback", timeout_result.stdout + timeout_result.stderr)

    def test_planner_cli_translates_timeout_without_traceback(self) -> None:
        stdout = io.StringIO()

        with mock.patch(
            "tools.plan_asset_identity.plan_asset_identity_backfill",
            side_effect=QueryTimeoutError("sensitive path"),
        ), redirect_stdout(stdout):
            exit_code = plan_cli(["--db-path", str(self.db_path)])
        self.assertEqual(exit_code, 1)
        rendered = stdout.getvalue()
        payload = json.loads(rendered)
        self.assertEqual(payload["error_code"], "query_timeout")
        self.assertNotIn(str(self.db_path), rendered)
        self.assertNotIn("sensitive path", rendered)

    def _install_and_assign(
        self,
        conn: sqlite3.Connection,
        file_ids: tuple[int, ...],
    ) -> None:
        conn.execute("PRAGMA foreign_keys=ON")
        install_asset_identity_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for file_id in file_ids:
            insert_asset_identity(
                conn,
                file_id,
                asset_id_factory=lambda file_id=file_id: self._uuid(file_id),
                assignment_source=CANONICAL_SOURCE,
            )
        conn.commit()

    @staticmethod
    def _direct_identity_insert(
        conn: sqlite3.Connection,
        *,
        file_id: int,
        asset_id: object,
        assigned_at: str = CANONICAL_TIMESTAMP,
        source: str = CANONICAL_SOURCE,
    ) -> None:
        parameters = (
            file_id,
            asset_id,
            assigned_at,
            source,
            ASSET_IDENTITY_SCHEMA_VERSION,
        )
        _execute_authorized_asset_identity_insert(
            conn,
            f"""
            INSERT INTO {ASSET_IDENTITY_TABLE}
                (
                    file_id,
                    asset_id,
                    assigned_at,
                    assignment_source,
                    schema_version
                )
            VALUES (?, ?, ?, ?, ?)
            """,
            parameters,
            parameters,  # type: ignore[arg-type]
        )

    @staticmethod
    def _create_base_database(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """
            )
            conn.executemany(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                ((1, "root/1.jpg"), (2, "root/2.jpg")),
            )
            conn.commit()

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value:012x}"

    @staticmethod
    def _run_installer(path: Path) -> dict[str, object]:
        with closing(sqlite3.connect(path, timeout=10.0)) as conn:
            return install_asset_identity_schema(conn)

    @staticmethod
    def _run_cli(
        path: Path,
        *extra_args: str,
    ) -> subprocess.CompletedProcess[str]:
        repo_root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [
                "py",
                "-3.11",
                "-B",
                str(repo_root / "tools" / "plan_asset_identity.py"),
                "--db-path",
                str(path),
                *extra_args,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )


if __name__ == "__main__":
    unittest.main()
