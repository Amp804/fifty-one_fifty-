from __future__ import annotations

import unittest
from pathlib import Path

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.face_search.repository import FaceSearchRepository
from library_manager.face_search.review_html import face_search_result_to_html
from library_manager.face_search.schemas import SimilarFaceRequest
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class FaceSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)

    def test_vector_decode_normalize_and_cosine(self) -> None:
        blob = self.search.db.fetch_one("SELECT embedding FROM face_embeddings WHERE file_id = 101")["embedding"]
        vector = decode_float32_vector(blob, 4)
        self.assertEqual(len(vector), 4)
        normalized = normalize(vector)
        self.assertAlmostEqual(cosine_similarity(normalized, normalized), 1.0, places=6)

    def test_similar_faces_excludes_same_file_and_keeps_model_separate(self) -> None:
        result = self.search.find_similar(SimilarFaceRequest(anchor_file_id=101, top_k=10, minimum_similarity=-1))
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(101, ids)
        self.assertNotIn(113, ids)
        self.assertIn(102, ids)
        self.assertTrue(any("malformed embedding" in warning.lower() for warning in result["warnings"]))

    def test_exact_duplicate_exclusion(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=10, exclude_exact_duplicates=True, minimum_similarity=-1)
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(102, ids)

    def test_same_folder_exclusion(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=10, exclude_same_folder=True, minimum_similarity=-1)
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(102, ids)
        self.assertNotIn(109, ids)

    def test_root_filter_and_confirmed_identity_exclusion(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(
                anchor_file_id=101,
                top_k=10,
                root_filters=["ig"],
                exclude_confirmed_same_identity=True,
                minimum_similarity=-1,
            )
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(109, ids)
        self.assertTrue(all(item["root_name"] == "ig" for item in result["candidates"]))

    def test_unassigned_only(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=10, unassigned_only=True, minimum_similarity=-1)
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(103, ids)
        self.assertIn(105, ids)

    def test_review_html_is_read_only(self) -> None:
        result = self.search.find_similar(SimilarFaceRequest(anchor_file_id=101, top_k=2))
        html = face_search_result_to_html(result)
        self.assertIn("Face search review", html)
        self.assertIn("disabled", html)
        self.assertIn("Confirm same person", html)


if __name__ == "__main__":
    unittest.main()
