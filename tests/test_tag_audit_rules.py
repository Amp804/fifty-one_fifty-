from __future__ import annotations

import unittest

from library_manager.tag_audit.proposals import build_candidate
from library_manager.tag_audit.rules import get_profile, list_profiles, match_patterns


class TagAuditRuleTests(unittest.TestCase):
    def test_profiles_are_metadata_only(self) -> None:
        self.assertIn("non_ig_black_metadata_gap", list_profiles())
        for profile_name in list_profiles():
            config = get_profile(profile_name).to_config()
            self.assertTrue(config["safety"]["metadata_only"])
            self.assertFalse(config["safety"]["pixel_inference"])
            self.assertFalse(config["safety"]["cloud_vision"])
            self.assertFalse(config["safety"]["auto_apply"])

    def test_weak_folder_patterns_match_review_buckets(self) -> None:
        matches = match_patterns(r"unknown\various\black\image.jpg", ("unknown", "various"))
        self.assertEqual(set(matches), {"unknown", "various"})

    def test_black_folder_metadata_proposes_missing_tag(self) -> None:
        row = {
            "file_id": 1,
            "logical_root": "erome2",
            "relative_path": r"black\candidate.jpg",
            "folder_path": "black",
            "filename": "candidate.jpg",
            "existing_tags": [],
            "existing_aliases": [],
        }
        candidate = build_candidate(row, get_profile("non_ig_black_metadata_gap"))
        self.assertIsNotNone(candidate)
        proposal = candidate.proposals[0]
        self.assertEqual(proposal.operation, "suggest_add_tag")
        self.assertEqual(proposal.normalized_tag_value, "black")
        self.assertEqual(proposal.auto_apply_allowed, 0)

    def test_weak_folder_is_review_only(self) -> None:
        row = {
            "file_id": 2,
            "logical_root": "erome2",
            "relative_path": r"idk\black\candidate.jpg",
            "folder_path": r"idk\black",
            "filename": "candidate.jpg",
            "existing_tags": [],
            "existing_aliases": [],
        }
        candidate = build_candidate(row, get_profile("non_ig_black_metadata_gap"))
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.candidate_type, "weak_folder_review")
        self.assertTrue(all(proposal.operation == "suggest_review" for proposal in candidate.proposals))

    def test_blasian_metadata_proposes_paired_evidence_tags(self) -> None:
        row = {
            "file_id": 3,
            "logical_root": "decided",
            "relative_path": r"blasian\portrait.jpg",
            "folder_path": "blasian",
            "filename": "portrait.jpg",
            "existing_tags": [],
            "existing_aliases": [],
        }
        candidate = build_candidate(row, get_profile("blasian_metadata_gap"))
        self.assertIsNotNone(candidate)
        tags = {proposal.normalized_tag_value for proposal in candidate.proposals}
        self.assertIn("black", tags)
        self.assertIn("asian", tags)
        self.assertIn("blasian", tags)


if __name__ == "__main__":
    unittest.main()
