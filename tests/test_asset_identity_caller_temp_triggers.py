from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import library_manager.asset_identity as asset_identity
from library_manager.db.controlled_writer import ControlledSQLiteWriter
from library_manager.db.readonly import ReadOnlySQLite


# This parent fixture is intentionally independent of the identity module's
# table constants.  The small form exercises lifecycle helpers; the full form
# independently models the established controlled-registration columns.
MINIMAL_FILES_SQL = """
CREATE TABLE files (
    file_id INTEGER PRIMARY KEY,
    path TEXT NOT NULL
)
"""

FULL_FILES_SQL = """
CREATE TABLE files (
    file_id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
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

RETIREMENT_INSERT_SQL = """
INSERT INTO main.asset_identity_retirements (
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
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class AssetIdentityCallerTempTriggerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._path_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_real_sqlite_reproduces_shadow_identity_and_false_success(
        self,
    ) -> None:
        path, _ = self._create_database(
            "raw-identity-shadow",
            file_ids=(1, 2),
        )
        shadow_asset_id = self._uuid(2)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            # This reproduces an application-integrity breach only: an
            # ordinary connection never receives this capability function.
            conn.create_function(
                asset_identity._ASSET_IDENTITY_INSERT_AUTHORIZATION_FUNCTION,
                5,
                lambda _file_id, _asset_id, _assigned_at, _source, _version: 1,
            )
            conn.execute(
                f"""
                CREATE TEMP TRIGGER raw_identity_shadow
                BEFORE INSERT ON main.asset_identities
                WHEN NEW.file_id = 1
                BEGIN
                    INSERT INTO asset_identities (
                        file_id,
                        asset_id,
                        assigned_at,
                        assignment_source,
                        schema_version
                    ) VALUES (
                        2,
                        '{shadow_asset_id}',
                        '2026-07-30T00:00:00.000Z',
                        'temp.shadow',
                        1
                    );
                    SELECT RAISE(IGNORE);
                END
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                INSERT INTO main.asset_identities (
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
                    "2026-07-30T00:00:00.000Z",
                    "temp.requested",
                    1,
                ),
            )

            self.assertEqual(cursor.rowcount, 0)
            self.assertEqual(
                conn.execute(
                    """
                    SELECT file_id, asset_id
                    FROM main.asset_identities
                    ORDER BY file_id
                    """
                ).fetchall(),
                [(2, shadow_asset_id)],
            )
            conn.rollback()
            self.assertEqual(self._identity_count(conn), 0)

    def test_real_sqlite_reproduces_one_use_retirement_redirection(
        self,
    ) -> None:
        path, asset_ids = self._create_database(
            "raw-retirement-redirect",
            file_ids=(1, 2),
            assigned_file_ids=(1, 2),
        )
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                CREATE TEMP TRIGGER raw_retirement_redirect
                BEFORE INSERT ON main.asset_identity_retirements
                WHEN NEW.retired_file_id = 1
                BEGIN
                    INSERT INTO asset_identity_retirements (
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
                    SELECT
                        identity.file_id,
                        identity.asset_id,
                        identity.assigned_at,
                        identity.assignment_source,
                        identity.schema_version,
                        files.path,
                        '2026-07-30T00:00:00.000Z',
                        'temp.redirect',
                        'file_retirement',
                        'redirect the one-use grant'
                    FROM asset_identities AS identity
                    JOIN files ON files.file_id = identity.file_id
                    WHERE identity.file_id = 2;
                    SELECT RAISE(IGNORE);
                END
                """
            )
            authorization = {"consumed": False}

            def authorize_once() -> int:
                if authorization["consumed"]:
                    return 0
                authorization["consumed"] = True
                return 1

            conn.create_function(
                "_library_manager_asset_retirement_authorized",
                0,
                authorize_once,
            )
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                RETIREMENT_INSERT_SQL,
                self._retirement_parameters(
                    conn,
                    1,
                    asset_ids[1],
                    action="file_retirement",
                ),
            )

            self.assertEqual(cursor.rowcount, 0)
            self.assertTrue(authorization["consumed"])
            self.assertEqual(
                conn.execute(
                    "SELECT file_id FROM main.files ORDER BY file_id"
                ).fetchall(),
                [(1,)],
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT file_id
                    FROM main.asset_identities
                    ORDER BY file_id
                    """
                ).fetchall(),
                [(1,)],
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT retired_file_id
                    FROM main.asset_identity_retirements
                    """
                ).fetchall(),
                [(2,)],
            )
            conn.rollback()
            self.assertEqual(self._identity_count(conn), 2)
            self.assertEqual(self._retirement_count(conn), 0)

    def test_identity_insert_rejects_before_factory_callback_or_rows(
        self,
    ) -> None:
        path, _ = self._create_database(
            "identity-insert-guard",
            file_ids=(1, 2),
        )
        with closing(sqlite3.connect(path)) as conn:
            callback_calls = 0
            factory_calls = 0

            def callback() -> int:
                nonlocal callback_calls
                callback_calls += 1
                return 1

            def factory() -> str:
                nonlocal factory_calls
                factory_calls += 1
                return self._uuid(1)

            conn.create_function("temp_identity_callback", 0, callback)
            conn.execute(
                """
                CREATE TEMP TRIGGER active_identity_insert
                AFTER INSERT ON main.asset_identities
                BEGIN
                    SELECT temp_identity_callback();
                END
                """
            )
            persistent = (
                asset_identity.inspect_asset_identity_schema_connection(conn)
            )
            self.assertTrue(persistent["schema_ready"])

            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TABLE guard_markers(value TEXT)")
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO guard_markers VALUES ('outer')")
            conn.execute("SAVEPOINT caller_scope")
            with self.assertRaisesRegex(
                asset_identity.AssetIdentityCallerLocalTriggerError,
                "identity-owned writes",
            ):
                asset_identity.insert_asset_identity(
                    conn,
                    1,
                    asset_id_factory=factory,
                    assignment_source="temp.guard",
                )

            self.assertEqual(callback_calls, 0)
            self.assertEqual(factory_calls, 0)
            self.assertEqual(self._identity_count(conn), 0)
            self.assertEqual(self._retirement_count(conn), 0)
            self.assertTrue(conn.in_transaction)
            conn.execute("INSERT INTO guard_markers VALUES ('inner')")
            conn.execute("ROLLBACK TO caller_scope")
            conn.execute("RELEASE caller_scope")
            self.assertEqual(
                conn.execute(
                    "SELECT value FROM guard_markers ORDER BY rowid"
                ).fetchall(),
                [("outer",)],
            )
            conn.rollback()

    def test_retirement_and_orphan_repair_reject_direct_and_nested_triggers(
        self,
    ) -> None:
        cases = (
            (
                "retirement-insert",
                """
                CREATE TEMP TRIGGER active_retirement_insert
                BEFORE INSERT ON main.asset_identity_retirements
                BEGIN
                    SELECT lifecycle_callback();
                END
                """,
                "active_retirement_insert",
            ),
            (
                "identity-delete",
                """
                CREATE TEMP TRIGGER active_identity_delete
                AFTER DELETE ON main.asset_identities
                BEGIN
                    SELECT lifecycle_callback();
                END
                """,
                "active_identity_delete",
            ),
        )
        for action in ("file_retirement", "orphan_repair"):
            for label, trigger_sql, trigger_name in cases:
                with self.subTest(action=action, trigger=label):
                    path, asset_ids = self._create_database(
                        f"{action}-{label}",
                        file_ids=(1,),
                        assigned_file_ids=(1,),
                    )
                    if action == "orphan_repair":
                        self._make_orphan(path, 1)
                    with closing(sqlite3.connect(path)) as conn:
                        callback_calls = 0

                        def callback() -> int:
                            nonlocal callback_calls
                            callback_calls += 1
                            return 1

                        conn.create_function(
                            "lifecycle_callback",
                            0,
                            callback,
                        )
                        conn.execute(trigger_sql)
                        conn.execute("PRAGMA foreign_keys=ON")
                        conn.execute(
                            "CREATE TABLE guard_markers(value TEXT)"
                        )
                        conn.commit()
                        before = self._lifecycle_counts(conn)
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "INSERT INTO guard_markers VALUES ('outer')"
                        )
                        conn.execute("SAVEPOINT lifecycle_scope")
                        with self.assertRaisesRegex(
                            asset_identity.AssetIdentityCallerLocalTriggerError,
                            "identity-owned writes",
                        ):
                            asset_identity.retire_asset_identity(
                                conn,
                                1,
                                expected_asset_id=asset_ids[1],
                                retirement_action=action,
                                retirement_source="temp.guard",
                                retirement_reason=(
                                    "caller-local trigger must reject"
                                ),
                            )

                        self.assertEqual(callback_calls, 0)
                        self.assertEqual(
                            self._lifecycle_counts(conn),
                            before,
                        )
                        self.assertTrue(conn.in_transaction)
                        conn.execute(
                            "INSERT INTO guard_markers VALUES ('inner')"
                        )
                        conn.execute("ROLLBACK TO lifecycle_scope")
                        conn.execute("RELEASE lifecycle_scope")
                        self.assertEqual(
                            conn.execute(
                                """
                                SELECT value
                                FROM guard_markers
                                ORDER BY rowid
                                """
                            ).fetchall(),
                            [("outer",)],
                        )

                        conn.execute(
                            f'DROP TRIGGER temp."{trigger_name}"'
                        )
                        with self.assertRaisesRegex(
                            sqlite3.IntegrityError,
                            "controlled helper authorization",
                        ):
                            conn.execute(
                                RETIREMENT_INSERT_SQL,
                                self._retirement_parameters(
                                    conn,
                                    1,
                                    asset_ids[1],
                                    action=action,
                                ),
                            )
                        self.assertEqual(
                            self._lifecycle_counts(conn),
                            before,
                        )
                        conn.rollback()

    def test_recursive_secondary_update_and_delete_paths_reject_prewrite(
        self,
    ) -> None:
        identity_path, _ = self._create_database(
            "secondary-identity-update",
            file_ids=(1, 2),
            assigned_file_ids=(1,),
        )
        with closing(sqlite3.connect(identity_path)) as conn:
            callback_calls = 0

            def callback() -> int:
                nonlocal callback_calls
                callback_calls += 1
                return 1

            conn.create_function("secondary_callback", 0, callback)
            conn.executescript(
                """
                CREATE TEMP TRIGGER secondary_identity_update
                AFTER UPDATE ON main.asset_identities
                BEGIN
                    SELECT secondary_callback();
                END;
                CREATE TEMP TRIGGER root_identity_insert
                AFTER INSERT ON main.asset_identities
                BEGIN
                    UPDATE asset_identities
                    SET assignment_source = assignment_source
                    WHERE file_id = NEW.file_id;
                END;
                """
            )
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(
                asset_identity.AssetIdentityCallerLocalTriggerError
            ):
                asset_identity.insert_asset_identity(
                    conn,
                    2,
                    asset_id_factory=lambda: self._uuid(2),
                    assignment_source="temp.guard",
                )
            self.assertEqual(callback_calls, 0)
            self.assertEqual(self._identity_count(conn), 1)
            conn.rollback()

        retirement_path, asset_ids = self._create_database(
            "secondary-retirement-delete",
            file_ids=(1,),
            assigned_file_ids=(1,),
        )
        with closing(sqlite3.connect(retirement_path)) as conn:
            callback_calls = 0

            def retirement_callback() -> int:
                nonlocal callback_calls
                callback_calls += 1
                return 1

            conn.create_function(
                "secondary_retirement_callback",
                0,
                retirement_callback,
            )
            conn.executescript(
                """
                CREATE TEMP TRIGGER secondary_retirement_delete
                AFTER DELETE ON main.asset_identity_retirements
                BEGIN
                    SELECT secondary_retirement_callback();
                END;
                CREATE TEMP TRIGGER root_retirement_insert
                AFTER INSERT ON main.asset_identity_retirements
                BEGIN
                    DELETE FROM asset_identity_retirements
                    WHERE retirement_id = NEW.retirement_id;
                END;
                """
            )
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(
                asset_identity.AssetIdentityCallerLocalTriggerError
            ):
                asset_identity.retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=asset_ids[1],
                    retirement_action="file_retirement",
                    retirement_source="temp.guard",
                    retirement_reason="secondary delete must reject",
                )
            self.assertEqual(callback_calls, 0)
            self.assertEqual(
                self._lifecycle_counts(conn),
                (1, 1, 0),
            )
            conn.rollback()

    def test_inert_update_only_identity_owned_triggers_remain_harmless(
        self,
    ) -> None:
        path, _ = self._create_database(
            "inert-update-controls",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(path)) as conn:
            callback_calls = 0

            def callback() -> int:
                nonlocal callback_calls
                callback_calls += 1
                return 1

            conn.create_function("inert_callback", 0, callback)
            conn.executescript(
                """
                CREATE TEMP TRIGGER inert_identity_update
                AFTER UPDATE ON main.asset_identities
                BEGIN
                    SELECT inert_callback();
                END;
                CREATE TEMP TRIGGER inert_retirement_update
                AFTER UPDATE ON main.asset_identity_retirements
                BEGIN
                    SELECT inert_callback();
                END;
                CREATE TEMP TRIGGER inert_retirement_delete
                AFTER DELETE ON main.asset_identity_retirements
                BEGIN
                    SELECT inert_callback();
                END;
                """
            )
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            assigned_asset_id = asset_identity.insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source="temp.control",
            )
            conn.commit()
            self.assertEqual(callback_calls, 0)

            conn.execute("BEGIN IMMEDIATE")
            retirement_id = asset_identity.retire_asset_identity(
                conn,
                1,
                expected_asset_id=assigned_asset_id,
                retirement_action="file_retirement",
                retirement_source="temp.control",
                retirement_reason="inert trigger compatibility control",
            )
            conn.commit()

            self.assertGreater(retirement_id, 0)
            self.assertEqual(callback_calls, 0)
            self.assertEqual(
                self._lifecycle_counts(conn),
                (0, 0, 1),
            )

    def test_unrelated_temp_and_attached_trigger_decoys_are_ignored(
        self,
    ) -> None:
        path, _ = self._create_database(
            "temp-attached-decoys",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(path)) as conn:
            callback_calls = 0

            def callback() -> int:
                nonlocal callback_calls
                callback_calls += 1
                return 1

            conn.create_function("decoy_callback", 0, callback)
            conn.execute("CREATE TABLE unrelated(value INTEGER)")
            conn.execute(
                """
                CREATE TEMP TRIGGER unrelated_identity_named_decoy
                AFTER INSERT ON main.unrelated
                BEGIN
                    SELECT decoy_callback();
                END
                """
            )
            conn.execute("ATTACH DATABASE ':memory:' AS auxiliary")
            conn.executescript(
                """
                CREATE TABLE auxiliary.asset_identities(value INTEGER);
                CREATE TABLE auxiliary.asset_identity_retirements(
                    value INTEGER
                );
                CREATE TEMP TABLE asset_identities(value INTEGER);
                CREATE TEMP TABLE asset_identity_retirements(value INTEGER);
                CREATE TEMP TRIGGER temp_table_identity_decoy
                AFTER INSERT ON temp.asset_identities
                BEGIN
                    SELECT decoy_callback();
                END;
                CREATE TEMP TRIGGER temp_table_retirement_decoy
                AFTER INSERT ON temp.asset_identity_retirements
                BEGIN
                    SELECT decoy_callback();
                END;
                CREATE TEMP TRIGGER
                    trg_asset_identities_immutable_insert
                AFTER INSERT ON auxiliary.asset_identities
                BEGIN
                    SELECT decoy_callback();
                END;
                CREATE TEMP TRIGGER
                    trg_asset_identities_immutable_delete
                AFTER DELETE ON auxiliary.asset_identities
                BEGIN
                    SELECT decoy_callback();
                END;
                CREATE TRIGGER auxiliary.persistent_identity_decoy
                AFTER INSERT ON asset_identities
                BEGIN
                    SELECT 1;
                END;
                CREATE TRIGGER auxiliary.persistent_retirement_decoy
                AFTER INSERT ON asset_identity_retirements
                BEGIN
                    SELECT 1;
                END;
                """
            )
            conn.commit()

            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            assigned_asset_id = asset_identity.insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source="temp.control",
            )
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            asset_identity.retire_asset_identity(
                conn,
                1,
                expected_asset_id=assigned_asset_id,
                retirement_action="file_retirement",
                retirement_source="temp.control",
                retirement_reason="attached decoy compatibility control",
            )
            conn.commit()

            self.assertEqual(callback_calls, 0)
            self.assertEqual(
                self._lifecycle_counts(conn),
                (0, 0, 1),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM temp.asset_identities"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM temp.asset_identity_retirements
                    """
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM auxiliary.asset_identities"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM auxiliary.asset_identity_retirements
                    """
                ).fetchone()[0],
                0,
            )

    def test_idempotent_installer_rejects_active_identity_temp_programs(
        self,
    ) -> None:
        trigger_cases = (
            (
                "identity-insert",
                """
                CREATE TEMP TRIGGER installer_identity_insert
                BEFORE INSERT ON main.asset_identities
                BEGIN
                    SELECT RAISE(IGNORE);
                END
                """,
            ),
            (
                "retirement-insert",
                """
                CREATE TEMP TRIGGER installer_retirement_insert
                AFTER INSERT ON main.asset_identity_retirements
                BEGIN
                    SELECT RAISE(IGNORE);
                END
                """,
            ),
            (
                "nested-identity-delete",
                """
                CREATE TEMP TRIGGER installer_identity_delete
                AFTER DELETE ON main.asset_identities
                BEGIN
                    SELECT 1;
                END
                """,
            ),
        )
        for label, trigger_sql in trigger_cases:
            with self.subTest(trigger=label):
                path, _ = self._create_database(
                    f"installer-{label}",
                    file_ids=(1,),
                )
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute(trigger_sql)
                    persistent = (
                        asset_identity
                        .inspect_asset_identity_schema_connection(conn)
                    )
                    self.assertTrue(persistent["schema_ready"])
                    before_schema = self._main_schema(conn)
                    before_counts = self._lifecycle_counts(conn)

                    with self.assertRaisesRegex(
                        RuntimeError,
                        "TEMP namespace",
                    ):
                        asset_identity.install_asset_identity_schema(conn)

                    self.assertFalse(conn.in_transaction)
                    self.assertEqual(self._main_schema(conn), before_schema)
                    self.assertEqual(
                        self._lifecycle_counts(conn),
                        before_counts,
                    )
                    self.assertEqual(
                        conn.execute(
                            """
                            SELECT COUNT(*)
                            FROM temp.sqlite_schema
                            WHERE type = 'trigger'
                            """
                        ).fetchone()[0],
                        1,
                    )

    def test_fresh_connection_planner_is_isolated_from_caller_temp_state(
        self,
    ) -> None:
        path, asset_ids = self._create_database(
            "fresh-connection-isolation",
            file_ids=(1,),
            assigned_file_ids=(1,),
        )
        with closing(sqlite3.connect(path)) as caller:
            caller.execute(
                """
                CREATE TEMP TRIGGER caller_only_retirement
                AFTER INSERT ON main.asset_identity_retirements
                BEGIN
                    SELECT RAISE(IGNORE);
                END
                """
            )
            self.assertTrue(
                asset_identity.inspect_asset_identity_schema_connection(
                    caller
                )["schema_ready"]
            )
            plan = asset_identity.plan_asset_identity_backfill(
                ReadOnlySQLite(path)
            )
            self.assertTrue(plan["write_ready"])

            caller.execute("PRAGMA foreign_keys=ON")
            caller.execute("BEGIN IMMEDIATE")
            with self.assertRaises(
                asset_identity.AssetIdentityCallerLocalTriggerError
            ):
                asset_identity.retire_asset_identity(
                    caller,
                    1,
                    expected_asset_id=asset_ids[1],
                    retirement_action="file_retirement",
                    retirement_source="temp.guard",
                    retirement_reason="caller-only trigger must reject",
                )
            caller.rollback()

        with closing(sqlite3.connect(path)) as fresh:
            fresh.execute("PRAGMA foreign_keys=ON")
            fresh.execute("BEGIN IMMEDIATE")
            asset_identity.retire_asset_identity(
                fresh,
                1,
                expected_asset_id=asset_ids[1],
                retirement_action="file_retirement",
                retirement_source="temp.control",
                retirement_reason="fresh connection compatibility control",
            )
            fresh.commit()
            self.assertEqual(
                self._lifecycle_counts(fresh),
                (0, 0, 1),
            )

    def test_controlled_writer_rejects_before_numeric_or_uuid_allocation(
        self,
    ) -> None:
        path, _ = self._create_database(
            "controlled-writer-guard",
            file_ids=(),
            full_parent=True,
        )
        candidate = self.tmp_path / "controlled-writer.jpg"
        candidate.write_bytes(b"controlled-writer-temp-trigger")
        next_id_calls = 0
        uuid_calls = 0
        callback_calls = 0

        def asset_id_factory() -> str:
            nonlocal uuid_calls
            uuid_calls += 1
            return self._uuid(1)

        class TriggeredWriter(ControlledSQLiteWriter):
            def _connect(inner_self) -> sqlite3.Connection:
                nonlocal callback_calls
                conn = super()._connect()

                def callback() -> int:
                    nonlocal callback_calls
                    callback_calls += 1
                    return 1

                conn.create_function("writer_temp_callback", 0, callback)
                conn.execute(
                    """
                    CREATE TEMP TRIGGER writer_identity_insert
                    AFTER INSERT ON main.asset_identities
                    BEGIN
                        SELECT writer_temp_callback();
                    END
                    """
                )
                return conn

            def _next_file_id(
                inner_self,
                conn: sqlite3.Connection,
                *,
                requested_count: int,
            ) -> int:
                nonlocal next_id_calls
                next_id_calls += 1
                return super()._next_file_id(
                    conn,
                    requested_count=requested_count,
                )

        writer = TriggeredWriter(
            path,
            asset_id_factory=asset_id_factory,
        )
        with self.assertRaises(
            asset_identity.AssetIdentityCallerLocalTriggerError
        ):
            writer.apply_new_files(
                "writer_root",
                [self._registration_row(candidate)],
            )

        self.assertEqual(next_id_calls, 0)
        self.assertEqual(uuid_calls, 0)
        self.assertEqual(callback_calls, 0)
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                self._lifecycle_counts(conn),
                (0, 0, 0),
            )

    def _create_database(
        self,
        label: str,
        *,
        file_ids: tuple[int, ...],
        assigned_file_ids: tuple[int, ...] = (),
        full_parent: bool = False,
    ) -> tuple[Path, dict[int, str]]:
        self._path_counter += 1
        path = self.tmp_path / f"{self._path_counter:03d}-{label}.sqlite"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(FULL_FILES_SQL if full_parent else MINIMAL_FILES_SQL)
            conn.execute(
                """
                CREATE UNIQUE INDEX uq_fixture_files_path_binary
                ON files(path COLLATE BINARY)
                """
            )
            for file_id in file_ids:
                if full_parent:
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
                            file_id,
                            f"fixture/root/{file_id}.jpg",
                            "fixture_root",
                            f"{file_id}.jpg",
                            f"{file_id}.jpg",
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO files(file_id, path) VALUES (?, ?)",
                        (file_id, f"fixture/root/{file_id}.jpg"),
                    )
            conn.commit()
            installed = asset_identity.install_asset_identity_schema(conn)
            self.assertTrue(installed["schema_ready"])
            asset_ids: dict[int, str] = {}
            if assigned_file_ids:
                conn.execute("BEGIN IMMEDIATE")
                for file_id in assigned_file_ids:
                    asset_id = asset_identity.insert_asset_identity(
                        conn,
                        file_id,
                        asset_id_factory=(
                            lambda file_id=file_id: self._uuid(file_id)
                        ),
                        assignment_source="temp.fixture",
                    )
                    asset_ids[file_id] = asset_id
                conn.commit()
        return path, asset_ids

    def _make_orphan(self, path: Path, file_id: int) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                f"""
                DROP TRIGGER
                {asset_identity.FILES_ASSET_IDENTITY_DELETE_TRIGGER}
                """
            )
            conn.execute(
                "DELETE FROM files WHERE file_id = ?",
                (file_id,),
            )
            conn.execute(
                asset_identity.FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL
            )
            conn.commit()

    def _retirement_parameters(
        self,
        conn: sqlite3.Connection,
        file_id: int,
        asset_id: str,
        *,
        action: str,
    ) -> tuple[object, ...]:
        active = conn.execute(
            """
            SELECT assigned_at, assignment_source, schema_version
            FROM main.asset_identities
            WHERE file_id = ?
            """,
            (file_id,),
        ).fetchone()
        self.assertIsNotNone(active)
        path_row = conn.execute(
            "SELECT path FROM main.files WHERE file_id = ?",
            (file_id,),
        ).fetchone()
        return (
            file_id,
            asset_id,
            str(active[0]),
            str(active[1]),
            int(active[2]),
            None if path_row is None else str(path_row[0]),
            "2026-07-30T00:00:00.000Z",
            "temp.fixture",
            action,
            "independent TEMP-trigger fixture",
        )

    @staticmethod
    def _identity_count(conn: sqlite3.Connection) -> int:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM main.asset_identities"
            ).fetchone()[0]
        )

    @staticmethod
    def _retirement_count(conn: sqlite3.Connection) -> int:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM main.asset_identity_retirements"
            ).fetchone()[0]
        )

    def _lifecycle_counts(
        self,
        conn: sqlite3.Connection,
    ) -> tuple[int, int, int]:
        return (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM main.files"
                ).fetchone()[0]
            ),
            self._identity_count(conn),
            self._retirement_count(conn),
        )

    @staticmethod
    def _main_schema(
        conn: sqlite3.Connection,
    ) -> list[tuple[object, ...]]:
        return [
            tuple(row)
            for row in conn.execute(
                """
                SELECT type, name, tbl_name, sql
                FROM main.sqlite_schema
                ORDER BY type, name
                """
            ).fetchall()
        ]

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value:012x}"

    @staticmethod
    def _registration_row(path: Path) -> dict[str, object]:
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
            "first_seen": "2026-07-30T00:00:00Z",
            "last_seen": "2026-07-30T00:00:00Z",
            "last_changed": "2026-07-30T00:00:00Z",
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


if __name__ == "__main__":
    unittest.main()
