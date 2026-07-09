from __future__ import annotations

import unittest
from pathlib import Path

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.face_search.repository import FaceSearchRepository
from library_manager.face_search.review_html import face_search_result_to_html
from library_manager.face_search.schemas import CompatibleFaceRequest, SimilarFaceRequest
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class FaceSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)

    def assertEquivalentResults(self, left: dict, right: dict) -> None:
        self.assertEqual(left["candidates_scanned"], right["candidates_scanned"])
        self.assertEqual(left["warnings"], right["warnings"])
        left_candidates = left["candidates"]
        right_candidates = right["candidates"]
        self.assertEqual([item["file_id"] for item in left_candidates], [item["file_id"] for item in right_candidates])
        for left_item, right_item in zip(left_candidates, right_candidates):
            self.assertAlmostEqual(left_item["similarity"], right_item["similarity"], places=12)
            self.assertEqual(left_item["current_identity_evidence"], right_item["current_identity_evidence"])
            self.assertEqual(left_item["duplicate_family_evidence"], right_item["duplicate_family_evidence"])
            self.assertEqual(left_item["same_folder"], right_item["same_folder"])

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
        self.assertNotIn(114, ids)
        self.assertIn(109, ids)

    def test_same_folder_exclusion(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=10, exclude_same_folder=True, minimum_similarity=-1)
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(102, ids)
        self.assertNotIn(109, ids)
        self.assertIn(114, ids)

    def test_combined_same_folder_and_exact_duplicate_filters(self) -> None:
        result = self.search.find_similar(
            SimilarFaceRequest(
                anchor_file_id=101,
                top_k=10,
                exclude_same_folder=True,
                exclude_exact_duplicates=True,
                minimum_similarity=-1,
            )
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(102, ids)
        self.assertNotIn(109, ids)
        self.assertNotIn(114, ids)
        self.assertIn(105, ids)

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

    def test_compatible_faces_return_mid_band_and_exclude_same_identity_duplicates_and_reposts(self) -> None:
        result = self.search.find_compatible(
            CompatibleFaceRequest(
                anchor_file_id=101,
                top_k=10,
                candidate_limit=50,
                minimum_similarity=0.7,
                maximum_similarity=0.95,
            )
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertEqual(result["search_mode"], "compatible")
        self.assertEqual(result["method"], "exact_cosine_compatibility_band")
        self.assertNotIn(102, ids)
        self.assertNotIn(109, ids)
        self.assertNotIn(114, ids)
        self.assertNotIn(105, ids)
        self.assertNotIn(104, ids)
        self.assertIn(103, ids)
        self.assertIn(110, ids)
        self.assertTrue(all(0.7 <= item["similarity"] <= 0.95 for item in result["candidates"]))

    def test_compatible_max_similarity_can_narrow_the_band(self) -> None:
        result = self.search.find_compatible(
            CompatibleFaceRequest(
                anchor_file_id=101,
                top_k=10,
                minimum_similarity=0.7,
                maximum_similarity=0.75,
            )
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertIn(110, ids)
        self.assertNotIn(103, ids)
        self.assertTrue(all(item["similarity"] <= 0.75 for item in result["candidates"]))

    def test_compatible_same_identity_exclusion_still_applies_inside_band(self) -> None:
        result = self.search.find_compatible(
            CompatibleFaceRequest(
                anchor_file_id=101,
                top_k=10,
                minimum_similarity=0.99,
                maximum_similarity=1.0,
                exclude_exact_duplicates=False,
                exclude_same_folder=False,
                exclude_confirmed_same_identity=True,
            )
        )
        ids = [item["file_id"] for item in result["candidates"]]
        self.assertNotIn(109, ids)
        self.assertIn(105, ids)

    def test_compatible_candidate_limit_bounds_scanned_rows(self) -> None:
        result = self.search.find_compatible(
            CompatibleFaceRequest(
                anchor_file_id=101,
                top_k=10,
                candidate_limit=3,
                minimum_similarity=0.7,
                maximum_similarity=0.95,
                exclude_same_folder=False,
            )
        )
        self.assertEqual(result["candidates_scanned"], 3)
        self.assertEqual([item["file_id"] for item in result["candidates"]], [103])

    def test_batch_prefetch_preserves_unfiltered_and_filtered_results(self) -> None:
        small_batch = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
        large_batch = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=50)
        unfiltered = SimilarFaceRequest(anchor_file_id=101, top_k=10, minimum_similarity=-1)
        filtered = SimilarFaceRequest(
            anchor_file_id=101,
            top_k=10,
            exclude_same_folder=True,
            exclude_exact_duplicates=True,
            exclude_confirmed_same_identity=True,
            unassigned_only=True,
            minimum_similarity=-1,
        )
        self.assertEquivalentResults(small_batch.find_similar(unfiltered), large_batch.find_similar(unfiltered))
        self.assertEquivalentResults(small_batch.find_similar(filtered), large_batch.find_similar(filtered))

    def test_empty_and_small_candidate_sets(self) -> None:
        empty = self.search.find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=10, root_filters=["missing_root"], minimum_similarity=-1)
        )
        self.assertEqual(empty["candidates_scanned"], 0)
        self.assertEqual(empty["candidates"], [])

        small = self.search.find_similar(SimilarFaceRequest(anchor_file_id=101, top_k=1, minimum_similarity=-1))
        self.assertEqual(small["candidates_returned"], 1)
        self.assertEqual(len(small["candidates"]), 1)

    def test_filtered_query_count_is_batched(self) -> None:
        db = ReadOnlySQLite(FIXTURE)
        search = FaceSearchRepository(db, batch_size=50)
        result = search.find_similar(
            SimilarFaceRequest(
                anchor_file_id=101,
                top_k=10,
                exclude_same_folder=True,
                exclude_exact_duplicates=True,
                minimum_similarity=-1,
            )
        )
        evidence_queries = [
            entry
            for entry in db.query_log
            if "asset_family_members" in entry.sql.lower() or "file_identity_links" in entry.sql.lower()
        ]
        per_candidate_queries = [
            entry
            for entry in evidence_queries
            if "where file_id = ?" in " ".join(entry.sql.lower().split())
            or "where afm.file_id = ?" in " ".join(entry.sql.lower().split())
        ]
        self.assertEqual(per_candidate_queries, [])
        self.assertLessEqual(len(evidence_queries), 4)
        self.assertLess(len(evidence_queries), result["candidates_scanned"])

    def test_review_html_is_read_only(self) -> None:
        result = self.search.find_similar(SimilarFaceRequest(anchor_file_id=101, top_k=2))
        html = face_search_result_to_html(result)
        self.assertIn("Face search review", html)
        self.assertIn("disabled", html)
        self.assertIn("Confirm same person", html)


if __name__ == "__main__":
    unittest.main()
