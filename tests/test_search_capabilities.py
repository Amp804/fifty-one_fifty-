from __future__ import annotations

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
        ids = {item["id"] for item in data["capabilities"]}
        self.assertIn("same_identity_search", ids)
        self.assertIn("compatible_face_search", ids)
        self.assertIn("blur_score_filter", ids)

    def test_detail_endpoint_returns_single_capability(self) -> None:
        client = TestClient(create_app())
        response = client.get("/search/capabilities/compatible_face_search?profile=fixture")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["id"], "compatible_face_search")
        self.assertEqual(data["status"], "available")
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

    def test_tag_audit_capabilities_reflect_missing_fixture_schema(self) -> None:
        items = self._capabilities_by_id()
        self.assertEqual(items["tag_gap_candidates"]["status"], "available")
        self.assertEqual(items["tag_audit_proposal_search"]["status"], "blocked")
        self.assertTrue(any("tag_audit_runs" in item for item in items["tag_audit_proposal_search"]["missing_requirements"]))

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
