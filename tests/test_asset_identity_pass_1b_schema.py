from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import library_manager.asset_identity as asset_identity
from library_manager.db.readonly import ReadOnlySQLite


CANONICAL_ASSET_ID = "00000000-0000-4000-8000-000000000001"
CANONICAL_TIMESTAMP = "2026-07-26T12:34:56.789Z"
CANONICAL_SOURCE = "pass1b.test"


class AssetIdentityPass1BSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_python_and_sql_timestamp_domains_agree_at_calendar_boundaries(
        self,
    ) -> None:
        cases = (
            ("month_zero", "2026-00-01T00:00:00.000Z", False),
            ("month_thirteen", "2026-13-01T00:00:00.000Z", False),
            ("day_zero", "2026-01-00T00:00:00.000Z", False),
            ("day_thirty_two", "2026-01-32T00:00:00.000Z", False),
            ("non_leap_february_29", "2025-02-29T00:00:00.000Z", False),
            ("february_30", "2024-02-30T00:00:00.000Z", False),
            ("april_31", "2026-04-31T00:00:00.000Z", False),
            ("year_zero", "0000-01-01T00:00:00.000Z", False),
            ("hour_24", "2026-01-01T24:00:00.000Z", False),
            ("minute_60", "2026-01-01T23:60:00.000Z", False),
            ("second_60", "2026-01-01T23:59:60.000Z", False),
            ("year_one", "0001-01-01T00:00:00.000Z", True),
            ("century_non_leap_last_day", "1900-02-28T23:59:59.999Z", True),
            ("century_leap_day", "2000-02-29T00:00:00.000Z", True),
            ("ordinary_leap_day", "2024-02-29T12:34:56.789Z", True),
            ("thirty_day_month_end", "2026-04-30T23:59:59.999Z", True),
            ("year_9999", "9999-12-31T23:59:59.999Z", True),
        )
        path = self._create_files_database(
            "timestamp-domain.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(
                asset_identity.install_asset_identity_schema(conn)[
                    "schema_status"
                ],
                "ready",
            )
            for label, value, expected in cases:
                with self.subTest(case=label):
                    self.assertEqual(
                        self._python_timestamp_accepts(value),
                        expected,
                    )
                    self.assertEqual(
                        self._sql_accepts_active_timestamp(conn, value),
                        expected,
                    )

    def test_all_exact_timestamp_columns_reject_invalid_calendar_values(
        self,
    ) -> None:
        active_path = self._create_files_database(
            "active-timestamp.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(active_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            asset_identity.install_asset_identity_schema(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                self._insert_active_identity(
                    conn,
                    assigned_at="2026-00-01T00:00:00.000Z",
                )
            conn.rollback()
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM main.{asset_identity.ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                0,
            )

        retired_at_path = self._create_files_database(
            "retired-at.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(retired_at_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            asset_identity.install_asset_identity_schema(conn)
            self._insert_active_identity(conn)
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                self._insert_retirement(
                    conn,
                    original_assigned_at=CANONICAL_TIMESTAMP,
                    retired_at="2026-13-01T00:00:00.000Z",
                )
            conn.rollback()
            self._assert_failed_retirement_left_parent_and_identity(conn)

        original_at_path = self._create_files_database(
            "original-assigned-at.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(original_at_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            asset_identity.install_asset_identity_schema(conn)
            malformed_original = "2026-01-00T00:00:00.000Z"
            conn.execute("PRAGMA ignore_check_constraints=ON")
            self._insert_active_identity(
                conn,
                assigned_at=malformed_original,
            )
            conn.commit()
            conn.execute("PRAGMA ignore_check_constraints=OFF")
            with self.assertRaises(sqlite3.IntegrityError):
                self._insert_retirement(
                    conn,
                    original_assigned_at=malformed_original,
                    retired_at=CANONICAL_TIMESTAMP,
                )
            conn.rollback()
            self._assert_failed_retirement_left_parent_and_identity(conn)

    def test_planner_counts_each_malformed_timestamp_in_independent_degraded_schema(
        self,
    ) -> None:
        cases = (
            (
                "active_assigned_at",
                "2026-00-01T00:00:00.000Z",
                None,
                None,
                1,
                0,
            ),
            (
                "retirement_original_assigned_at",
                None,
                "2026-01-00T00:00:00.000Z",
                CANONICAL_TIMESTAMP,
                0,
                1,
            ),
            (
                "retirement_retired_at",
                None,
                CANONICAL_TIMESTAMP,
                "2026-13-01T00:00:00.000Z",
                0,
                1,
            ),
        )
        for (
            label,
            active_timestamp,
            original_timestamp,
            retired_timestamp,
            expected_active_malformed,
            expected_retirement_malformed,
        ) in cases:
            with self.subTest(case=label):
                path = self._create_files_database(
                    f"degraded-{label}.sqlite",
                    "CREATE TABLE files("
                    "file_id INTEGER PRIMARY KEY, "
                    "path TEXT NOT NULL UNIQUE"
                    ")",
                )
                with closing(sqlite3.connect(path)) as conn:
                    self._create_independent_degraded_identity_tables(conn)
                    if active_timestamp is not None:
                        conn.execute(
                            """
                            INSERT INTO asset_identities
                                (
                                    file_id,
                                    asset_id,
                                    assigned_at,
                                    assignment_source,
                                    schema_version
                                )
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                1,
                                CANONICAL_ASSET_ID,
                                active_timestamp,
                                CANONICAL_SOURCE,
                                1,
                            ),
                        )
                    if original_timestamp is not None:
                        conn.execute(
                            """
                            INSERT INTO asset_identity_retirements
                                (
                                    retirement_id,
                                    retired_file_id,
                                    asset_id,
                                    original_assigned_at,
                                    original_assignment_source,
                                    original_schema_version,
                                    original_path,
                                    retired_at,
                                    retirement_source,
                                    retirement_action,
                                    retirement_reason
                                )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                1,
                                1,
                                CANONICAL_ASSET_ID,
                                original_timestamp,
                                CANONICAL_SOURCE,
                                1,
                                "one.jpg",
                                retired_timestamp,
                                CANONICAL_SOURCE,
                                "file_retirement",
                                "independent degraded fixture",
                            ),
                        )
                    conn.commit()

                plan = asset_identity.plan_asset_identity_backfill(
                    ReadOnlySQLite(path)
                )
                self.assertEqual(plan["schema_status"], "incompatible")
                self.assertTrue(plan["counts_available"])
                self.assertEqual(
                    plan["malformed_assignment_provenance_count"],
                    expected_active_malformed,
                )
                self.assertEqual(
                    plan["malformed_retirement_provenance_count"],
                    expected_retirement_malformed,
                )
                self.assertFalse(plan["schema_ready"])
                self.assertFalse(plan["coverage_ready"])
                self.assertFalse(plan["write_ready"])
                self.assertTrue(plan["read_only"])
                self.assertFalse(plan["database_written"])
                self.assertEqual(plan["asset_ids_allocated"], 0)

    def test_unsafe_files_path_contracts_block_planner_and_installer(
        self,
    ) -> None:
        variants = {
            "no_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL"
                ")",
                (),
            ),
            "nullable_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT UNIQUE"
                ")",
                (),
            ),
            "partial_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL"
                ")",
                (
                    "CREATE UNIQUE INDEX ux_files_path_partial "
                    "ON files(path) WHERE path IS NOT NULL",
                ),
            ),
            "composite_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL, "
                "other TEXT NOT NULL DEFAULT 'x', "
                "UNIQUE(path, other)"
                ")",
                (),
            ),
            "nocase_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL COLLATE NOCASE UNIQUE"
                ")",
                (),
            ),
            "expression_unique": (
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, "
                "path TEXT NOT NULL"
                ")",
                (
                    "CREATE UNIQUE INDEX ux_files_path_expression "
                    "ON files(lower(path))",
                ),
            ),
        }
        for label, (table_sql, index_sql) in variants.items():
            with self.subTest(case=label):
                path = self._create_files_database(
                    f"path-{label}.sqlite",
                    table_sql,
                    index_sql=index_sql,
                )
                schema_before = self._read_main_schema(path)
                plan = asset_identity.plan_asset_identity_backfill(
                    ReadOnlySQLite(path)
                )
                self.assertEqual(plan["schema_status"], "damaged")
                self.assertFalse(plan["schema"]["files_path_guard_ready"])
                self.assertFalse(plan["schema_ready"])
                self.assertFalse(plan["coverage_ready"])
                self.assertFalse(plan["write_ready"])
                self.assertFalse(plan["database_written"])
                self.assertEqual(self._read_main_schema(path), schema_before)

                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("PRAGMA foreign_keys=OFF")
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        0,
                    )
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=damaged",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertFalse(conn.in_transaction)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        self._connection_main_schema(conn),
                        schema_before,
                    )

    def test_text_not_null_binary_unique_path_contract_installs_and_noops(
        self,
    ) -> None:
        path = self._create_files_database(
            "path-valid.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        plan = asset_identity.plan_asset_identity_backfill(ReadOnlySQLite(path))
        self.assertEqual(plan["schema_status"], "absent")
        self.assertTrue(plan["schema"]["files_path_guard_ready"])
        self.assertFalse(plan["schema_ready"])
        self.assertFalse(plan["write_ready"])

        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 0)
            installed = asset_identity.install_asset_identity_schema(conn)
            self.assertEqual(installed["schema_status"], "ready")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            schema_after_install = self._connection_main_schema(conn)

            conn.execute("PRAGMA foreign_keys=OFF")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 0)
            no_op = asset_identity.install_asset_identity_schema(conn)
            self.assertEqual(no_op["schema_status"], "ready")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(
                self._connection_main_schema(conn),
                schema_after_install,
            )

    def test_case_variant_owned_tables_and_views_are_not_reported_absent(
        self,
    ) -> None:
        table_cases = (
            (
                asset_identity.ASSET_IDENTITY_TABLE,
                asset_identity.ASSET_IDENTITY_TABLE_SQL,
            ),
            (
                asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE,
                asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE_SQL,
            ),
        )
        for expected_name, canonical_sql in table_cases:
            with self.subTest(kind="table", name=expected_name):
                path = self._create_files_database(
                    f"case-table-{expected_name}.sqlite",
                    "CREATE TABLE files("
                    "file_id INTEGER PRIMARY KEY, "
                    "path TEXT NOT NULL UNIQUE"
                    ")",
                )
                alias = expected_name.upper()
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(
                        canonical_sql.replace(
                            f"CREATE TABLE {expected_name}",
                            f"CREATE TABLE {alias}",
                            1,
                        )
                    )
                    conn.commit()
                    readiness = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(readiness["schema_status"], "incompatible")
                    self.assertIn(alias, readiness["case_conflicting_objects"])
                    self.assertFalse(readiness["schema_ready"])
                    schema_before = self._connection_main_schema(conn)
                    conn.execute("PRAGMA foreign_keys=OFF")
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=incompatible",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        self._connection_main_schema(conn),
                        schema_before,
                    )

        for expected_name, _ in table_cases:
            with self.subTest(kind="view", name=expected_name):
                path = self._create_files_database(
                    f"case-view-{expected_name}.sqlite",
                    "CREATE TABLE files("
                    "file_id INTEGER PRIMARY KEY, "
                    "path TEXT NOT NULL UNIQUE"
                    ")",
                )
                alias = expected_name.upper()
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(
                        f"CREATE VIEW {alias} AS SELECT 1 AS file_id"
                    )
                    conn.commit()
                    readiness = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(readiness["schema_status"], "damaged")
                    self.assertFalse(readiness["schema_ready"])
                    schema_before = self._connection_main_schema(conn)
                    conn.execute("PRAGMA foreign_keys=OFF")
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=damaged",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        self._connection_main_schema(conn),
                        schema_before,
                    )

    def test_every_case_variant_owned_trigger_is_incompatible(self) -> None:
        for trigger_name, (_, trigger_sql) in (
            asset_identity._EXPECTED_TRIGGER_SQL.items()
        ):
            with self.subTest(trigger=trigger_name):
                path = self._create_files_database(
                    f"case-trigger-{trigger_name}.sqlite",
                    "CREATE TABLE files("
                    "file_id INTEGER PRIMARY KEY, "
                    "path TEXT NOT NULL UNIQUE"
                    ")",
                )
                alias = trigger_name.upper()
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    asset_identity.install_asset_identity_schema(conn)
                    conn.execute(f"DROP TRIGGER main.{trigger_name}")
                    conn.execute(
                        trigger_sql.replace(
                            f"CREATE TRIGGER {trigger_name}",
                            f"CREATE TRIGGER {alias}",
                            1,
                        )
                    )
                    conn.commit()
                    readiness = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(readiness["schema_status"], "incompatible")
                    self.assertIn(alias, readiness["case_conflicting_objects"])
                    self.assertFalse(readiness["schema_ready"])
                    schema_before = self._connection_main_schema(conn)
                    conn.execute("PRAGMA foreign_keys=OFF")
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=incompatible",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        self._connection_main_schema(conn),
                        schema_before,
                    )

    def test_temp_case_alias_blocks_absent_install_atomically(self) -> None:
        path = self._create_files_database(
            "temp-conflict-absent.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TEMP TABLE ASSET_IDENTITIES(fake TEXT)")
            schema_before = self._connection_main_schema(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(
                RuntimeError,
                "TEMP namespace",
            ):
                asset_identity.install_asset_identity_schema(conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(self._connection_main_schema(conn), schema_before)
            self.assertEqual(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM temp.sqlite_schema
                    WHERE name = 'ASSET_IDENTITIES'
                    """
                ).fetchone()[0],
                1,
            )

    def test_main_schema_and_helpers_ignore_temp_alias_but_installer_refuses_it(
        self,
    ) -> None:
        path = self._create_files_database(
            "temp-conflict-ready.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            asset_identity.install_asset_identity_schema(conn)
            conn.execute("CREATE TEMP TABLE ASSET_IDENTITIES(fake TEXT)")
            readiness = asset_identity.inspect_asset_identity_schema_connection(
                conn
            )
            self.assertEqual(readiness["schema_status"], "ready")

            conn.execute("BEGIN IMMEDIATE")
            asset_identity.insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: CANONICAL_ASSET_ID,
                assignment_source=CANONICAL_SOURCE,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM main.{asset_identity.ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM temp.ASSET_IDENTITIES"
                ).fetchone()[0],
                0,
            )
            conn.rollback()

            schema_before = self._connection_main_schema(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(
                RuntimeError,
                "TEMP namespace",
            ):
                asset_identity.install_asset_identity_schema(conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(self._connection_main_schema(conn), schema_before)

    def test_structural_pragma_names_cannot_redirect_main_or_temp_inspection(
        self,
    ) -> None:
        structural_names = (
            "pragma_table_xinfo",
            "pragma_foreign_key_list",
            "pragma_index_list",
            "pragma_index_xinfo",
        )
        for namespace in ("main", "temp"):
            with self.subTest(namespace=namespace):
                path = self._create_files_database(
                    f"pragma-shadow-{namespace}.sqlite",
                    "CREATE TABLE files("
                    "file_id INTEGER PRIMARY KEY, "
                    "path TEXT NOT NULL UNIQUE"
                    ")",
                )
                with closing(sqlite3.connect(path)) as conn:
                    qualifier = "TEMP " if namespace == "temp" else ""
                    for name in structural_names:
                        conn.execute(
                            f'CREATE {qualifier}TABLE "{name}"(fake TEXT)'
                        )
                    if namespace == "temp":
                        conn.execute(
                            "CREATE TEMP TABLE pragma_foreign_keys(fake TEXT)"
                        )
                    conn.commit()

                    readiness = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(readiness["schema_status"], "absent")
                    if namespace == "main":
                        plan = asset_identity.plan_asset_identity_backfill(
                            ReadOnlySQLite(path)
                        )
                        self.assertEqual(plan["schema_status"], "absent")
                        self.assertFalse(plan["write_ready"])
                    installed = asset_identity.install_asset_identity_schema(conn)
                    self.assertEqual(installed["schema_status"], "ready")
                    self.assertTrue(installed["schema_ready"])
                    for name in structural_names:
                        self.assertEqual(
                            conn.execute(
                                f"""
                                SELECT COUNT(*)
                                FROM {namespace}.sqlite_schema
                                WHERE type='table' AND name=?
                                """,
                                (name,),
                            ).fetchone()[0],
                            1,
                        )

                    if namespace == "temp":
                        conn.execute("BEGIN IMMEDIATE")
                        asset_identity.insert_asset_identity(
                            conn,
                            1,
                            asset_id_factory=lambda: CANONICAL_ASSET_ID,
                            assignment_source=CANONICAL_SOURCE,
                        )
                        asset_identity.retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=CANONICAL_ASSET_ID,
                            retirement_action="file_retirement",
                            retirement_source=CANONICAL_SOURCE,
                            retirement_reason="prove TEMP pragma shadow isolation",
                        )
                        conn.commit()
                        self.assertEqual(
                            conn.execute(
                                "SELECT COUNT(*) FROM temp.pragma_foreign_keys"
                            ).fetchone()[0],
                            0,
                        )

    def test_main_foreign_keys_pragma_shadow_is_incompatible_and_atomic(
        self,
    ) -> None:
        path = self._create_files_database(
            "pragma-foreign-keys-main-shadow.sqlite",
            "CREATE TABLE files("
            "file_id INTEGER PRIMARY KEY, "
            "path TEXT NOT NULL UNIQUE"
            ")",
        )
        with closing(sqlite3.connect(path)) as conn:
            actual_name = "Pragma_Foreign_Keys"
            conn.execute(f'CREATE TABLE "{actual_name}"(fake TEXT)')
            conn.commit()
            schema_before = self._connection_main_schema(conn)

            readiness = asset_identity.inspect_asset_identity_schema_connection(
                conn
            )
            self.assertEqual(readiness["schema_status"], "incompatible")
            self.assertFalse(readiness["schema_ready"])
            self.assertEqual(readiness["runtime_namespace_conflict_count"], 1)
            self.assertEqual(
                readiness["runtime_namespace_conflicts"],
                [actual_name],
            )
            self.assertFalse(
                readiness["runtime_namespace_conflicts_truncated"]
            )
            plan = asset_identity.plan_asset_identity_backfill(
                ReadOnlySQLite(path)
            )
            self.assertEqual(plan["schema_status"], "incompatible")
            self.assertFalse(plan["write_ready"])

            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(
                RuntimeError,
                "status=incompatible",
            ):
                asset_identity.install_asset_identity_schema(conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(self._connection_main_schema(conn), schema_before)

    def _create_files_database(
        self,
        filename: str,
        table_sql: str,
        *,
        index_sql: tuple[str, ...] = (),
    ) -> Path:
        path = self.tmp_path / filename
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(table_sql)
            for statement in index_sql:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                (1, "one.jpg"),
            )
            conn.commit()
        return path

    @staticmethod
    def _create_independent_degraded_identity_tables(
        conn: sqlite3.Connection,
    ) -> None:
        # Deliberately independent DDL: planner validation must not depend on
        # reusing the installer's canonical schema strings as its test oracle.
        conn.execute(
            """
            CREATE TABLE asset_identities (
                file_id INTEGER,
                asset_id TEXT,
                assigned_at TEXT,
                assignment_source TEXT,
                schema_version INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE asset_identity_retirements (
                retirement_id INTEGER,
                retired_file_id INTEGER,
                asset_id TEXT,
                original_assigned_at TEXT,
                original_assignment_source TEXT,
                original_schema_version INTEGER,
                original_path TEXT,
                retired_at TEXT,
                retirement_source TEXT,
                retirement_action TEXT,
                retirement_reason TEXT
            )
            """
        )

    @staticmethod
    def _python_timestamp_accepts(value: str) -> bool:
        try:
            asset_identity.validate_assignment_timestamp(value)
        except ValueError:
            return False
        return True

    def _sql_accepts_active_timestamp(
        self,
        conn: sqlite3.Connection,
        value: str,
    ) -> bool:
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._insert_active_identity(conn, assigned_at=value)
        except sqlite3.IntegrityError:
            accepted = False
        else:
            accepted = True
        finally:
            conn.rollback()
        return accepted

    @staticmethod
    def _insert_active_identity(
        conn: sqlite3.Connection,
        *,
        assigned_at: str = CANONICAL_TIMESTAMP,
    ) -> None:
        parameters = (
            1,
            CANONICAL_ASSET_ID,
            assigned_at,
            CANONICAL_SOURCE,
            1,
        )
        asset_identity._execute_authorized_asset_identity_insert(
            conn,
            f"""
            INSERT INTO main.{asset_identity.ASSET_IDENTITY_TABLE}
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
            parameters,
        )

    @staticmethod
    def _insert_retirement(
        conn: sqlite3.Connection,
        *,
        original_assigned_at: str,
        retired_at: str,
    ) -> None:
        conn.execute(
            f"""
            INSERT INTO main.{asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE}
                (
                    retired_file_id,
                    asset_id,
                    original_assigned_at,
                    original_assignment_source,
                    original_schema_version,
                    original_path,
                    retired_at,
                    retirement_source,
                    retirement_action,
                    retirement_reason
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                CANONICAL_ASSET_ID,
                original_assigned_at,
                CANONICAL_SOURCE,
                1,
                "one.jpg",
                retired_at,
                CANONICAL_SOURCE,
                "file_retirement",
                "pass 1b timestamp regression",
            ),
        )

    def _assert_failed_retirement_left_parent_and_identity(
        self,
        conn: sqlite3.Connection,
    ) -> None:
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM main.files WHERE file_id = 1"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM main.{asset_identity.ASSET_IDENTITY_TABLE}
                WHERE file_id = 1
                """
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            conn.execute(
                f"SELECT COUNT(*) FROM main.{asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE}"
            ).fetchone()[0],
            0,
        )

    @staticmethod
    def _connection_main_schema(
        conn: sqlite3.Connection,
    ) -> list[tuple[object, ...]]:
        return conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM main.sqlite_schema
            ORDER BY type, name
            """
        ).fetchall()

    @classmethod
    def _read_main_schema(
        cls,
        path: Path,
    ) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(path)) as conn:
            return cls._connection_main_schema(conn)


if __name__ == "__main__":
    unittest.main()
