from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from library_manager.tag_audit.proposals import build_candidate
from library_manager.tag_audit.reports import write_run_reports
from library_manager.tag_audit.rules import get_profile


class TagAuditReportTests(unittest.TestCase):
    def test_reports_are_generated_without_embedded_images(self) -> None:
        row = {
            "file_id": 10,
            "logical_root": "erome2",
            "relative_path": r"idk\black\candidate.jpg",
            "folder_path": r"idk\black",
            "filename": "candidate.jpg",
            "existing_tags": [],
            "existing_aliases": [],
        }
        candidate = build_candidate(row, get_profile("non_ig_black_metadata_gap"))
        self.assertIsNotNone(candidate)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_run_reports(
                [candidate],
                Path(tmp),
                run_key="fixture_run",
                export_html=True,
                export_csv=True,
                export_json=True,
            )
            for path in paths.values():
                self.assertTrue(path.exists())
            html = paths["review_html"].read_text(encoding="utf-8").lower()
            self.assertNotIn("<img", html)
            self.assertIn("weak", html)

            with paths["proposals_csv"].open(newline="", encoding="utf-8") as handle:
                proposals = list(csv.DictReader(handle))
            self.assertEqual(proposals[0]["auto_apply_allowed"], "0")

            evidence = json.loads(paths["evidence_json"].read_text(encoding="utf-8"))
            self.assertTrue(any(row["evidence_type"] == "weak_folder_name" for row in evidence))


if __name__ == "__main__":
    unittest.main()
