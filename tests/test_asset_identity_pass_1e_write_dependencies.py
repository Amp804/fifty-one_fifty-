from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import library_manager.asset_identity as asset_identity
from library_manager.config import AppConfig
from library_manager.db.controlled_writer import ControlledSQLiteWriter
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.ingestion_registration import (
    REGISTRATION_CONFIRMATION_TOKEN,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
)


# This fixture is deliberately independent of the identity installer DDL. It
# models the established registration parent while allowing synthetic CHECK
# and generated-column tails to exercise fresh-connection write compilation.
FILES_DDL_TEMPLATE = """
CREATE TABLE files (
    file_id INTEGER PRIMARY KEY,
    path TEXT COLLATE "{path_collation}" NOT NULL,
    root_name TEXT NOT NULL,
    role TEXT,
    priority INTEGER,
    phase TEXT,
    relative_path TEXT NOT NULL,
    parent_folder TEXT,
    top_folder TEXT,
    {filename_definition},
    stem TEXT,
    extension TEXT,
    size_bytes INTEGER,
    mtime_ns INTEGER,
    width INTEGER,
    height INTEGER,
    image_pixels INTEGER,
    ig_timestamp_ms INTEGER,
    first_seen TEXT,
    last_seen TEXT,
    last_changed TEXT,
    missing INTEGER DEFAULT 0,
    needs_metadata INTEGER DEFAULT 1,
    needs_face_embedding INTEGER DEFAULT 0,
    needs_image_embedding INTEGER DEFAULT 0,
    needs_tag_normalization INTEGER DEFAULT 1,
    read_error TEXT,
    face_status TEXT,
    face_count INTEGER,
    primary_face_score REAL,
    primary_face_area_ratio REAL,
    primary_face_center_score REAL,
    extra_face_count INTEGER,
    face_processed_at TEXT
    {table_tail}
)
"""

CUSTOM_COLLATION = "P1E_Custom"
CUSTOM_FUNCTION = "APP_FN"


