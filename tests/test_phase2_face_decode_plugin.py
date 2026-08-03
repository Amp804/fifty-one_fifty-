from __future__ import annotations

from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from library_manager.config import AppConfig, DatabaseConfig, LibraryRootConfig, PathsConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.face_search.artifacts import attach_review_artifacts
from library_manager.file_location import CurrentFileLocationResolver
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
            # GitHub Actions can expose its temporary directory through the
            # RUNNER~1 short-name alias.  This is a valid-generation fixture,
            # so give the resolver the ordinary resolved spelling; the
            # dedicated alias tests retain the required fail-closed behavior.
            root = Path(tmp).resolve()
            image_root = root / "images"
            image_root.mkdir()
            image_path = image_root / "source.jpg"
            candidate_path = image_root / "candidaté.jpg"
            Image.new("RGB", (100, 80), "blue").save(image_path)
            Image.new("RGB", (100, 80), "green").save(candidate_path)
            db_path = root / "fixture.sqlite"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE roots(root_name TEXT PRIMARY KEY, path TEXT NOT NULL, role TEXT, enabled INTEGER);
                    CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT UNIQUE, root_name TEXT, relative_path TEXT);
                    """
                )
                conn.execute("INSERT INTO roots VALUES ('fixture', ?, 'library', 1)", (str(image_root),))
                conn.executemany(
                    "INSERT INTO files(file_id, path, root_name, relative_path) VALUES (?, ?, 'fixture', ?)",
                    ((1, str(image_path), image_path.name), (2, str(candidate_path), candidate_path.name)),
                )
                conn.commit()
            config = AppConfig(
                database=DatabaseConfig(production_path=db_path, fixture_path=db_path),
                paths=PathsConfig(reports_dir=root / "reports"),
                library_roots=[
                    LibraryRootConfig(
                        root_id="fixture",
                        root_name="fixture",
                        database_root_name="fixture",
                        path=image_root,
                    )
                ],
                config_path=root / "config.json",
            )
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
                        "absolute_path": str(candidate_path),
                        "display_path": f"fixture:{candidate_path.name}",
                        "face_bounding_box": [20, 20, 80, 75],
                        "similarity": 0.99,
                    }
                ],
                "method": "fixture",
                "candidates_scanned": 1,
                "candidates_returned": 1,
            }
            location_resolver = CurrentFileLocationResolver(ReadOnlySQLite(db_path), config)
            enriched = attach_review_artifacts(
                result,
                root / "review",
                location_resolver=location_resolver,
            )
            for label, item in (
                ("ordinary anchor", enriched["anchor"]),
                ("Unicode candidate", enriched["candidates"][0]),
            ):
                artifacts = item["review_artifacts"]
                self.assertIsNone(artifacts["error"], f"{label}: {artifacts['error']}")
                for artifact_name in ("thumbnail_path", "face_crop_path"):
                    rendered_path = artifacts[artifact_name]
                    self.assertIsNotNone(rendered_path, f"{label}: {artifact_name}")
                    artifact_path = Path(rendered_path)
                    self.assertTrue(artifact_path.exists(), f"{label}: {artifact_path}")
                    with Image.open(artifact_path) as generated:
                        generated.verify()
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
