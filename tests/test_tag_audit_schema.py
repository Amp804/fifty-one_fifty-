from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
import gc
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import tools.setup_tag_audit_tables as setup_tag_audit_tables_tool
from library_manager.config import CONFIG_ENV_VAR
from library_manager.tag_audit.schema import (
    LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR,
    LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE,
    LegacyTagAuditProductionWriteQuarantined,
    PRODUCTION_WRITE_QUARANTINE_CODE,
    TAG_AUDIT_INDEXES,
    TAG_AUDIT_TABLES,
    ensure_write_targets_tag_audit,
    execute_audit_write,
    executemany_audit_write,
    setup_tag_audit_schema,
)


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class TagAuditSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.production_db_path = Path(self.tmp.name) / "configured_production.sqlite"
        shutil.copy2(FIXTURE, self.production_db_path)
        self.reports_dir = Path(self.tmp.name) / "reports"
        self.previous_acknowledgement = os.environ.get(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR)
        self.previous_config = os.environ.get(CONFIG_ENV_VAR)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.production_db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "paths": {"reports_dir": str(self.reports_dir)},
                }
            ),
            encoding="utf-8",
        )
        os.environ[CONFIG_ENV_VAR] = str(self.config_path)
        os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE

    def tearDown(self) -> None:
        if self.previous_acknowledgement is None:
            os.environ.pop(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR, None)
        else:
            os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = self.previous_acknowledgement
        if self.previous_config is None:
            os.environ.pop(CONFIG_ENV_VAR, None)
        else:
            os.environ[CONFIG_ENV_VAR] = self.previous_config
        gc.collect()
        self.tmp.cleanup()

    def _objects(self, kind: str) -> set[str]:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT name FROM sqlite_schema WHERE type=? AND name NOT LIKE 'sqlite_%'", (kind,)).fetchall()
        finally:
            conn.close()
        return {str(row[0]) for row in rows}

    def test_schema_setup_dry_run_creates_no_tables(self) -> None:
        before = self._objects("table")
        result = setup_tag_audit_schema(self.db_path, dry_run=True, allow_db_path=True, reports_dir=self.reports_dir)
        after = self._objects("table")
        self.assertEqual(before, after)
        self.assertFalse(set(TAG_AUDIT_TABLES) & after)
        self.assertTrue(Path(result.report_path).exists())
        self.assertFalse(result.applied)

    def test_schema_setup_apply_creates_only_audit_objects_and_is_idempotent(self) -> None:
        tables_before = self._objects("table")
        indexes_before = self._objects("index")
        result = setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=self.reports_dir)
        tables_after = self._objects("table")
        indexes_after = self._objects("index")
        self.assertEqual(set(TAG_AUDIT_TABLES), tables_after - tables_before)
        self.assertEqual(set(TAG_AUDIT_INDEXES), indexes_after - indexes_before)
        self.assertTrue(result.applied)

        setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=self.reports_dir)
        self.assertEqual(tables_after, self._objects("table"))
        self.assertEqual(indexes_after, self._objects("index"))

    def test_unexpected_db_path_requires_allow_flag(self) -> None:
        with self.assertRaises(ValueError):
            setup_tag_audit_schema(self.db_path, dry_run=True, reports_dir=self.reports_dir)

    def test_schema_apply_requires_explicit_legacy_write_acknowledgement(self) -> None:
        with mock.patch.dict(os.environ, {LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR: "incorrect"}):
            with self.assertRaises(RuntimeError):
                setup_tag_audit_schema(
                    self.db_path,
                    apply=True,
                    allow_db_path=True,
                    reports_dir=self.reports_dir,
                )
        self.assertFalse(set(TAG_AUDIT_TABLES) & self._objects("table"))

    def test_configured_production_schema_apply_is_quarantined_with_or_without_acknowledgement(self) -> None:
        before = self.production_db_path.stat()
        for acknowledgement in (None, LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE):
            with self.subTest(acknowledgement=acknowledgement):
                with mock.patch.dict(os.environ, {}, clear=False):
                    if acknowledgement is None:
                        os.environ.pop(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR, None)
                    else:
                        os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = acknowledgement
                    with mock.patch("library_manager.tag_audit.schema.sqlite3.connect") as connect:
                        with mock.patch("library_manager.tag_audit.schema.write_schema_setup_report") as write_report:
                            with self.assertRaises(LegacyTagAuditProductionWriteQuarantined):
                                setup_tag_audit_schema(
                                    self.production_db_path,
                                    apply=True,
                                    reports_dir=self.reports_dir,
                                )
                    connect.assert_not_called()
                    write_report.assert_not_called()
        after = self.production_db_path.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def test_configured_production_schema_dry_run_remains_read_only(self) -> None:
        before = self.production_db_path.stat()
        with mock.patch("library_manager.tag_audit.schema.sqlite3.connect") as connect:
            result = setup_tag_audit_schema(
                self.production_db_path,
                dry_run=True,
                reports_dir=self.reports_dir,
            )
        after = self.production_db_path.stat()
        connect.assert_not_called()
        self.assertTrue(result.dry_run)
        self.assertFalse(result.applied)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def test_configured_production_path_alias_cannot_bypass_quarantine(self) -> None:
        case_alias = Path(str(self.production_db_path).swapcase())
        with self.assertRaises(LegacyTagAuditProductionWriteQuarantined):
            setup_tag_audit_schema(
                case_alias,
                apply=True,
                allow_db_path=True,
                reports_dir=self.reports_dir,
            )

    def test_schema_tool_prints_structured_production_quarantine(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = setup_tag_audit_tables_tool.main(
                ["--db-path", str(self.production_db_path), "--apply", "--reports-dir", str(self.reports_dir)]
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 2)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["code"], PRODUCTION_WRITE_QUARANTINE_CODE)
        self.assertFalse(payload["database_written"])
        self.assertFalse(payload["acknowledgement_authorizes_bypass"])
        self.assertIn("controlled-writer contract", payload["message"])

    def test_executable_tag_audit_source_has_no_hard_coded_production_database_path(self) -> None:
        repository_root = Path(__file__).resolve().parents[1]
        forbidden = "g:\\programs\\scripts\\library_index\\library_index.sqlite"
        executable_files = [
            *repository_root.joinpath("src").rglob("*.py"),
            *repository_root.joinpath("tools").rglob("*.py"),
        ]
        for path in executable_files:
            with self.subTest(path=path):
                self.assertNotIn(forbidden, path.read_text(encoding="utf-8").lower())

    def test_direct_execute_helper_quarantines_configured_production_connection(self) -> None:
        self._create_write_guard_table(self.production_db_path)
        with sqlite3.connect(self.production_db_path) as conn:
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            with self.assertRaises(LegacyTagAuditProductionWriteQuarantined):
                execute_audit_write(
                    conn,
                    "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                    ("blocked",),
                )
            count = int(conn.execute("SELECT COUNT(*) FROM tag_audit_write_guard").fetchone()[0])
        self.assertEqual(count, 0)
        self.assertFalse(any(statement.lstrip().upper().startswith("INSERT") for statement in statements))

    def test_direct_executemany_helper_quarantines_configured_production_connection(self) -> None:
        self._create_write_guard_table(self.production_db_path)
        with sqlite3.connect(self.production_db_path) as conn:
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            with self.assertRaises(LegacyTagAuditProductionWriteQuarantined):
                executemany_audit_write(
                    conn,
                    "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                    [("blocked-1",), ("blocked-2",)],
                )
            count = int(conn.execute("SELECT COUNT(*) FROM tag_audit_write_guard").fetchone()[0])
        self.assertEqual(count, 0)
        self.assertFalse(any(statement.lstrip().upper().startswith("INSERT") for statement in statements))

    def test_attached_configured_production_database_cannot_bypass_direct_helper_quarantine(self) -> None:
        self._create_write_guard_table(self.production_db_path)
        with sqlite3.connect(":memory:") as conn:
            conn.execute("ATTACH DATABASE ? AS configured_production", (str(self.production_db_path),))
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            with self.assertRaises(LegacyTagAuditProductionWriteQuarantined):
                execute_audit_write(
                    conn,
                    "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                    ("blocked-attached",),
                )
        with sqlite3.connect(self.production_db_path) as conn:
            count = int(conn.execute("SELECT COUNT(*) FROM tag_audit_write_guard").fetchone()[0])
        self.assertEqual(count, 0)
        self.assertFalse(any(statement.lstrip().upper().startswith("INSERT") for statement in statements))

    def test_direct_helpers_allow_fixture_and_in_memory_connections_with_existing_guards(self) -> None:
        self._create_write_guard_table(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            execute_audit_write(
                conn,
                "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                ("fixture-one",),
            )
            executemany_audit_write(
                conn,
                "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                [("fixture-two",), ("fixture-three",)],
            )
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tag_audit_write_guard").fetchone()[0], 3)

        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE tag_audit_write_guard (value TEXT NOT NULL)")
            execute_audit_write(
                conn,
                "INSERT INTO tag_audit_write_guard (value) VALUES (?)",
                ("memory",),
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tag_audit_write_guard").fetchone()[0], 1)

    def test_direct_helper_still_rejects_non_audit_sql_before_mutation(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            before = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            with self.assertRaises(ValueError):
                execute_audit_write(conn, "INSERT INTO files (file_id, path) VALUES (?, ?)", (999999, "blocked"))
            after = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        self.assertEqual(before, after)
        self.assertFalse(any(statement.lstrip().upper().startswith("INSERT") for statement in statements))

    @staticmethod
    def _create_write_guard_table(db_path: Path) -> None:
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS tag_audit_write_guard (value TEXT NOT NULL)")
            conn.commit()

    def test_write_guard_rejects_non_audit_tables(self) -> None:
        ensure_write_targets_tag_audit("INSERT INTO tag_audit_runs (run_key) VALUES (?)")
        ensure_write_targets_tag_audit("UPDATE tag_audit_runs SET status=?, proposal_count=? WHERE tag_audit_run_id=?")
        with self.assertRaises(ValueError):
            ensure_write_targets_tag_audit("UPDATE image_tags SET tag_norm='black'")
        with self.assertRaises(ValueError):
            ensure_write_targets_tag_audit("INSERT INTO files (file_id) VALUES (1)")
        with self.assertRaises(ValueError):
            ensure_write_targets_tag_audit("DELETE FROM tag_audit_proposals WHERE tag_audit_proposal_id=?")
        with self.assertRaises(ValueError):
            ensure_write_targets_tag_audit("UPDATE tag_audit_proposals SET review_status='approved' WHERE tag_audit_proposal_id=?")
        with self.assertRaises(ValueError):
            ensure_write_targets_tag_audit("UPDATE tag_audit_runs SET run_key=? WHERE tag_audit_run_id=?")


if __name__ == "__main__":
    unittest.main()
