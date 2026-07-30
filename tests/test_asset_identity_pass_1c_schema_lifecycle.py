from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import library_manager.asset_identity as asset_identity


CANONICAL_TIMESTAMP = "2026-07-28T12:34:56.789Z"
CANONICAL_SOURCE = "pass1c.test"


class _PersistentCancellationConnection(sqlite3.Connection):
    """Test seam that arms a cancellation callback during installer work."""

    cancellation_phase: str | None = None
    cancellation_armed = False

    def execute(
        self,
        sql: str,
        parameters: object = (),
    ) -> sqlite3.Cursor:
        normalized = " ".join(str(sql).lower().split())
        if (
            self.cancellation_phase == "ddl"
            and not self.cancellation_armed
            and normalized.startswith(
                "create table asset_identity_retirements"
            )
        ):
            self._arm_persistent_cancellation()

        cursor = super().execute(sql, parameters)
        if (
            self.cancellation_phase == "final_verification"
            and not self.cancellation_armed
            and normalized.startswith(
                "create trigger "
                + asset_identity.FILES_ASSET_IDENTITY_UPDATE_TRIGGER
            )
        ):
            self._arm_persistent_cancellation()
        return cursor

    def _arm_persistent_cancellation(self) -> None:
        self.cancellation_armed = True
        self.set_progress_handler(lambda: 1, 1)


class _RollbackFailureConnection(_PersistentCancellationConnection):
    fail_rollback = False

    def rollback(self) -> None:
        if self.fail_rollback:
            raise sqlite3.OperationalError("injected rollback failure")
        super().rollback()


