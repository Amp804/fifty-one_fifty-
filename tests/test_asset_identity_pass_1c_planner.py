from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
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
    SCHEMA_DIAGNOSTIC_ITEM_LIMIT,
    plan_asset_identity_backfill,
)
from library_manager.db.readonly import (
    QueryTimeoutError,
    ReadOnlySQLite,
    _DeadlineConnection,
)
import tools.plan_asset_identity as planner_cli


class AssetIdentityPass1CPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_directory.name)
        self.repo_root = Path(__file__).resolve().parents[1]
        self.planner_path = (
            self.repo_root / "tools" / "plan_asset_identity.py"
        )

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    def test_delete_lock_deadline_matrix_uses_small_bounded_waits(self) -> None:
        database_path = self.temp_path / "delete-lock.sqlite"
        self._create_files_database(database_path)
        locker = sqlite3.connect(
            database_path,
            timeout=1.0,
            isolation_level=None,
        )
        try:
            mode = locker.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            self.assertEqual(str(mode).casefold(), "delete")
            locker.execute("BEGIN EXCLUSIVE")

            for timeout_ms in (1, 25, 75, 100, 250):
                with self.subTest(timeout_ms=timeout_ms):
                    deadline = time.monotonic() + (timeout_ms / 1000.0)
                    db = ReadOnlySQLite(
                        database_path,
                        query_timeout_ms=timeout_ms,
                        operation_deadline=deadline,
                    )
                    started = time.perf_counter()
                    with self.assertRaises(QueryTimeoutError):
                        plan_asset_identity_backfill(db)
                    elapsed = time.perf_counter() - started
                    self.assertLess(
                        elapsed,
                        (timeout_ms / 1000.0) + 0.05,
                        "SQLite lock handling exceeded the deadline grossly",
                    )
        finally:
            if locker.in_transaction:
                locker.rollback()
            locker.close()

    def test_wal_writer_deadline_matrix_reads_one_consistent_snapshot(self) -> None:
        database_path = self.temp_path / "wal-writer.sqlite"
        self._create_files_database(database_path, file_count=1)
        writer = sqlite3.connect(
            database_path,
            timeout=1.0,
            isolation_level=None,
        )
        try:
            mode = writer.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            self.assertEqual(str(mode).casefold(), "wal")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                (2, "ig/uncommitted.jpg"),
            )

            for timeout_ms in (1, 25, 75, 100, 250):
                with self.subTest(timeout_ms=timeout_ms):
                    deadline = time.monotonic() + (timeout_ms / 1000.0)
                    db = ReadOnlySQLite(
                        database_path,
                        query_timeout_ms=timeout_ms,
                        operation_deadline=deadline,
                    )
                    started = time.perf_counter()
                    try:
                        plan = plan_asset_identity_backfill(db)
                    except QueryTimeoutError:
                        self.assertEqual(timeout_ms, 1)
                    else:
                        self.assertEqual(plan["schema_status"], "absent")
                        self.assertEqual(plan["total_registered_records"], 1)
                        self.assertEqual(plan["records_missing_asset_id"], 1)
                    elapsed = time.perf_counter() - started
                    self.assertLess(
                        elapsed,
                        (timeout_ms / 1000.0) + 0.05,
                        "WAL inspection exceeded the deadline grossly",
                    )
        finally:
            if writer.in_transaction:
                writer.rollback()
            writer.close()

    def test_real_cli_delete_lock_is_one_bounded_timeout_json_line(self) -> None:
        database_path = self.temp_path / "subprocess-lock.sqlite"
        self._create_files_database(database_path)
        locker = sqlite3.connect(
            database_path,
            timeout=1.0,
            isolation_level=None,
        )
        try:
            locker.execute("PRAGMA journal_mode=DELETE")
            locker.execute("BEGIN EXCLUSIVE")
            started = time.perf_counter()
            result = self._run_cli(
                "--db-path",
                str(database_path),
                "--query-timeout-ms",
                "75",
            )
            elapsed = time.perf_counter() - started
        finally:
            if locker.in_transaction:
                locker.rollback()
            locker.close()

        payload = self._assert_one_json_line(result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        self.assertEqual(payload["error_code"], "query_timeout")
        self.assertLess(
            elapsed,
            1.0,
            "process startup plus a 75 ms lock deadline took too long",
        )

    def test_absolute_deadline_covers_post_snapshot_output_phases(self) -> None:
        valid_payload = {
            "schema_status": "absent",
            "write_ready": False,
        }
        real_render = planner_cli._render_json
        real_dumps = planner_cli.json.dumps
        real_stdout_size = planner_cli._stdout_size

        def delayed_plan(_db: ReadOnlySQLite) -> dict[str, object]:
            time.sleep(0.060)
            return valid_payload

        def delayed_render(payload: dict[str, object]) -> str:
            time.sleep(0.060)
            return real_render(payload)

        def delayed_dumps(*args: object, **kwargs: object) -> str:
            time.sleep(0.060)
            return real_dumps(*args, **kwargs)

        size_call_count = 0

        def delayed_prewrite_size(rendered: str) -> int:
            nonlocal size_call_count
            size_call_count += 1
            if size_call_count == 2:
                time.sleep(0.060)
            return real_stdout_size(rendered)

        cases = (
            (
                "assembly",
                mock.patch.object(
                    planner_cli,
                    "plan_asset_identity_backfill",
                    side_effect=delayed_plan,
                ),
            ),
            (
                "render",
                mock.patch.object(
                    planner_cli,
                    "plan_asset_identity_backfill",
                    return_value=valid_payload,
                ),
                mock.patch.object(
                    planner_cli,
                    "_render_json",
                    side_effect=delayed_render,
                ),
            ),
            (
                "serialization",
                mock.patch.object(
                    planner_cli,
                    "plan_asset_identity_backfill",
                    return_value=valid_payload,
                ),
                mock.patch.object(
                    planner_cli.json,
                    "dumps",
                    side_effect=delayed_dumps,
                ),
            ),
            (
                "pre_write_size",
                mock.patch.object(
                    planner_cli,
                    "plan_asset_identity_backfill",
                    return_value=valid_payload,
                ),
                mock.patch.object(
                    planner_cli,
                    "_stdout_size",
                    side_effect=delayed_prewrite_size,
                ),
            ),
        )

        for case in cases:
            phase, *patches = case
            with self.subTest(phase=phase):
                size_call_count = 0
                with self._entered_patches(patches):
                    exit_code, stdout, stderr = self._invoke_main(
                        timeout_ms=25
                    )
                payload = self._assert_one_json_line(stdout)
                self.assertEqual(exit_code, 1)
                self.assertEqual(stderr, "")
                self.assertEqual(payload["error_code"], "query_timeout")

    def test_snapshot_cleanup_preserves_primary_exception_and_attempts_all_steps(
        self,
    ) -> None:
        database_path = self.temp_path / "cleanup-primary.sqlite"
        self._create_files_database(database_path)
        db = ReadOnlySQLite(database_path)
        real_progress = _DeadlineConnection.set_progress_handler
        real_rollback = _DeadlineConnection.rollback
        real_close = _DeadlineConnection.close
        calls: list[str] = []

        def progress(
            conn: _DeadlineConnection,
            callback: object,
            instruction_count: int,
        ) -> object:
            if callback is None:
                calls.append("progress_handler_removal")
                raise RuntimeError("injected progress cleanup failure")
            return real_progress(conn, callback, instruction_count)

        def rollback(conn: _DeadlineConnection) -> object:
            calls.append("rollback")
            raise RuntimeError("injected rollback failure")

        def close(conn: _DeadlineConnection) -> object:
            calls.append("close")
            return real_close(conn)

        with (
            mock.patch.object(
                _DeadlineConnection,
                "set_progress_handler",
                progress,
            ),
            mock.patch.object(_DeadlineConnection, "rollback", rollback),
            mock.patch.object(_DeadlineConnection, "close", close),
        ):
            primary_errors = (
                QueryTimeoutError("primary timeout"),
                sqlite3.OperationalError("database is locked"),
                sqlite3.OperationalError("not authorized"),
                RuntimeError("ordinary primary failure"),
            )
            for primary_error in primary_errors:
                with self.subTest(primary=type(primary_error).__name__):
                    calls.clear()
                    with self.assertRaises(
                        type(primary_error)
                    ) as caught:
                        with db.read_snapshot():
                            raise primary_error
                    self.assertIs(caught.exception, primary_error)
                    self.assertEqual(
                        calls,
                        [
                            "progress_handler_removal",
                            "rollback",
                            "close",
                        ],
                    )

    def test_snapshot_cleanup_raises_first_error_only_after_success(self) -> None:
        database_path = self.temp_path / "cleanup-success.sqlite"
        self._create_files_database(database_path)
        db = ReadOnlySQLite(database_path)
        real_progress = _DeadlineConnection.set_progress_handler
        real_close = _DeadlineConnection.close
        calls: list[str] = []

        def progress(
            conn: _DeadlineConnection,
            callback: object,
            instruction_count: int,
        ) -> object:
            if callback is None:
                calls.append("progress_handler_removal")
                raise RuntimeError("first cleanup failure")
            return real_progress(conn, callback, instruction_count)

        def rollback(_conn: _DeadlineConnection) -> object:
            calls.append("rollback")
            raise RuntimeError("second cleanup failure")

        def close(conn: _DeadlineConnection) -> object:
            calls.append("close")
            return real_close(conn)

        with (
            mock.patch.object(
                _DeadlineConnection,
                "set_progress_handler",
                progress,
            ),
            mock.patch.object(_DeadlineConnection, "rollback", rollback),
            mock.patch.object(_DeadlineConnection, "close", close),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "first cleanup failure",
            ):
                with db.read_snapshot() as conn:
                    self.assertEqual(
                        conn.execute("SELECT 1").fetchone()[0],
                        1,
                    )

        self.assertEqual(
            calls,
            ["progress_handler_removal", "rollback", "close"],
        )

    def test_snapshot_deadline_is_checked_after_cleanup(self) -> None:
        database_path = self.temp_path / "cleanup-deadline.sqlite"
        self._create_files_database(database_path)
        db = ReadOnlySQLite(database_path, query_timeout_ms=25)
        real_close = _DeadlineConnection.close

        def delayed_close(conn: _DeadlineConnection) -> object:
            time.sleep(0.060)
            return real_close(conn)

        with mock.patch.object(
            _DeadlineConnection,
            "close",
            delayed_close,
        ):
            with self.assertRaises(QueryTimeoutError):
                with db.read_snapshot() as conn:
                    self.assertEqual(
                        conn.execute("SELECT 1").fetchone()[0],
                        1,
                    )

    def test_full_internal_columns_drive_counts_but_public_sample_is_bounded(
        self,
    ) -> None:
        database_path = self.temp_path / "wide-columns.sqlite"
        self._create_files_database(database_path, file_count=1)
        padding = [f"padding_{index:02d}" for index in range(30)]
        with closing(sqlite3.connect(database_path)) as conn:
            columns = ", ".join(f'"{name}" TEXT' for name in padding)
            conn.execute(
                f"""
                CREATE TABLE {ASSET_IDENTITY_TABLE} (
                    {columns},
                    file_id INTEGER,
                    asset_id TEXT,
                    assigned_at TEXT,
                    assignment_source TEXT,
                    schema_version INTEGER
                )
                """
            )
            conn.execute(
                f"""
                INSERT INTO {ASSET_IDENTITY_TABLE}(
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
                    "12345678-1234-4abc-8def-1234567890ab",
                    "2026-07-28T12:00:00.000Z",
                    "pass1c.test",
                    1,
                ),
            )
            conn.commit()

        exit_code, stdout, stderr = self._invoke_real_main(database_path)
        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 2)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["schema_status"], "incompatible")
        self.assertEqual(payload["total_registered_records"], 1)
        self.assertEqual(payload["records_with_asset_id"], 1)
        self.assertEqual(payload["records_missing_asset_id"], 0)
        self.assertEqual(payload["identity_row_count"], 1)
        self.assertEqual(payload["malformed_asset_id_count"], 0)
        self.assertEqual(
            payload["malformed_assignment_provenance_count"],
            0,
        )
        self.assertEqual(payload["orphaned_identity_link_count"], 0)
        schema = payload["schema"]
        self.assertEqual(schema["active_column_count"], 35)
        self.assertEqual(
            len(schema["active_column_names"]),
            SCHEMA_DIAGNOSTIC_ITEM_LIMIT,
        )
        self.assertTrue(schema["active_column_names_truncated"])
        self._assert_no_private_keys(payload)

    def test_hostile_and_malformed_payloads_are_bounded_json_errors(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        nested: object = "end"
        for _ in range(planner_cli.PLANNER_MAX_NESTING_DEPTH + 2):
            nested = [nested]

        cases = (
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": object(),
            },
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": cycle,
            },
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": float("nan"),
            },
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": {1: "non-string-key"},
            },
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": nested,
            },
            {
                "schema_status": "absent",
                "write_ready": False,
                "diagnostic": [None]
                * (planner_cli.PLANNER_MAX_STRUCTURE_NODES + 1),
            },
            {"write_ready": False},
            {"schema_status": "ABSENT", "write_ready": False},
            {"schema_status": "absent"},
            {"schema_status": "absent", "write_ready": 1},
            {"schema_status": "absent", "write_ready": "false"},
        )

        for index, hostile_payload in enumerate(cases):
            with self.subTest(case=index):
                with mock.patch.object(
                    planner_cli,
                    "plan_asset_identity_backfill",
                    return_value=hostile_payload,
                ):
                    exit_code, stdout, stderr = self._invoke_main()
                payload = self._assert_one_json_line(stdout)
                self.assertEqual(exit_code, 1)
                self.assertEqual(stderr, "")
                self.assertEqual(
                    payload["error_code"],
                    "planner_output_invalid",
                )
                self.assertNotIn("Traceback", stdout)

    def test_private_structural_facts_are_dropped_before_serialization(self) -> None:
        private_cycle: list[object] = []
        private_cycle.append(private_cycle)
        raw_payload = {
            "schema_status": "absent",
            "write_ready": False,
            "_active_column_names_full": private_cycle,
            "schema": {
                "active_column_names": ["bounded"],
                "_active_column_names_full": object(),
            },
        }
        with mock.patch.object(
            planner_cli,
            "plan_asset_identity_backfill",
            return_value=raw_payload,
        ):
            exit_code, stdout, stderr = self._invoke_main()

        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 2)
        self.assertEqual(stderr, "")
        self.assertEqual(
            payload["schema"]["active_column_names"],
            ["bounded"],
        )
        self._assert_no_private_keys(payload)

    def test_oversized_output_uses_fixed_bounded_fallbacks(self) -> None:
        oversized = {
            "schema_status": "incompatible",
            "write_ready": False,
            "diagnostic": "x" * (planner_cli.PLANNER_MAX_JSON_BYTES * 3),
        }
        with mock.patch.object(
            planner_cli,
            "plan_asset_identity_backfill",
            return_value=oversized,
        ):
            exit_code, stdout, stderr = self._invoke_main()
        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["error_code"], "planner_output_limit")
        self.assertEqual(payload["schema_status"], "incompatible")

        with (
            mock.patch.object(
                planner_cli,
                "plan_asset_identity_backfill",
                return_value={
                    "schema_status": "ready",
                    "write_ready": True,
                },
            ),
            mock.patch.object(
                planner_cli,
                "_render_json",
                return_value="x" * (planner_cli.PLANNER_MAX_JSON_BYTES + 1),
            ),
        ):
            exit_code, stdout, stderr = self._invoke_main()
        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["error_code"], "planner_output_failure")
        self.assertEqual(
            stdout,
            planner_cli.ULTIMATE_FALLBACK_JSON + "\n",
        )

        with (
            mock.patch.object(
                planner_cli,
                "plan_asset_identity_backfill",
                return_value={
                    "schema_status": "ready",
                    "write_ready": True,
                },
            ),
            mock.patch.object(
                planner_cli,
                "_render_json",
                return_value='{"first":true}\n{"second":true}',
            ),
        ):
            exit_code, stdout, stderr = self._invoke_main()
        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["error_code"], "planner_output_invalid")

    def test_unicode_encoded_byte_boundary_includes_the_newline(self) -> None:
        base_payload = {
            "schema_status": "absent",
            "write_ready": False,
            "diagnostic": "",
        }
        base_size = planner_cli._stdout_size(
            planner_cli._render_json(base_payload)
        )
        one_character_size = planner_cli._stdout_size(
            planner_cli._render_json(
                {**base_payload, "diagnostic": "\u00e9"}
            )
        )
        encoded_character_size = one_character_size - base_size
        fitting_count = (
            planner_cli.PLANNER_MAX_JSON_BYTES - base_size
        ) // encoded_character_size

        with mock.patch.object(
            planner_cli,
            "plan_asset_identity_backfill",
            return_value={
                **base_payload,
                "diagnostic": "\u00e9" * fitting_count,
            },
        ):
            exit_code, stdout, stderr = self._invoke_main()
        self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 2)
        self.assertEqual(stderr, "")
        self.assertLessEqual(
            len(stdout.encode("utf-8")),
            planner_cli.PLANNER_MAX_JSON_BYTES,
        )

        with mock.patch.object(
            planner_cli,
            "plan_asset_identity_backfill",
            return_value={
                **base_payload,
                "diagnostic": "\u00e9" * (fitting_count + 1),
            },
        ):
            exit_code, stdout, stderr = self._invoke_main()
        payload = self._assert_one_json_line(stdout)
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["error_code"], "planner_output_limit")
        self.assertLessEqual(
            len(stdout.encode("utf-8")),
            planner_cli.PLANNER_MAX_JSON_BYTES,
        )

    def test_help_retains_standard_argparse_behavior(self) -> None:
        result = self._run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertIn("usage:", result.stdout.casefold())
        self.assertIn("--query-timeout-ms", result.stdout)
        self.assertGreater(len(result.stdout.splitlines()), 1)

    def test_db_path_does_not_enable_sqlite_uri_syntax(self) -> None:
        database_path = self.temp_path / "ordinary-path.sqlite"
        self._create_files_database(database_path)
        uri_text = database_path.resolve().as_uri() + "?mode=ro"

        result = self._run_cli("--db-path", uri_text)
        payload = self._assert_one_json_line(result.stdout)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        self.assertEqual(payload["error_code"], "database_not_found")

    def _create_files_database(
        self,
        path: Path,
        *,
        file_count: int = 0,
    ) -> None:
        with closing(sqlite3.connect(path)) as conn:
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
                (
                    (index, f"ig/{index}.jpg")
                    for index in range(1, file_count + 1)
                ),
            )
            conn.commit()

    def _invoke_main(
        self,
        *,
        timeout_ms: int = 1_000,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = planner_cli.main(
                [
                    "--db-path",
                    str(self.temp_path / "unused.sqlite"),
                    "--query-timeout-ms",
                    str(timeout_ms),
                ]
            )
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def _invoke_real_main(
        self,
        database_path: Path,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = planner_cli.main(
                ["--db-path", str(database_path)]
            )
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def _run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE"] = "1"
        environment["PYTHONPATH"] = "src"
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
            timeout=10.0,
            check=False,
        )

    def _assert_one_json_line(self, stdout: str) -> dict[str, object]:
        self.assertLessEqual(
            len(stdout.encode("utf-8")),
            planner_cli.PLANNER_MAX_JSON_BYTES,
        )
        lines = stdout.splitlines()
        self.assertEqual(
            len(lines),
            1,
            f"expected exactly one JSON line, received {stdout!r}",
        )
        payload = json.loads(lines[0])
        self.assertIsInstance(payload, dict)
        return payload

    def _assert_no_private_keys(self, value: object) -> None:
        if type(value) is dict:
            for key, nested in value.items():
                self.assertFalse(str(key).startswith("_"))
                self._assert_no_private_keys(nested)
        elif type(value) is list:
            for nested in value:
                self._assert_no_private_keys(nested)

    @staticmethod
    def _entered_patches(
        patches: list[mock._patch],
    ) -> "_PatchGroup":
        return _PatchGroup(patches)


class _PatchGroup:
    def __init__(self, patches: list[mock._patch]) -> None:
        self.patches = patches

    def __enter__(self) -> None:
        for patcher in self.patches:
            patcher.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()


if __name__ == "__main__":
    unittest.main()
