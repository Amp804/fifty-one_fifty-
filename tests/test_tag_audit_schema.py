from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
import gc
import os
from pathlib import Path
from unittest import mock

from library_manager.tag_audit.schema import (
    LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR,
    LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE,
    TAG_AUDIT_INDEXES,
    TAG_AUDIT_TABLES,
    ensure_write_targets_tag_audit,
    setup_tag_audit_schema,
)


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class TagAuditSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.reports_dir = Path(self.tmp.name) / "reports"
        self.previous_acknowledgement = os.environ.get(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR)
        os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE

    def tearDown(self) -> None:
        if self.previous_acknowledgement is None:
            os.environ.pop(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR, None)
        else:
            os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = self.previous_acknowledgement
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
