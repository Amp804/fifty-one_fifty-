from __future__ import annotations

import json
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
        self.db = ReadOnlySQLite(self.db_path)

    def tearDown(self) -> None:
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

    def test_markdown_summary_is_redacted_and_includes_key_sections(self) -> None:
        inventory = collect_inventory(self.db, repo_root=REPO_ROOT)
        markdown = render_markdown(inventory)
        self.assertIn("## Folder Manifest Draft", markdown)
        self.assertIn("## Draft SQLite Table/View Options", markdown)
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
        self.assertEqual(ig_summary["folder_count"], 2)
        self.assertEqual(ig_summary["metadata_field_keys"], ["Keywords", "Subject", "XPKeywords"])
        self.assertIn("metadata_fields", ig_summary["sample_folder_fields"])
        self.assertEqual(ig_summary["metadata_field_key_counts"]["Keywords"], 1)
        self.assertEqual(ig_summary["scan_root"], "<working_sets>\\ig")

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


if __name__ == "__main__":
    unittest.main()