class AssetIdentityPass1EWriteDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_non_owned_main_files_trigger_timing_operation_matrix(
        self,
    ) -> None:
        for timing in ("BEFORE", "AFTER"):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                with self.subTest(timing=timing, operation=operation):
                    name = (
                        f"trg_external_{timing.lower()}_"
                        f"{operation.lower()}"
                    )
                    path = self._create_parent(
                        f"trigger-{timing}-{operation}",
                        trigger_sql=(
                            self._trigger_sql(
                                name,
                                timing=timing,
                                operation=operation,
                            ),
                        ),
                    )
                    result = self._inspect(path)

                    self._assert_incompatible(result)
                    self.assertFalse(
                        result["files_write_dependencies_ready"]
                    )
                    self.assertEqual(
                        result["unexpected_files_trigger_count"],
                        1,
                    )
                    self.assertFalse(
                        result["unexpected_files_triggers_truncated"]
                    )
                    self.assertTrue(
                        any(
                            name in str(item)
                            for item in result[
                                "unexpected_files_triggers"
                            ]
                        ),
                        result["unexpected_files_triggers"],
                    )
                    self.assertEqual(
                        result["files_write_dependency_error_count"],
                        0,
                    )
                    self.assertEqual(
                        result["files_write_dependency_errors"],
                        [],
                    )

    def test_quoted_case_variant_trigger_and_irrelevant_check_controls(
        self,
    ) -> None:
        trigger_name = 'MiXeD "files trigger"'
        quoted_name = trigger_name.replace('"', '""')
        trigger_path = self._create_parent(
            "quoted-case-trigger",
            trigger_sql=(
                f"""
                CREATE TRIGGER "{quoted_name}"
                AFTER INSERT ON "FiLeS"
                BEGIN
                    SELECT 1;
                END
                """,
            ),
        )
        trigger_result = self._inspect(trigger_path)
        self._assert_incompatible(trigger_result)
        self.assertEqual(
            trigger_result["unexpected_files_triggers"],
            [trigger_name],
        )

        irrelevant_path = self._create_parent(
            "irrelevant-check-branch",
            table_tail=(
                ", CONSTRAINT ck_unreachable_dependency "
                "CHECK (1 OR APP_FN(path) IS NOT NULL)"
            ),
            creation_functions=(CUSTOM_FUNCTION,),
        )
        irrelevant = self._inspect(irrelevant_path)
        self.assertEqual(irrelevant["schema_status"], "absent")
        self.assertTrue(irrelevant["files_write_dependencies_ready"])
        self.assertEqual(
            irrelevant["files_write_dependency_error_count"],
            0,
        )
        self._install_identity_schema(irrelevant_path)

    def test_missing_trigger_dependencies_cover_when_body_and_operations(
        self,
    ) -> None:
        dependencies = (
            (
                "function",
                CUSTOM_FUNCTION,
                "unavailable_function",
            ),
            (
                "collation",
                CUSTOM_COLLATION,
                "unavailable_collation",
            ),
        )
        for timing in ("BEFORE", "AFTER"):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                for (
                    dependency_kind,
                    dependency_name,
                    category,
                ) in dependencies:
                    for location in ("when", "body"):
                        label = (
                            f"{timing}-{operation}-"
                            f"{dependency_kind}-{location}"
                        ).lower()
                        with self.subTest(label=label):
                            trigger_name = (
                                f"trg_{label.replace('-', '_')}"
                            )
                            path = self._create_parent(
                                label,
                                trigger_sql=(
                                    self._trigger_sql(
                                        trigger_name,
                                        timing=timing,
                                        operation=operation,
                                        dependency_kind=dependency_kind,
                                        location=location,
                                    ),
                                ),
                            )
                            result = self._inspect(path)

                            self._assert_incompatible(result)
                            self.assertFalse(
                                result[
                                    "files_write_dependencies_ready"
                                ]
                            )
                            self.assertEqual(
                                result[
                                    "unexpected_files_trigger_count"
                                ],
                                1,
                            )
                            self._assert_dependency_diagnostic(
                                result,
                                operation=operation,
                                dependency_name=dependency_name,
                                category=category,
                            )

    def test_check_constraints_require_fresh_write_dependencies(
        self,
    ) -> None:
        cases = (
            (
                "check-function",
                (
                    ", CONSTRAINT ck_app_fn "
                    "CHECK (APP_FN(path) IS NOT NULL)"
                ),
                (CUSTOM_FUNCTION,),
                (),
                CUSTOM_FUNCTION,
                "unavailable_function",
            ),
            (
                "check-collation",
                (
                    f', CONSTRAINT ck_custom_collation '
                    f'CHECK ((path COLLATE "{CUSTOM_COLLATION}") <> \'\')'
                ),
                (),
                (CUSTOM_COLLATION,),
                CUSTOM_COLLATION,
                "unavailable_collation",
            ),
        )
        for (
            label,
            table_tail,
            functions,
            collations,
            dependency_name,
            category,
        ) in cases:
            with self.subTest(label=label):
                path = self._create_parent(
                    label,
                    table_tail=table_tail,
                    creation_functions=functions,
                    creation_collations=collations,
                    seed_rows=1,
                )
                result = self._inspect(path)

                self._assert_incompatible(result)
                self.assertEqual(
                    result["unexpected_files_trigger_count"],
                    0,
                )
                self._assert_dependency_diagnostic(
                    result,
                    operation="INSERT",
                    dependency_name=dependency_name,
                    category=category,
                )

    def test_stored_and_virtual_generated_columns_require_dependencies(
        self,
    ) -> None:
        cases = (
            (
                "stored-function",
                (
                    ", generated_probe TEXT GENERATED ALWAYS AS "
                    "(APP_FN(path)) STORED"
                ),
                (CUSTOM_FUNCTION,),
                (),
                CUSTOM_FUNCTION,
                "unavailable_function",
            ),
            (
                "virtual-function",
                (
                    ", generated_probe TEXT GENERATED ALWAYS AS "
                    "(APP_FN(path)) VIRTUAL"
                ),
                (CUSTOM_FUNCTION,),
                (),
                CUSTOM_FUNCTION,
                "unavailable_function",
            ),
            (
                "stored-collation",
                (
                    ", generated_probe INTEGER GENERATED ALWAYS AS "
                    f"((path COLLATE \"{CUSTOM_COLLATION}\") <> '') STORED"
                ),
                (),
                (CUSTOM_COLLATION,),
                CUSTOM_COLLATION,
                "unavailable_collation",
            ),
            (
                "virtual-collation",
                (
                    ", generated_probe INTEGER GENERATED ALWAYS AS "
                    f"((path COLLATE \"{CUSTOM_COLLATION}\") <> '') VIRTUAL"
                ),
                (),
                (CUSTOM_COLLATION,),
                CUSTOM_COLLATION,
                "unavailable_collation",
            ),
        )
        for (
            label,
            table_tail,
            functions,
            collations,
            dependency_name,
            category,
        ) in cases:
            with self.subTest(label=label):
                path = self._create_parent(
                    label,
                    table_tail=table_tail,
                    creation_functions=functions,
                    creation_collations=collations,
                    seed_rows=1,
                )
                result = self._inspect(path)

                self._assert_incompatible(result)
                self.assertEqual(
                    result["unexpected_files_trigger_count"],
                    0,
                )
                self._assert_dependency_diagnostic(
                    result,
                    operation="INSERT",
                    dependency_name=dependency_name,
                    category=category,
                )

    def test_writer_owned_generated_column_rejects_before_id_planning(
        self,
    ) -> None:
        compatible = self._create_parent(
            "extra-generated-control",
            table_tail=(
                ", generated_path_length INTEGER GENERATED ALWAYS AS "
                "(length(path)) VIRTUAL"
            ),
        )
        self._install_identity_schema(compatible)
        compatible_schema = self._inspect(compatible)
        self.assertEqual(compatible_schema["schema_status"], "ready")
        self.assertTrue(
            compatible_schema["files_write_dependencies_ready"]
        )
        control_candidate = self._temporary_file(
            "extra-generated-control.jpg"
        )
        control_result = ControlledSQLiteWriter(
            compatible
        ).apply_new_files(
            "writer_root",
            [self._registration_row(control_candidate)],
        )
        self.assertEqual(control_result.inserted_count, 1)

        incompatible = self._create_parent(
            "writer-owned-generated-column"
        )
        self._install_identity_schema(incompatible)
        self._rewrite_filename_as_generated(incompatible)
        incompatible_schema = self._inspect(incompatible)
        self.assertEqual(
            incompatible_schema["schema_status"],
            "incompatible",
        )
        self.assertFalse(
            incompatible_schema["files_write_dependencies_ready"]
        )
        self._assert_dependency_diagnostic(
            incompatible_schema,
            operation="INSERT",
            dependency_name="filename",
            category="other_compile_failure",
        )

        factory_calls = 0

        def forbidden_factory() -> str:
            nonlocal factory_calls
            factory_calls += 1
            raise AssertionError(
                "asset_id_factory ran before generated-column readiness"
            )

        candidate = self._temporary_file(
            "writer-owned-generated-column.jpg"
        )
        writer = ControlledSQLiteWriter(
            incompatible,
            asset_id_factory=forbidden_factory,
        )
        with mock.patch.object(
            writer,
            "_next_file_id",
            side_effect=AssertionError(
                "file ID planning ran before schema readiness"
            ),
        ):
            with self.assertRaises(
                asset_identity.AssetIdentityMigrationRequiredError
            ) as raised:
                writer.apply_new_files(
                    "writer_root",
                    [self._registration_row(candidate)],
                )
        self.assertNotIsInstance(
            raised.exception,
            sqlite3.OperationalError,
        )
        self.assertEqual(factory_calls, 0)
        with closing(sqlite3.connect(incompatible)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM files NOT INDEXED"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                0,
            )

    def test_malformed_and_other_compile_failures_are_distinguished(
        self,
    ) -> None:
        cases = (
            (
                "malformed",
                """
                CREATE TRIGGER trg_malformed_definition
                BEFORE INSERT ON files
                WHEN NEW.missing_column IS NULL
                BEGIN
                    SELECT 1;
                END
                """,
                "missing_column",
                "malformed_definition",
            ),
            (
                "other",
                """
                CREATE TRIGGER trg_other_compile_failure
                BEFORE INSERT ON files
                BEGIN
                    INSERT INTO missing_sink(value) VALUES(NEW.path);
                END
                """,
                "missing_sink",
                "other_compile_failure",
            ),
        )
        for label, trigger_sql, evidence, category in cases:
            with self.subTest(label=label):
                path = self._create_parent(
                    f"compile-{label}",
                    trigger_sql=(trigger_sql,),
                )
                result = self._inspect(path)

                if category == "malformed_definition":
                    self.assertEqual(result["schema_status"], "damaged")
                    self.assertFalse(result["schema_ready"])
                    self.assertTrue(result["migration_required"])
                else:
                    self._assert_incompatible(result)
                self._assert_dependency_diagnostic(
                    result,
                    operation="INSERT",
                    dependency_name=evidence,
                    category=category,
                )

    def test_temp_and_attached_trigger_decoys_are_ignored(self) -> None:
        path = self._create_parent("temp-attached-decoys")
        self._install_identity_schema(path)
        attached = self._new_path("attached-decoy")

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("ATTACH DATABASE ? AS auxiliary", (str(attached),))
            conn.execute(
                """
                CREATE TABLE auxiliary.files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TRIGGER auxiliary.trg_attached_decoy
                BEFORE INSERT ON files
                WHEN ATTACHED_FN(NEW.path) IS NOT NULL
                BEGIN
                    SELECT 1;
                END
                """
            )
            conn.execute(
                f"""
                CREATE TEMP TRIGGER trg_temp_decoy
                AFTER UPDATE ON main.files
                WHEN NEW.path COLLATE "{CUSTOM_COLLATION}" <> ''
                BEGIN
                    SELECT TEMP_FN(NEW.path);
                END
                """
            )

            result = (
                asset_identity.inspect_asset_identity_schema_connection(
                    conn
                )
            )

        self.assertEqual(result["schema_status"], "ready")
        self.assertTrue(result["schema_ready"])
        self.assertTrue(result["files_write_dependencies_ready"])
        self.assertEqual(result["unexpected_files_trigger_count"], 0)
        self.assertEqual(result["unexpected_files_triggers"], [])
        self.assertEqual(
            result["files_write_dependency_error_count"],
            0,
        )
        self.assertEqual(result["files_write_dependency_errors"], [])

    def test_temp_trigger_on_attached_files_is_not_a_main_write_conflict(
        self,
    ) -> None:
        path = self._create_parent("temp-attached-runtime-decoy")
        self._install_identity_schema(path)
        attached = self._new_path("temp-attached-runtime-target")

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "ATTACH DATABASE ? AS auxiliary",
                (str(attached),),
            )
            conn.execute(
                """
                CREATE TABLE auxiliary.files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TEMP TRIGGER temp_attached_files_decoy
                AFTER INSERT ON auxiliary.files
                WHEN AUXILIARY_ONLY_FN(NEW.path) IS NOT NULL
                BEGIN
                    SELECT 1;
                END
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO main.files (
                    file_id,
                    path,
                    root_name,
                    relative_path,
                    filename
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "synthetic/root/attached-decoy.jpg",
                    "synthetic_root",
                    "attached-decoy.jpg",
                    "attached-decoy.jpg",
                ),
            )
            assigned_asset_id = asset_identity.insert_asset_identity(
                conn,
                1,
                assignment_source="pass1e.test",
            )
            conn.commit()

            self.assertTrue(
                asset_identity.is_valid_asset_id(assigned_asset_id)
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM main.files"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM main.asset_identities"
                ).fetchone()[0],
                1,
            )

    def test_unrelated_broken_view_does_not_taint_files_write_readiness(
        self,
    ) -> None:
        path = self._create_parent("unrelated-broken-view")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                CREATE VIEW unrelated_broken_view AS
                SELECT BROKEN_FN(missing_column)
                FROM unrelated_missing_table
                """
            )
            conn.commit()

        self._install_identity_schema(path)
        inspected = self._inspect(path)
        self.assertEqual(inspected["schema_status"], "ready")
        self.assertTrue(inspected["schema_ready"])
        self.assertTrue(inspected["files_write_dependencies_ready"])
        self.assertEqual(inspected["unexpected_files_trigger_count"], 0)
        self.assertEqual(
            inspected["files_write_dependency_error_count"],
            0,
        )
        self.assertEqual(inspected["files_write_dependency_errors"], [])

    def test_files_foreign_key_parent_contract_is_preserved_in_clone(
        self,
    ) -> None:
        for valid_parent_key in (True, False):
            with self.subTest(valid_parent_key=valid_parent_key):
                path = self._new_path(
                    f"files-foreign-key-{valid_parent_key}"
                )
                with closing(sqlite3.connect(path)) as conn:
                    parent_key = (
                        "PRIMARY KEY" if valid_parent_key else ""
                    )
                    conn.execute(
                        f"""
                        CREATE TABLE roots (
                            root_name TEXT {parent_key},
                            description TEXT
                        )
                        """
                    )
                    conn.execute(
                        FILES_DDL_TEMPLATE.format(
                            path_collation="BINARY",
                            filename_definition="filename TEXT NOT NULL",
                            table_tail=(
                                ", FOREIGN KEY (root_name) "
                                "REFERENCES roots(root_name)"
                            ),
                        )
                    )
                    conn.execute(
                        """
                        CREATE UNIQUE INDEX uq_files_path_binary
                        ON files(path COLLATE BINARY)
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO roots (root_name, description)
                        VALUES ('synthetic_root', 'fixture parent')
                        """
                    )
                    conn.commit()

                inspected = self._inspect(path)
                if valid_parent_key:
                    self.assertEqual(
                        inspected["schema_status"],
                        "absent",
                    )
                    self.assertTrue(
                        inspected["files_write_dependencies_ready"]
                    )
                    self.assertEqual(
                        inspected["files_write_dependency_error_count"],
                        0,
                    )
                    self._install_identity_schema(path)
                else:
                    self._assert_incompatible(inspected)
                    self.assertFalse(
                        inspected["files_write_dependencies_ready"]
                    )
                    self.assertTrue(
                        any(
                            "foreign key mismatch" in str(item).casefold()
                            for item in inspected[
                                "files_write_dependency_errors"
                            ]
                        ),
                        inspected["files_write_dependency_errors"],
                    )

    def test_operational_probe_setup_failures_are_not_schema_findings(
        self,
    ) -> None:
        path = self._create_parent("operational-probe-failures")
        for error_code, error_name in (
            (sqlite3.SQLITE_BUSY, "SQLITE_BUSY"),
            (sqlite3.SQLITE_IOERR, "SQLITE_IOERR"),
            (sqlite3.SQLITE_CORRUPT, "SQLITE_CORRUPT"),
            (sqlite3.SQLITE_INTERRUPT, "SQLITE_INTERRUPT"),
        ):
            with self.subTest(error_name=error_name):
                error = sqlite3.OperationalError(
                    f"synthetic {error_name} probe failure"
                )
                error.sqlite_errorcode = error_code
                error.sqlite_errorname = error_name
                with closing(sqlite3.connect(path)) as conn:
                    with mock.patch.object(
                        asset_identity,
                        "_fresh_main_write_program_probe_connection",
                        side_effect=error,
                    ):
                        with self.assertRaises(
                            sqlite3.OperationalError
                        ) as raised:
                            asset_identity.inspect_asset_identity_schema_connection(
                                conn
                            )
                self.assertIs(raised.exception, error)

    def test_primary_compile_error_survives_cleanup_failure(
        self,
    ) -> None:
        path = self._create_parent("primary-error-precedence")
        missing_function = sqlite3.OperationalError(
            "no such function: APP_FN"
        )
        missing_function.sqlite_errorcode = sqlite3.SQLITE_ERROR
        missing_function.sqlite_errorname = "SQLITE_ERROR"
        primary_error = sqlite3.OperationalError(
            "synthetic busy during write-program compile"
        )
        primary_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        primary_error.sqlite_errorname = "SQLITE_BUSY"
        cleanup_error = RuntimeError("synthetic callback cleanup failure")

        class FailingProbe:
            def __init__(self) -> None:
                self.execute_count = 0
                self.cleanup_attempted = False
                self.closed = False

            def execute(self, statement: str) -> sqlite3.Cursor:
                del statement
                self.execute_count += 1
                if self.execute_count == 1:
                    raise missing_function
                raise primary_error

            def create_function(
                self,
                name: str,
                narg: int,
                callback: object,
                *,
                deterministic: bool = False,
            ) -> None:
                del name, narg, deterministic
                if callback is None:
                    self.cleanup_attempted = True
                    raise cleanup_error

            def create_collation(
                self,
                name: str,
                callback: object,
            ) -> None:
                del name, callback

            def close(self) -> None:
                self.closed = True

        probe = FailingProbe()
        with closing(sqlite3.connect(path)) as conn:
            with mock.patch.object(
                asset_identity,
                "_fresh_main_write_program_probe_connection",
                return_value=probe,
            ):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    asset_identity._files_write_dependency_facts(conn)

        self.assertIs(raised.exception, primary_error)
        self.assertTrue(probe.cleanup_attempted)
        self.assertTrue(probe.closed)

    def test_temp_main_files_shadow_trigger_is_rejected_at_write_boundaries(
        self,
    ) -> None:
        installer_path = self._create_parent(
            "temp-shadow-installer"
        )
        with closing(sqlite3.connect(installer_path)) as conn:
            conn.execute(self._temp_shadow_trigger_sql("temp_shadow"))
            conn.commit()

            persistent = (
                asset_identity.inspect_asset_identity_schema_connection(
                    conn
                )
            )
            self.assertEqual(persistent["schema_status"], "absent")
            self.assertTrue(
                persistent["files_write_dependencies_ready"]
            )
            self.assertEqual(
                persistent["unexpected_files_trigger_count"],
                0,
            )

            # Prove this is an active shadowing trigger without preserving
            # either synthetic row.
            conn.execute("BEGIN")
            conn.execute(
                """
                INSERT INTO files (
                    file_id,
                    path,
                    root_name,
                    relative_path,
                    filename
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "synthetic/root/temp-shadow.jpg",
                    "synthetic_root",
                    "temp-shadow.jpg",
                    "temp-shadow.jpg",
                ),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT file_id FROM files ORDER BY file_id"
                ).fetchall(),
                [(1,), (1001,)],
            )
            conn.rollback()

            before = self._main_schema(conn)
            with self.assertRaisesRegex(
                RuntimeError,
                "TEMP namespace",
            ):
                asset_identity.install_asset_identity_schema(conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(self._main_schema(conn), before)
            self.assertEqual(self._owned_identity_object_count(conn), 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                0,
            )

        retirement_path, assigned_asset_id = self._assigned_parent(
            "temp-shadow-retirement",
            orphan=False,
            add_persistent_dependency=False,
        )
        with closing(sqlite3.connect(retirement_path)) as conn:
            conn.execute(
                self._temp_shadow_trigger_sql(
                    "temp_shadow_retirement"
                )
            )
            conn.commit()
            persistent = (
                asset_identity.inspect_asset_identity_schema_connection(
                    conn
                )
            )
            self.assertEqual(persistent["schema_status"], "ready")
            self.assertEqual(
                persistent["unexpected_files_trigger_count"],
                0,
            )

            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(
                RuntimeError,
                "caller-local TEMP triggers",
            ):
                asset_identity.require_asset_identity_write_ready(conn)
            with self.assertRaisesRegex(
                RuntimeError,
                "caller-local TEMP triggers",
            ):
                asset_identity.retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=assigned_asset_id,
                    retirement_action="file_retirement",
                    retirement_source="pass1e.test",
                    retirement_reason=(
                        "TEMP shadow trigger must block retirement"
                    ),
                )
            self.assertTrue(conn.in_transaction)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identity_retirements"
                ).fetchone()[0],
                0,
            )
            conn.rollback()

    def test_canonical_owned_controls_and_pass1c_1d_paths_stay_ready(
        self,
    ) -> None:
        path = self._create_parent(
            "canonical-controls",
            index_sql=(
                """
                CREATE INDEX idx_builtin_expression
                ON files(lower(filename) COLLATE NOCASE)
                """,
                """
                CREATE INDEX idx_builtin_partial
                ON files(path COLLATE RTRIM)
                WHERE missing = 0
                """,
            ),
        )
        self._install_identity_schema(path)

        inspected = self._inspect(path)
        self.assertEqual(inspected["schema_status"], "ready")
        self.assertTrue(inspected["schema_ready"])
        self.assertTrue(inspected["files_write_dependencies_ready"])
        self.assertEqual(inspected["unexpected_files_trigger_count"], 0)
        self.assertEqual(inspected["files_write_dependency_error_count"], 0)
        self.assertTrue(inspected["files_index_write_program_ready"])

        candidate = self._temporary_file("canonical-controls.jpg")
        inserted = ControlledSQLiteWriter(path).apply_new_files(
            "writer_root",
            [self._registration_row(candidate)],
        )
        self.assertEqual(inserted.inserted_count, 1)

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            retirement_id = asset_identity.retire_asset_identity(
                conn,
                inserted.inserted_file_ids[0],
                expected_asset_id=inserted.inserted_asset_ids[0],
                retirement_action="file_retirement",
                retirement_source="pass1e.test",
                retirement_reason="canonical trigger compatibility control",
            )
            self.assertGreater(retirement_id, 0)
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identity_retirements"
                ).fetchone()[0],
                1,
            )

    def test_hundreds_of_diagnostics_are_complete_privately_and_bounded_publicly(
        self,
    ) -> None:
        trigger_count = 425
        self.assertGreater(trigger_count, 24)
        self.assertGreater(trigger_count, 100)
        self.assertGreater(trigger_count, 400)
        path = self._create_parent("hundreds-of-dependencies")
        with closing(sqlite3.connect(path)) as conn:
            for index in range(trigger_count):
                function_name = f"P1E_FN_{index:03d}"
                conn.execute(
                    f"""
                    CREATE TRIGGER trg_bulk_{index:03d}
                    BEFORE INSERT ON files
                    WHEN {function_name}(NEW.path) IS NOT NULL
                    BEGIN
                        SELECT 1;
                    END
                    """
                )
            conn.commit()

        def inspect_internal() -> dict[str, object]:
            with closing(sqlite3.connect(path)) as conn:
                return (
                    asset_identity._inspect_asset_identity_schema_connection(
                        conn
                    )
                )

        internal = inspect_internal()
        repeated_internal = inspect_internal()
        public = asset_identity._public_schema_facts(internal)
        repeated_public = asset_identity._public_schema_facts(
            repeated_internal
        )

        for private_key in (
            "_files_trigger_facts_full",
            "_unexpected_files_triggers_full",
            "_files_write_program_facts_full",
            "_files_write_dependency_errors_full",
        ):
            self.assertEqual(
                internal[private_key],
                repeated_internal[private_key],
                private_key,
            )
        for public_key in (
            "unexpected_files_triggers",
            "unexpected_files_trigger_count",
            "unexpected_files_triggers_truncated",
            "files_write_dependency_errors",
            "files_write_dependency_error_count",
            "files_write_dependency_errors_truncated",
        ):
            self.assertEqual(
                public[public_key],
                repeated_public[public_key],
                public_key,
            )

        self.assertEqual(
            len(internal["_files_trigger_facts_full"]),
            trigger_count,
        )
        self.assertEqual(
            len(internal["_unexpected_files_triggers_full"]),
            trigger_count,
        )
        self.assertEqual(
            len(internal["_files_write_dependency_errors_full"]),
            trigger_count,
        )
        self.assertTrue(internal["_files_write_program_facts_full"])
        rendered_programs = " ".join(
            str(item)
            for item in internal["_files_write_program_facts_full"]
        ).casefold()
        for operation in ("insert", "update", "delete"):
            self.assertIn(operation, rendered_programs)

        self.assertEqual(
            public["unexpected_files_trigger_count"],
            trigger_count,
        )
        self.assertEqual(len(public["unexpected_files_triggers"]), 24)
        self.assertTrue(
            public["unexpected_files_triggers_truncated"]
        )
        self.assertEqual(
            public["files_write_dependency_error_count"],
            trigger_count,
        )
        self.assertEqual(
            len(public["files_write_dependency_errors"]),
            24,
        )
        self.assertTrue(
            public["files_write_dependency_errors_truncated"]
        )
        self.assertTrue(
            all(
                len(str(item))
                <= asset_identity.SCHEMA_DIAGNOSTIC_TEXT_LIMIT
                for item in (
                    *public["unexpected_files_triggers"],
                    *public["files_write_dependency_errors"],
                )
            )
        )
        for private_key in (
            "_files_trigger_facts_full",
            "_unexpected_files_triggers_full",
            "_files_write_program_facts_full",
            "_files_write_dependency_errors_full",
        ):
            self.assertNotIn(private_key, public)

    def test_unmigrated_planner_is_readable_and_installer_rejects_atomically(
        self,
    ) -> None:
        trigger_name = "trg_unmigrated_dependency"
        path = self._create_parent(
            "unmigrated-readable",
            trigger_sql=(
                self._trigger_sql(
                    trigger_name,
                    timing="BEFORE",
                    operation="INSERT",
                    dependency_kind="function",
                    location="when",
                ),
            ),
            creation_functions=(CUSTOM_FUNCTION,),
            seed_rows=1,
        )

        plan = asset_identity.plan_asset_identity_backfill(
            ReadOnlySQLite(path)
        )
        self.assertFalse(plan["write_ready"])
        self.assertEqual(plan["schema_status"], "incompatible")
        self.assertEqual(plan["total_registered_records"], 1)
        self.assertEqual(
            plan["schema"]["unexpected_files_trigger_count"],
            1,
        )
        self._assert_dependency_diagnostic(
            plan["schema"],
            operation="INSERT",
            dependency_name=CUSTOM_FUNCTION,
            category="unavailable_function",
        )

        with closing(sqlite3.connect(path)) as conn:
            before = self._main_schema(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaises(RuntimeError) as raised:
                asset_identity.install_asset_identity_schema(conn)
            self.assertNotIsInstance(
                raised.exception,
                sqlite3.OperationalError,
            )
            self.assertFalse(conn.in_transaction)
            self.assertEqual(
                conn.execute("PRAGMA foreign_keys").fetchone()[0],
                1,
            )
            self.assertEqual(self._main_schema(conn), before)
            self.assertEqual(self._owned_identity_object_count(conn), 0)

    def test_controlled_writer_rejects_before_parent_or_identity_mutation(
        self,
    ) -> None:
        path = self._ready_then_add_trigger(
            "writer-rejection",
            self._trigger_sql(
                "trg_writer_dependency",
                timing="AFTER",
                operation="INSERT",
                dependency_kind="function",
                location="body",
            ),
        )
        candidate = self._temporary_file("writer-rejection.jpg")

        with self.assertRaises(
            asset_identity.AssetIdentityMigrationRequiredError
        ) as raised:
            ControlledSQLiteWriter(path).apply_new_files(
                "writer_root",
                [self._registration_row(candidate)],
            )
        self.assertNotIsInstance(
            raised.exception,
            sqlite3.OperationalError,
        )

        with closing(sqlite3.connect(path)) as conn:
            self.assertFalse(conn.in_transaction)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM files NOT INDEXED"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identity_retirements"
                ).fetchone()[0],
                0,
            )

    def test_public_insert_identity_rejects_before_factory_or_mapping(
        self,
    ) -> None:
        path = self._create_parent("public-insert-identity-guard")
        self._install_identity_schema(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                INSERT INTO files (
                    file_id,
                    path,
                    root_name,
                    relative_path,
                    filename
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "synthetic/root/unmapped.jpg",
                    "synthetic_root",
                    "unmapped.jpg",
                    "unmapped.jpg",
                ),
            )
            conn.execute(
                self._trigger_sql(
                    "trg_public_identity_dependency",
                    timing="BEFORE",
                    operation="UPDATE",
                    dependency_kind="function",
                    location="body",
                )
            )
            conn.commit()

        factory_calls = 0

        def forbidden_factory() -> str:
            nonlocal factory_calls
            factory_calls += 1
            raise AssertionError(
                "asset_id_factory ran before public schema readiness"
            )

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(
                asset_identity.AssetIdentityMigrationRequiredError
            ) as raised:
                asset_identity.insert_asset_identity(
                    conn,
                    1,
                    asset_id_factory=forbidden_factory,
                    assignment_source="pass1e.test",
                )
            self.assertNotIsInstance(
                raised.exception,
                sqlite3.OperationalError,
            )
            self.assertEqual(factory_calls, 0)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                1,
            )
            conn.rollback()

    def test_registration_ingestion_guard_blocks_before_writer(
        self,
    ) -> None:
        root = self.tmp_path / "ingestion_root"
        candidate = root / "nested" / "new_only.jpg"
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b"pass-1e-registration-guard")
        path = self._ready_then_add_trigger(
            "registration-rejection",
            self._trigger_sql(
                "trg_registration_dependency",
                timing="BEFORE",
                operation="INSERT",
                dependency_kind="collation",
                location="when",
            ),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT,
                    role TEXT,
                    priority INTEGER,
                    enabled INTEGER,
                    face_default INTEGER,
                    build_identity_centroids INTEGER,
                    read_exif_tags INTEGER,
                    last_config_seen TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO roots (
                    root_name,
                    path,
                    role,
                    priority,
                    enabled,
                    face_default,
                    build_identity_centroids,
                    read_exif_tags,
                    last_config_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "ingestion_root",
                    str(root),
                    "library",
                    0,
                    1,
                    1,
                    1,
                    1,
                    "2026-07-29T00:00:00Z",
                ),
            )
            conn.commit()

        service = ControlledFileRegistrationService(
            ReadOnlySQLite(path),
            config=self._config(path, root),
        )
        guard = service._schema_guard()
        with mock.patch(
            "library_manager.ingestion_registration.ControlledSQLiteWriter",
            side_effect=AssertionError(
                "unsafe files write dependency reached writer construction"
            ),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingestion_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=(REGISTRATION_CONFIRMATION_TOKEN),
                )
            )

        self.assertFalse(guard["schema_compatible"])
        self.assertTrue(guard["asset_identity_migration_required"])
        schema = guard["asset_identity_plan"]["schema"]
        self.assertFalse(schema["files_write_dependencies_ready"])
        self._assert_dependency_diagnostic(
            schema,
            operation="INSERT",
            dependency_name=CUSTOM_COLLATION,
            category="unavailable_collation",
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["schema_compatible"])
        self.assertTrue(result["asset_identity_migration_required"])
        result_schema = result["asset_identity_plan"]["schema"]
        self.assertEqual(
            result_schema["unexpected_files_trigger_count"],
            1,
        )
        self._assert_dependency_diagnostic(
            result_schema,
            operation="INSERT",
            dependency_name=CUSTOM_COLLATION,
            category="unavailable_collation",
        )

        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM files NOT INDEXED"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0],
                0,
            )

    def test_retirement_and_orphan_repair_gates_reject_before_mutation(
        self,
    ) -> None:
        for orphan in (False, True):
            with self.subTest(orphan=orphan):
                path, assigned_asset_id = self._assigned_parent(
                    f"retirement-gate-{orphan}",
                    orphan=orphan,
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(
                        asset_identity.AssetIdentityMigrationRequiredError
                    ):
                        asset_identity.require_asset_identity_write_ready(
                            conn
                        )
                    with self.assertRaises(
                        asset_identity.AssetIdentityMigrationRequiredError
                    ):
                        asset_identity.retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=assigned_asset_id,
                            retirement_action=(
                                "orphan_repair"
                                if orphan
                                else "file_retirement"
                            ),
                            retirement_source="pass1e.test",
                            retirement_reason=(
                                "unsafe dependency must block lifecycle write"
                            ),
                        )
                    self.assertTrue(conn.in_transaction)
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM asset_identities"
                        ).fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        conn.execute(
                            """
                            SELECT COUNT(*)
                            FROM asset_identity_retirements
                            """
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM files"
                        ).fetchone()[0],
                        0 if orphan else 1,
                    )
                    conn.rollback()

    def test_schema_classification_absent_incompatible_and_ready(
        self,
    ) -> None:
        absent_path = self._create_parent("classification-absent")
        absent = self._inspect(absent_path)
        self.assertEqual(absent["schema_status"], "absent")
        self.assertTrue(absent["files_write_dependencies_ready"])

        incompatible_path = self._create_parent(
            "classification-incompatible",
            table_tail=(
                ", CONSTRAINT ck_classification "
                "CHECK (APP_FN(path) IS NOT NULL)"
            ),
            creation_functions=(CUSTOM_FUNCTION,),
        )
        incompatible = self._inspect(incompatible_path)
        self.assertEqual(
            incompatible["schema_status"],
            "incompatible",
        )
        self.assertFalse(
            incompatible["files_write_dependencies_ready"]
        )

        ready_path = self._create_parent("classification-ready")
        self._install_identity_schema(ready_path)
        ready = self._inspect(ready_path)
        self.assertEqual(ready["schema_status"], "ready")
        self.assertTrue(ready["files_write_dependencies_ready"])

        damaged_path = self._ready_then_add_trigger(
            "classification-installed-unsafe",
            self._trigger_sql(
                "trg_classification_external",
                timing="BEFORE",
                operation="DELETE",
            ),
        )
        damaged = self._inspect(damaged_path)
        self.assertEqual(damaged["schema_status"], "incompatible")
        self.assertFalse(damaged["files_write_dependencies_ready"])
        self.assertEqual(damaged["unexpected_files_trigger_count"], 1)

    def _create_parent(
        self,
        label: str,
        *,
        path_collation: str = "BINARY",
        filename_definition: str = "filename TEXT NOT NULL",
        table_tail: str = "",
        creation_collations: tuple[str, ...] = (),
        creation_functions: tuple[str, ...] = (),
        index_sql: tuple[str, ...] = (),
        trigger_sql: tuple[str, ...] = (),
        seed_rows: int = 0,
    ) -> Path:
        path = self._new_path(label)
        with closing(sqlite3.connect(path)) as conn:
            self._register_dependencies(
                conn,
                collations=creation_collations,
                functions=creation_functions,
            )
            conn.execute(
                FILES_DDL_TEMPLATE.format(
                    path_collation=path_collation,
                    filename_definition=filename_definition,
                    table_tail=table_tail,
                )
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX uq_files_path_binary
                ON files(path COLLATE BINARY)
                """
            )
            for statement in index_sql:
                conn.execute(statement)
            for statement in trigger_sql:
                conn.execute(statement)
            for index in range(seed_rows):
                conn.execute(
                    """
                    INSERT INTO files (
                        file_id,
                        path,
                        root_name,
                        relative_path,
                        filename
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        index + 1,
                        f"synthetic/root/seed-{index:03d}.jpg",
                        "synthetic_root",
                        f"seed-{index:03d}.jpg",
                        f"seed-{index:03d}.jpg",
                    ),
                )
            conn.commit()
        return path

    def _install_identity_schema(self, path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            result = asset_identity.install_asset_identity_schema(conn)
            self.assertEqual(result["schema_status"], "ready")

    def _ready_then_add_trigger(
        self,
        label: str,
        trigger_sql: str,
    ) -> Path:
        path = self._create_parent(label)
        self._install_identity_schema(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(trigger_sql)
            conn.commit()
        return path

    def _assigned_parent(
        self,
        label: str,
        *,
        orphan: bool,
        add_persistent_dependency: bool = True,
    ) -> tuple[Path, str]:
        path = self._create_parent(label)
        self._install_identity_schema(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO files (
                    file_id,
                    path,
                    root_name,
                    relative_path,
                    filename
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "synthetic/root/assigned.jpg",
                    "synthetic_root",
                    "assigned.jpg",
                    "assigned.jpg",
                ),
            )
            assigned_asset_id = asset_identity.insert_asset_identity(
                conn,
                1,
                assignment_source="pass1e.test",
            )
            conn.commit()

            if orphan:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute(
                    f"""
                    DROP TRIGGER
                    {asset_identity.FILES_ASSET_IDENTITY_DELETE_TRIGGER}
                    """
                )
                conn.execute("DELETE FROM files WHERE file_id=1")
                conn.execute(
                    asset_identity.FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL
                )
                conn.commit()

            if add_persistent_dependency:
                conn.execute(
                    self._trigger_sql(
                        "trg_lifecycle_dependency",
                        timing="AFTER",
                        operation="UPDATE",
                        dependency_kind="function",
                        location="body",
                    )
                )
            conn.commit()
        return path, assigned_asset_id

    def _rewrite_filename_as_generated(self, path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            row = conn.execute(
                """
                SELECT sql
                FROM main.sqlite_schema
                WHERE type = 'table'
                  AND name = 'files'
                """
            ).fetchone()
            self.assertIsNotNone(row)
            original_sql = str(row[0])
            generated_sql = original_sql.replace(
                "filename TEXT NOT NULL",
                (
                    "filename TEXT GENERATED ALWAYS AS "
                    "(lower(path)) STORED"
                ),
                1,
            )
            self.assertNotEqual(generated_sql, original_sql)
            schema_version = int(
                conn.execute("PRAGMA schema_version").fetchone()[0]
            )
            conn.execute("PRAGMA writable_schema=ON")
            conn.execute(
                """
                UPDATE main.sqlite_schema
                SET sql = ?
                WHERE type = 'table'
                  AND name = 'files'
                """,
                (generated_sql,),
            )
            conn.execute(
                f"PRAGMA schema_version={schema_version + 1}"
            )
            conn.execute("PRAGMA writable_schema=OFF")
            conn.commit()

    @staticmethod
    def _inspect(path: Path) -> dict[str, object]:
        with closing(sqlite3.connect(path)) as conn:
            return (
                asset_identity.inspect_asset_identity_schema_connection(
                    conn
                )
            )

    def _assert_incompatible(
        self,
        result: dict[str, object],
    ) -> None:
        self.assertEqual(result["schema_status"], "incompatible")
        self.assertFalse(result["schema_ready"])
        self.assertTrue(result["migration_required"])

    def _assert_dependency_diagnostic(
        self,
        result: dict[str, object],
        *,
        operation: str,
        dependency_name: str,
        category: str,
    ) -> None:
        diagnostics = result["files_write_dependency_errors"]
        self.assertIsInstance(diagnostics, list)
        self.assertGreaterEqual(
            result["files_write_dependency_error_count"],
            1,
        )
        normalized_category = category.casefold().replace("-", "_")
        matches = []
        for entry in diagnostics:
            text = str(entry)
            normalized = (
                text.casefold()
                .replace("-", "_")
                .replace(" ", "_")
            )
            if (
                operation.casefold() in text.casefold()
                and dependency_name.casefold() in text.casefold()
                and normalized_category in normalized
            ):
                matches.append(text)
        self.assertTrue(matches, diagnostics)

    @staticmethod
    def _trigger_sql(
        name: str,
        *,
        timing: str,
        operation: str,
        dependency_kind: str | None = None,
        location: str = "body",
    ) -> str:
        timing = timing.upper()
        operation = operation.upper()
        reference = "OLD" if operation == "DELETE" else "NEW"
        if dependency_kind == "function":
            expression = (
                f"{CUSTOM_FUNCTION}({reference}.path) IS NOT NULL"
            )
        elif dependency_kind == "collation":
            expression = (
                f'{reference}.path COLLATE "{CUSTOM_COLLATION}" <> \'\''
            )
        elif dependency_kind is None:
            expression = "1"
        else:
            raise ValueError(f"unsupported dependency kind: {dependency_kind}")

        if dependency_kind is not None and location == "when":
            when_sql = f"WHEN {expression}"
            body_sql = "SELECT 1;"
        elif dependency_kind is not None and location == "body":
            when_sql = ""
            body_sql = (
                f"SELECT CASE WHEN {expression} THEN 1 ELSE 0 END;"
            )
        elif dependency_kind is None:
            when_sql = ""
            body_sql = "SELECT 1;"
        else:
            raise ValueError(f"unsupported dependency location: {location}")
        quoted_name = name.replace('"', '""')
        return f"""
            CREATE TRIGGER "{quoted_name}"
            {timing} {operation} ON files
            {when_sql}
            BEGIN
                {body_sql}
            END
        """

    @staticmethod
    def _temp_shadow_trigger_sql(name: str) -> str:
        quoted_name = name.replace('"', '""')
        return f"""
            CREATE TEMP TRIGGER "{quoted_name}"
            AFTER INSERT ON main.files
            BEGIN
                INSERT INTO files (
                    file_id,
                    path,
                    root_name,
                    relative_path,
                    filename
                ) VALUES (
                    NEW.file_id + 1000,
                    NEW.path || '.shadow',
                    NEW.root_name,
                    NEW.relative_path || '.shadow',
                    NEW.filename || '.shadow'
                );
            END
        """

    def _registration_row(self, path: Path) -> dict[str, object]:
        stat = path.stat()
        return {
            "path": str(path),
            "root_name": "writer_root",
            "role": "library",
            "priority": 0,
            "phase": "unknown",
            "relative_path": path.name,
            "parent_folder": "writer_root",
            "top_folder": "_root",
            "filename": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "width": None,
            "height": None,
            "image_pixels": None,
            "ig_timestamp_ms": None,
            "first_seen": "2026-07-29T00:00:00Z",
            "last_seen": "2026-07-29T00:00:00Z",
            "last_changed": "2026-07-29T00:00:00Z",
            "missing": 0,
            "needs_metadata": 1,
            "needs_face_embedding": 0,
            "needs_image_embedding": 0,
            "needs_tag_normalization": 1,
            "read_error": None,
            "face_status": None,
            "face_count": None,
            "primary_face_score": None,
            "primary_face_area_ratio": None,
            "primary_face_center_score": None,
            "extra_face_count": None,
            "face_processed_at": None,
        }

    def _config(self, database_path: Path, root: Path) -> AppConfig:
        return AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(database_path),
                    "fixture_path": str(database_path),
                },
                "paths": {
                    "reports_dir": str(self.tmp_path / "reports"),
                },
                "library_roots": [
                    {
                        "root_id": "ingestion_root",
                        "name": "ingestion_root",
                        "database_root_name": "ingestion_root",
                        "path": str(root),
                        "role": "library",
                        "enabled": True,
                        "order": 0,
                    }
                ],
                "providers": [],
            }
        )

    def _temporary_file(self, name: str) -> Path:
        path = self.tmp_path / name
        path.write_bytes(f"synthetic-{name}".encode("ascii"))
        return path

    @staticmethod
    def _register_dependencies(
        conn: sqlite3.Connection,
        *,
        collations: tuple[str, ...],
        functions: tuple[str, ...],
    ) -> None:
        for collation in collations:
            conn.create_collation(
                collation,
                lambda left, right: (left > right) - (left < right),
            )
        for function_name in functions:
            conn.create_function(
                function_name,
                1,
                lambda value: value,
                deterministic=True,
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
    def _owned_identity_object_count(
        conn: sqlite3.Connection,
    ) -> int:
        return int(
            conn.execute(
                """
                SELECT COUNT(*)
                FROM main.sqlite_schema
                WHERE name = 'asset_identities' COLLATE NOCASE
                   OR name = 'asset_identity_retirements' COLLATE NOCASE
                   OR name LIKE 'trg_asset_identit%'
                   OR name LIKE 'trg_files_asset_identit%'
                   OR name LIKE 'trg_files_retired_file_id%'
                """
            ).fetchone()[0]
        )

    def _new_path(self, label: str) -> Path:
        self._counter += 1
        return self.tmp_path / f"{self._counter:03d}-{label}.sqlite"


if __name__ == "__main__":
    unittest.main()
