from __future__ import annotations

import json
import gc
import io
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest import mock

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.config import CONFIG_ENV_VAR
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.tag_audit.scanner import AuditRunOptions, run_tag_gap_audit
from library_manager.tag_audit.schema import setup_tag_audit_schema
from library_manager.tag_audit.schema import (
    LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR,
    LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE,
    PRODUCTION_WRITE_QUARANTINE_CODE,
)
import tools.run_tag_gap_audit as run_tag_gap_audit_tool


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class TagGapAuditRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.production_db_path = Path(self.tmp.name) / "configured_production.sqlite"
        shutil.copy2(FIXTURE, self.production_db_path)
        self.output_root = Path(self.tmp.name) / "reports" / "tag_audit"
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
                    "paths": {"reports_dir": str(self.output_root)},
                }
            ),
            encoding="utf-8",
        )
        os.environ[CONFIG_ENV_VAR] = str(self.config_path)
        os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE
        self._insert_metadata_rows()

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

    def _insert_metadata_rows(self) -> None:
        rows = [
            (1, r"G:\photo_data\working_sets\new_set\2 erome 2\black\candidate.jpg", "erome2", r"black\candidate.jpg", "black", "candidate.jpg"),
            (2, r"G:\photo_data\working_sets\ig\black\ig_candidate.jpg", "ig", r"black\ig_candidate.jpg", "black", "ig_candidate.jpg"),
            (3, r"G:\photo_data\working_sets\new_set\2 erome 2\blasian\candidate.jpg", "erome2", r"blasian\candidate.jpg", "blasian", "candidate.jpg"),
            (4, r"G:\photo_data\working_sets\new_set\2 erome 2\idk\black\candidate.jpg", "erome2", r"idk\black\candidate.jpg", r"idk\black", "candidate.jpg"),
        ]
        with sqlite3.connect(self.db_path) as conn:
            for file_id, path, root, relative, folder, filename in rows:
                conn.execute(
                    """
                    INSERT INTO files (file_id, path, root_name, relative_path, parent_folder, filename, missing)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (file_id, path, root, relative, folder, filename),
                )
            conn.execute(
                """
                INSERT INTO image_tags (file_id, tag, tag_norm, tag_type, source, confidence, is_manual)
                VALUES (3, 'black', 'black', 'metadata', 'fixture', 1.0, 0)
                """
            )
            conn.commit()

    def _non_audit_counts(self) -> dict[str, int]:
        with sqlite3.connect(self.db_path) as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'tag_audit_%'"
                )
            ]
            return {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in tables}

    def test_runner_dry_run_writes_no_rows_and_excludes_ig(self) -> None:
        result = run_tag_gap_audit(
            AuditRunOptions(
                db_path=self.db_path,
                profile="non_ig_black_metadata_gap",
                dry_run=True,
                exclude_roots=("ig",),
                export_html=True,
                export_csv=True,
                output_root=self.output_root,
            )
        )
        self.assertFalse(result.database_written)
        self.assertGreaterEqual(result.candidate_count, 2)
        self.assertFalse(any(candidate.logical_root == "ig" for candidate in result.candidates))
        self.assertTrue(Path(result.report_paths["review_html"]).exists())
        with sqlite3.connect(self.db_path) as conn:
            audit_tables = conn.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name LIKE 'tag_audit_%'").fetchall()
        self.assertEqual(audit_tables, [])

    def test_write_proposals_writes_only_audit_tables_and_resume_dedupes(self) -> None:
        setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=Path(self.tmp.name) / "schema_reports")
        before_counts = self._non_audit_counts()
        result = run_tag_gap_audit(
            AuditRunOptions(
                db_path=self.db_path,
                profile="blasian_metadata_gap",
                write_proposals=True,
                dry_run=False,
                include_roots=("erome2",),
                include_folder_patterns=("blasian",),
                export_html=True,
                export_csv=True,
                export_json=True,
                output_root=self.output_root,
            )
        )
        self.assertTrue(result.database_written)
        self.assertGreaterEqual(result.proposal_count, 2)
        self.assertEqual(before_counts, self._non_audit_counts())

        with sqlite3.connect(self.db_path) as conn:
            rows_before = conn.execute("SELECT COUNT(*) FROM tag_audit_proposals").fetchone()[0]
        run_tag_gap_audit(
            AuditRunOptions(
                db_path=self.db_path,
                profile="blasian_metadata_gap",
                write_proposals=True,
                dry_run=False,
                resume_run_key=result.run_key,
                include_roots=("erome2",),
                include_folder_patterns=("blasian",),
                output_root=self.output_root,
            )
        )
        with sqlite3.connect(self.db_path) as conn:
            rows_after = conn.execute("SELECT COUNT(*) FROM tag_audit_proposals").fetchone()[0]
        self.assertEqual(rows_before, rows_after)

    def test_write_proposals_require_explicit_legacy_write_acknowledgement(self) -> None:
        setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=Path(self.tmp.name) / "schema_reports")
        before_counts = self._non_audit_counts()
        with mock.patch.dict(os.environ, {LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR: "incorrect"}):
            with self.assertRaises(RuntimeError):
                run_tag_gap_audit(
                    AuditRunOptions(
                        db_path=self.db_path,
                        profile="blasian_metadata_gap",
                        write_proposals=True,
                        dry_run=False,
                        output_root=self.output_root,
                    )
                )
        self.assertEqual(before_counts, self._non_audit_counts())

    def test_configured_production_proposal_writes_block_before_opening_any_database(self) -> None:
        before = self.production_db_path.stat()
        for acknowledgement in (None, LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE):
            with self.subTest(acknowledgement=acknowledgement):
                with mock.patch.dict(os.environ, {}, clear=False):
                    if acknowledgement is None:
                        os.environ.pop(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR, None)
                    else:
                        os.environ[LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR] = acknowledgement
                    with mock.patch("library_manager.tag_audit.scanner.ReadOnlySQLite") as read_only:
                        with mock.patch("library_manager.tag_audit.scanner.TagAuditStore") as store:
                            with self.assertRaisesRegex(RuntimeError, "production tag-audit writes are quarantined"):
                                run_tag_gap_audit(
                                    AuditRunOptions(
                                        db_path=self.production_db_path,
                                        profile="blasian_metadata_gap",
                                        write_proposals=True,
                                        dry_run=False,
                                        output_root=self.output_root,
                                    )
                                )
                    read_only.assert_not_called()
                    store.assert_not_called()
        after = self.production_db_path.stat()
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def test_configured_production_dry_run_remains_read_only(self) -> None:
        before = self.production_db_path.stat()
        with mock.patch("library_manager.tag_audit.scanner.TagAuditStore") as store:
            result = run_tag_gap_audit(
                AuditRunOptions(
                    db_path=self.production_db_path,
                    profile="contradiction_review",
                    dry_run=True,
                    limit=1,
                    output_root=self.output_root,
                )
            )
        after = self.production_db_path.stat()
        store.assert_not_called()
        self.assertTrue(result.dry_run)
        self.assertFalse(result.database_written)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))

    def test_runner_tool_prints_structured_production_quarantine(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = run_tag_gap_audit_tool.main(
                [
                    "--db-path",
                    str(self.production_db_path),
                    "--profile",
                    "blasian_metadata_gap",
                    "--write-proposals",
                    "--output-root",
                    str(self.output_root),
                ]
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 2)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["code"], PRODUCTION_WRITE_QUARANTINE_CODE)
        self.assertFalse(payload["database_written"])
        self.assertFalse(payload["acknowledgement_authorizes_bypass"])

    def test_row_limit_and_api_read_endpoints(self) -> None:
        setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=Path(self.tmp.name) / "schema_reports")
        result = run_tag_gap_audit(
            AuditRunOptions(
                db_path=self.db_path,
                profile="non_ig_black_metadata_gap",
                write_proposals=True,
                dry_run=False,
                limit=1,
                include_roots=("erome2",),
                output_root=self.output_root,
            )
        )
        self.assertEqual(result.candidate_count, 1)

        config_path = Path(self.tmp.name) / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "paths": {"reports_dir": str(self.output_root)},
                }
            ),
            encoding="utf-8",
        )
        previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            client = TestClient(create_app())
            runs = client.get("/tag-audit/runs?profile=fixture")
            self.assertEqual(runs.status_code, 200)
            self.assertTrue(runs.json()["data"]["items"])
            proposals = client.get(f"/tag-audit/runs/{result.run_key}/proposals?profile=fixture")
            self.assertEqual(proposals.status_code, 200)
            self.assertTrue(proposals.json()["data"]["items"])
            openapi = client.get("/openapi.json")
            self.assertIn("/tag-audit/runs", openapi.json()["paths"])
        finally:
            if previous is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous

    def test_read_only_loader_can_inspect_written_run(self) -> None:
        setup_tag_audit_schema(self.db_path, apply=True, allow_db_path=True, reports_dir=Path(self.tmp.name) / "schema_reports")
        result = run_tag_gap_audit(
            AuditRunOptions(
                db_path=self.db_path,
                profile="contradiction_review",
                write_proposals=True,
                dry_run=False,
                include_roots=("erome2",),
                review_weak_folders=True,
                output_root=self.output_root,
            )
        )
        db = ReadOnlySQLite(self.db_path)
        rows = db.fetch_all("SELECT operation FROM tag_audit_proposals WHERE tag_audit_run_id IN (SELECT tag_audit_run_id FROM tag_audit_runs WHERE run_key=?)", (result.run_key,))
        self.assertIn("suggest_contradiction_review", {row["operation"] for row in rows})


if __name__ == "__main__":
    unittest.main()