class AssetIdentityPass1CSchemaLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_raw_retirement_dml_is_rejected_in_every_transaction_and_fk_mode(
        self,
    ) -> None:
        dml_modes = ("insert", "insert_or_replace", "replace", "upsert")
        transaction_modes = ("autocommit", "transaction", "savepoint")
        for foreign_keys in (0, 1):
            for transaction_mode in transaction_modes:
                for dml_mode in dml_modes:
                    with self.subTest(
                        foreign_keys=foreign_keys,
                        transaction_mode=transaction_mode,
                        dml_mode=dml_mode,
                    ):
                        path = self._create_ready_database(
                            f"raw-{foreign_keys}-{transaction_mode}-{dml_mode}",
                            file_ids=(1,),
                        )
                        isolation_level = (
                            None if transaction_mode == "autocommit" else ""
                        )
                        with closing(
                            sqlite3.connect(
                                path,
                                isolation_level=isolation_level,
                            )
                        ) as conn:
                            conn.execute(
                                f"PRAGMA foreign_keys={foreign_keys}"
                            )
                            if transaction_mode == "transaction":
                                conn.execute("BEGIN IMMEDIATE")
                            elif transaction_mode == "savepoint":
                                conn.execute("BEGIN IMMEDIATE")
                                conn.execute("SAVEPOINT raw_retirement")

                            parameters = self._retirement_parameters(conn, 1)
                            with self.assertRaises(sqlite3.Error):
                                conn.execute(
                                    self._retirement_sql(dml_mode),
                                    parameters,
                                )

                            if transaction_mode == "transaction":
                                conn.rollback()
                            elif transaction_mode == "savepoint":
                                conn.execute("ROLLBACK TO raw_retirement")
                                conn.execute("RELEASE raw_retirement")
                                conn.commit()

                            self._assert_active_state(
                                conn,
                                active_file_ids=(1,),
                                retired_file_ids=(),
                            )

    def test_raw_retirement_rejects_copied_and_altered_provenance(self) -> None:
        alterations = (
            ("exact_copy", {}),
            (
                "assignment_source",
                {"original_assignment_source": "copied.source"},
            ),
            (
                "assigned_at",
                {"original_assigned_at": "2026-07-28T12:34:56.788Z"},
            ),
            ("schema_version", {"original_schema_version": 999}),
            ("path_case", {"original_path": "ROOT/1.JPG"}),
        )
        for label, changes in alterations:
            with self.subTest(label=label):
                path = self._create_ready_database(
                    f"raw-provenance-{label}",
                    file_ids=(1,),
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN IMMEDIATE")
                    parameters = self._retirement_parameters(
                        conn,
                        1,
                        **changes,
                    )
                    with self.assertRaises(sqlite3.Error):
                        conn.execute(
                            self._retirement_sql("insert"),
                            parameters,
                        )
                    conn.rollback()
                    self._assert_active_state(
                        conn,
                        active_file_ids=(1,),
                        retired_file_ids=(),
                    )

    def test_helper_success_consumes_and_clears_connection_authorization(
        self,
    ) -> None:
        path = self._create_ready_database(
            "helper-success-clears",
            file_ids=(1, 2),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            retirement_id = asset_identity.retire_asset_identity(
                conn,
                1,
                expected_asset_id=self._uuid(1),
                retirement_action="file_retirement",
                retirement_source=CANONICAL_SOURCE,
                retirement_reason="controlled helper success",
            )
            self.assertGreater(retirement_id, 0)

            with self.assertRaises(sqlite3.Error):
                conn.execute(
                    self._retirement_sql("insert"),
                    self._retirement_parameters(conn, 2),
                )
            conn.commit()

            self._assert_active_state(
                conn,
                active_file_ids=(2,),
                retired_file_ids=(1,),
            )

    def test_helper_authorization_is_cleared_after_trigger_exception(self) -> None:
        path = self._create_ready_database(
            "helper-trigger-exception",
            file_ids=(1, 2),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            def deny_files_delete(
                action: int,
                argument_1: str | None,
                argument_2: str | None,
                database_name: str | None,
                trigger_name: str | None,
            ) -> int:
                del argument_2, database_name, trigger_name
                if (
                    action == sqlite3.SQLITE_DELETE
                    and argument_1 == "files"
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(deny_files_delete)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    asset_identity.retire_asset_identity(
                        conn,
                        1,
                        expected_asset_id=self._uuid(1),
                        retirement_action="file_retirement",
                        retirement_source=CANONICAL_SOURCE,
                        retirement_reason="controlled helper failure",
                    )
            finally:
                conn.set_authorizer(None)

            with self.assertRaises(sqlite3.Error):
                conn.execute(
                    self._retirement_sql("insert"),
                    self._retirement_parameters(conn, 2),
                )
            conn.rollback()
            self._assert_active_state(
                conn,
                active_file_ids=(1, 2),
                retired_file_ids=(),
            )

    def test_helper_validation_exception_never_leaves_authorization(self) -> None:
        path = self._create_ready_database(
            "helper-validation-exception",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ValueError):
                asset_identity.retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=self._uuid(1),
                    retirement_action="file_retirement",
                    retirement_source="INVALID SOURCE",
                    retirement_reason="validation failure",
                )
            with self.assertRaises(sqlite3.Error):
                conn.execute(
                    self._retirement_sql("insert"),
                    self._retirement_parameters(conn, 1),
                )
            conn.rollback()
            self._assert_active_state(
                conn,
                active_file_ids=(1,),
                retired_file_ids=(),
            )

    def test_savepoint_rollback_restores_rows_but_not_authorization(self) -> None:
        path = self._create_ready_database(
            "helper-savepoint-rollback",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("SAVEPOINT controlled_retirement")
            asset_identity.retire_asset_identity(
                conn,
                1,
                expected_asset_id=self._uuid(1),
                retirement_action="file_retirement",
                retirement_source=CANONICAL_SOURCE,
                retirement_reason="rolled back helper operation",
            )
            conn.execute("ROLLBACK TO controlled_retirement")
            conn.execute("RELEASE controlled_retirement")

            with self.assertRaises(sqlite3.Error):
                conn.execute(
                    self._retirement_sql("insert"),
                    self._retirement_parameters(conn, 1),
                )
            conn.rollback()
            self._assert_active_state(
                conn,
                active_file_ids=(1,),
                retired_file_ids=(),
            )

    def test_downstream_immediate_restrict_and_deferred_failures_are_atomic(
        self,
    ) -> None:
        cases = (
            ("immediate", "NO ACTION", False),
            ("restrict", "RESTRICT", False),
            ("deferred", "DEFERRED", True),
        )
        for label, evidence_fk, fails_at_commit in cases:
            with self.subTest(label=label):
                path = self._create_ready_database(
                    f"downstream-{label}",
                    file_ids=(1, 2),
                    evidence_file_ids=(1,),
                    evidence_fk=evidence_fk,
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN IMMEDIATE")
                    if fails_at_commit:
                        asset_identity.retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=self._uuid(1),
                            retirement_action="file_retirement",
                            retirement_source=CANONICAL_SOURCE,
                            retirement_reason="deferred downstream failure",
                        )
                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.commit()
                    else:
                        with self.assertRaises(sqlite3.IntegrityError):
                            asset_identity.retire_asset_identity(
                                conn,
                                1,
                                expected_asset_id=self._uuid(1),
                                retirement_action="file_retirement",
                                retirement_source=CANONICAL_SOURCE,
                                retirement_reason=(
                                    "immediate downstream failure"
                                ),
                            )

                    self.assertTrue(conn.in_transaction)
                    if not fails_at_commit:
                        with self.assertRaises(sqlite3.Error):
                            conn.execute(
                                self._retirement_sql("insert"),
                                self._retirement_parameters(conn, 2),
                            )
                    conn.rollback()
                    self._assert_active_state(
                        conn,
                        active_file_ids=(1, 2),
                        retired_file_ids=(),
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT file_id FROM conventional_evidence"
                        ).fetchall(),
                        [(1,)],
                    )

    def test_installer_persistent_cancellation_rolls_back_and_retries_cleanly(
        self,
    ) -> None:
        for journal_mode in ("DELETE", "WAL"):
            for phase in ("ddl", "final_verification"):
                with self.subTest(
                    journal_mode=journal_mode,
                    phase=phase,
                ):
                    path = self._create_parent_database(
                        f"installer-{journal_mode}-{phase}",
                        journal_mode=journal_mode,
                    )
                    conn = sqlite3.connect(
                        path,
                        factory=_PersistentCancellationConnection,
                    )
                    try:
                        conn.cancellation_phase = phase
                        with self.assertRaisesRegex(
                            sqlite3.OperationalError,
                            "interrupted",
                        ):
                            asset_identity.install_asset_identity_schema(conn)
                        self.assertFalse(conn.in_transaction)
                        self.assertEqual(
                            self._owned_schema_names(conn),
                            [],
                        )
                        with closing(sqlite3.connect(path)) as observer:
                            self.assertEqual(
                                self._owned_schema_names(observer),
                                [],
                            )
                        self.assertEqual(
                            conn.execute("SELECT 42").fetchone()[0],
                            42,
                        )

                        conn.cancellation_phase = None
                        ready = asset_identity.install_asset_identity_schema(
                            conn
                        )
                        self.assertEqual(ready["schema_status"], "ready")
                        self.assertFalse(conn.in_transaction)
                    finally:
                        conn.close()

    def test_installer_reports_unproven_atomic_recovery_on_rollback_failure(
        self,
    ) -> None:
        path = self._create_parent_database(
            "installer-rollback-failure",
            journal_mode="WAL",
        )
        conn = sqlite3.connect(
            path,
            factory=_RollbackFailureConnection,
        )
        try:
            conn.cancellation_phase = "final_verification"
            conn.fail_rollback = True
            with self.assertRaises(
                asset_identity.AssetIdentityInstallerRecoveryError
            ) as captured:
                asset_identity.install_asset_identity_schema(conn)
            self.assertIsInstance(
                captured.exception.__cause__,
                sqlite3.OperationalError,
            )
            self.assertIn(
                "atomic recovery was not proven",
                str(captured.exception),
            )
            self.assertTrue(conn.in_transaction)

            conn.fail_rollback = False
            sqlite3.Connection.rollback(conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(self._owned_schema_names(conn), [])
        finally:
            conn.close()

    def test_path_defaults_are_safe_with_explicit_binary_unique_contract(
        self,
    ) -> None:
        cases = (
            ("binary", "BINARY", False),
            ("nocase", "NOCASE", False),
            ("rtrim", "RTRIM", False),
            ("custom", "PASS1C_CUSTOM", True),
        )
        for label, collation, is_custom in cases:
            with self.subTest(label=label):
                path = self._new_path(f"path-default-{label}")
                with closing(sqlite3.connect(path)) as conn:
                    if is_custom:
                        conn.create_collation(
                            collation,
                            lambda left, right: (left > right)
                            - (left < right),
                        )
                    conn.execute(
                        f"""
                        CREATE TABLE files (
                            file_id INTEGER PRIMARY KEY,
                            path TEXT COLLATE {collation} NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE UNIQUE INDEX files_path_binary_unique
                        ON files(path COLLATE BINARY)
                        """
                    )
                    conn.execute(
                        "INSERT INTO files(file_id, path) VALUES (1, 'Root/One.jpg')"
                    )
                    conn.commit()
                    ready = asset_identity.install_asset_identity_schema(conn)
                    self.assertTrue(ready["files_path_guard_ready"])
                    conn.execute("BEGIN IMMEDIATE")
                    asset_identity.insert_asset_identity(
                        conn,
                        1,
                        asset_id_factory=lambda: self._uuid(1),
                        assignment_source=CANONICAL_SOURCE,
                    )
                    conn.commit()

                # Deliberately do not register the custom collation on this
                # fresh connection. Owned comparisons must be explicit BINARY.
                with closing(sqlite3.connect(path)) as fresh:
                    fresh.execute("PRAGMA foreign_keys=ON")
                    inspected = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            fresh
                        )
                    )
                    self.assertEqual(inspected["schema_status"], "ready")
                    fresh.execute("BEGIN IMMEDIATE")
                    asset_identity.retire_asset_identity(
                        fresh,
                        1,
                        expected_asset_id=self._uuid(1),
                        retirement_action="file_retirement",
                        retirement_source=CANONICAL_SOURCE,
                        retirement_reason="fresh connection retirement",
                    )
                    fresh.commit()
                    self._assert_active_state(
                        fresh,
                        active_file_ids=(),
                        retired_file_ids=(1,),
                    )

    def test_parent_requires_a_true_integer_primary_key_rowid_alias(
        self,
    ) -> None:
        cases = (
            (
                "true-rowid",
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """,
                True,
                False,
            ),
            (
                "without-rowid",
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                ) WITHOUT ROWID
                """,
                False,
                True,
            ),
            (
                "composite",
                """
                CREATE TABLE files (
                    file_id INTEGER NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    PRIMARY KEY (file_id, path)
                )
                """,
                False,
                False,
            ),
            (
                "int-primary",
                """
                CREATE TABLE files (
                    file_id INT PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """,
                False,
                False,
            ),
            (
                "integer-primary-desc",
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY DESC,
                    path TEXT NOT NULL UNIQUE
                )
                """,
                False,
                False,
            ),
        )
        for label, ddl, expected_ready, expected_without_rowid in cases:
            with self.subTest(label=label):
                path = self._new_path(f"parent-{label}")
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(ddl)
                    conn.execute(
                        "INSERT INTO files(file_id, path) VALUES (1, 'one.jpg')"
                    )
                    conn.commit()
                    result = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(
                        result["files_file_id_ready"],
                        expected_ready,
                    )
                    self.assertEqual(
                        result["files_rowid_alias_ready"],
                        expected_ready,
                    )
                    self.assertEqual(
                        result["files_without_rowid"],
                        expected_without_rowid,
                    )
                    if expected_ready:
                        self.assertEqual(result["schema_status"], "absent")
                        self.assertEqual(
                            asset_identity.install_asset_identity_schema(conn)[
                                "schema_status"
                            ],
                            "ready",
                        )
                    else:
                        self.assertEqual(result["schema_status"], "damaged")
                        with self.assertRaisesRegex(
                            RuntimeError,
                            "status=damaged",
                        ):
                            asset_identity.install_asset_identity_schema(conn)
                        self.assertFalse(conn.in_transaction)
                        self.assertEqual(self._owned_schema_names(conn), [])

    def test_unrelated_trigger_named_files_is_order_independent(self) -> None:
        for order in ("trigger_first", "table_first"):
            with self.subTest(order=order):
                path = self._new_path(f"typed-discovery-{order}")
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("CREATE TABLE anchor(value INTEGER)")
                    if order == "trigger_first":
                        conn.execute(
                            """
                            CREATE TRIGGER files
                            AFTER INSERT ON anchor
                            BEGIN
                                SELECT 1;
                            END
                            """
                        )
                    conn.execute(
                        """
                        CREATE TABLE files (
                            file_id INTEGER PRIMARY KEY,
                            path TEXT NOT NULL UNIQUE
                        )
                        """
                    )
                    if order == "table_first":
                        conn.execute(
                            """
                            CREATE TRIGGER files
                            AFTER INSERT ON anchor
                            BEGIN
                                SELECT 1;
                            END
                            """
                        )
                    conn.commit()
                    inspected = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertTrue(inspected["files_file_id_ready"])
                    self.assertEqual(inspected["schema_status"], "absent")
                    self.assertEqual(
                        asset_identity.install_asset_identity_schema(conn)[
                            "schema_status"
                        ],
                        "ready",
                    )

    def test_wrong_parent_types_and_case_variants_fail_closed(self) -> None:
        cases = (
            (
                "view",
                """
                CREATE VIEW files AS
                SELECT 1 AS file_id, 'one.jpg' AS path
                """,
            ),
            (
                "case-variant",
                """
                CREATE TABLE FiLeS (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """,
            ),
        )
        for label, ddl in cases:
            with self.subTest(label=label):
                path = self._new_path(f"parent-type-{label}")
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(ddl)
                    conn.commit()
                    before = self._main_schema(conn)
                    inspected = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(inspected["schema_status"], "damaged")
                    self.assertFalse(inspected["schema_ready"])
                    if label == "case-variant":
                        self.assertIn(
                            "FiLeS",
                            inspected["case_conflicting_objects"],
                        )
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=damaged",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertFalse(conn.in_transaction)
                    self.assertEqual(self._main_schema(conn), before)

    def test_reserved_pragma_alias_is_rejected_before_structural_inspection(
        self,
    ) -> None:
        for alias in ("pragma", "PRAGMA", "PrAgMa"):
            with self.subTest(alias=alias):
                path = self._create_parent_database(
                    f"reserved-alias-{alias}",
                )
                redirect = self._create_pragma_redirect_database(
                    f"redirect-{alias}"
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(
                        f'ATTACH DATABASE ? AS "{alias}"',
                        (str(redirect),),
                    )
                    before = self._main_schema(conn)
                    inspected = (
                        asset_identity.inspect_asset_identity_schema_connection(
                            conn
                        )
                    )
                    self.assertEqual(
                        inspected["schema_status"],
                        "incompatible",
                    )
                    self.assertEqual(
                        inspected["attached_schema_alias_conflict_count"],
                        1,
                    )
                    self.assertFalse(inspected["schema_ready"])
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "reserved alias 'pragma'",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertFalse(conn.in_transaction)
                    self.assertEqual(self._main_schema(conn), before)
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN")
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "reserved alias 'pragma'",
                    ):
                        asset_identity.insert_asset_identity(
                            conn,
                            1,
                            asset_id_factory=lambda: self._uuid(1),
                            assignment_source=CANONICAL_SOURCE,
                        )
                    conn.rollback()

    def test_unrelated_attached_alias_cannot_redirect_structural_inspection(
        self,
    ) -> None:
        path = self._create_parent_database("unrelated-attached-alias")
        redirect = self._create_pragma_redirect_database("redirect-control")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                'ATTACH DATABASE ? AS "structural_decoy"',
                (str(redirect),),
            )
            inspected = (
                asset_identity.inspect_asset_identity_schema_connection(conn)
            )
            self.assertEqual(inspected["schema_status"], "absent")
            self.assertEqual(
                inspected["attached_schema_alias_conflict_count"],
                0,
            )
            self.assertEqual(
                asset_identity.install_asset_identity_schema(conn)[
                    "schema_status"
                ],
                "ready",
            )

    def test_complete_private_column_facts_drive_bounded_coverage_decisions(
        self,
    ) -> None:
        path = self._new_path("private-column-facts")
        padding = [f"padding_{index:03d}" for index in range(100)]
        active_columns = ", ".join(
            [*(f"{name} TEXT" for name in padding)]
            + [
                "file_id INTEGER",
                "asset_id TEXT",
                "assigned_at TEXT",
                "assignment_source TEXT",
                "schema_version INTEGER",
            ]
        )
        retirement_columns = ", ".join(
            [*(f"{name} TEXT" for name in padding)]
            + [
                "retirement_id INTEGER",
                "retired_file_id INTEGER",
                "asset_id TEXT",
                "original_assigned_at TEXT",
                "original_assignment_source TEXT",
                "original_schema_version INTEGER",
                "original_path TEXT",
                "retired_at TEXT",
                "retirement_source TEXT",
                "retirement_action TEXT",
                "retirement_reason TEXT",
            ]
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """
            )
            conn.execute(
                "INSERT INTO files(file_id, path) VALUES (1, 'one.jpg')"
            )
            conn.execute(
                f"CREATE TABLE asset_identities ({active_columns})"
            )
            conn.execute(
                f"CREATE TABLE asset_identity_retirements ({retirement_columns})"
            )
            conn.execute(
                """
                INSERT INTO asset_identities (
                    file_id,
                    asset_id,
                    assigned_at,
                    assignment_source,
                    schema_version
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    1,
                    self._uuid(1),
                    CANONICAL_TIMESTAMP,
                    CANONICAL_SOURCE,
                    1,
                ),
            )
            conn.execute(
                """
                INSERT INTO asset_identity_retirements (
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
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    2,
                    self._uuid(2),
                    CANONICAL_TIMESTAMP,
                    CANONICAL_SOURCE,
                    1,
                    None,
                    CANONICAL_TIMESTAMP,
                    CANONICAL_SOURCE,
                    "orphan_repair",
                    "valid historical repair",
                ),
            )
            conn.commit()

            coverage = (
                asset_identity.inspect_asset_identity_coverage_connection(conn)
            )
            public_schema = coverage["schema"]
            self.assertEqual(len(public_schema["active_column_names"]), 24)
            self.assertEqual(
                len(public_schema["retirement_column_names"]),
                24,
            )
            self.assertTrue(public_schema["active_column_names_truncated"])
            self.assertTrue(
                public_schema["retirement_column_names_truncated"]
            )
            self.assertNotIn(
                "asset_id",
                public_schema["active_column_names"],
            )
            self.assertNotIn(
                "retired_file_id",
                public_schema["retirement_column_names"],
            )
            self.assertEqual(coverage["total_registered_records"], 1)
            self.assertEqual(coverage["records_with_asset_id"], 1)
            self.assertEqual(coverage["records_missing_asset_id"], 0)
            self.assertEqual(coverage["identity_row_count"], 1)
            self.assertEqual(coverage["retirement_row_count"], 1)
            self.assertEqual(coverage["malformed_asset_id_count"], 0)
            self.assertEqual(
                coverage["malformed_assignment_provenance_count"],
                0,
            )
            self.assertEqual(
                coverage["malformed_retirement_provenance_count"],
                0,
            )
            self.assertFalse(coverage["schema_ready"])
            self.assertFalse(coverage["coverage_ready"])

    def test_required_columns_after_thirty_and_several_hundred_padding_columns(
        self,
    ) -> None:
        for padding_count in (30, 320):
            with self.subTest(padding_count=padding_count):
                path = self._new_path(f"private-columns-{padding_count}")
                padding = [
                    f"padding_{index:03d}"
                    for index in range(padding_count)
                ]
                active_columns = ", ".join(
                    [*(f"{name} TEXT" for name in padding)]
                    + [
                        "file_id INTEGER",
                        "asset_id TEXT",
                        "assigned_at TEXT",
                        "assignment_source TEXT",
                        "schema_version INTEGER",
                    ]
                )
                retirement_columns = ", ".join(
                    [*(f"{name} TEXT" for name in padding)]
                    + [
                        "retirement_id INTEGER",
                        "retired_file_id INTEGER",
                        "asset_id TEXT",
                        "original_assigned_at TEXT",
                        "original_assignment_source TEXT",
                        "original_schema_version INTEGER",
                        "original_path TEXT",
                        "retired_at TEXT",
                        "retirement_source TEXT",
                        "retirement_action TEXT",
                        "retirement_reason TEXT",
                    ]
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(
                        """
                        CREATE TABLE files (
                            file_id INTEGER PRIMARY KEY,
                            path TEXT NOT NULL UNIQUE
                        )
                        """
                    )
                    conn.execute(
                        "INSERT INTO files VALUES (1, 'one.jpg')"
                    )
                    conn.execute(
                        f"CREATE TABLE asset_identities ({active_columns})"
                    )
                    conn.execute(
                        "CREATE TABLE asset_identity_retirements "
                        f"({retirement_columns})"
                    )
                    conn.execute(
                        """
                        INSERT INTO asset_identities (
                            file_id, asset_id, assigned_at,
                            assignment_source, schema_version
                        ) VALUES (?, ?, ?, ?, 1)
                        """,
                        (
                            1,
                            self._uuid(1),
                            CANONICAL_TIMESTAMP,
                            CANONICAL_SOURCE,
                        ),
                    )
                    coverage = (
                        asset_identity
                        .inspect_asset_identity_coverage_connection(conn)
                    )

                schema = coverage["schema"]
                self.assertEqual(
                    schema["active_column_count"],
                    padding_count + 5,
                )
                self.assertEqual(
                    schema["retirement_column_count"],
                    padding_count + 11,
                )
                self.assertEqual(len(schema["active_column_names"]), 24)
                self.assertEqual(
                    len(schema["retirement_column_names"]),
                    24,
                )
                self.assertEqual(coverage["records_with_asset_id"], 1)
                self.assertEqual(coverage["records_missing_asset_id"], 0)
                self.assertEqual(coverage["malformed_asset_id_count"], 0)
                self.assertEqual(
                    coverage["malformed_assignment_provenance_count"],
                    0,
                )
                self.assertEqual(
                    coverage["malformed_retirement_provenance_count"],
                    0,
                )

    def _create_ready_database(
        self,
        label: str,
        *,
        file_ids: tuple[int, ...],
        evidence_file_ids: tuple[int, ...] = (),
        evidence_fk: str | None = None,
    ) -> Path:
        path = self._create_parent_database(label)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            if evidence_fk is not None:
                if evidence_fk == "DEFERRED":
                    fk_sql = (
                        "ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED"
                    )
                else:
                    fk_sql = f"ON DELETE {evidence_fk}"
                conn.execute(
                    f"""
                    CREATE TABLE conventional_evidence (
                        evidence_id INTEGER PRIMARY KEY,
                        file_id INTEGER NOT NULL,
                        FOREIGN KEY (file_id) REFERENCES files(file_id)
                            {fk_sql}
                    )
                    """
                )
            else:
                conn.execute(
                    """
                    CREATE TABLE conventional_evidence (
                        evidence_id INTEGER PRIMARY KEY,
                        file_id INTEGER NOT NULL
                    )
                    """
                )
            for file_id in file_ids:
                conn.execute(
                    "INSERT INTO files(file_id, path) VALUES (?, ?)",
                    (file_id, f"root/{file_id}.jpg"),
                )
            for evidence_id, file_id in enumerate(
                evidence_file_ids,
                start=1,
            ):
                conn.execute(
                    """
                    INSERT INTO conventional_evidence(evidence_id, file_id)
                    VALUES (?, ?)
                    """,
                    (evidence_id, file_id),
                )
            conn.commit()
            asset_identity.install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for file_id in file_ids:
                asset_identity.insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=(
                        lambda file_id=file_id: self._uuid(file_id)
                    ),
                    assignment_source=CANONICAL_SOURCE,
                )
            conn.commit()
        return path

    def _create_parent_database(
        self,
        label: str,
        *,
        journal_mode: str = "DELETE",
    ) -> Path:
        path = self._new_path(label)
        with closing(sqlite3.connect(path)) as conn:
            actual_mode = str(
                conn.execute(
                    f"PRAGMA journal_mode={journal_mode}"
                ).fetchone()[0]
            ).upper()
            self.assertEqual(actual_mode, journal_mode)
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE
                )
                """
            )
            conn.commit()
        return path

    def _create_pragma_redirect_database(self, label: str) -> Path:
        path = self._new_path(label)
        names = (
            "pragma_table_list",
            "pragma_table_xinfo",
            "pragma_foreign_key_list",
            "pragma_index_list",
            "pragma_index_xinfo",
        )
        with closing(sqlite3.connect(path)) as conn:
            for name in names:
                conn.execute(f'CREATE TABLE "{name}"(redirected TEXT)')
            conn.commit()
        return path

    def _retirement_parameters(
        self,
        conn: sqlite3.Connection,
        file_id: int,
        **changes: object,
    ) -> tuple[object, ...]:
        active = conn.execute(
            f"""
            SELECT asset_id, assigned_at, assignment_source, schema_version
            FROM main.{asset_identity.ASSET_IDENTITY_TABLE}
            WHERE file_id=?
            """,
            (file_id,),
        ).fetchone()
        self.assertIsNotNone(active)
        values: dict[str, object] = {
            "retired_file_id": file_id,
            "asset_id": active[0],
            "original_assigned_at": active[1],
            "original_assignment_source": active[2],
            "original_schema_version": active[3],
            "original_path": f"root/{file_id}.jpg",
            "retired_at": CANONICAL_TIMESTAMP,
            "retirement_source": CANONICAL_SOURCE,
            "retirement_action": "file_retirement",
            "retirement_reason": "ordinary raw SQL must be rejected",
        }
        values.update(changes)
        return tuple(values[name] for name in self._retirement_column_order())

    @staticmethod
    def _retirement_column_order() -> tuple[str, ...]:
        return (
            "retired_file_id",
            "asset_id",
            "original_assigned_at",
            "original_assignment_source",
            "original_schema_version",
            "original_path",
            "retired_at",
            "retirement_source",
            "retirement_action",
            "retirement_reason",
        )

    @classmethod
    def _retirement_sql(cls, dml_mode: str) -> str:
        columns = ", ".join(cls._retirement_column_order())
        placeholders = ", ".join("?" for _ in cls._retirement_column_order())
        if dml_mode == "insert":
            prefix = "INSERT"
            suffix = ""
        elif dml_mode == "insert_or_replace":
            prefix = "INSERT OR REPLACE"
            suffix = ""
        elif dml_mode == "replace":
            prefix = "REPLACE"
            suffix = ""
        elif dml_mode == "upsert":
            prefix = "INSERT"
            suffix = (
                " ON CONFLICT(retired_file_id) DO UPDATE"
                " SET retirement_reason=excluded.retirement_reason"
            )
        else:
            raise AssertionError(f"unknown dml mode: {dml_mode}")
        return (
            f"{prefix} INTO main.{asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE}"
            f" ({columns}) VALUES ({placeholders}){suffix}"
        )

    def _assert_active_state(
        self,
        conn: sqlite3.Connection,
        *,
        active_file_ids: tuple[int, ...],
        retired_file_ids: tuple[int, ...],
    ) -> None:
        expected_active = [(file_id,) for file_id in active_file_ids]
        expected_retired = [(file_id,) for file_id in retired_file_ids]
        self.assertEqual(
            conn.execute(
                "SELECT file_id FROM main.files ORDER BY file_id"
            ).fetchall(),
            expected_active,
        )
        self.assertEqual(
            conn.execute(
                f"""
                SELECT file_id
                FROM main.{asset_identity.ASSET_IDENTITY_TABLE}
                ORDER BY file_id
                """
            ).fetchall(),
            expected_active,
        )
        self.assertEqual(
            conn.execute(
                f"""
                SELECT retired_file_id
                FROM main.{asset_identity.ASSET_IDENTITY_RETIREMENT_TABLE}
                ORDER BY retired_file_id
                """
            ).fetchall(),
            expected_retired,
        )

    @staticmethod
    def _main_schema(
        conn: sqlite3.Connection,
    ) -> list[tuple[object, ...]]:
        return conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM main.sqlite_schema
            ORDER BY type, name
            """
        ).fetchall()

    @staticmethod
    def _owned_schema_names(conn: sqlite3.Connection) -> list[str]:
        expected = tuple(asset_identity._EXPECTED_OBJECT_NAMES)
        placeholders = ", ".join("?" for _ in expected)
        return [
            str(row[0])
            for row in conn.execute(
                f"""
                SELECT name
                FROM main.sqlite_schema
                WHERE name IN ({placeholders})
                ORDER BY name
                """,
                expected,
            ).fetchall()
        ]

    def _new_path(self, label: str) -> Path:
        self._counter += 1
        return self.tmp_path / f"{self._counter:03d}-{label}.sqlite"

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value:012x}"


if __name__ == "__main__":
    unittest.main()
