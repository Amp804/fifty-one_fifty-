from __future__ import annotations

from contextlib import closing
import io
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.relocation_preflight import RelocationPreviewRequest, RelocationService
from tools.preflight_relocation import main as preflight_cli


class RelocationPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name).resolve()
        self.library_root = self.repo_root / "library"
        self.library_root.mkdir()
        self.working_sets = self.library_root
        self.ig_root = self.library_root / "ig"
        self.legacy_ig_root_evidence = self.repo_root / "legacy_G_equivalent" / "ig"
        self.erome2_root = self.library_root / "new_set" / "2 erome 2"
        self.decided_good_root = self.library_root / "new_set" / "decided" / "good"
        self.decided_people_root = self.library_root / "new_set" / "decided" / "people"
        self.erome_new_root = self.library_root / "new_set" / "1 erome new"
        for path in (
            self.ig_root,
            self.erome2_root,
            self.decided_good_root,
            self.decided_people_root,
            self.erome_new_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
        self._write_bytes(self.working_sets / "shared" / "dup.jpg", b"parent-dup")
        self._write_bytes(self.ig_root / "shared" / "dup.jpg", b"child-dup")
        self._write_bytes(self.ig_root / "unicode" / "unicode_ñ.jpg", b"unicode-bytes")
        self._write_bytes(self.ig_root / "readable" / "unreadable.jpg", b"unreadable-bytes")
        self._write_bytes(self.ig_root / "nested" / "nested_keep.jpg", b"nested-bytes")
        self._write_bytes(self.erome2_root / "shared" / "dup.jpg", b"erome-dup")
        self._write_bytes(self.erome2_root / "nested" / "other.jpg", b"other-bytes")
        self._write_bytes(self.decided_good_root / "placeholder.jpg", b"placeholder")
        self.db_path = self.repo_root / "fixture.sqlite"
        self.config_path = self.repo_root / "config.json"
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        self._os_access = os.access
        self._seed_db(self.db_path)
        self._write_config()
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self.service = RelocationService(ReadOnlySQLite(self.db_path), config=self._config())

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def test_plan_only_inventory_reports_overlap_hash_coverage_and_missing_source_evidence(self) -> None:
        with mock.patch("library_manager.relocation_preflight.os.access", side_effect=self._patched_access):
            inventory = self.service.inventory(
                proposed_root_paths={
                    "working_sets": str(self.repo_root / "planned" / "library"),
                    "ig": str(self.repo_root / "planned" / "library" / "ig"),
                    "erome2": str(self.repo_root / "planned" / "library" / "new_set" / "2 erome 2"),
                },
                sample_limit=10,
                filesystem_check_limit=10,
            )
        self.assertEqual(inventory["status"], "partially_available")
        self.assertTrue(inventory["read_only"])
        self.assertFalse(inventory["database_written"])
        self.assertFalse(inventory["source_files_written"])
        self.assertEqual(inventory["configured_root_count"], 6)
        self.assertEqual(inventory["observed_root_count"], 3)
        self.assertEqual(inventory["registered_file_count"], 6)
        self.assertEqual(inventory["exact_hash_valid_count"], 2)
        self.assertEqual(inventory["exact_hash_invalid_count"], 3)
        self.assertEqual(inventory["orphan_hash_rows"], 1)
        self.assertEqual(inventory["relative_path_missing_count"], 1)
        self.assertEqual(inventory["source_missing_count"], 0)
        self.assertEqual(inventory["source_unreadable_count"], 2)
        self.assertTrue(inventory["overlapping_root_relationships"])
        self.assertTrue(
            any(
                row["parent_root_id"] == "working_sets" and row["child_root_id"] == "ig"
                for row in inventory["overlapping_root_relationships"]
            )
        )
        self.assertEqual(inventory["blocked_reasons"], [])
        self.assertTrue(any("invalid or failed validation" in warning.lower() for warning in inventory["warnings"]))
        self.assertTrue(any("orphan" in warning.lower() for warning in inventory["warnings"]))
        self.assertTrue(any("double count" in warning.lower() for warning in inventory["warnings"]))
        self.assertTrue(any("no unambiguous sqlite mapping" in warning.lower() for warning in inventory["warnings"]))
        self.assertEqual(inventory["suggestions"], ["Use the most specific configured child root as the relocation unit whenever a parent contains it."])
        ig_summary = next(row for row in inventory["root_summaries"] if row["root_id"] == "ig")
        self.assertEqual(ig_summary["exact_hash_valid_count"], 1)
        self.assertEqual(ig_summary["missing_relative_paths"], 1)
        self.assertEqual(ig_summary["configured_current_path"], str(self.ig_root))
        self.assertEqual(ig_summary["current_filesystem_root"], str(self.ig_root))
        self.assertEqual(ig_summary["current_path_source"], "configuration")
        self.assertTrue(ig_summary["current_path_authoritative"])
        self.assertEqual(ig_summary["database_root_path_evidence"], str(self.legacy_ig_root_evidence))
        self.assertEqual(ig_summary["database_path_evidence_role"], "legacy_root_identity_evidence")
        self.assertFalse(ig_summary["database_path_matches_configured_current"])
        self.assertTrue(ig_summary["root_identity_proven"])
        self.assertTrue(ig_summary["current_resolution_available"])

    def test_cli_inventory_keeps_configured_current_path_separate_from_sqlite_evidence(self) -> None:
        payload = json.loads(
            self._run_cli(
                [
                    "--profile",
                    "fixture",
                    "--root-id",
                    "ig",
                    "--sample-limit",
                    "1",
                    "--filesystem-check-limit",
                    "1",
                ]
            )
        )
        root = payload["root_summaries"][0]
        self.assertEqual(root["configured_current_path"], str(self.ig_root))
        self.assertEqual(root["current_filesystem_root"], str(self.ig_root))
        self.assertEqual(root["current_path_source"], "configuration")
        self.assertTrue(root["current_path_authoritative"])
        self.assertEqual(root["database_root_path_evidence"], str(self.legacy_ig_root_evidence))
        self.assertFalse(root["database_path_matches_configured_current"])

    def test_preview_reconstructs_paths_and_reports_cross_root_collisions(self) -> None:
        inventory = self.service.inventory(
            root_ids=["working_sets", "ig", "erome2"],
            proposed_root_paths={
                "working_sets": str(self.repo_root / "planned" / "library"),
                "ig": str(self.repo_root / "planned" / "library"),
                "erome2": str(self.repo_root / "planned" / "library"),
            },
            sample_limit=10,
            filesystem_check_limit=10,
        )
        self.assertTrue(inventory["collision_assessment_complete"])
        self.assertGreaterEqual(inventory["proposed_path_collision_count"], 1)
        self.assertEqual(inventory["case_collision_count"], 0)
        self.assertIsNone(inventory["sampled_collision_count"])
        self.assertIsNone(inventory["sampled_case_collision_count"])
        sample = next(row for row in next(row for row in inventory["root_summaries"] if row["root_id"] == "working_sets")["sample_rows"] if row["file_id"] == 101)
        self.assertEqual(sample["proposed_absolute_path"], str(self.repo_root / "planned" / "library" / "shared" / "dup.jpg"))
        self.assertEqual(sample["file_id"], 101)
        self.assertEqual(sample["root_id"], "working_sets")

    def test_inconsistent_child_mapping_is_reported(self) -> None:
        inventory = self.service.inventory(
            root_ids=["working_sets", "ig"],
            proposed_root_paths={
                "working_sets": str(self.repo_root / "planned" / "library"),
                "ig": str(self.repo_root / "planned" / "elsewhere"),
            },
            sample_limit=5,
            filesystem_check_limit=5,
        )
        self.assertGreaterEqual(inventory["inconsistent_mapping_count"], 1)
        self.assertTrue(any("nesting" in warning.lower() for warning in inventory["warnings"]))

    def test_destination_validation_requires_existing_explicit_destination(self) -> None:
        destination = self.repo_root / "missing_destination"
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination)},
            destination_path=str(destination),
            sample_limit=5,
            filesystem_check_limit=5,
        )
        self.assertEqual(inventory["status"], "blocked")
        self.assertFalse(inventory["destination_exists"])
        self.assertFalse(inventory["destination_validation_complete"])
        self.assertTrue(any("does not exist" in reason for reason in inventory["blocked_reasons"]))

    def test_destination_validation_is_sampled_and_bounded(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            sample_limit=2,
            filesystem_check_limit=2,
            hash_sample_limit=1,
            verify_hashes=True,
        )
        self.assertEqual(inventory["status"], "ok")
        self.assertTrue(inventory["destination_exists"])
        self.assertTrue(inventory["destination_validation_requested"])
        self.assertTrue(inventory["destination_validation_complete"] is False)
        self.assertFalse(inventory["destination_assessment_complete"])
        self.assertTrue(inventory["validation_is_sampled"])
        self.assertEqual(inventory["destination_checked_count"], 2)
        self.assertLessEqual(inventory["destination_hash_checked_count"], 1)
        self.assertIsNone(inventory["destination_hash_match_count"])
        self.assertGreaterEqual(inventory["sampled_hash_match_count"], 1)
        self.assertIsNone(inventory["destination_missing_count"])
        self.assertLessEqual(len(inventory["destination_sample_rows"]), 2)

    def test_full_hash_validation_requires_explicit_confirmation_gate(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            verify_hashes=True,
            verify_all_hashes=True,
            large_validation_threshold=1,
            allow_large_validation=False,
        )
        self.assertEqual(inventory["status"], "blocked")
        self.assertFalse(inventory["destination_validation_complete"])
        self.assertEqual(inventory["destination_hash_checked_count"], 0)
        self.assertTrue(any("large_validation_threshold" in reason for reason in inventory["blocked_reasons"]))

    def test_verify_all_hashes_without_verify_hashes_is_blocked_before_destination_validation(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        with mock.patch.object(self.service, "_destination_validation", side_effect=AssertionError("destination validation should not run")):
            inventory = self.service.inventory(
                root_ids=["ig"],
                proposed_root_paths={"ig": str(destination / "ig")},
                destination_path=str(destination / "ig"),
                verify_all_hashes=True,
                allow_large_validation=True,
            )
        self.assertEqual(inventory["status"], "blocked")
        self.assertTrue(inventory["destination_validation_requested"])
        self.assertFalse(inventory["destination_validation_complete"])
        self.assertEqual(inventory["destination_hash_checked_count"], 0)
        self.assertEqual(inventory["query_counts"]["destination_database_lookup"], 0)
        self.assertEqual(inventory["query_counts"]["destination_filesystem_checks"], 0)
        self.assertEqual(inventory["query_counts"]["destination_hashing"], 0)
        self.assertTrue(any("requires verify_hashes" in reason for reason in inventory["blocked_reasons"]))

    def test_cli_rejects_verify_all_hashes_without_verify_hashes(self) -> None:
        with self.assertRaisesRegex(SystemExit, "--verify-all-hashes requires --verify-hashes"):
            preflight_cli(
                [
                    "--profile",
                    "fixture",
                    "--root-id",
                    "ig",
                    "--map-root",
                    f"ig={self.repo_root / 'copied' / 'ig'}",
                    "--mode",
                    "validate_destination",
                    "--destination-path",
                    str(self.repo_root / "copied" / "ig"),
                    "--verify-all-hashes",
                ]
            )

    def test_cli_and_api_parse_equivalent_validation_fields(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        with mock.patch.dict(os.environ, {"LIBRARY_MANAGER_CONFIG": str(self.config_path)}, clear=False):
            client = TestClient(create_app())
            api_response = client.post(
                "/roots/ig/relocation/validate-destination?profile=fixture",
                json={
                    "new_base_path": str(destination / "ig"),
                    "max_samples": 2,
                    "filesystem_check_limit": 2,
                    "hash_sample_limit": 1,
                    "verify_hashes": True,
                },
            )
            self.assertEqual(api_response.status_code, 200)
            api_data = api_response.json()["data"]
            stdout = self._run_cli(
                [
                    "--profile",
                    "fixture",
                    "--root-id",
                    "ig",
                    "--map-root",
                    f"ig={destination / 'ig'}",
                    "--mode",
                    "validate_destination",
                    "--destination-path",
                    str(destination / "ig"),
                    "--sample-limit",
                    "2",
                    "--filesystem-check-limit",
                    "2",
                    "--hash-sample-limit",
                    "1",
                    "--verify-hashes",
                    "--summary",
                ]
            )
        cli_data = json.loads(stdout)
        self.assertEqual(api_data["status"], cli_data["status"])
        self.assertEqual(api_data["destination_validation_requested"], cli_data["destination_validation_requested"])
        self.assertEqual(api_data["destination_checked_count"], cli_data["destination_checked_count"])
        self.assertEqual(api_data["destination_hash_checked_count"], cli_data["destination_hash_checked_count"])

    def test_missing_relative_paths_and_unicode_names_are_preserved(self) -> None:
        inventory = self.service.inventory(root_ids=["ig"], sample_limit=10, filesystem_check_limit=10)
        self.assertGreaterEqual(inventory["relative_path_missing_count"], 1)
        sample = next(row for row in next(row for row in inventory["root_summaries"] if row["root_id"] == "ig")["sample_rows"] if row["file_id"] == 103)
        self.assertEqual(sample["relative_path"], "unicode\\unicode_ñ.jpg")
        self.assertEqual(sample["file_id"], 103)

    def test_no_database_or_source_writes_occur(self) -> None:
        before = self._count("files")
        inventory = self.service.inventory(root_ids=["ig"], sample_limit=5, filesystem_check_limit=5)
        after = self._count("files")
        self.assertEqual(before, after)
        self.assertTrue(inventory["read_only"])
        self.assertFalse(inventory["database_written"])

    def test_markdown_and_json_reports_are_writable_and_redacted(self) -> None:
        inventory = self.service.inventory(root_ids=["ig"], sample_limit=5, filesystem_check_limit=5)
        output_md = self.repo_root / "reports" / "relocation_preflight.md"
        output_json = self.repo_root / "reports" / "relocation_preflight.json"
        from library_manager.relocation_preflight import render_markdown, write_report

        write_report(inventory, output_md, "md")
        write_report(inventory, output_json, "json")
        self.assertTrue(output_md.exists())
        self.assertTrue(output_json.exists())
        markdown = output_md.read_text(encoding="utf-8")
        payload = json.loads(output_json.read_text(encoding="utf-8"))
        self.assertIn("# Relocation Preflight", markdown)
        self.assertEqual(payload["inventory_type"], "relocation_preflight")
        self.assertNotIn("working_sets", markdown)
        self.assertIn("ig", render_markdown(inventory))

    def test_destination_escape_is_blocked_before_filesystem_access(self) -> None:
        self._execute_sql(
            """
            UPDATE files
            SET relative_path = ?, parent_folder = ?, filename = ?
            WHERE file_id = ?
            """,
            ("folder\\..\\..\\outside.jpg", "folder", "outside.jpg", 104),
        )
        self.assertFalse(self.service._is_safe_relative_path("folder\\..\\..\\outside.jpg"))
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(self.repo_root / "copied" / "ig")},
            destination_path=str(self.repo_root / "copied" / "ig"),
            sample_limit=5,
            filesystem_check_limit=5,
        )
        self.assertFalse(inventory["destination_validation_complete"])

    def test_missing_destination_hashes_are_reported_as_unavailable(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        missing_file = destination / "ig" / "shared" / "dup.jpg"
        missing_file.unlink()
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            sample_limit=5,
            filesystem_check_limit=5,
            verify_hashes=True,
        )
        self.assertFalse(inventory["destination_validation_complete"])
        self.assertGreaterEqual(inventory["sampled_hash_unavailable_count"], 1)
        self.assertIsNone(inventory["destination_hash_match_count"])

    def test_missing_asset_hashes_return_structured_unavailable_evidence(self) -> None:
        service = self._service_without_asset_hashes()
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        inventory = service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            verify_hashes=True,
            verify_all_hashes=True,
            allow_large_validation=True,
        )
        self.assertTrue(inventory["destination_validation_complete"])
        self.assertGreaterEqual(inventory["destination_hash_unavailable_count"], 1)
        self.assertEqual(inventory["destination_hash_checked_count"], 0)

    def test_non_sha_hash_rows_are_ignored_for_expected_sha256(self) -> None:
        self._execute_sql(
            """
            INSERT INTO asset_hashes (
                file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (104, "md5", "1234567890abcdef1234567890abcdef", 10, 10_000, "2026-07-15T00:00:00Z", "ok", None),
        )
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            sample_limit=5,
            filesystem_check_limit=5,
            verify_hashes=True,
        )
        self.assertGreaterEqual(inventory["sampled_hash_unavailable_count"], 1)
        self.assertIsNone(inventory["destination_hash_match_count"])

    def test_exact_limit_sampling_is_not_marked_capped(self) -> None:
        inventory = self.service.inventory(root_ids=["ig"], sample_limit=4, filesystem_check_limit=4)
        self.assertTrue(inventory["source_assessment_complete"])
        self.assertFalse(inventory["source_assessment_is_sampled"])
        self.assertFalse(inventory["processing_capped"])

    def test_multi_root_destination_validation_is_blocked(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        shutil.copytree(self.erome2_root, destination / "erome2", dirs_exist_ok=True)
        inventory = self.service.inventory(
            root_ids=["ig", "erome2"],
            proposed_root_paths={
                "ig": str(destination / "ig"),
                "erome2": str(destination / "erome2"),
            },
            destination_path=str(destination / "ig"),
            sample_limit=5,
            filesystem_check_limit=5,
            mode="validate_destination",
        )
        self.assertEqual(inventory["status"], "blocked")
        self.assertTrue(any("exactly one logical root" in reason for reason in inventory["blocked_reasons"]))

    def test_verify_all_hashes_runs_in_bounded_chunks(self) -> None:
        destination = self.repo_root / "copied"
        shutil.copytree(self.ig_root, destination / "ig", dirs_exist_ok=True)
        inventory = self.service.inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination / "ig")},
            destination_path=str(destination / "ig"),
            verify_hashes=True,
            verify_all_hashes=True,
            allow_large_validation=True,
        )
        self.assertTrue(inventory["destination_validation_complete"])
        self.assertLessEqual(inventory["query_counts"]["destination_database_lookup"], 4)
        self.assertLessEqual(len(inventory["destination_sample_rows"]), 25)

    def _config(self) -> AppConfig:
        payload = {
            "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
            "paths": {"reports_dir": str(self.repo_root / "reports")},
            "library_roots": [
                {"root_id": "working_sets", "name": "working_sets", "path": str(self.working_sets), "role": "library", "enabled": True, "order": 0},
                {"root_id": "ig", "name": "ig", "path": str(self.ig_root), "role": "library", "enabled": True, "order": 1},
                {"root_id": "decided_good", "name": "decided_good", "path": str(self.decided_good_root), "role": "library", "enabled": True, "order": 2},
                {"root_id": "decided_people", "name": "decided_people", "path": str(self.decided_people_root), "role": "library", "enabled": True, "order": 3},
                {"root_id": "erome2", "name": "erome2", "path": str(self.erome2_root), "role": "library", "enabled": True, "order": 4},
                {"root_id": "erome_new", "name": "erome_new", "path": str(self.erome_new_root), "role": "library", "enabled": True, "order": 5},
            ],
            "providers": [],
        }
        return AppConfig.from_dict(payload)

    def _write_config(self) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                    "paths": {"reports_dir": str(self.repo_root / "reports")},
                    "library_roots": [
                        {"root_id": "working_sets", "name": "working_sets", "path": str(self.working_sets), "role": "library", "enabled": True, "order": 0},
                        {"root_id": "ig", "name": "ig", "path": str(self.ig_root), "role": "library", "enabled": True, "order": 1},
                        {"root_id": "decided_good", "name": "decided_good", "path": str(self.decided_good_root), "role": "library", "enabled": True, "order": 2},
                        {"root_id": "decided_people", "name": "decided_people", "path": str(self.decided_people_root), "role": "library", "enabled": True, "order": 3},
                        {"root_id": "erome2", "name": "erome2", "path": str(self.erome2_root), "role": "library", "enabled": True, "order": 4},
                        {"root_id": "erome_new", "name": "erome_new", "path": str(self.erome_new_root), "role": "library", "enabled": True, "order": 5},
                    ],
                    "providers": [],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    def _seed_db(self, db_path: Path) -> None:
        with closing(sqlite3.connect(db_path)) as conn:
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
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT UNIQUE NOT NULL,
                    root_name TEXT,
                    relative_path TEXT,
                    parent_folder TEXT,
                    filename TEXT,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER DEFAULT 0,
                    read_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER,
                    hash_algorithm TEXT,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            roots = [
                ("working_sets", str(self.working_sets), "library", 0, 1, 0, 0, 0, "2026-07-15T00:00:00Z"),
                ("ig", str(self.legacy_ig_root_evidence), "library", 1, 1, 0, 0, 0, "2026-07-15T00:00:00Z"),
                ("erome2", str(self.erome2_root), "library", 2, 1, 0, 0, 0, "2026-07-15T00:00:00Z"),
            ]
            conn.executemany(
                """
                INSERT INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                roots,
            )
            ig_dup = self.ig_root / "shared" / "dup.jpg"
            parent_dup = self.working_sets / "shared" / "dup.jpg"
            erome_dup = self.erome2_root / "shared" / "dup.jpg"
            unicode_path = self.ig_root / "unicode" / "unicode_ñ.jpg"
            unreadable_path = self.ig_root / "readable" / "unreadable.jpg"
            nested_path = self.ig_root / "nested" / "nested_keep.jpg"
            missing_path = self.ig_root / "missing" / "missing.jpg"
            rows = [
                (101, str(parent_dup), "working_sets", "shared\\dup.jpg", "shared", "dup.jpg", parent_dup.stat().st_size, parent_dup.stat().st_mtime_ns, 0, None),
                (102, str(ig_dup), "ig", "shared\\dup.jpg", "shared", "dup.jpg", ig_dup.stat().st_size, ig_dup.stat().st_mtime_ns, 0, None),
                (103, str(unicode_path), "ig", "unicode\\unicode_ñ.jpg", "unicode", "unicode_ñ.jpg", unicode_path.stat().st_size, unicode_path.stat().st_mtime_ns, 0, None),
                (104, str(missing_path), "ig", "", "", "missing.jpg", 10, 10_000, 0, None),
                (105, str(unreadable_path), "ig", "readable\\unreadable.jpg", "readable", "unreadable.jpg", unreadable_path.stat().st_size, unreadable_path.stat().st_mtime_ns, 0, None),
                (106, str(nested_path), "erome2", "shared\\dup.jpg", "nested", "other.jpg", nested_path.stat().st_size, nested_path.stat().st_mtime_ns, 0, None),
            ]
            conn.executemany(
                """
                INSERT INTO files (
                    file_id, path, root_name, relative_path, parent_folder, filename, size_bytes, mtime_ns, missing, read_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.executemany(
                """
                INSERT INTO asset_hashes (
                    file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (101, "sha256", self._sha256(parent_dup), parent_dup.stat().st_size, parent_dup.stat().st_mtime_ns, "2026-07-15T00:00:00Z", "ok", None),
                    (102, "sha256", self._sha256(ig_dup), ig_dup.stat().st_size, ig_dup.stat().st_mtime_ns, "2026-07-15T00:00:00Z", "ok", None),
                    (103, "sha256", "1234", unicode_path.stat().st_size, unicode_path.stat().st_mtime_ns, "2026-07-15T00:00:00Z", "ok", None),
                    (104, "sha256", "", 10, 10_000, "2026-07-15T00:00:00Z", "ok", None),
                    (105, "sha256", self._sha256(unreadable_path), unreadable_path.stat().st_size, unreadable_path.stat().st_mtime_ns, "2026-07-15T00:00:00Z", "failed", "decode error"),
                    (9999, "sha256", self._sha256(self.working_sets / "shared" / "dup.jpg"), 9, 9_000, "2026-07-15T00:00:00Z", "ok", None),
                ],
            )
            conn.commit()

    def _run_cli(self, args: list[str]) -> str:
        previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        try:
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                code = preflight_cli(args)
            self.assertEqual(code, 0)
            stdout.seek(0)
            return stdout.read()
        finally:
            if previous is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous

    def _patched_access(self, path: os.PathLike[str] | str, mode: int) -> bool:
        if str(path).endswith("unreadable.jpg"):
            return False
        return self._os_access(path, mode)

    def _write_bytes(self, path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    def _sha256(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _count(self, table: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _execute_sql(self, sql: str, params: tuple[object, ...] = ()) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(sql, params)
            conn.commit()

    def _service_without_asset_hashes(self) -> RelocationService:
        db_path = self.repo_root / "no_asset_hashes.sqlite"
        shutil.copy2(self.db_path, db_path)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TABLE asset_hashes")
            conn.commit()
        return RelocationService(ReadOnlySQLite(db_path), config=self._config())


if __name__ == "__main__":
    unittest.main()
