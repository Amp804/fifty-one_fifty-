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
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
from library_manager.ingestion_registration import (
    REGISTRATION_CONFIRMATION_TOKEN,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
)


# This parent fixture is intentionally independent of installer constants. It
# models the existing registration parent closely enough to exercise the real
# writer without treating asset-identity DDL as an oracle for the parent.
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
    filename TEXT NOT NULL,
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
)
"""

CUSTOM = "P1D_Custom"
CUSTOM_FIRST = "P1D_First"
CUSTOM_SECOND = "P1D_Second"


class _SerializeForbiddenConnection(sqlite3.Connection):
    def serialize(self, *args: object, **kwargs: object) -> bytes:
        raise AssertionError(
            "file-backed schema probe unexpectedly serialized main"
        )


class _CompileDeadlineState:
    def __init__(self) -> None:
        self.compile_statements: list[str] = []


class _DeadlineBoundaryConnection(sqlite3.Connection):
    deadline_state: _CompileDeadlineState

    def check_deadline(
        self,
        *,
        update_busy_timeout: bool = True,
    ) -> None:
        del update_busy_timeout
        if self.deadline_state.compile_statements:
            raise QueryTimeoutError(
                "synthetic deadline reached after first index compile"
            )


class _CompileTrackingConnection(sqlite3.Connection):
    deadline_state: _CompileDeadlineState

    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
        /,
    ) -> sqlite3.Cursor:
        normalized = " ".join(sql.strip().casefold().split())
        if normalized.startswith("explain reindex "):
            self.deadline_state.compile_statements.append(normalized)
        return super().execute(sql, parameters)


class _ProbeLifecycleState:
    def __init__(self) -> None:
        self.primary_error = sqlite3.OperationalError(
            "primary probe setup failure"
        )
        self.close_error = RuntimeError("secondary probe close failure")
        self.close_calls = 0
        self.reindex_statements: list[str] = []
        self.collation_events: list[tuple[str, bool]] = []
        self.function_events: list[tuple[str, int, bool, bool]] = []


class _SetupFailureProbeConnection(sqlite3.Connection):
    lifecycle_state: _ProbeLifecycleState

    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
        /,
    ) -> sqlite3.Cursor:
        if " ".join(sql.strip().casefold().split()) == "pragma query_only=on":
            raise self.lifecycle_state.primary_error
        return super().execute(sql, parameters)

    def close(self) -> None:
        self.lifecycle_state.close_calls += 1
        super().close()
        raise self.lifecycle_state.close_error


class _DependencyTrackingConnection(sqlite3.Connection):
    lifecycle_state: _ProbeLifecycleState

    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
        /,
    ) -> sqlite3.Cursor:
        normalized = " ".join(sql.strip().casefold().split())
        if "reindex" in normalized.split():
            self.lifecycle_state.reindex_statements.append(sql)
        return super().execute(sql, parameters)

    def create_collation(
        self,
        name: str,
        callback: object,
    ) -> None:
        self.lifecycle_state.collation_events.append(
            (name, callback is None)
        )
        super().create_collation(name, callback)

    def create_function(
        self,
        name: str,
        narg: int,
        func: object,
        *,
        deterministic: bool = False,
    ) -> None:
        self.lifecycle_state.function_events.append(
            (name, narg, func is None, deterministic)
        )
        super().create_function(
            name,
            narg,
            func,
            deterministic=deterministic,
        )

    def close(self) -> None:
        self.lifecycle_state.close_calls += 1
        super().close()


class AssetIdentityPass1DParentIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_custom_path_default_with_binary_unique_allows_fresh_writer(
        self,
    ) -> None:
        path = self._create_parent(
            "safe-custom-default",
            path_collation=CUSTOM,
            registered_collations=(CUSTOM,),
        )
        self._install_empty_identity_schema(path, collations=(CUSTOM,))

        inspected = self._inspect_fresh(path)
        self.assertEqual(inspected["schema_status"], "ready")
        self.assertTrue(inspected["files_path_guard_ready"])
        self.assertEqual(inspected["files_index_key_term_count"], 1)
        self._assert_collation_diagnostics(
            inspected,
            count=0,
            truncated=False,
        )

        candidate = self._temporary_file("safe-custom-default.jpg")
        result = ControlledSQLiteWriter(path).apply_new_files(
            "writer_root",
            [self._registration_row(candidate)],
        )
        self.assertEqual(result.inserted_count, 1)
        self.assertEqual(result.insert_queries, 2)
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT file_id, filename FROM files"
                ).fetchall(),
                [(result.inserted_file_ids[0], candidate.name)],
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT file_id
                    FROM asset_identities
                    """
                ).fetchall(),
                [(result.inserted_file_ids[0],)],
            )

    def test_benign_ambiguous_custom_default_names_remain_safe(self) -> None:
        for label, collation in (
            ("empty", ""),
            ("single-letter", "B"),
            ("numeric", "1"),
        ):
            with self.subTest(label=label, collation=collation):
                path = self._create_parent(
                    f"benign-custom-default-{label}",
                    path_collation=collation,
                    registered_collations=(collation,),
                )
                self._install_empty_identity_schema(
                    path,
                    collations=(collation,),
                )

                first = self._inspect_fresh(path)
                second = self._inspect_fresh(path)
                self.assertEqual(first["schema_status"], "ready")
                self.assertEqual(second["schema_status"], "ready")
                self.assertTrue(first["files_index_collations_ready"])
                self.assertEqual(
                    first["files_index_key_term_count"],
                    1,
                )
                self._assert_collation_diagnostics(
                    first,
                    count=0,
                    truncated=False,
                )
                self.assertEqual(
                    first["files_unsupported_index_collations"],
                    second["files_unsupported_index_collations"],
                )

                candidate = self._temporary_file(
                    f"benign-custom-default-{label}.jpg"
                )
                result = ControlledSQLiteWriter(path).apply_new_files(
                    "writer_root",
                    [self._registration_row(candidate)],
                )
                self.assertEqual(result.inserted_count, 1)

    def test_inherited_custom_nonunique_path_index_is_rejected(self) -> None:
        path = self._create_parent(
            "inherited-custom-index",
            path_collation=CUSTOM,
            registered_collations=(CUSTOM,),
            index_sql=(
                """
                CREATE INDEX idx_inherited_custom_path
                ON files(path)
                """,
            ),
        )
        result = self._inspect_fresh(path)
        self._assert_unsafe_parent(result, expected_count=1)
        self._assert_diagnostic_entry(
            result["files_unsupported_index_collations"][0],
            index_name="idx_inherited_custom_path",
            key_position=0,
            collation=CUSTOM,
        )

    def test_explicit_custom_nonunique_path_index_is_rejected(self) -> None:
        path = self._create_parent(
            "explicit-custom-index",
            index_sql=(
                f"""
                CREATE INDEX idx_explicit_custom_path
                ON files(path COLLATE "{CUSTOM}")
                """,
            ),
            registered_collations=(CUSTOM,),
        )
        result = self._inspect_fresh(path)
        self._assert_unsafe_parent(result, expected_count=1)
        self._assert_diagnostic_entry(
            result["files_unsupported_index_collations"][0],
            index_name="idx_explicit_custom_path",
            key_position=0,
            collation=CUSTOM,
        )

    def test_custom_unique_composite_and_expression_indexes_are_rejected(
        self,
    ) -> None:
        cases = (
            (
                "custom-unique",
                (
                    f"""
                    CREATE UNIQUE INDEX idx_custom_unique_path
                    ON files(path COLLATE "{CUSTOM}")
                    """,
                ),
                (CUSTOM,),
                1,
                (
                    ("idx_custom_unique_path", 0, CUSTOM),
                ),
            ),
            (
                "custom-composite",
                (
                    f"""
                    CREATE INDEX idx_custom_composite
                    ON files(
                        root_name COLLATE "{CUSTOM_FIRST}",
                        path COLLATE BINARY,
                        filename COLLATE "{CUSTOM_SECOND}"
                    )
                    """,
                ),
                (CUSTOM_FIRST, CUSTOM_SECOND),
                2,
                (
                    ("idx_custom_composite", 0, CUSTOM_FIRST),
                    ("idx_custom_composite", 2, CUSTOM_SECOND),
                ),
            ),
            (
                "custom-expression",
                (
                    f"""
                    CREATE INDEX idx_custom_expression
                    ON files(
                        (path || ':' || filename) COLLATE "{CUSTOM}"
                    )
                    """,
                ),
                (CUSTOM,),
                1,
                (
                    ("idx_custom_expression", 0, CUSTOM),
                ),
            ),
        )
        for (
            label,
            index_sql,
            collations,
            expected_count,
            expected_entries,
        ) in cases:
            with self.subTest(label=label):
                path = self._create_parent(
                    label,
                    index_sql=index_sql,
                    registered_collations=collations,
                )
                result = self._inspect_fresh(path)
                self._assert_unsafe_parent(
                    result,
                    expected_count=expected_count,
                )
                expected_key_terms = {
                    "custom-unique": 2,
                    "custom-composite": 4,
                    "custom-expression": 2,
                }[label]
                self.assertEqual(
                    result["files_index_key_term_count"],
                    expected_key_terms,
                )
                diagnostics = result[
                    "files_unsupported_index_collations"
                ]
                for index_name, key_position, collation in expected_entries:
                    self.assertTrue(
                        any(
                            self._diagnostic_entry_matches(
                                entry,
                                index_name=index_name,
                                key_position=key_position,
                                collation=collation,
                            )
                            for entry in diagnostics
                        ),
                        diagnostics,
                    )

    def test_non_ascii_distinct_custom_collations_are_each_diagnosed_once(
        self,
    ) -> None:
        index_name = "idx_dual_custom"
        sharp_s = "\u00df"
        path = self._create_parent(
            "non-ascii-distinct-collations",
            index_sql=(
                f"""
                CREATE INDEX {index_name}
                ON files(
                    root_name COLLATE "{sharp_s}",
                    path COLLATE "ss"
                )
                """,
            ),
            registered_collations=(sharp_s, "ss"),
        )
        result = self._inspect_fresh(path)
        self._assert_unsafe_parent(result, expected_count=2)
        diagnostics = result["files_unsupported_index_collations"]
        self.assertEqual(
            sum(
                index_name in entry
                and f"unsupported collation '{sharp_s}'" in entry
                for entry in diagnostics
            ),
            1,
            diagnostics,
        )
        self.assertEqual(
            sum(
                index_name in entry
                and "unsupported collation 'ss'" in entry
                for entry in diagnostics
            ),
            1,
            diagnostics,
        )

    def test_builtin_index_collations_are_fresh_connection_operational(
        self,
    ) -> None:
        path = self._create_parent(
            "builtin-index-collations",
            path_collation=CUSTOM,
            registered_collations=(CUSTOM,),
            index_sql=(
                """
                CREATE INDEX idx_path_binary
                ON files(path COLLATE BINARY)
                """,
                """
                CREATE INDEX idx_path_nocase
                ON files(path COLLATE NOCASE)
                """,
                """
                CREATE INDEX idx_path_rtrim
                ON files(path COLLATE RTRIM)
                """,
            ),
        )
        self._install_empty_identity_schema(path, collations=(CUSTOM,))
        inspected = self._inspect_fresh(path)
        self.assertEqual(inspected["schema_status"], "ready")
        self.assertEqual(inspected["files_index_key_term_count"], 4)
        self._assert_collation_diagnostics(
            inspected,
            count=0,
            truncated=False,
        )

        candidate = self._temporary_file("builtin-indexes.jpg")
        write_result = ControlledSQLiteWriter(path).apply_new_files(
            "writer_root",
            [self._registration_row(candidate)],
        )
        self.assertEqual(write_result.inserted_count, 1)
        file_id = write_result.inserted_file_ids[0]
        asset_id = write_result.inserted_asset_ids[0]

        # This connection deliberately does not register the custom default.
        # INSERT above, UPDATE here, and the retirement DELETE must maintain
        # only the three built-in indexes and the BINARY uniqueness key.
        with closing(sqlite3.connect(path)) as fresh:
            fresh.execute("PRAGMA foreign_keys=ON")
            fresh.execute("BEGIN IMMEDIATE")
            fresh.execute(
                "UPDATE files SET path=? WHERE file_id=?",
                (str(candidate) + ".renamed", file_id),
            )
            fresh.commit()
            fresh.execute("BEGIN IMMEDIATE")
            asset_identity.retire_asset_identity(
                fresh,
                file_id,
                expected_asset_id=asset_id,
                retirement_action="file_retirement",
                retirement_source="pass1d.test",
                retirement_reason="exercise built-in maintained indexes",
            )
            fresh.commit()
            self.assertEqual(
                fresh.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                0,
            )
            self.assertEqual(
                fresh.execute(
                    "SELECT retired_file_id FROM asset_identity_retirements"
                ).fetchall(),
                [(file_id,)],
            )

    def test_builtin_collations_allow_complex_nonunique_index_shapes(
        self,
    ) -> None:
        path = self._create_parent(
            "builtin-complex-index-shapes",
            index_sql=(
                """
                CREATE INDEX idx_builtin_composite
                ON files(
                    root_name COLLATE NOCASE,
                    path COLLATE RTRIM
                )
                """,
                """
                CREATE INDEX idx_builtin_expression
                ON files(lower(filename) COLLATE NOCASE)
                """,
                """
                CREATE INDEX idx_builtin_partial
                ON files(path COLLATE BINARY)
                WHERE missing = 0
                """,
                """
                CREATE INDEX idx_builtin_descending
                ON files(path COLLATE RTRIM DESC)
                """,
            ),
        )
        self._install_empty_identity_schema(path)
        inspected = self._inspect_fresh(path)
        self.assertEqual(inspected["schema_status"], "ready")
        self.assertTrue(inspected["files_index_collations_ready"])
        self.assertEqual(inspected["files_index_key_term_count"], 6)
        self._assert_collation_diagnostics(
            inspected,
            count=0,
            truncated=False,
        )

        candidate = self._temporary_file("builtin-complex-shapes.jpg")
        result = ControlledSQLiteWriter(path).apply_new_files(
            "writer_root",
            [self._registration_row(candidate)],
        )
        self.assertEqual(result.inserted_count, 1)
        with closing(sqlite3.connect(path)) as fresh:
            fresh.execute("PRAGMA foreign_keys=ON")
            fresh.execute("BEGIN IMMEDIATE")
            fresh.execute(
                """
                UPDATE files
                SET path=?, filename=?
                WHERE file_id=?
                """,
                (
                    str(candidate) + ".updated",
                    "BUILTIN-COMPLEX-SHAPES.JPG",
                    result.inserted_file_ids[0],
                ),
            )
            fresh.commit()
            self.assertEqual(
                fresh.execute(
                    "SELECT filename FROM files"
                ).fetchone()[0],
                "BUILTIN-COMPLEX-SHAPES.JPG",
            )

    def test_hidden_custom_dependencies_with_binary_xinfo_are_rejected(
        self,
    ) -> None:
        cases = (
            (
                "expression-comparison",
                "idx_hidden_expression_custom",
                f"""
                CREATE INDEX idx_hidden_expression_custom
                ON files(
                    ((path COLLATE "{CUSTOM}") = 'sentinel')
                )
                """,
            ),
            (
                "partial-predicate",
                "idx_hidden_partial_custom",
                f"""
                CREATE INDEX idx_hidden_partial_custom
                ON files(path COLLATE BINARY)
                WHERE (path COLLATE "{CUSTOM}") <> ''
                """,
            ),
        )
        for label, index_name, index_sql in cases:
            with self.subTest(label=label):
                path = self._create_parent(
                    f"hidden-custom-{label}",
                    index_sql=(index_sql,),
                    registered_collations=(CUSTOM,),
                )
                with closing(sqlite3.connect(path)) as conn:
                    key_collations = [
                        str(row[4])
                        for row in conn.execute(
                            f'PRAGMA main.index_xinfo("{index_name}")'
                        ).fetchall()
                        if int(row[5] or 0) == 1
                    ]
                self.assertEqual(key_collations, ["BINARY"])

                inspected = self._inspect_fresh(path)
                self.assertFalse(inspected["schema_ready"])
                self.assertFalse(
                    inspected["files_index_collations_ready"]
                )
                self.assertEqual(
                    inspected["schema_status"],
                    "incompatible",
                )
                self.assertGreaterEqual(
                    inspected[
                        "files_unsupported_index_collation_count"
                    ],
                    1,
                )
                self.assertTrue(
                    any(
                        CUSTOM.casefold() in str(entry).casefold()
                        for entry in inspected[
                            "files_unsupported_index_collations"
                        ]
                    ),
                    inspected["files_unsupported_index_collations"],
                )

    def test_quoted_mixed_case_names_are_reported_with_actual_spelling(
        self,
    ) -> None:
        collation = "MiXeD_Custom"
        index_name = "Quoted Mixed Index"
        path = self._create_parent(
            "quoted-mixed-case",
            index_sql=(
                f"""
                CREATE INDEX "{index_name}"
                ON files(path COLLATE "{collation}")
                """,
            ),
            registered_collations=(collation,),
        )
        result = self._inspect_fresh(path)
        self._assert_unsafe_parent(result, expected_count=1)
        entry = result["files_unsupported_index_collations"][0]
        self._assert_diagnostic_entry(
            entry,
            index_name=index_name,
            key_position=0,
            collation=collation,
        )

    def test_temp_and_attached_custom_index_decoys_do_not_taint_main(
        self,
    ) -> None:
        path = self._create_parent("main-safe-for-decoys")
        self._install_empty_identity_schema(path)
        attached = self._create_parent(
            "attached-custom-decoy",
            path_collation=CUSTOM,
            registered_collations=(CUSTOM,),
            index_sql=(
                """
                CREATE INDEX idx_attached_custom
                ON files(path)
                """,
            ),
        )

        with closing(sqlite3.connect(path)) as conn:
            conn.create_collation(CUSTOM, self._compare_text)
            conn.execute(
                "ATTACH DATABASE ? AS auxiliary",
                (str(attached),),
            )
            conn.execute(
                f"""
                CREATE TEMP TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT COLLATE "{CUSTOM}" NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX temp.idx_temp_custom
                ON files(path)
                """
            )
            result = (
                asset_identity.inspect_asset_identity_schema_connection(conn)
            )
            self.assertEqual(result["schema_status"], "ready")
            self._assert_collation_diagnostics(
                result,
                count=0,
                truncated=False,
            )

    def test_file_backed_row_connections_never_use_serialize_probe_fallback(
        self,
    ) -> None:
        path = self._create_parent("file-backed-row-probe")
        self._install_empty_identity_schema(path)

        readonly = ReadOnlySQLite(path)
        with readonly.read_snapshot() as conn:
            self.assertIs(conn.row_factory, sqlite3.Row)
            with mock.patch.object(
                asset_identity.sqlite3,
                "Connection",
                _SerializeForbiddenConnection,
            ):
                inspected = (
                    asset_identity.inspect_asset_identity_schema_connection(
                        conn
                    )
                )
            self.assertEqual(inspected["schema_status"], "ready")

        writer = ControlledSQLiteWriter(path)
        with closing(writer._connect()) as conn:
            self.assertIs(conn.row_factory, sqlite3.Row)
            with mock.patch.object(
                asset_identity.sqlite3,
                "Connection",
                _SerializeForbiddenConnection,
            ):
                inspected = (
                    asset_identity.inspect_asset_identity_schema_connection(
                        conn
                    )
                )
            self.assertEqual(inspected["schema_status"], "ready")

    def test_custom_expression_function_is_a_write_program_incompatibility(
        self,
    ) -> None:
        index_name = "idx_app_fn_path"
        index_sql = f"""
            CREATE INDEX {index_name}
            ON files(APP_FN(path))
        """
        path = self._create_parent(
            "custom-expression-function",
            index_sql=(index_sql,),
            registered_functions=("APP_FN",),
        )

        inspected = self._inspect_fresh(path)
        self.assertFalse(inspected["schema_ready"])
        self.assertTrue(inspected["migration_required"])
        self.assertEqual(inspected["schema_status"], "incompatible")
        self.assertTrue(inspected["files_index_collations_ready"])
        self._assert_collation_diagnostics(
            inspected,
            count=0,
            truncated=False,
        )
        self._assert_write_program_diagnostics(
            inspected,
            count=1,
            truncated=False,
            index_name=index_name,
            dependency_name="APP_FN",
        )
        self.assertTrue(
            any(
                (
                    "write program" in str(reason).casefold()
                    or (
                        "compiled" in str(reason).casefold()
                        and "maintenance" in str(reason).casefold()
                    )
                )
                for reason in inspected["incompatible_reasons"]
            ),
            inspected["incompatible_reasons"],
        )

        plan = asset_identity.plan_asset_identity_backfill(
            ReadOnlySQLite(path)
        )
        self.assertFalse(plan["write_ready"])
        planned_schema = plan["schema"]
        self.assertEqual(planned_schema["schema_status"], "incompatible")
        self._assert_write_program_diagnostics(
            planned_schema,
            count=1,
            truncated=False,
            index_name=index_name,
            dependency_name="APP_FN",
        )

        with closing(sqlite3.connect(path)) as conn:
            before = self._main_schema(conn)
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaisesRegex(RuntimeError, "status=") as raised:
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

        writer_path = self._ready_schema_then_add_unsafe_index(
            "writer-custom-expression-function",
            index_sql,
            registered_functions=("APP_FN",),
        )
        candidate = self._temporary_file("app-fn-writer-guard.jpg")
        with self.assertRaises(
            asset_identity.AssetIdentityMigrationRequiredError
        ) as writer_raised:
            ControlledSQLiteWriter(writer_path).apply_new_files(
                "writer_root",
                [self._registration_row(candidate)],
            )
        self.assertNotIsInstance(
            writer_raised.exception,
            sqlite3.OperationalError,
        )
        with closing(sqlite3.connect(writer_path)) as conn:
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

    def test_deadline_aware_row_connection_checks_between_index_compiles(
        self,
    ) -> None:
        path = self._create_parent(
            "per-index-compile-deadline",
            index_sql=(
                """
                CREATE INDEX idx_deadline_a
                ON files(path COLLATE BINARY)
                """,
                """
                CREATE INDEX idx_deadline_b
                ON files(filename COLLATE NOCASE)
                """,
            ),
        )
        state = _CompileDeadlineState()
        real_connect = sqlite3.connect

        def tracking_connect(
            *args: object,
            **kwargs: object,
        ) -> sqlite3.Connection:
            options = dict(kwargs)
            options["factory"] = _CompileTrackingConnection
            probe = real_connect(*args, **options)
            probe.deadline_state = state
            return probe

        with closing(
            real_connect(path, factory=_DeadlineBoundaryConnection)
        ) as conn:
            conn.deadline_state = state
            conn.row_factory = sqlite3.Row
            self.assertIs(conn.row_factory, sqlite3.Row)
            with mock.patch.object(
                asset_identity.sqlite3,
                "connect",
                side_effect=tracking_connect,
            ):
                with self.assertRaisesRegex(
                    QueryTimeoutError,
                    "after first index compile",
                ):
                    asset_identity.inspect_asset_identity_schema_connection(
                        conn
                    )

        self.assertEqual(len(state.compile_statements), 1)
        self.assertTrue(
            state.compile_statements[0].startswith("explain reindex "),
            state.compile_statements,
        )

    def test_probe_setup_failure_closes_probe_and_preserves_primary_error(
        self,
    ) -> None:
        path = self._create_parent("probe-setup-cleanup")
        state = _ProbeLifecycleState()
        real_connect = sqlite3.connect

        def failing_probe_connect(
            *args: object,
            **kwargs: object,
        ) -> sqlite3.Connection:
            options = dict(kwargs)
            options["factory"] = _SetupFailureProbeConnection
            probe = real_connect(*args, **options)
            probe.lifecycle_state = state
            return probe

        with closing(real_connect(path)) as caller:
            with mock.patch.object(
                asset_identity.sqlite3,
                "connect",
                side_effect=failing_probe_connect,
            ):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    asset_identity._fresh_main_schema_probe_connection(
                        caller
                    )

        self.assertIs(raised.exception, state.primary_error)
        self.assertEqual(state.close_calls, 1)

    def test_dependency_probe_is_compile_only_temporary_and_caller_isolated(
        self,
    ) -> None:
        index_name = 'Quoted "Dependency" Index'
        quoted_index_name = index_name.replace('"', '""')
        path = self._create_parent(
            "dependency-probe-lifecycle",
            index_sql=(
                f"""
                CREATE INDEX "{quoted_index_name}"
                ON files(
                    APP_FN(path),
                    filename COLLATE "{CUSTOM}"
                )
                """,
            ),
            registered_collations=(CUSTOM,),
            registered_functions=("APP_FN",),
        )
        state = _ProbeLifecycleState()
        real_connect = sqlite3.connect

        def tracking_probe_connect(
            *args: object,
            **kwargs: object,
        ) -> sqlite3.Connection:
            options = dict(kwargs)
            options["factory"] = _DependencyTrackingConnection
            probe = real_connect(*args, **options)
            probe.lifecycle_state = state
            return probe

        with closing(real_connect(path)) as caller:
            caller.row_factory = sqlite3.Row
            with mock.patch.object(
                asset_identity.sqlite3,
                "connect",
                side_effect=tracking_probe_connect,
            ):
                collations, errors = (
                    asset_identity._files_index_write_collation_facts(
                        caller,
                        {index_name},
                    )
                )

            with self.assertRaisesRegex(
                sqlite3.OperationalError,
                "no such function",
            ):
                caller.execute("SELECT APP_FN('value')").fetchall()
            with self.assertRaisesRegex(
                sqlite3.OperationalError,
                "no such collation sequence",
            ):
                caller.execute(
                    f"""
                    SELECT CASE
                        WHEN 'a' COLLATE "{CUSTOM}" < 'b'
                        THEN 1
                        ELSE 0
                    END
                    """
                ).fetchall()

        expected_statement = (
            f'EXPLAIN REINDEX main."{quoted_index_name}"'
        )
        self.assertGreaterEqual(len(state.reindex_statements), 1)
        self.assertEqual(
            set(state.reindex_statements),
            {expected_statement},
        )
        self.assertFalse(
            any(
                statement.lstrip().casefold().startswith("reindex ")
                for statement in state.reindex_statements
            ),
            state.reindex_statements,
        )
        self.assertEqual(
            collations,
            [{"index_name": index_name, "collation": CUSTOM}],
        )
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["index_name"], index_name)
        self.assertIn(
            "APP_FN",
            str(errors[0]["error"]).upper(),
        )
        self.assertEqual(
            state.collation_events,
            [(CUSTOM, False), (CUSTOM, True)],
        )
        self.assertEqual(
            [
                (name, narg, removed)
                for name, narg, removed, _ in state.function_events
            ],
            [("APP_FN", -1, False), ("APP_FN", -1, True)],
        )
        self.assertTrue(state.function_events[0][3])
        self.assertFalse(state.function_events[1][3])
        self.assertEqual(state.close_calls, 1)

    def test_planner_reports_complete_counts_with_bounded_diagnostics(
        self,
    ) -> None:
        index_sql = tuple(
            f"""
            CREATE INDEX idx_custom_{index:03d}
            ON files(path COLLATE "{CUSTOM}")
            """
            for index in range(30)
        )
        path = self._create_parent(
            "bounded-diagnostics",
            index_sql=index_sql,
            registered_collations=(CUSTOM,),
        )
        first = asset_identity.plan_asset_identity_backfill(
            ReadOnlySQLite(path)
        )
        second = asset_identity.plan_asset_identity_backfill(
            ReadOnlySQLite(path)
        )
        first_schema = first["schema"]
        second_schema = second["schema"]
        self.assertFalse(first["write_ready"])
        self.assertEqual(
            first_schema["files_unsupported_index_collation_count"],
            30,
        )
        self.assertEqual(first_schema["files_index_key_term_count"], 31)
        self.assertEqual(
            len(first_schema["files_unsupported_index_collations"]),
            24,
        )
        self.assertTrue(
            first_schema[
                "files_unsupported_index_collations_truncated"
            ]
        )
        self.assertEqual(
            first_schema["files_unsupported_index_collations"],
            second_schema["files_unsupported_index_collations"],
        )
        self.assertTrue(
            all(
                len(entry)
                <= asset_identity.SCHEMA_DIAGNOSTIC_TEXT_LIMIT
                for entry in first_schema[
                    "files_unsupported_index_collations"
                ]
            )
        )
        self._assert_diagnostic_entry(
            first_schema["files_unsupported_index_collations"][0],
            index_name="idx_custom_000",
            key_position=0,
            collation=CUSTOM,
        )
        self._assert_diagnostic_entry(
            first_schema["files_unsupported_index_collations"][-1],
            index_name="idx_custom_023",
            key_position=0,
            collation=CUSTOM,
        )

    def test_installer_rejects_unsafe_parent_indexes_atomically(self) -> None:
        for label, path in self._unsafe_parent_paths():
            with self.subTest(label=label):
                with closing(sqlite3.connect(path)) as conn:
                    before = self._main_schema(conn)
                    conn.execute("PRAGMA foreign_keys=OFF")
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "status=",
                    ):
                        asset_identity.install_asset_identity_schema(conn)
                    self.assertFalse(conn.in_transaction)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                    self.assertEqual(self._main_schema(conn), before)
                    self.assertEqual(
                        self._owned_identity_object_count(conn),
                        0,
                    )

    def test_controlled_writer_rejects_unsafe_index_before_mutation(
        self,
    ) -> None:
        path = self._ready_schema_then_add_unsafe_index(
            "writer-guard",
            f"""
            CREATE INDEX idx_writer_custom
            ON files(path COLLATE "{CUSTOM}")
            """,
            collations=(CUSTOM,),
        )
        candidate = self._temporary_file("writer-guard.jpg")
        with self.assertRaises(
            asset_identity.AssetIdentityMigrationRequiredError
        ):
            ControlledSQLiteWriter(path).apply_new_files(
                "writer_root",
                [self._registration_row(candidate)],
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

    def test_ingestion_schema_guard_blocks_before_writer_or_mutation(
        self,
    ) -> None:
        root = self.tmp_path / "ingest_root"
        candidate = root / "nested" / "new_only.jpg"
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b"pass-1d-ingestion-guard")
        path = self._ready_schema_then_add_unsafe_index(
            "ingestion-guard",
            f"""
            CREATE INDEX idx_ingestion_custom
            ON files(path COLLATE "{CUSTOM}")
            """,
            collations=(CUSTOM,),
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
                    "ingest_root",
                    str(root),
                    "library",
                    0,
                    1,
                    1,
                    1,
                    1,
                    "2026-07-28T00:00:00Z",
                ),
            )
            conn.commit()

        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(path),
                    "fixture_path": str(path),
                },
                "paths": {
                    "reports_dir": str(self.tmp_path / "reports"),
                },
                "library_roots": [
                    {
                        "root_id": "ingest_root",
                        "name": "ingest_root",
                        "database_root_name": "ingest_root",
                        "path": str(root),
                        "role": "library",
                        "enabled": True,
                        "order": 0,
                    }
                ],
                "providers": [],
            }
        )
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(path),
            config=config,
        )
        schema_guard = service._schema_guard()
        with mock.patch(
            "library_manager.ingestion_registration.ControlledSQLiteWriter",
            side_effect=AssertionError(
                "unsafe parent index reached registration writer"
            ),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=(REGISTRATION_CONFIRMATION_TOKEN),
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["schema_compatible"])
        self.assertTrue(result["asset_identity_migration_required"])
        schema = schema_guard["asset_identity_plan"]["schema"]
        self.assertEqual(
            schema["files_unsupported_index_collation_count"],
            1,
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

    def _unsafe_parent_paths(self) -> tuple[tuple[str, Path], ...]:
        return (
            (
                "inherited",
                self._create_parent(
                    "installer-inherited",
                    path_collation=CUSTOM,
                    registered_collations=(CUSTOM,),
                    index_sql=(
                        """
                        CREATE INDEX idx_installer_inherited
                        ON files(path)
                        """,
                    ),
                ),
            ),
            (
                "explicit",
                self._create_parent(
                    "installer-explicit",
                    registered_collations=(CUSTOM,),
                    index_sql=(
                        f"""
                        CREATE INDEX idx_installer_explicit
                        ON files(path COLLATE "{CUSTOM}")
                        """,
                    ),
                ),
            ),
            (
                "unique",
                self._create_parent(
                    "installer-unique",
                    registered_collations=(CUSTOM,),
                    index_sql=(
                        f"""
                        CREATE UNIQUE INDEX idx_installer_unique
                        ON files(path COLLATE "{CUSTOM}")
                        """,
                    ),
                ),
            ),
            (
                "composite",
                self._create_parent(
                    "installer-composite",
                    registered_collations=(CUSTOM,),
                    index_sql=(
                        f"""
                        CREATE INDEX idx_installer_composite
                        ON files(root_name, path COLLATE "{CUSTOM}")
                        """,
                    ),
                ),
            ),
            (
                "expression",
                self._create_parent(
                    "installer-expression",
                    registered_collations=(CUSTOM,),
                    index_sql=(
                        f"""
                        CREATE INDEX idx_installer_expression
                        ON files((path || filename) COLLATE "{CUSTOM}")
                        """,
                    ),
                ),
            ),
        )

    def _create_parent(
        self,
        label: str,
        *,
        path_collation: str = "BINARY",
        index_sql: tuple[str, ...] = (),
        registered_collations: tuple[str, ...] = (),
        registered_functions: tuple[str, ...] = (),
    ) -> Path:
        path = self._new_path(label)
        with closing(sqlite3.connect(path)) as conn:
            for collation in registered_collations:
                conn.create_collation(collation, self._compare_text)
            for function_name in registered_functions:
                conn.create_function(
                    function_name,
                    1,
                    self._app_fn,
                    deterministic=True,
                )
            conn.execute(
                FILES_DDL_TEMPLATE.format(
                    path_collation=path_collation,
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
            conn.commit()
        return path

    def _install_empty_identity_schema(
        self,
        path: Path,
        *,
        collations: tuple[str, ...] = (),
    ) -> None:
        with closing(sqlite3.connect(path)) as conn:
            for collation in collations:
                conn.create_collation(collation, self._compare_text)
            result = asset_identity.install_asset_identity_schema(conn)
            self.assertEqual(result["schema_status"], "ready")

    def _ready_schema_then_add_unsafe_index(
        self,
        label: str,
        index_sql: str,
        *,
        collations: tuple[str, ...] = (),
        registered_functions: tuple[str, ...] = (),
    ) -> Path:
        path = self._create_parent(label)
        self._install_empty_identity_schema(path)
        with closing(sqlite3.connect(path)) as conn:
            for collation in collations:
                conn.create_collation(collation, self._compare_text)
            for function_name in registered_functions:
                conn.create_function(
                    function_name,
                    1,
                    self._app_fn,
                    deterministic=True,
                )
            conn.execute(index_sql)
            conn.commit()
        return path

    @staticmethod
    def _inspect_fresh(path: Path) -> dict[str, object]:
        with closing(sqlite3.connect(path)) as conn:
            return asset_identity.inspect_asset_identity_schema_connection(
                conn
            )

    def _assert_unsafe_parent(
        self,
        result: dict[str, object],
        *,
        expected_count: int,
    ) -> None:
        self.assertFalse(result["schema_ready"])
        self.assertTrue(result["migration_required"])
        self.assertNotEqual(result["schema_status"], "absent")
        self._assert_collation_diagnostics(
            result,
            count=expected_count,
            truncated=False,
        )
        self.assertTrue(
            any(
                "collation" in str(reason).casefold()
                and "index" in str(reason).casefold()
                for reason in result["incompatible_reasons"]
            ),
            result["incompatible_reasons"],
        )

    def _assert_collation_diagnostics(
        self,
        result: dict[str, object],
        *,
        count: int,
        truncated: bool,
    ) -> None:
        diagnostics = result["files_unsupported_index_collations"]
        self.assertIsInstance(diagnostics, list)
        self.assertEqual(
            result["files_unsupported_index_collation_count"],
            count,
        )
        self.assertEqual(
            result["files_unsupported_index_collations_truncated"],
            truncated,
        )
        self.assertEqual(len(diagnostics), min(count, 24))

    def _assert_write_program_diagnostics(
        self,
        result: dict[str, object],
        *,
        count: int,
        truncated: bool,
        index_name: str,
        dependency_name: str,
    ) -> None:
        diagnostics = result["files_index_write_program_errors"]
        self.assertIsInstance(diagnostics, list)
        self.assertFalse(result["files_index_write_program_ready"])
        self.assertEqual(
            result["files_index_write_program_error_count"],
            count,
        )
        self.assertEqual(
            result["files_index_write_program_errors_truncated"],
            truncated,
        )
        self.assertEqual(len(diagnostics), min(count, 24))
        self.assertTrue(
            any(
                index_name in str(entry)
                and dependency_name.casefold() in str(entry).casefold()
                for entry in diagnostics
            ),
            diagnostics,
        )

    def _assert_diagnostic_entry(
        self,
        entry: object,
        *,
        index_name: str,
        key_position: int,
        collation: str,
    ) -> None:
        self.assertTrue(
            self._diagnostic_entry_matches(
                entry,
                index_name=index_name,
                key_position=key_position,
                collation=collation,
            ),
            entry,
        )

    @staticmethod
    def _diagnostic_entry_matches(
        entry: object,
        *,
        index_name: str,
        key_position: int,
        collation: str,
    ) -> bool:
        text = str(entry)
        return bool(
            index_name in text
            and collation.casefold() in text.casefold()
            and str(key_position) in text
        )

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
            "first_seen": "2026-07-28T00:00:00Z",
            "last_seen": "2026-07-28T00:00:00Z",
            "last_changed": "2026-07-28T00:00:00Z",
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

    def _temporary_file(self, name: str) -> Path:
        path = self.tmp_path / name
        path.write_bytes(f"synthetic-{name}".encode("ascii"))
        return path

    @staticmethod
    def _compare_text(left: str, right: str) -> int:
        return (left > right) - (left < right)

    @staticmethod
    def _app_fn(value: object) -> object:
        return value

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
