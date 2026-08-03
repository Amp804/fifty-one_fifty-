from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.config import AppConfig, ProviderConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.providers.registry import ProviderRegistry
from library_manager.providers.routing import routing_preview
from library_manager.relocation.service import RelocationPreviewRequest, RelocationService


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class ProviderTests(unittest.TestCase):
    def test_local_ollama_disabled_by_default_but_configured(self) -> None:
        registry = ProviderRegistry(AppConfig.defaults())
        provider = registry.get("local_ollama")
        self.assertIsNotNone(provider)
        info = provider.describe()
        self.assertFalse(info.enabled)
        self.assertTrue(info.configured)
        self.assertTrue(info.local)
        self.assertTrue(info.capabilities.text_generation)

    def test_cloud_provider_missing_api_key_is_disabled(self) -> None:
        os.environ.pop("LIBRARY_MANAGER_TEST_PROVIDER_KEY", None)
        config = AppConfig(
            providers=[
                ProviderConfig(
                    provider_id="cloud_test",
                    provider_type="openai_compatible",
                    enabled=True,
                    base_url="https://example.invalid/v1",
                    api_key_env="LIBRARY_MANAGER_TEST_PROVIDER_KEY",
                    local=False,
                )
            ]
        )
        info = ProviderRegistry(config).get("cloud_test").describe()
        self.assertFalse(info.enabled)
        self.assertFalse(info.api_key_present)

    def test_routing_preview_redacts_paths_and_bounds_images(self) -> None:
        preview = routing_preview(
            {
                "policy_id": "cloud_preview_only",
                "provider_id": "cloud_openai_compatible",
                "text": r"look at G:\photo_data\working_sets\ig\a\b.jpg",
                "images": [{"file_id": 1, "absolute_path": r"G:\photo_data\a.jpg"} for _ in range(10)],
            },
            registry=ProviderRegistry(AppConfig.defaults()),
        )
        self.assertIn("<redacted_path>", preview["would_send"]["text"])
        self.assertLessEqual(len(preview["would_send"]["images"]), 4)
        self.assertEqual(preview["provisional_result_status"], "preview_only")

    def test_provider_api_routes(self) -> None:
        client = TestClient(create_app())
        providers = client.get("/providers")
        self.assertEqual(providers.status_code, 200)
        self.assertTrue(providers.json()["ok"])
        policies = client.get("/routing/policies")
        self.assertEqual(policies.status_code, 200)
        preview = client.post("/routing/preview", json={"text": r"G:\secret\file.jpg"})
        self.assertEqual(preview.status_code, 200)
        self.assertIn("<redacted_path>", preview.json()["data"]["would_send"]["text"])


class RelocationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.tmp.name).resolve()
        self.config_path = self.temp_root / "config.json"
        self.current_root = self.temp_root / "configured_K_equivalent" / "ig"
        self.current_root.mkdir(parents=True)
        config_payload = {
            "database": {"production_path": str(FIXTURE), "fixture_path": str(FIXTURE)},
            "library_roots": [
                {
                    "root_id": "ig",
                    "name": "ig",
                    "database_root_name": "ig",
                    "path": str(self.current_root),
                    "role": "library",
                    "enabled": True,
                }
            ],
        }
        self.config_path.write_text(json.dumps(config_payload), encoding="utf-8")
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self.service = RelocationService(ReadOnlySQLite(FIXTURE), config=AppConfig.from_dict(config_payload))

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def test_root_locations_and_readiness(self) -> None:
        locations = self.service.root_locations("ig")
        self.assertGreaterEqual(len(locations["locations"]), 2)
        self.assertEqual(locations["current_path"], str(self.current_root))
        self.assertEqual(locations["current_filesystem_root"], str(self.current_root))
        self.assertEqual(locations["current_path_source"], "configuration")
        self.assertTrue(locations["current_path_authoritative"])
        self.assertEqual(locations["database_root_path_evidence"], r"G:\photo_data\working_sets\ig")
        self.assertEqual(locations["database_path_evidence_role"], "legacy_root_identity_evidence")
        self.assertFalse(locations["database_root_evidence"]["authoritative_current"])
        self.assertFalse(locations["database_path_matches_configured_current"])
        self.assertTrue(locations["root_identity_proven"])
        self.assertTrue(locations["current_resolution_available"])
        self.assertTrue(all(not row["authoritative_current"] for row in locations["locations"]))
        self.assertTrue(
            any(row["recorded_location_status"] == "current" for row in locations["locations"])
        )
        readiness = self.service.relocation_readiness("ig")
        self.assertFalse(readiness["ready_for_apply"])
        self.assertTrue(readiness["stable_id_checks"]["file_ids_preserved"])
        self.assertEqual(readiness["current_path"], str(self.current_root))
        self.assertEqual(readiness["database_root_path_evidence"], r"G:\photo_data\working_sets\ig")
        self.assertTrue(readiness["root_identity_proven"])
        self.assertTrue(readiness["current_resolution_available"])

    def test_relocation_preview_preserves_stable_evidence(self) -> None:
        preview = self.service.relocation_preview(
            "ig",
            RelocationPreviewRequest(
                new_base_path=r"H:\image_library\ig",
                destination_files=[r"joialexandri\img_001.jpg"],
                destination_collisions=[r"joialexandri\img_001_copy.jpg"],
                max_samples=5,
            ),
        )
        self.assertFalse(preview["apply_enabled"])
        self.assertTrue(preview["preserves_relative_paths"])
        self.assertTrue(preview["regenerates_absolute_paths"])
        self.assertGreaterEqual(preview["collision_count"], 1)
        self.assertIn(r"H:\image_library\ig", preview["samples"][0]["new_absolute_path"])
        self.assertGreaterEqual(preview["stable_id_checks"]["face_embeddings_rows_for_root"], 1)
        self.assertGreaterEqual(preview["stable_id_checks"]["image_tags_rows_for_root"], 1)
        self.assertGreaterEqual(preview["stable_id_checks"]["asset_family_members_rows_for_root"], 1)
        self.assertGreaterEqual(preview["stable_id_checks"]["dataset_memberships_rows"], 1)
        self.assertGreaterEqual(preview["stable_id_checks"]["tombstones_rows"], 1)

    def test_relocation_api_routes(self) -> None:
        client = TestClient(create_app())
        locations = client.get("/roots/ig/locations?profile=fixture")
        self.assertEqual(locations.status_code, 200)
        location_data = locations.json()["data"]
        self.assertEqual(location_data["current_filesystem_root"], str(self.current_root))
        self.assertEqual(location_data["database_root_path_evidence"], r"G:\photo_data\working_sets\ig")
        self.assertTrue(location_data["root_identity_proven"])
        self.assertTrue(location_data["current_resolution_available"])
        response = client.get("/roots/ig/relocation-readiness?profile=fixture")
        self.assertEqual(response.status_code, 200)
        readiness_data = response.json()["data"]
        self.assertTrue(readiness_data["exists"])
        self.assertEqual(readiness_data["current_path"], str(self.current_root))
        self.assertEqual(readiness_data["current_path_source"], "configuration")
        self.assertTrue(readiness_data["current_path_authoritative"])
        self.assertFalse(readiness_data["database_path_matches_configured_current"])
        preview = client.post(
            "/roots/ig/relocation/preview?profile=fixture",
            json={"new_base_path": r"H:\image_library\ig", "max_samples": 2},
        )
        self.assertEqual(preview.status_code, 200)
        self.assertFalse(preview.json()["data"]["apply_enabled"])


if __name__ == "__main__":
    unittest.main()
