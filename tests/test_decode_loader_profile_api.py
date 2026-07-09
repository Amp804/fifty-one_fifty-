from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from library_manager.api.app import create_app
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.image_io.decode_report import list_decode_failures, summarize_decode_failures
from library_manager.image_io.loader import inspect_image
from library_manager.profiles.ig_folder import build_ig_folder_profile


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class DecodeFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ReadOnlySQLite(FIXTURE)

    def test_decode_failure_grouping_and_no_face_separation(self) -> None:
        rows = list_decode_failures(self.db)
        ids = {row["file_id"] for row in rows}
        self.assertIn(106, ids)
        self.assertIn(111, ids)
        self.assertNotIn(107, ids)
        summary = summarize_decode_failures(rows)
        self.assertEqual(summary["failed_all_core_pipelines"], 2)
        self.assertEqual(summary["heic_or_heif_failures"], 1)
        self.assertGreaterEqual(summary["by_pipeline"]["face"], 2)

    def test_unicode_path_flag(self) -> None:
        rows = list_decode_failures(self.db, limit=100)
        unicode_rows = [row for row in rows if row["unicode_or_special_path"]]
        self.assertEqual(unicode_rows, [])


class ImageLoaderTests(unittest.TestCase):
    def test_png_and_unicode_windows_safe_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_path = Path(tmp) / "fixture_ñ.png"
            Image.new("RGBA", (5, 7), (255, 0, 0, 128)).save(image_path)
            result = inspect_image(image_path, load_pixels=True)
            self.assertTrue(result.ok)
            self.assertEqual(result.width, 5)
            self.assertEqual(result.height, 7)

    def test_structured_decode_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "broken.jpg"
            broken.write_bytes(b"nope")
            result = inspect_image(broken, load_pixels=True)
            self.assertFalse(result.ok)
            self.assertIsNotNone(result.error_type)


class ProfileAndApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ReadOnlySQLite(FIXTURE)

    def test_ig_folder_profile_is_derived(self) -> None:
        profile = build_ig_folder_profile(self.db, "joialexandri")
        self.assertFalse(profile["authoritative"])
        self.assertEqual(profile["candidate_primary_person"]["canonical_label"], "joialexandri")
        self.assertGreaterEqual(profile["counts"]["file_count"], 3)

    def test_api_envelopes_and_openapi_generation(self) -> None:
        client = TestClient(create_app())
        health = client.get("/health?profile=fixture")
        self.assertEqual(health.status_code, 200)
        payload = health.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema_version"], "phase1.readonly.v1")

        roots = client.get("/roots?profile=fixture")
        self.assertEqual(roots.status_code, 200)
        self.assertTrue(roots.json()["data"][0]["root_name"])

        models = client.get("/models/inventory?profile=fixture")
        self.assertEqual(models.status_code, 200)
        self.assertIn("face_embeddings", models.json()["data"])

        openapi = client.get("/openapi.json")
        self.assertEqual(openapi.status_code, 200)
        paths = openapi.json()["paths"]
        self.assertIn("/face-search/similar", paths)
        self.assertIn("/face-search/compatible", paths)
        self.assertIn("/faces/{face_id}/compatible", paths)
        self.assertIn("/models/inventory", paths)


if __name__ == "__main__":
    unittest.main()
