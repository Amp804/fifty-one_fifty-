from __future__ import annotations

from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from library_manager.asset_identity import (
    ASSET_IDENTITY_TABLE,
    ASSET_IDENTITY_TABLE_SQL,
    SCHEMA_DIAGNOSTIC_ITEM_LIMIT,
    SCHEMA_DIAGNOSTIC_TEXT_LIMIT,
    insert_asset_identity,
    install_asset_identity_schema,
    plan_asset_identity_backfill,
)
from library_manager.db.readonly import (
    QueryTimeoutError,
    ReadOnlySQLite,
    _DeadlineConnection,
)
from tools.plan_asset_identity import (
    PLANNER_MAX_JSON_BYTES,
    _sqlite_error_code,
    main as planner_main,
)


class _ControlledMonotonic:
    """A deterministic monotonic clock for deadline-boundary tests."""

    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _DelayedConnectSQLite(ReadOnlySQLite):
    def __init__(
        self,
        db_path: Path,
        *,
        clock: _ControlledMonotonic,
        query_timeout_ms: int,
    ) -> None:
        super().__init__(db_path, query_timeout_ms=query_timeout_ms)
        self.clock = clock
        self.phase_reached = False

    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        self.phase_reached = True
        self.clock.advance(2.0)
        return super().connect(deadline=deadline)


class _DelayedTracePhaseSQLite(ReadOnlySQLite):
    def __init__(
        self,
        db_path: Path,
        *,
        clock: _ControlledMonotonic,
        target_statement: str,
        query_timeout_ms: int,
    ) -> None:
        super().__init__(db_path, query_timeout_ms=query_timeout_ms)
        self.clock = clock
        self.target_statement = target_statement
        self.phase_reached = False
        self.connections: list[sqlite3.Connection] = []

    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        conn = super().connect(deadline=deadline)
        self.connections.append(conn)

        def trace(statement: str) -> None:
            normalized = " ".join(statement.strip().lower().split())
            if (
                not self.phase_reached
                and normalized == self.target_statement
            ):
                self.phase_reached = True
                self.clock.advance(2.0)

        conn.set_trace_callback(trace)
        return conn


class _DeniedReadSQLite(ReadOnlySQLite):
    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        conn = super().connect(deadline=deadline)

        def deny_reads(
            action: int,
            _arg1: str | None,
            _arg2: str | None,
            _database: str | None,
            _source: str | None,
        ) -> int:
            if action == sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_reads)
        return conn


class _DeniedFinalQueryOnlySQLite(ReadOnlySQLite):
    def __init__(
        self,
        db_path: Path,
        *,
        query_timeout_ms: int = 30_000,
    ) -> None:
        super().__init__(db_path, query_timeout_ms=query_timeout_ms)
        self.phase_reached = False

    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        conn = super().connect(deadline=deadline)

        def deny_final_query_only(
            action: int,
            argument: str | None,
            _arg2: str | None,
            _database: str | None,
            _source: str | None,
        ) -> int:
            if (
                action == sqlite3.SQLITE_PRAGMA
                and str(argument or "").casefold() == "query_only"
            ):
                self.phase_reached = True
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_final_query_only)
        return conn


