from __future__ import annotations

import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from pathlib import Path

from PIL import Image

from library_manager.face_search.artifacts import attach_review_artifacts
from library_manager.face_search.review_html import face_search_result_to_html
from library_manager.image_io.broken_files import classify_file
from library_manager.image_io.policy import compare_decoders


class BrokenFileClassificationTests(unittest.TestCase):
    def test_zero_byte_html_truncated_and_extension_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zero = root / "zero.jpg"
            zero.write_bytes(b"")
            self.assertEqual(classify_file(zero).category, "zero_byte")

            html = root / "error.jpg"
            html.write_text("<html><body>not an image</body></html>", encoding="utf-8")
            self.assertEqual(classify_file(html).category, "html_or_error_page")

            truncated = root / "truncated.jpg"
            truncated.write_bytes(b"\xff\xd8\xff\xe0" + b"bad jpeg")
            self.assertIn(classify_file(truncated).category, {"tiny_file", "truncated_jpeg"})

            mismatch = root / "mismatch.jpg"
            Image.new("RGB", (4, 4), "red").save(mismatch, format="PNG")
            self.assertEqual(classify_file(mismatch).category, "extension_mismatch")

    def test_corrupt_webp_and_policy_compare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            webp = Path(tmp) / "bad.webp"
            webp.write_bytes(b"RIFF\x10\x00\x00\x00WEBPbad")
            classification = classify_file(webp)
            self.assertIn(classification.category, {"tiny_file", "corrupt_webp"})
            comparison = compare_decoders(webp)
            self.assertIn("no_face_vs_decode", comparison["policy"])


class ReviewArtifactTests(unittest.TestCase):
    def test_thumbnail_and_face_crop_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_path = root / "source.jpg"
            Image.new("RGB", (100, 80), "blue").save(image_path)
            result = {
                "anchor": {
                    "file_id": 1,
                    "absolute_path": str(image_path),
                    "display_path": "fixture:source.jpg",
                    "face_bounding_box": [10, 10, 70, 70],
                },
                "candidates": [
                    {
                        "file_id": 2,
                        "absolute_path": str(image_path),
                        "display_path": "fixture:candidate.jpg",
                        "face_bounding_box": [20, 20, 80, 75],
                        "similarity": 0.99,
                    }
                ],
                "method": "fixture",
                "candidates_scanned": 1,
                "candidates_returned": 1,
            }
            location_resolver = mock.Mock()
            location_resolver.resolve_row.return_value = SimpleNamespace(path=image_path)
            enriched = attach_review_artifacts(
                result,
                root / "review",
                location_resolver=location_resolver,
            )
            self.assertEqual(location_resolver.resolve_row.call_count, 2)
            self.assertTrue(Path(enriched["anchor"]["review_artifacts"]["thumbnail_path"]).exists())
            self.assertTrue(Path(enriched["candidates"][0]["review_artifacts"]["face_crop_path"]).exists())
            html = face_search_result_to_html(enriched)
            self.assertIn("file:///", html)
            self.assertIn("Find more like this face", html)


class FiftyOnePluginSafetyTests(unittest.TestCase):
    def test_plugin_does_not_import_sqlite_or_production_database(self) -> None:
        plugin_root = Path(__file__).resolve().parents[1] / "fiftyone_plugins" / "library_manager_readonly"
        text = "\n".join(path.read_text(encoding="utf-8") for path in plugin_root.glob("*.py"))
        self.assertNotIn("sqlite3", text)
        self.assertNotIn("library_index.sqlite", text)
        self.assertIn("127.0.0.1", text)


if __name__ == "__main__":
    unittest.main()
