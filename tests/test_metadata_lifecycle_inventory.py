from __future__ import annotations

import json
import gc
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.metadata_lifecycle_inventory import collect_inventory, render_markdown, write_inventory_reports
from tools.inventory_metadata_lifecycle import main as inventory_main


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"
REPO_ROOT = Path(__file__).resolve().parents[1]


class MetadataLifecycleInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self._ensure_asset_hashes_table()
        self.db = ReadOnlySQLite(self.db_path)

    def tearDown(self) -> None:
        self.db = None  # type: ignore[assignment]
        gc.collect()
        self.tmp.cleanup()

    def test_inventory_reports_current_metadata_and_gaps(self) -> None:
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        sources = {row["name"] for row in inventory["metadata_source_map"]}
        self.assertIn("image_tags", sources)
        self.assertIn("identity_aliases", sources)
        self.assertIn("v_person_label_overrides_core_wide", sources)
        self.assertIn("canonical_tags", {row["name"] for row in inventory["tag_storage_map"]})
        self.assertTrue(any("asset/location history" in item for item in inventory["lifecycle_gap_report"]))
        self.assertTrue(inventory["objects"]["image_tags"]["exists"])
        self.assertFalse(inventory["objects"].get("canonical_tags", {}).get("exists"))
        self.assertTrue(inventory["image_tag_provenance"])
        self.assertTrue(inventory["identity_link_provenance"])
        self.assertEqual(inventory["ig_folder_index"]["status"], "not_supplied")
        self.assertIn("distinct_files_with_exact_hashes", inventory["hash_coverage"])
        self.assertEqual(inventory["hash_coverage"]["status"], "present")
        self.assertIn("assessment", inventory["relocation_readiness"])

    def test_markdown_summary_is_redacted_and_includes_key_sections(self) -> None:
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        markdown = render_markdown(inventory)
        self.assertIn("## Folder Manifest Draft", markdown)
        self.assertIn("## Draft SQLite Table/View Options", markdown)
        self.assertIn("## Tag Provenance", markdown)
        self.assertIn("## Identity-Link Provenance", markdown)
        self.assertIn("## Relocation Readiness", markdown)
        self.assertIn("status: `not_supplied`", markdown)
        self.assertNotIn(r"G:\photo_data\working_sets", markdown)
        self.assertNotIn(r"G:\Programs\scripts\library_index", markdown)
        self.assertIn("<working_sets>", markdown)

    def test_ig_folder_index_like_fixture_is_parsed(self) -> None:
        ig_index = Path(self.tmp.name) / "ig_folder_index.json"
        ig_index.write_text(
            json.dumps(
                {
                    "schema_version": "ig_folder_index.v1",
                    "generated_at_utc": "2026-07-12T00:00:00Z",
                    "scan_root": r"G:\photo_data\working_sets\ig",
                    "statistics": {
                        "supported_image_count": 3,
                        "metadata_rows": 2,
                        "metadata_matched_images": 2,
                        "folders_with_direct_tags": 1,
                        "total_direct_tagged_images": 2,
                    },
                    "folders": [
                        {
                            "folder_name": "ig",
                            "folder_path": r"G:\photo_data\working_sets\ig",
                            "relative_path": "",
                            "parent_relative_path": None,
                            "depth": 0,
                            "metadata_fields": {},
                        },
                        {
                            "folder_name": "joialexandri",
                            "folder_path": r"G:\photo_data\working_sets\ig\joialexandri",
                            "relative_path": "joialexandri",
                            "parent_relative_path": "",
                            "depth": 1,
                            "metadata_fields": {"Keywords": ["portrait"], "Subject": ["favorite"], "XPKeywords": ["tag1"]},
                        },
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT, ig_folder_index_path=ig_index)
        ig_summary = inventory["ig_folder_index"]
        self.assertEqual(ig_summary["schema_version"], "ig_folder_index.v1")
        self.assertEqual(ig_summary["status"], "present")
        self.assertEqual(ig_summary["folder_count"], 2)
        self.assertEqual(ig_summary["metadata_field_keys"], ["Keywords", "Subject", "XPKeywords"])
        self.assertIn("metadata_fields", ig_summary["sample_folder_fields"])
        self.assertEqual(ig_summary["metadata_field_key_counts"]["Keywords"], 1)
        self.assertEqual(ig_summary["scan_root"], "<working_sets>\\ig")

    def test_inventory_reports_measured_relocation_hash_and_provenance_gaps(self) -> None:
        baseline = collect_inventory(self.db, repo_root=REPO_ROOT)
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            file_rows = conn.execute(
                "SELECT file_id, root_name, relative_path FROM files ORDER BY file_id LIMIT 5"
            ).fetchall()
            hash_rows = conn.execute(
                "SELECT hash_id, file_id FROM asset_hashes ORDER BY file_id LIMIT 3"
            ).fetchall()
            identity_id = int(conn.execute("SELECT identity_id FROM identities ORDER BY identity_id LIMIT 1").fetchone()[0])
            target_file_id = int(file_rows[4]["file_id"])
            conn.execute(
                "UPDATE files SET root_name = '', relative_path = '' WHERE file_id = ?",
                (int(file_rows[0]["file_id"]),),
            )
            conn.execute(
                "UPDATE files SET relative_path = '' WHERE file_id = ?",
                (int(file_rows[1]["file_id"]),),
            )
            conn.execute(
                "UPDATE files SET root_name = ?, relative_path = ? WHERE file_id = ?",
                ("missing_root", "orphan/example.jpg", int(file_rows[2]["file_id"])),
            )
            conn.execute(
                "UPDATE files SET root_name = ?, relative_path = ? WHERE file_id = ?",
                (file_rows[4]["root_name"], file_rows[4]["relative_path"], int(file_rows[3]["file_id"])),
            )
            conn.execute(
                "UPDATE asset_hashes SET content_hash = NULL WHERE hash_id = ?",
                (int(hash_rows[0]["hash_id"]),),
            )
            conn.execute(
                "UPDATE asset_hashes SET content_hash = ? WHERE hash_id = ?",
                ("not-a-real-hash", int(hash_rows[1]["hash_id"])),
            )
            conn.execute(
                "UPDATE asset_hashes SET file_id = ?, content_hash = ? WHERE hash_id = ?",
                (999999, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", int(hash_rows[2]["hash_id"])),
            )
            conn.execute(
                """
                INSERT INTO image_tags (
                    file_id, tag, tag_norm, tag_type, source, confidence, is_manual, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_file_id,
                    "custom_provenance_tag",
                    "custom_provenance_tag",
                    "quality",
                    "unexpected_source",
                    1.0,
                    1,
                    "2026-07-12T00:00:00Z",
                    "2026-07-12T00:00:00Z",
                ),
            )
            conn.execute(
                """
                INSERT INTO file_identity_links (
                    file_id, identity_id, link_type, source, confidence, face_similarity, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_file_id,
                    identity_id,
                    "curated_override",
                    "unexpected_identity_source",
                    0.25,
                    0.0,
                    "unexpected provenance test row",
                    "2026-07-12T00:00:00Z",
                    "2026-07-12T00:00:00Z",
                ),
            )
            conn.commit()

        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        relocation = inventory["relocation_readiness"]
        hash_coverage = inventory["hash_coverage"]
        tag_provenance = inventory["image_tag_provenance"]
        link_provenance = inventory["identity_link_provenance"]

        self.assertEqual(relocation["total_files"], baseline["relocation_readiness"]["total_files"])
        self.assertEqual(relocation["files_with_root_name"], baseline["relocation_readiness"]["files_with_root_name"] - 1)
        self.assertEqual(relocation["files_with_relative_path"], baseline["relocation_readiness"]["files_with_relative_path"] - 2)
        self.assertEqual(relocation["absolute_path_only_files"], baseline["relocation_readiness"]["absolute_path_only_files"] + 1)
        self.assertEqual(relocation["missing_root_references"], baseline["relocation_readiness"]["missing_root_references"] + 1)
        self.assertGreaterEqual(relocation["duplicate_root_relative_collision_keys"], 1)
        self.assertEqual(hash_coverage["missing_or_blank_hash_rows"], baseline["hash_coverage"]["missing_or_blank_hash_rows"] + 1)
        self.assertEqual(hash_coverage["invalid_hash_rows"], baseline["hash_coverage"]["invalid_hash_rows"] + 1)
        self.assertEqual(hash_coverage["orphan_hash_rows"], baseline["hash_coverage"]["orphan_hash_rows"] + 1)
        self.assertEqual(
            hash_coverage["distinct_files_with_exact_hashes"],
            baseline["hash_coverage"]["distinct_files_with_exact_hashes"] - 3,
        )
        self.assertLess(hash_coverage["coverage_percent"], baseline["hash_coverage"]["coverage_percent"])
        self.assertEqual(relocation["files_with_stable_exact_hashes"], hash_coverage["distinct_files_with_exact_hashes"])
        self.assertTrue(any(row.get("source") == "unexpected_source" and row.get("tag_type") == "quality" and row.get("is_manual") == 1 for row in tag_provenance))
        self.assertTrue(any(row.get("source") == "unexpected_identity_source" and row.get("link_type") == "curated_override" for row in link_provenance))
        self.assertTrue(relocation["blockers"])
        self.assertTrue(hash_coverage["warnings"])

    def test_inventory_handles_missing_asset_hashes_table(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        db = None
        try:
            db_path = Path(tmp.name) / "no_hashes.sqlite"
            shutil.copy2(FIXTURE, db_path)
            db = ReadOnlySQLite(db_path)
            inventory = collect_inventory(db, repo_root=REPO_ROOT)
            hash_coverage = inventory["hash_coverage"]
            self.assertEqual(hash_coverage["status"], "missing_table")
            self.assertEqual(hash_coverage["distinct_files_with_exact_hashes"], 0)
            self.assertEqual(hash_coverage["coverage_percent"], 0.0)
            self.assertTrue(hash_coverage["blockers"])
            self.assertTrue(hash_coverage["warnings"])
            self.assertEqual(inventory["relocation_readiness"]["files_with_stable_exact_hashes"], 0)
            output_root = Path(tmp.name) / "reports"
            code = inventory_main(
                [
                    "--db-path",
                    str(db_path),
                    "--output-root",
                    str(output_root),
                    "--report-basename",
                    "missing_hashes",
                    "--summary",
                ]
            )
            self.assertEqual(code, 0)
            payload = json.loads((output_root / "missing_hashes.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["hash_coverage"]["status"], "missing_table")
        finally:
            db = None
            gc.collect()
            tmp.cleanup()

    def test_inventory_detects_group_and_per_file_override_views_when_present(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(
                """
                CREATE VIEW v_person_label_overrides_core_wide AS
                SELECT 1 AS person_instance_id, 'override' AS posture_override;

                CREATE VIEW v_person_label_history AS
                SELECT 'person_label_assertions' AS origin_table, 1 AS origin_id, 1 AS person_instance_id;

                CREATE VIEW v_person_labels_resolved AS
                SELECT 1 AS person_instance_id, 1 AS file_id, 1 AS candidate_id, 'standing' AS posture_label, 1 AS has_override;
                """
            )
            conn.commit()
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        self.assertTrue(inventory["objects"]["v_person_label_overrides_core_wide"]["exists"])
        self.assertTrue(inventory["objects"]["v_person_label_history"]["exists"])
        self.assertTrue(inventory["objects"]["v_person_labels_resolved"]["exists"])

    def test_cli_writes_json_and_markdown_reports_without_db_writes(self) -> None:
        before = self._count("files")
        output_root = Path(self.tmp.name) / "reports"
        code = inventory_main(
            [
                "--db-path",
                str(self.db_path),
                "--output-root",
                str(output_root),
                "--report-basename",
                "inventory",
                "--summary",
            ]
        )
        after = self._count("files")
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        json_path = output_root / "inventory.json"
        md_path = output_root / "inventory.md"
        self.assertTrue(json_path.exists())
        self.assertTrue(md_path.exists())
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["inventory_type"], "metadata_lifecycle_inventory")
        self.assertIn("folder_manifest_draft", payload)
        self.assertIn("draft_sqlite_table_options", payload)
        self.assertEqual(payload["ig_folder_index"]["status"], "not_supplied")
        self.assertIn("image_tag_provenance", payload)
        self.assertIn("identity_link_provenance", payload)
        self.assertIn("algorithm_counts", payload["hash_coverage"])

    def test_read_only_queries_are_used(self) -> None:
        before = self._count("sqlite_schema")
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        after = self._count("sqlite_schema")
        self.assertEqual(before, after)
        self.assertTrue(inventory["database"]["query_only"])
        for entry in self.db.query_log:
            normalized = " ".join(entry.sql.lower().split())
            self.assertTrue(normalized.startswith(("select", "with", "pragma")), normalized)

    def test_code_path_dependencies_are_redacted(self) -> None:
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        dependencies = inventory["code_path_dependencies"]
        self.assertTrue(dependencies)
        self.assertTrue(any(item["path"].endswith("tools\\create_synthetic_fixture.py") or item["path"].endswith("tools/create_synthetic_fixture.py") for item in dependencies))
        self.assertTrue(all(r"G:\photo_data\working_sets" not in item["snippet"] for item in dependencies))

    def _count(self, table: str) -> int:
        with sqlite3.connect(self.db_path) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _ensure_asset_hashes_table(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'asset_hashes'"
            ).fetchone()
            if not has_table:
                conn.execute(
                    """
                    CREATE TABLE asset_hashes (
                        hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        file_id INTEGER NOT NULL,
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
                rows = conn.execute("SELECT file_id FROM files ORDER BY file_id").fetchall()
                for row in rows:
                    file_id = int(row["file_id"])
                    conn.execute(
                        """
                        INSERT INTO asset_hashes (
                            file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                        ) VALUES (?, ?, ?, NULL, NULL, ?, ?, NULL)
                        """,
                        (
                            file_id,
                            "sha256",
                            f"{file_id:064x}",
                            "2026-07-12T00:00:00Z",
                            "ok",
                        ),
                    )
            conn.commit()


if __name__ == "__main__":
    unittest.main()