class AssetIdentityPass1BPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_directory.name)
        self.repo_root = Path(__file__).resolve().parents[1]
        self.planner_path = (
            self.repo_root / "tools" / "plan_asset_identity.py"
        )

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    def test_invalid_argument_matrix_is_one_bounded_json_error(self) -> None:
        safe_path = self.temp_path / "parse-only.sqlite"
        sentinel = "argument-value-must-not-be-echoed"
        cases = (
            ("--unknown-pass-1b-option", sentinel),
            (
                "--db-path",
                str(safe_path),
                "--query-timeout-ms",
                "not-an-integer",
            ),
            ("--db-path",),
            ("--profile", sentinel, "--db-path", str(safe_path)),
            (
                "--db-path",
                str(safe_path),
                "--query-timeout-ms",
                "0",
            ),
            (
                "--db-path",
                str(safe_path),
                "--query-timeout-ms",
                "-1",
            ),
            (sentinel,),
        )

        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self._run_cli(*arguments)
                payload = self._single_json_payload(
                    result,
                    expected_exit_code=1,
                )
                self.assertEqual(
                    set(payload),
                    {
                        "status",
                        "error_code",
                        "message",
                        "read_only",
                        "database_written",
                    },
                )
                self.assertEqual(payload["status"], "error")
                self.assertEqual(
                    payload["error_code"],
                    "invalid_arguments",
                )
                self.assertEqual(
                    payload["message"],
                    "Invalid command-line arguments.",
                )
                self.assertTrue(payload["read_only"])
                self.assertFalse(payload["database_written"])
                self.assertNotIn(sentinel, result.stdout)
                self.assertNotIn(str(safe_path), result.stdout)

    def test_schema_status_matrix_uses_only_zero_and_two(self) -> None:
        absent_path = self.temp_path / "absent.sqlite"
        self._create_files_database(absent_path)

        partial_path = self.temp_path / "partial.sqlite"
        self._create_files_database(partial_path)
        with closing(sqlite3.connect(partial_path)) as conn:
            conn.execute(ASSET_IDENTITY_TABLE_SQL)
            conn.commit()

        damaged_path = self.temp_path / "damaged.sqlite"
        with closing(sqlite3.connect(damaged_path)) as conn:
            conn.execute("CREATE TABLE files (path TEXT)")
            conn.commit()

        incompatible_path = self.temp_path / "incompatible.sqlite"
        self._create_files_database(incompatible_path)
        with closing(sqlite3.connect(incompatible_path)) as conn:
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER PRIMARY KEY,
                    asset_id TEXT,
                    incompatible_padding TEXT
                )
                """
            )
            conn.commit()

        ready_path = self.temp_path / "ready.sqlite"
        self._create_files_database(ready_path)
        self._install_ready_identities(ready_path)

        cases = (
            (ready_path, "ready", 0, True),
            (absent_path, "absent", 2, False),
            (partial_path, "partial", 2, False),
            (damaged_path, "damaged", 2, False),
            (incompatible_path, "incompatible", 2, False),
        )
        for path, status, exit_code, write_ready in cases:
            with self.subTest(status=status):
                result = self._run_database_cli(path)
                payload = self._single_json_payload(
                    result,
                    expected_exit_code=exit_code,
                )
                self.assertEqual(payload["schema_status"], status)
                self.assertIs(payload["write_ready"], write_ready)
                self.assertTrue(payload["read_only"])
                self.assertFalse(payload["database_written"])

    def test_delete_exclusive_lock_is_bounded_and_never_damaged(self) -> None:
        database_path = self.temp_path / "delete-locked.sqlite"
        self._create_files_database(database_path)

        locker = sqlite3.connect(
            database_path,
            timeout=1.0,
            isolation_level=None,
        )
        try:
            journal_mode = locker.execute(
                "PRAGMA journal_mode=DELETE"
            ).fetchone()[0]
            self.assertEqual(str(journal_mode).casefold(), "delete")
            locker.execute("BEGIN EXCLUSIVE")

            started = time.perf_counter()
            result = self._run_database_cli(
                database_path,
                "--query-timeout-ms",
                "75",
                timeout=10.0,
            )
            elapsed_seconds = time.perf_counter() - started
        finally:
            if locker.in_transaction:
                locker.rollback()
            locker.close()

        payload = self._single_json_payload(
            result,
            expected_exit_code=1,
        )
        self.assertIn(
            payload["error_code"],
            {"query_timeout", "database_busy"},
        )
        self.assertNotEqual(payload.get("schema_status"), "damaged")
        self.assertLess(
            elapsed_seconds,
            4.0,
            "the planner appears to have used a fixed multi-second busy wait",
        )

    def test_wal_writer_allows_a_consistent_old_read_snapshot(self) -> None:
        database_path = self.temp_path / "wal-control.sqlite"
        self._create_files_database(database_path, file_count=1)

        writer = sqlite3.connect(
            database_path,
            timeout=2.0,
            isolation_level=None,
        )
        try:
            journal_mode = writer.execute(
                "PRAGMA journal_mode=WAL"
            ).fetchone()[0]
            self.assertEqual(str(journal_mode).casefold(), "wal")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                (2, "ig/uncommitted.jpg"),
            )

            result = self._run_database_cli(
                database_path,
                "--query-timeout-ms",
                "2000",
                timeout=10.0,
            )
        finally:
            if writer.in_transaction:
                writer.rollback()
            writer.close()

        payload = self._single_json_payload(
            result,
            expected_exit_code=2,
        )
        self.assertEqual(payload["schema_status"], "absent")
        self.assertEqual(payload["total_registered_records"], 1)
        self.assertEqual(payload["records_missing_asset_id"], 1)
        self.assertTrue(payload["counts_consistent"])

    def test_one_deadline_covers_connect_begin_and_final_phase(self) -> None:
        database_path = self.temp_path / "deadline-phases.sqlite"
        self._create_files_database(database_path)

        for phase in ("connect", "begin", "final_query_only"):
            with self.subTest(phase=phase):
                clock = _ControlledMonotonic()
                if phase == "connect":
                    db: ReadOnlySQLite = _DelayedConnectSQLite(
                        database_path,
                        clock=clock,
                        query_timeout_ms=1_000,
                    )
                else:
                    target = (
                        "begin"
                        if phase == "begin"
                        else "pragma query_only"
                    )
                    db = _DelayedTracePhaseSQLite(
                        database_path,
                        clock=clock,
                        target_statement=target,
                        query_timeout_ms=1_000,
                    )

                started = time.perf_counter()
                with mock.patch(
                    "library_manager.db.readonly.time.monotonic",
                    clock,
                ):
                    with self.assertRaises(QueryTimeoutError):
                        plan_asset_identity_backfill(db)
                elapsed_seconds = time.perf_counter() - started

                self.assertTrue(db.phase_reached)
                self.assertLess(elapsed_seconds, 5.0)

    def test_timeout_closes_snapshot_and_releases_read_lock(self) -> None:
        database_path = self.temp_path / "timeout-cleanup.sqlite"
        self._create_files_database(database_path, file_count=2)
        before = self._database_signature(database_path)
        clock = _ControlledMonotonic()
        db = _DelayedTracePhaseSQLite(
            database_path,
            clock=clock,
            target_statement="pragma query_only",
            query_timeout_ms=1_000,
        )

        with mock.patch(
            "library_manager.db.readonly.time.monotonic",
            clock,
        ):
            with self.assertRaises(QueryTimeoutError):
                plan_asset_identity_backfill(db)

        self.assertTrue(db.phase_reached)
        self.assertEqual(len(db.connections), 1)
        with self.assertRaises(TypeError):
            sqlite3.Connection.execute(
                db.connections[0],
                "SELECT 1",
            )
        clock.value -= 2.0
        with mock.patch(
            "library_manager.db.readonly.time.monotonic",
            clock,
        ):
            with self.assertRaises(sqlite3.ProgrammingError):
                db.connections[0].execute("SELECT 1")

        verifier = sqlite3.connect(
            database_path,
            timeout=1.0,
            isolation_level=None,
        )
        try:
            verifier.execute("BEGIN EXCLUSIVE")
            self.assertEqual(
                verifier.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                2,
            )
            verifier.rollback()
        finally:
            verifier.close()
        self.assertEqual(self._database_signature(database_path), before)

    def test_operational_authorization_and_query_only_errors_propagate(self) -> None:
        database_path = self.temp_path / "authorization.sqlite"
        self._create_files_database(database_path)

        with self.assertRaises(sqlite3.DatabaseError):
            plan_asset_identity_backfill(_DeniedReadSQLite(database_path))

        query_only_db = _DeniedFinalQueryOnlySQLite(database_path)
        with self.assertRaises(sqlite3.DatabaseError):
            plan_asset_identity_backfill(query_only_db)
        self.assertTrue(query_only_db.phase_reached)

    def test_setup_failures_close_connections_before_propagating(self) -> None:
        database_path = self.temp_path / "setup-cleanup.sqlite"
        self._create_files_database(database_path)
        db = ReadOnlySQLite(database_path)

        real_connect = sqlite3.connect
        configured_connections: list[sqlite3.Connection] = []

        def capturing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
            conn = real_connect(*args, **kwargs)
            configured_connections.append(conn)
            return conn

        with (
            mock.patch(
                "library_manager.db.readonly.sqlite3.connect",
                side_effect=capturing_connect,
            ),
            mock.patch.object(
                _DeadlineConnection,
                "configure_deadline",
                side_effect=RuntimeError("injected setup failure"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected setup failure"):
                db.connect()

        self.assertEqual(len(configured_connections), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            sqlite3.Connection.execute(
                configured_connections[0],
                "SELECT 1",
            )

        progress_connection = db.connect()
        with (
            mock.patch.object(db, "connect", return_value=progress_connection),
            mock.patch.object(
                db,
                "_install_progress_handler",
                side_effect=RuntimeError("injected progress setup failure"),
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "injected progress setup failure",
            ):
                with db.read_snapshot():
                    self.fail("snapshot must not be yielded")

        with self.assertRaises(TypeError):
            sqlite3.Connection.execute(progress_connection, "SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            progress_connection.execute("SELECT 1")

    def test_cli_classifies_operational_sqlite_failures_as_exit_one(self) -> None:
        database_path = self.temp_path / "operational.sqlite"
        self._create_files_database(database_path)
        cases = (
            ("database is locked", "database_busy"),
            ("not authorized", "database_authorization_failed"),
            ("attempt to write a readonly database", "database_readonly"),
            ("query_only pragma denied", "database_readonly"),
            ("disk I/O error", "database_unreadable"),
            ("unclassified operational failure", "database_error"),
        )

        for message, expected_error_code in cases:
            with self.subTest(message=message):
                result = self._run_injected_sqlite_error(
                    database_path,
                    message,
                )
                payload = self._single_json_payload(
                    result,
                    expected_exit_code=1,
                )
                self.assertEqual(
                    payload["error_code"],
                    expected_error_code,
                )
                self.assertNotIn(message, result.stdout)
                self.assertNotEqual(payload.get("schema_status"), "damaged")

    def test_sqlite_result_codes_and_output_limit_control_exit_status(self) -> None:
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE protected(value TEXT)")

            def deny_reads(
                action: int,
                _arg1: str | None,
                _arg2: str | None,
                _database: str | None,
                _source: str | None,
            ) -> int:
                if action == sqlite3.SQLITE_READ:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(deny_reads)
            with self.assertRaises(sqlite3.DatabaseError) as caught:
                conn.execute("SELECT value FROM protected").fetchall()
            conn.set_authorizer(None)

        self.assertEqual(
            getattr(caught.exception, "sqlite_errorcode", None),
            sqlite3.SQLITE_AUTH,
        )
        self.assertEqual(
            _sqlite_error_code(caught.exception),
            "database_authorization_failed",
        )

        stdout = io.StringIO()
        oversized_ready_payload = {
            "write_ready": True,
            "schema_status": "ready",
            "diagnostic": "x" * (PLANNER_MAX_JSON_BYTES * 2),
        }
        with (
            mock.patch(
                "tools.plan_asset_identity.plan_asset_identity_backfill",
                return_value=oversized_ready_payload,
            ),
            redirect_stdout(stdout),
        ):
            exit_code = planner_main(
                ["--db-path", str(self.temp_path / "unused.sqlite")]
            )

        rendered = stdout.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertLessEqual(
            len(rendered.encode("utf-8")),
            PLANNER_MAX_JSON_BYTES,
        )
        self.assertEqual(len(rendered.splitlines()), 1)
        payload = json.loads(rendered)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error_code"], "planner_output_limit")
        self.assertTrue(payload["diagnostics_truncated"])

    def test_missing_corrupt_and_inaccessible_databases_are_operational(self) -> None:
        missing_path = self.temp_path / "missing.sqlite"

        corrupt_path = self.temp_path / "corrupt.sqlite"
        corrupt_path.write_bytes(b"this is not a SQLite database")

        inaccessible_path = self.temp_path / "directory-not-database"
        inaccessible_path.mkdir()

        cases = (
            (missing_path, "database_not_found"),
            (corrupt_path, "database_unreadable"),
            (inaccessible_path, "database_unreadable"),
        )
        for path, error_code in cases:
            with self.subTest(error_code=error_code):
                result = self._run_database_cli(path)
                payload = self._single_json_payload(
                    result,
                    expected_exit_code=1,
                )
                self.assertEqual(payload["error_code"], error_code)
                self.assertNotIn(str(path), result.stdout)
                self.assertNotEqual(payload.get("schema_status"), "damaged")

    def test_wide_schema_diagnostics_are_truthful_and_bounded(self) -> None:
        database_path = self.temp_path / "wide-schema.sqlite"
        self._create_files_database(database_path, file_count=1)
        padding_column_count = 260
        index_count = 120
        trigger_count = 120
        column_names = [
            f"padding_column_{index:03d}_" + ("c" * 200)
            for index in range(padding_column_count)
        ]
        index_names = [
            f"unexpected_index_{index:03d}_" + ("i" * 200)
            for index in range(index_count)
        ]
        trigger_names = [
            f"unexpected_trigger_{index:03d}_" + ("t" * 200)
            for index in range(trigger_count)
        ]

        with closing(sqlite3.connect(database_path)) as conn:
            conn.execute("BEGIN")
            columns_sql = ",\n".join(
                f'"{name}" TEXT' for name in column_names
            )
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    file_id INTEGER,
                    asset_id TEXT,
                    {columns_sql}
                )
                """
            )
            for index, index_name in enumerate(index_names):
                conn.execute(
                    f'CREATE INDEX "{index_name}" '
                    f'ON {ASSET_IDENTITY_TABLE} '
                    f'("{column_names[index]}")'
                )
            for index, trigger_name in enumerate(trigger_names):
                conn.execute(
                    f'CREATE TRIGGER "{trigger_name}" '
                    f'BEFORE UPDATE OF "{column_names[index]}" '
                    f"ON {ASSET_IDENTITY_TABLE} "
                    "BEGIN SELECT 1; END"
                )
            conn.commit()

            actual_column_count = conn.execute(
                "SELECT COUNT(*) "
                f"FROM pragma_table_xinfo('{ASSET_IDENTITY_TABLE}')"
            ).fetchone()[0]
            actual_index_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM sqlite_schema
                WHERE type = 'index' AND tbl_name = ?
                """,
                (ASSET_IDENTITY_TABLE,),
            ).fetchone()[0]
            actual_trigger_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM sqlite_schema
                WHERE type = 'trigger' AND tbl_name = ?
                """,
                (ASSET_IDENTITY_TABLE,),
            ).fetchone()[0]

        self.assertEqual(actual_column_count, padding_column_count + 2)
        self.assertEqual(actual_index_count, index_count)
        self.assertEqual(actual_trigger_count, trigger_count)

        result = self._run_database_cli(
            database_path,
            "--query-timeout-ms",
            "10000",
            timeout=20.0,
        )
        payload = self._single_json_payload(
            result,
            expected_exit_code=2,
        )
        self.assertEqual(payload["schema_status"], "incompatible")
        schema = payload["schema"]

        self.assertEqual(
            schema["active_column_count"],
            actual_column_count,
        )
        self.assertTrue(schema["active_column_names_truncated"])
        self.assertLessEqual(
            len(schema["active_column_names"]),
            SCHEMA_DIAGNOSTIC_ITEM_LIMIT,
        )
        self.assertTrue(
            all(
                len(name) <= SCHEMA_DIAGNOSTIC_TEXT_LIMIT
                for name in schema["active_column_names"]
            )
        )

        self.assertEqual(
            schema["unexpected_identity_trigger_count"],
            actual_trigger_count,
        )
        self.assertTrue(
            schema["unexpected_identity_triggers_truncated"]
        )
        self.assertLessEqual(
            len(schema["unexpected_identity_triggers"]),
            SCHEMA_DIAGNOSTIC_ITEM_LIMIT,
        )
        self.assertTrue(
            all(
                len(name) <= SCHEMA_DIAGNOSTIC_TEXT_LIMIT
                for name in schema["unexpected_identity_triggers"]
            )
        )

        self.assertFalse(schema["unique_asset_id_ready"])
        self.assertNotIn(index_names[-1], result.stdout)
        self.assertNotIn(column_names[-1], result.stdout)
        self.assertNotIn(trigger_names[-1], result.stdout)
        self.assertLessEqual(
            len(result.stdout.encode("utf-8")),
            PLANNER_MAX_JSON_BYTES,
        )

    def _run_database_cli(
        self,
        path: Path,
        *extra_arguments: str,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        return self._run_cli(
            "--db-path",
            str(path),
            *extra_arguments,
            timeout=timeout,
        )

    def _run_cli(
        self,
        *arguments: str,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(self.planner_path),
                *arguments,
            ],
            cwd=self.repo_root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _run_injected_sqlite_error(
        self,
        path: Path,
        error_message: str,
    ) -> subprocess.CompletedProcess[str]:
        probe = """
import sqlite3
import sys
from unittest import mock
from tools.plan_asset_identity import main

with mock.patch(
    "tools.plan_asset_identity.plan_asset_identity_backfill",
    side_effect=sqlite3.OperationalError(sys.argv[1]),
):
    raise SystemExit(main(["--db-path", sys.argv[2]]))
""".strip()
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                probe,
                error_message,
                str(path),
            ],
            cwd=self.repo_root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )

    def _single_json_payload(
        self,
        result: subprocess.CompletedProcess[str],
        *,
        expected_exit_code: int,
    ) -> dict[str, object]:
        self.assertEqual(result.returncode, expected_exit_code)
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual(
            len(lines),
            1,
            f"expected one JSON line, received: {result.stdout!r}",
        )
        payload = json.loads(lines[0])
        self.assertIsInstance(payload, dict)
        self.assertLessEqual(
            len(result.stdout.encode("utf-8")),
            PLANNER_MAX_JSON_BYTES,
        )
        self.assertNotIn("Traceback", result.stdout)
        return payload

    @staticmethod
    def _create_files_database(
        path: Path,
        *,
        file_count: int = 2,
    ) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL COLLATE BINARY UNIQUE
                )
                """
            )
            conn.executemany(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                (
                    (file_id, f"ig/{file_id}.jpg")
                    for file_id in range(1, file_count + 1)
                ),
            )
            conn.commit()

    @staticmethod
    def _install_ready_identities(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for file_id in (1, 2):
                asset_id = (
                    f"00000000-0000-4000-8000-{file_id:012x}"
                )
                insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=lambda value=asset_id: value,
                    assignment_source="test.pass1b",
                )
            conn.commit()

    @staticmethod
    def _database_signature(
        path: Path,
    ) -> tuple[list[tuple[str, str, str]], list[tuple[int, str]]]:
        with closing(sqlite3.connect(path)) as conn:
            schema = [
                (str(row[0]), str(row[1]), str(row[2]))
                for row in conn.execute(
                    """
                    SELECT type, name, COALESCE(sql, '')
                    FROM sqlite_schema
                    ORDER BY type, name
                    """
                )
            ]
            files = [
                (int(row[0]), str(row[1]))
                for row in conn.execute(
                    "SELECT file_id, path FROM files ORDER BY file_id"
                )
            ]
        return schema, files


if __name__ == "__main__":
    unittest.main()
