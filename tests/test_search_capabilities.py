from __future__ import annotations

from contextlib import closing
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.search_capabilities import search_capability_registry


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class SearchCapabilityInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ReadOnlySQLite(FIXTURE)

    def _registry(self) -> dict:
        return search_capability_registry(self.db)

    def _capabilities_by_id(self) -> dict[str, dict]:
        return {item["id"]: item for item in self._registry()["capabilities"]}

    def test_endpoint_returns_valid_registry(self) -> None:
        client = TestClient(create_app())
        response = client.get("/search/capabilities?profile=fixture")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertTrue(data["query_only"])
        self.assertGreaterEqual(data["summary"]["capability_count"], 70)
        self.assertEqual(data["registry_capability_count"], data["summary"]["capability_count"])
        self.assertEqual(
            data["execution_modes"],
            [
                "global_image_similarity_search",
                "outfit_similarity_search",
                "setting_similarity_search",
                "body_framing_search",
                "person_bbox_search",
                "full_body_candidate_search",
                "body_crop_candidate_search",
                "watermark_filter",
                "label_propagation_queue",
            ],
        )
        self.assertEqual(data["execution_mode_count"], len(data["execution_modes"]))
        self.assertEqual(data["summary"]["execution_mode_count"], data["execution_mode_count"])
        self.assertIn("pose_similarity_search", {item["id"] for item in data["capabilities"]})
        self.assertNotIn("pose_similarity_search", data["execution_modes"])
        ids = {item["id"] for item in data["capabilities"]}
        self.assertIn("same_identity_search", ids)
        self.assertIn("compatible_face_search", ids)
        self.assertIn("blur_score_filter", ids)
        self.assertIn("global_image_similarity_search", data["execution_modes"])

    def test_detail_endpoint_returns_single_capability(self) -> None:
        client = TestClient(create_app())
        response = client.get("/search/capabilities/compatible_face_search?profile=fixture")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["id"], "compatible_face_search")
        self.assertEqual(data["status"], "available")
        self.assertFalse(data["execution_supported"])
        self.assertEqual(data["execution_state"], "not_implemented")
        self.assertEqual(data["request_contract"]["anchor_input"], {"required": False, "one_of": []})
        missing = client.get("/search/capabilities/not_real?profile=fixture")
        self.assertEqual(missing.status_code, 404)

    def test_known_current_capabilities_are_available(self) -> None:
        items = self._capabilities_by_id()
        self.assertEqual(items["same_identity_search"]["status"], "available")
        self.assertEqual(items["compatible_face_search"]["status"], "available")
        self.assertEqual(items["root_search"]["status"], "available")
        self.assertEqual(items["exact_duplicate_search"]["status"], "available")
        self.assertIn("face_embeddings", items["compatible_face_search"]["available_fields"])

    def test_blocked_capabilities_include_missing_requirements(self) -> None:
        items = self._capabilities_by_id()
        for search_id in ("blur_score_filter", "watermark_filter", "pose_similarity_search"):
            self.assertEqual(items[search_id]["status"], "blocked")
            self.assertTrue(items[search_id]["missing_requirements"])
        self.assertTrue(any("image_quality_scores" in item for item in items["blur_score_filter"]["missing_requirements"]))
        self.assertFalse(items["pose_similarity_search"]["execution_supported"])
        self.assertEqual(items["pose_similarity_search"]["execution_state"], "deferred")
        self.assertFalse(items["pose_similarity_search"]["request_contract"]["can_estimate_without_scoring"])
        self.assertFalse(items["pose_similarity_search"]["request_contract"]["supports_large_search_preflight"])
        self.assertIn("pose similarity", items["pose_similarity_search"]["execution_reason"].lower())
        self.assertTrue(items["watermark_filter"]["request_contract"]["can_estimate_without_scoring"])
        self.assertTrue(items["watermark_filter"]["request_contract"]["supports_large_search_preflight"])

    def test_profile_dependent_capabilities_do_not_duplicate_execution_state_inside_request_contract(self) -> None:
        items = self._capabilities_by_id()
        watermark = items["watermark_filter"]
        self.assertEqual(watermark["status"], "blocked")
        self.assertEqual(watermark["execution_state"], "profile_dependent")
        self.assertNotIn("execution_state", watermark["request_contract"])
        self.assertNotIn("execution_reason", watermark["request_contract"])
        self.assertTrue(watermark["request_contract"]["can_estimate_without_scoring"])
        self.assertTrue(watermark["request_contract"]["supports_large_search_preflight"])

    def test_tag_audit_capabilities_reflect_missing_fixture_schema(self) -> None:
        items = self._capabilities_by_id()
        self.assertEqual(items["tag_gap_candidates"]["status"], "available")
        self.assertEqual(items["tag_audit_proposal_search"]["status"], "blocked")
        self.assertTrue(any("tag_audit_runs" in item for item in items["tag_audit_proposal_search"]["missing_requirements"]))

    def test_similarity_anchor_input_is_explicitly_one_of(self) -> None:
        items = self._capabilities_by_id()
        similarity = items["global_image_similarity_search"]["request_contract"]
        self.assertEqual(similarity["anchor_input"], {"required": True, "one_of": ["anchor_file_id", "anchor_path"]})
        self.assertIn("anchor_file_id", similarity["request_options"])
        self.assertIn("anchor_path", similarity["request_options"])
        self.assertNotIn("required_anchor_inputs", similarity)
        self.assertTrue(similarity["supports_offset"])
        self.assertEqual(similarity["bounded_result_window"]["requested_window"], "offset + limit")
        self.assertEqual(similarity["person_diversification"]["availability"], "available")
        self.assertEqual(
            similarity["person_diversification"]["authoritative_combinations"],
            [
                {"source": "manual", "link_type": "manual_confirmed"},
                {"source": "ig_parent_folder", "link_type": "home_folder_member"},
            ],
        )
        self.assertIn("At most one unassigned or ambiguous", similarity["person_diversification"]["unknown_policy"])
        self.assertIn("ambiguous", similarity["person_diversification"]["ambiguous_policy"])

        body_crop = items["body_crop_candidate_search"]["request_contract"]
        self.assertEqual(body_crop["body_crop_result_window"]["requested_window"], "offset + limit")
        self.assertIn("candidate_limit when supplied", body_crop["body_crop_result_window"]["effective_candidate_cap"])
        self.assertIn("blocked before", body_crop["body_crop_result_window"]["impossible_window_behavior"])

    def test_person_diversification_capability_reports_missing_profile_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "missing-identities.sqlite"
            shutil.copy2(FIXTURE, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("DROP TABLE identities")
                conn.commit()
            registry = search_capability_registry(ReadOnlySQLite(db_path))
        similarity = next(
            item for item in registry["capabilities"] if item["id"] == "global_image_similarity_search"
        )
        person = similarity["request_contract"]["person_diversification"]
        self.assertEqual(person["availability"], "unavailable")
        self.assertIn("unavailable", person["unavailable_reason"].lower())

    def test_person_diversification_capability_requires_recognized_authoritative_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "candidate-only.sqlite"
            shutil.copy2(FIXTURE, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("UPDATE file_identity_links SET source = 'model', link_type = 'model_candidate'")
                conn.commit()
            registry = search_capability_registry(ReadOnlySQLite(db_path))
        similarity = next(
            item for item in registry["capabilities"] if item["id"] == "global_image_similarity_search"
        )
        person = similarity["request_contract"]["person_diversification"]
        self.assertEqual(person["availability"], "unavailable")
        self.assertIn("No recognized authoritative", person["unavailable_reason"])

    def test_inventory_uses_read_only_queries(self) -> None:
        before = self.db.fetch_one("SELECT COUNT(*) AS n FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")["n"]
        registry = self._registry()
        after = self.db.fetch_one("SELECT COUNT(*) AS n FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")["n"]
        self.assertEqual(before, after)
        self.assertTrue(registry["query_only"])
        for entry in self.db.query_log:
            normalized = " ".join(entry.sql.lower().split())
            self.assertTrue(normalized.startswith(("select", "pragma")), normalized)


if __name__ == "__main__":
    unittest.main()
