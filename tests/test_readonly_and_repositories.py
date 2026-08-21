from __future__ import annotations

from contextlib import closing
import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import library_manager.db.readonly as readonly_module
from library_manager.config import load_config
from library_manager.db.readonly import (
    QueryTimeoutError,
    ReadOnlyAuthorizationError,
    ReadOnlySQLite,
    ReadOnlyViolation,
    _DeadlineConnection,
)
from library_manager.db.repositories import LibraryRepository, display_path
from library_manager.db.schema_catalog import schema_summary


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


def _file_evidence(path: Path) -> dict[str, object]:
    if not path.exists():
        return {"exists": False}
    details = path.stat()
    return {
        "exists": True,
        "size": details.st_size,
        "mtime_ns": details.st_mtime_ns,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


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


class ReadOnlySQLiteAuthorizerTests(unittest.TestCase):
    wal_shm_observation: dict[str, object] | None = None

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.db_path = Path(self.temporary_directory.name) / "authorizer.sqlite"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE groups (
                    group_id INTEGER PRIMARY KEY,
                    label TEXT NOT NULL
                );
                CREATE TABLE items (
                    item_id INTEGER PRIMARY KEY,
                    group_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    FOREIGN KEY (group_id) REFERENCES groups(group_id)
                );
                CREATE TABLE trigger_log (item_id INTEGER NOT NULL);
                CREATE TRIGGER trg_items_update
                AFTER UPDATE ON items
                BEGIN
                    INSERT INTO trigger_log(item_id) VALUES (NEW.item_id);
                END;
                CREATE VIEW item_labels AS
                SELECT item_id, label FROM items;
                CREATE INDEX idx_items_group_id ON items(group_id);
                INSERT INTO groups(group_id, label) VALUES (1, 'alpha'), (2, 'beta');
                INSERT INTO items(item_id, group_id, label, amount)
                VALUES (10, 1, 'One', 3), (20, 1, 'Two', 4), (30, 2, 'Three', 5);
                """
            )
            conn.commit()
        self.db = ReadOnlySQLite(self.db_path)

    def test_select_parameters_joins_aggregates_ctes_and_functions(self) -> None:
        rows = self.db.fetch_all(
            """
            WITH selected AS (
                SELECT item.group_id,
                       lower(trim(item.label)) AS normalized_label,
                       length(item.label) AS label_length,
                       item.amount
                FROM items AS item
                WHERE item.label LIKE ?
            )
            SELECT group_row.label AS group_label,
                   count(*) AS item_count,
                   sum(selected.amount) AS total_amount,
                   min(selected.label_length) AS minimum_length,
                   max(instr(selected.normalized_label, ?)) AS match_position,
                   coalesce(substr(replace(group_row.label, 'x', 'x'), 1, 5), '') AS sample
            FROM selected
            JOIN groups AS group_row USING (group_id)
            GROUP BY group_row.label
            """,
            ("%o%", "o"),
        )
        self.assertEqual(
            rows,
            [
                {
                    "group_label": "alpha",
                    "item_count": 2,
                    "total_amount": 7,
                    "minimum_length": 3,
                    "match_position": 3,
                    "sample": "alpha",
                }
            ],
        )

        recursive = self.db.fetch_one(
            """
            WITH RECURSIVE sequence(value) AS (
                VALUES (1)
                UNION ALL
                SELECT value + 1 FROM sequence WHERE value < ?
            )
            SELECT sum(value) AS total FROM sequence
            """,
            (4,),
        )
        self.assertEqual(recursive, {"total": 10})

    def test_schema_and_readiness_pragmas_are_allowed_read_only(self) -> None:
        self.assertTrue(self.db.fetch_all("PRAGMA table_info(items)"))
        self.assertTrue(self.db.fetch_all("PRAGMA table_xinfo(items)"))
        self.assertTrue(self.db.fetch_all("PRAGMA index_list(items)"))
        self.assertTrue(self.db.fetch_all("PRAGMA index_info(idx_items_group_id)"))
        self.assertTrue(self.db.fetch_all("PRAGMA index_xinfo(idx_items_group_id)"))
        self.assertTrue(self.db.fetch_all("PRAGMA foreign_key_list(items)"))
        self.assertTrue(self.db.fetch_all("PRAGMA database_list"))
        self.assertTrue(self.db.fetch_all("PRAGMA page_count"))
        self.assertTrue(self.db.fetch_all("PRAGMA page_size"))
        self.assertTrue(self.db.fetch_all("PRAGMA journal_mode"))
        self.assertEqual(self.db.fetch_all("PRAGMA user_version"), [{"user_version": 0}])
        self.assertEqual(self.db.fetch_all("PRAGMA application_id"), [{"application_id": 0}])
        self.assertTrue(self.db.fetch_all("PRAGMA schema_version"))
        self.assertEqual(self.db.fetch_all("PRAGMA query_only"), [{"query_only": 1}])
        self.assertEqual(self.db.fetch_all("PRAGMA integrity_check"), [{"integrity_check": "ok"}])
        self.assertEqual(self.db.fetch_all("PRAGMA foreign_key_check"), [])

    def test_authorizer_is_observed_and_cannot_be_replaced(self) -> None:
        with closing(self.db.connect()) as conn:
            calls_after_initialization = conn.authorizer_call_count
            self.assertGreater(calls_after_initialization, 0)
            self.assertIn(sqlite3.SQLITE_PRAGMA, conn.authorizer_action_codes)
            self.assertEqual(conn.execute("SELECT label FROM items WHERE item_id = ?", (10,)).fetchone()[0], "One")
            self.assertGreater(conn.authorizer_call_count, calls_after_initialization)
            self.assertIn(sqlite3.SQLITE_SELECT, conn.authorizer_action_codes)
            self.assertIn(sqlite3.SQLITE_READ, conn.authorizer_action_codes)
            with self.assertRaises(ReadOnlyViolation):
                conn.set_authorizer(None)
            supplemental_calls: list[int] = []
            conn.set_authorizer(
                lambda action, *_: supplemental_calls.append(action)
                or sqlite3.SQLITE_OK
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM items").fetchone()[0], 3)
            self.assertTrue(supplemental_calls)
            with self.assertRaises(ReadOnlyViolation):
                conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("DELETE FROM items")
            self.assertIn(sqlite3.SQLITE_DELETE, conn.authorizer_denial_codes)

        with closing(self.db.connect()) as conn:
            conn.set_authorizer(lambda *_: sqlite3.SQLITE_IGNORE)
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("SELECT label FROM items")
            self.assertIn(sqlite3.SQLITE_SELECT, conn.authorizer_denial_codes)

    def test_facades_block_raw_base_apis_and_hide_dangerous_surface(self) -> None:
        with closing(self.db.connect()) as conn:
            self.assertNotIsInstance(conn, sqlite3.Connection)
            callbacks: list[str] = []

            class Aggregate:
                def __init__(self) -> None:
                    callbacks.append("aggregate_init")

                def step(self, value: object) -> None:
                    callbacks.append(f"aggregate_step:{value}")

                def finalize(self) -> int:
                    callbacks.append("aggregate_finalize")
                    return 0

            class Window(Aggregate):
                def value(self) -> int:
                    callbacks.append("window_value")
                    return 0

                def inverse(self, value: object) -> None:
                    callbacks.append(f"window_inverse:{value}")

            base_attempts = (
                ("execute", ("SELECT 1",)),
                ("cursor", ()),
                ("commit", ()),
                ("rollback", ()),
                ("set_authorizer", (None,)),
                ("create_function", ("lower", 1, lambda value: callbacks.append(str(value)))),
                ("create_aggregate", ("unsafe_total", 1, Aggregate)),
                ("create_window_function", ("unsafe_window", 1, Window)),
                ("create_collation", ("unsafe_collation", lambda left, right: callbacks.append(f"{left}:{right}"))),
                ("enable_load_extension", (True,)),
                ("load_extension", ("not-used",)),
            )
            attempted: set[str] = set()
            for name, arguments in base_attempts:
                method = getattr(sqlite3.Connection, name, None)
                if method is None:
                    continue
                attempted.add(name)
                with self.subTest(base_method=name):
                    with self.assertRaises(TypeError):
                        method(conn, *arguments)

            self.assertIn("set_authorizer", attempted)
            self.assertEqual(callbacks, [])
            self.assertEqual(conn.execute("SELECT lower('ABC')").fetchone()[0], "abc")
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("SELECT random()")
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)

            dangerous_names = {
                "backup",
                "blobopen",
                "commit",
                "create_aggregate",
                "create_collation",
                "create_function",
                "create_window_function",
                "deserialize",
                "enable_load_extension",
                "executescript",
                "iterdump",
                "load_extension",
                "serialize",
            }
            for name in dangerous_names:
                with self.subTest(public_attribute=name):
                    with self.assertRaises(AttributeError):
                        getattr(conn, name)

            cursor = conn.cursor()
            self.assertNotIsInstance(cursor, sqlite3.Cursor)
            with self.assertRaises(AttributeError):
                getattr(cursor, "connection")
            cursor_base_attempts = (
                ("execute", ("SELECT 1",)),
                ("executemany", ("SELECT 1", ())),
                ("executescript", ("SELECT 1",)),
                ("fetchone", ()),
                ("fetchmany", ()),
                ("fetchall", ()),
                ("close", ()),
            )
            for name, arguments in cursor_base_attempts:
                method = getattr(sqlite3.Cursor, name, None)
                if method is None:
                    continue
                with self.subTest(cursor_base_method=name):
                    with self.assertRaises(TypeError):
                        method(cursor, *arguments)
            cursor.close()

    def test_strict_supplemental_authorizer_result_typing(self) -> None:
        class EqualToZero:
            def __eq__(self, other: object) -> bool:
                return other == 0

        rejected_results = (
            None,
            False,
            True,
            0.0,
            "0",
            b"0",
            EqualToZero(),
            sqlite3.SQLITE_IGNORE,
            sqlite3.SQLITE_DENY,
            -1,
            99,
        )
        for result in rejected_results:
            with self.subTest(result=repr(result)), closing(self.db.connect()) as conn:
                conn.set_authorizer(lambda *_args, result=result: result)
                with self.assertRaises(ReadOnlyAuthorizationError):
                    conn.execute("SELECT label FROM items")

        with closing(self.db.connect()) as conn:
            conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            self.assertEqual(conn.execute("SELECT count(*) FROM items").fetchone()[0], 3)

        with closing(self.db.connect()) as conn:
            conn.set_authorizer(lambda *_: (_ for _ in ()).throw(RuntimeError("callback")))
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("SELECT label FROM items")

        supplemental_calls: list[int] = []
        with closing(self.db.connect()) as conn:
            conn.set_authorizer(
                lambda action, *_: supplemental_calls.append(action)
                or sqlite3.SQLITE_OK
            )
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("DELETE FROM items")
        self.assertEqual(supplemental_calls, [])

    def test_initialization_is_one_use_traced_and_fully_installed(self) -> None:
        with closing(self.db.connect()) as conn:
            self.assertTrue(conn.protection_ready)
            self.assertFalse(conn.initialization_capability_available)
            self.assertEqual(
                conn.initialization_sql_trace,
                (("PRAGMA query_only=ON", True),),
            )
            self.assertIn(
                sqlite3.SQLITE_PRAGMA,
                conn.initialization_authorizer_action_codes,
            )
            denial_count = conn.authorizer_denial_count
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("PRAGMA query_only=ON")
            self.assertGreater(conn.authorizer_denial_count, denial_count)
            with self.assertRaises(ReadOnlyAuthorizationError):
                conn.execute("PRAGMA query_only=OFF")
            self.assertFalse(conn.initialization_capability_available)
            with self.assertRaises(AttributeError):
                conn.initialization_capability_available = True
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_initialization_failure_closes_private_raw_connection(self) -> None:
        real_connect = sqlite3.connect
        captured: list[sqlite3.Connection] = []

        def capture(*args: object, **kwargs: object) -> sqlite3.Connection:
            connection = real_connect(*args, **kwargs)
            captured.append(connection)
            return connection

        with (
            mock.patch(
                "library_manager.db.readonly.sqlite3.connect",
                side_effect=capture,
            ),
            mock.patch.object(
                _DeadlineConnection,
                "execute_initialization",
                side_effect=RuntimeError("initialization failed"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "initialization failed"):
                self.db.connect()
        self.assertEqual(len(captured), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            sqlite3.Connection.execute(captured[0], "SELECT 1")

    def test_context_entry_timeout_closes_private_raw_connection(self) -> None:
        class ControlledMonotonic:
            def __init__(self) -> None:
                self.value = 1_000.0

            def __call__(self) -> float:
                return self.value

            def advance(self, seconds: float) -> None:
                self.value += seconds

        clock = ControlledMonotonic()
        database_before = _file_evidence(self.db_path)
        db = ReadOnlySQLite(self.db_path, query_timeout_ms=1_000)
        real_connect = sqlite3.connect
        captured: list[sqlite3.Connection] = []
        query_callbacks: list[str] = []

        def capture(*args: object, **kwargs: object) -> sqlite3.Connection:
            connection = real_connect(*args, **kwargs)
            captured.append(connection)
            return connection

        with (
            mock.patch(
                "library_manager.db.readonly.sqlite3.connect",
                side_effect=capture,
            ),
            mock.patch("library_manager.db.readonly.time.monotonic", clock),
        ):
            facade = db.connect()
            facade.set_trace_callback(query_callbacks.append)
            original_check_deadline = (
                readonly_module._ReadOnlyConnectionFacade._check_deadline
            )

            def expire_during_context_entry(
                connection: readonly_module._ReadOnlyConnectionFacade,
            ) -> None:
                clock.advance(2.0)
                original_check_deadline(connection)

            with (
                mock.patch.object(
                    readonly_module._ReadOnlyConnectionFacade,
                    "_check_deadline",
                    new=expire_during_context_entry,
                ),
                mock.patch.object(
                    readonly_module._ReadOnlyConnectionFacade,
                    "__exit__",
                    autospec=True,
                ) as exit_method,
            ):
                with self.assertRaises(QueryTimeoutError):
                    facade.__enter__()
                exit_method.assert_not_called()

            self.assertEqual(len(captured), 1)
            self.assertEqual(query_callbacks, [])
            with self.assertRaises(TypeError):
                sqlite3.Connection.execute(facade, "SELECT 1")

            clock.advance(-2.0)
            with self.assertRaises(sqlite3.ProgrammingError):
                facade.execute("SELECT 1")
            with self.assertRaises(sqlite3.ProgrammingError):
                sqlite3.Connection.execute(captured[0], "SELECT 1")

            facade.close()

        self.assertEqual(_file_evidence(self.db_path), database_before)
        self.assertEqual(
            self.db.fetch_one("SELECT count(*) AS count FROM items"),
            {"count": 3},
        )

    def test_pragma_syntax_policy_on_connection_and_cursor_facades(self) -> None:
        allowed = (
            " PRAGMA table_info(items) ",
            "/*lead*/ PrAgMa /*middle*/ main.table_xinfo(\"items\") ; -- tail",
            "PRAGMA database_list",
            "PRAGMA integrity_check",
            "PRAGMA foreign_key_check",
        )
        denied = (
            "PRAGMA query_only=ON",
            "PRAGMA query_only=OFF",
            "PRAGMA table_info=items",
            "PRAGMA integrity_check=1",
            "PRAGMA foreign_key_check=items",
            "PRAGMA table_info(1)",
            "PRAGMA integrity_check(1)",
            "PRAGMA temp.table_info(items)",
            "/*lead*/ pRaGmA /*middle*/ query_only /*equals*/ = /*value*/ ON",
        )
        malformed = (
            "PRAGMA table_info(items, groups)",
            "PRAGMA table_info(items) trailing",
            "PRAGMA table_info(items); SELECT 1",
            "PRAGMA table_info(items); PRAGMA query_only",
            "PRAGMA /* unterminated",
        )
        for use_cursor in (False, True):
            with self.subTest(entry="cursor" if use_cursor else "connection"), closing(self.db.connect()) as conn:
                executor = conn.cursor() if use_cursor else conn
                for sql in allowed:
                    with self.subTest(sql=sql):
                        self.assertIsNotNone(executor.execute(sql).fetchall())
                for sql in denied:
                    with self.subTest(sql=sql):
                        denial_count = conn.authorizer_denial_count
                        with self.assertRaises(ReadOnlyAuthorizationError):
                            executor.execute(sql)
                        self.assertGreater(conn.authorizer_denial_count, denial_count)
                        self.assertIn(sqlite3.SQLITE_PRAGMA, conn.authorizer_denial_codes)
                for sql in malformed:
                    with self.subTest(sql=sql):
                        with self.assertRaises(ReadOnlyViolation):
                            executor.execute(sql)
                if use_cursor:
                    executor.close()

    def test_connection_and_cursor_compatibility_inventory(self) -> None:
        with self.db.connect() as conn:
            self.assertIs(conn.__enter__(), conn)
            self.assertFalse(conn.in_transaction)
            self.assertIs(conn.row_factory, sqlite3.Row)
            with self.assertRaises(AttributeError):
                conn.row_factory = None
            traced: list[str] = []
            conn.set_trace_callback(traced.append)
            conn.execute("BEGIN")
            self.assertTrue(conn.in_transaction)
            cursor = conn.cursor()
            self.assertIs(cursor.execute("SELECT item_id, label FROM items WHERE group_id=? ORDER BY item_id", (1,)), cursor)
            self.assertEqual(cursor.description[0][0], "item_id")
            self.assertEqual(cursor.rowcount, -1)
            cursor.arraysize = 1
            self.assertEqual(cursor.arraysize, 1)
            self.assertEqual(tuple(cursor.fetchone()), (10, "One"))
            self.assertEqual([tuple(row) for row in cursor.fetchmany()], [(20, "Two")])
            self.assertEqual(cursor.fetchall(), [])
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT item_id FROM items ORDER BY item_id")],
                [(10,), (20,), (30,)],
            )
            conn.rollback()
            self.assertFalse(conn.in_transaction)
            conn.set_trace_callback(None)
            self.assertTrue(any("SELECT item_id" in sql for sql in traced))

        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

        with closing(self.db.connect()) as second:
            cursor = second.cursor()
            with cursor as entered:
                self.assertIs(entered, cursor)
                self.assertEqual(cursor.execute("SELECT 1").fetchone()[0], 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                cursor.fetchone()

    def test_mutations_and_ddl_are_denied_by_engine_authorizer(self) -> None:
        attempts = (
            ("INSERT INTO items(item_id, group_id, label, amount) VALUES (40, 1, 'Four', 6)", {sqlite3.SQLITE_INSERT}),
            ("UPDATE items SET amount = amount + 1 WHERE item_id = 10", {sqlite3.SQLITE_UPDATE}),
            ("DELETE FROM items WHERE item_id = 10", {sqlite3.SQLITE_DELETE}),
            ("REPLACE INTO items(item_id, group_id, label, amount) VALUES (10, 1, 'One', 3)", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE}),
            ("CREATE TABLE forbidden_table(id INTEGER)", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_CREATE_TABLE}),
            ("CREATE INDEX forbidden_index ON items(label)", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_CREATE_INDEX}),
            ("CREATE VIEW forbidden_view AS SELECT * FROM items", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_CREATE_VIEW}),
            ("CREATE TRIGGER forbidden_trigger AFTER INSERT ON items BEGIN SELECT 1; END", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_CREATE_TRIGGER}),
            ("DROP TABLE items", {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DROP_TABLE}),
            ("DROP INDEX idx_items_group_id", {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DROP_INDEX}),
            ("DROP VIEW item_labels", {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DROP_VIEW}),
            ("DROP TRIGGER trg_items_update", {sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DROP_TRIGGER}),
            ("ALTER TABLE items ADD COLUMN forbidden INTEGER", {sqlite3.SQLITE_ALTER_TABLE}),
            ("CREATE TEMP TABLE forbidden_temp(id INTEGER)", {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_CREATE_TEMP_TABLE}),
            ("ANALYZE", {sqlite3.SQLITE_ANALYZE, sqlite3.SQLITE_INSERT}),
            ("REINDEX", {sqlite3.SQLITE_REINDEX}),
            ("VACUUM", {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_INSERT}),
            ("ATTACH DATABASE ':memory:' AS forbidden", {sqlite3.SQLITE_ATTACH}),
            ("DETACH DATABASE main", {sqlite3.SQLITE_DETACH}),
            ("WITH source AS (SELECT 40, 1, 'Four', 6) INSERT INTO items SELECT * FROM source", {sqlite3.SQLITE_INSERT}),
        )
        with closing(self.db.connect()) as conn:
            for sql, expected_actions in attempts:
                with self.subTest(sql=sql):
                    denial_count = conn.authorizer_denial_count
                    with self.assertRaises(ReadOnlyAuthorizationError):
                        conn.execute(sql)
                    self.assertGreater(conn.authorizer_denial_count, denial_count)
                    self.assertTrue(expected_actions.intersection(conn.authorizer_denial_codes))
        self.assertEqual(self.db.fetch_one("SELECT count(*) AS count FROM items"), {"count": 3})
        self.assertEqual(self.db.fetch_one("SELECT count(*) AS count FROM trigger_log"), {"count": 0})

    def test_unsafe_pragmas_are_denied_by_engine_authorizer(self) -> None:
        statements = (
            "PRAGMA query_only=OFF",
            "PRAGMA writable_schema=ON",
            "PRAGMA journal_mode=WAL",
            "PRAGMA wal_checkpoint",
            "PRAGMA user_version=2",
            "PRAGMA application_id=2",
            "PRAGMA schema_version=2",
            "PRAGMA optimize",
            "PRAGMA foreign_keys=OFF",
            "PRAGMA busy_timeout=1000",
        )
        with closing(self.db.connect()) as conn:
            for sql in statements:
                with self.subTest(sql=sql):
                    denial_count = conn.authorizer_denial_count
                    with self.assertRaises(ReadOnlyAuthorizationError):
                        conn.execute(sql)
                    self.assertGreater(conn.authorizer_denial_count, denial_count)
                    self.assertIn(sqlite3.SQLITE_PRAGMA, conn.authorizer_denial_codes)
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)

    def test_unsafe_and_unknown_functions_are_denied_by_engine_authorizer(self) -> None:
        with closing(self.db.connect()) as conn:
            for sql in (
                "SELECT load_extension('not-used')",
                "SELECT random()",
            ):
                with self.subTest(sql=sql):
                    denial_count = conn.authorizer_denial_count
                    with self.assertRaises(ReadOnlyAuthorizationError):
                        conn.execute(sql)
                    self.assertGreater(conn.authorizer_denial_count, denial_count)
                    self.assertIn(sqlite3.SQLITE_FUNCTION, conn.authorizer_denial_codes)

    def test_unrelated_sql_errors_are_not_mislabeled_as_authorization(self) -> None:
        with closing(self.db.connect()) as conn:
            denial_count = conn.authorizer_denial_count
            with self.assertRaises(sqlite3.OperationalError) as caught:
                conn.execute("SELECT missing_column FROM items")
            self.assertNotIsInstance(caught.exception, ReadOnlyAuthorizationError)
            self.assertEqual(conn.authorizer_denial_count, denial_count)

        corrupt_path = Path(self.temporary_directory.name) / "corrupt.sqlite"
        corrupt_path.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError) as caught:
            ReadOnlySQLite(corrupt_path).fetch_all(
                "SELECT name FROM sqlite_schema"
            )
        self.assertNotIsInstance(caught.exception, ReadOnlyAuthorizationError)

    def test_authorization_error_diagnostic_is_generic(self) -> None:
        with closing(self.db.connect()) as conn:
            with self.assertRaises(ReadOnlyAuthorizationError) as caught:
                conn.execute("DELETE FROM items")
        self.assertEqual(
            str(caught.exception),
            "SQLite read-only statement authorization denied",
        )
        self.assertNotIn(str(self.db_path), str(caught.exception))

    def test_direct_connection_keeps_progress_timeout(self) -> None:
        with closing(ReadOnlySQLite(self.db_path, query_timeout_ms=50).connect()) as conn:
            with self.assertRaises(QueryTimeoutError):
                conn.execute(
                    """
                    WITH RECURSIVE sequence(value) AS (
                        VALUES (1)
                        UNION ALL
                        SELECT value + 1 FROM sequence WHERE value < 100000000
                    )
                    SELECT sum(value) FROM sequence
                    """
                ).fetchone()

    def test_script_and_transaction_escape_attempts_are_engine_denied(self) -> None:
        with closing(self.db.connect()) as conn:
            for sql in ("COMMIT", "SAVEPOINT forbidden", "RELEASE SAVEPOINT forbidden"):
                with self.subTest(sql=sql):
                    denial_count = conn.authorizer_denial_count
                    with self.assertRaises(ReadOnlyAuthorizationError):
                        conn.execute(sql)
                    self.assertGreater(conn.authorizer_denial_count, denial_count)
            with self.assertRaises(AttributeError):
                getattr(conn, "executescript")
        self.assertEqual(self.db.fetch_one("SELECT count(*) AS count FROM items"), {"count": 3})

    def test_consistent_read_snapshot(self) -> None:
        writer = sqlite3.connect(self.db_path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        with self.db.read_snapshot() as conn:
            initial = conn.execute("SELECT count(*) FROM items").fetchone()[0]
            writer.execute(
                "INSERT INTO items(item_id, group_id, label, amount) VALUES (40, 1, 'Four', 6)"
            )
            writer.commit()
            repeated = conn.execute("SELECT count(*) FROM items").fetchone()[0]
        self.assertEqual((initial, repeated), (3, 3))
        self.assertEqual(self.db.fetch_one("SELECT count(*) AS count FROM items"), {"count": 4})

    def test_wal_visible_committed_rows_and_sidecar_evidence(self) -> None:
        writer = sqlite3.connect(self.db_path)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute(
            "INSERT INTO items(item_id, group_id, label, amount) VALUES (40, 1, 'wal-only', 6)"
        )
        writer.commit()

        wal_path = Path(f"{self.db_path}-wal")
        shm_path = Path(f"{self.db_path}-shm")
        journal_path = Path(f"{self.db_path}-journal")
        before = {
            "main": _file_evidence(self.db_path),
            "wal": _file_evidence(wal_path),
            "shm": _file_evidence(shm_path),
            "journal": _file_evidence(journal_path),
        }
        self.assertTrue(before["wal"]["exists"])
        self.assertGreater(before["wal"]["size"], 0)

        self.assertEqual(
            self.db.fetch_one("SELECT label FROM items WHERE item_id = ?", (40,)),
            {"label": "wal-only"},
        )

        after = {
            "main": _file_evidence(self.db_path),
            "wal": _file_evidence(wal_path),
            "shm": _file_evidence(shm_path),
            "journal": _file_evidence(journal_path),
        }
        self.assertEqual(after["main"], before["main"])
        self.assertEqual(after["wal"], before["wal"])
        self.assertEqual(after["journal"], before["journal"])
        self.assertEqual(after["shm"]["exists"], before["shm"]["exists"])
        self.assertEqual(after["shm"].get("size"), before["shm"].get("size"))
        type(self).wal_shm_observation = {
            "bytes_changed": before["shm"].get("sha256") != after["shm"].get("sha256"),
            "metadata_changed": before["shm"].get("mtime_ns") != after["shm"].get("mtime_ns"),
            "size_before": before["shm"].get("size"),
            "size_after": after["shm"].get("size"),
        }

    def test_rollback_journal_reader_leaves_main_and_journal_unchanged(self) -> None:
        rollback_path = Path(self.temporary_directory.name) / "rollback.sqlite"
        with closing(sqlite3.connect(rollback_path)) as writer:
            self.assertEqual(
                writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0],
                "delete",
            )
            writer.execute("CREATE TABLE evidence(value TEXT NOT NULL)")
            writer.execute("INSERT INTO evidence(value) VALUES ('committed')")
            writer.commit()

        journal_path = Path(f"{rollback_path}-journal")
        shm_path = Path(f"{rollback_path}-shm")
        self.assertFalse(journal_path.exists())
        before_main = _file_evidence(rollback_path)
        before_shm = _file_evidence(shm_path)
        rollback_db = ReadOnlySQLite(rollback_path)
        self.assertEqual(
            rollback_db.fetch_one("SELECT value FROM evidence"),
            {"value": "committed"},
        )
        self.assertEqual(_file_evidence(rollback_path), before_main)
        self.assertEqual(_file_evidence(shm_path), before_shm)
        self.assertFalse(journal_path.exists())

        # A zero-header journal is explicitly non-hot and can safely coexist
        # with the committed fixture. The reader must leave it byte-for-byte
        # and metadata-for-metadata unchanged.
        journal_path.write_bytes(bytes(512))
        before_journal = _file_evidence(journal_path)
        before_main = _file_evidence(rollback_path)
        self.assertEqual(
            rollback_db.fetch_one("SELECT count(*) AS count FROM evidence"),
            {"count": 1},
        )
        self.assertEqual(_file_evidence(rollback_path), before_main)
        self.assertEqual(_file_evidence(journal_path), before_journal)
        self.assertEqual(_file_evidence(shm_path), before_shm)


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
