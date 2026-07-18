from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from pydantic import ValidationError

from library_manager.api.app import create_app
from library_manager.db.query_limits import MAX_FACE_SEARCH_CANDIDATES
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
                top_k=3,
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
        self.assertLessEqual(len(evidence_queries), 6)

    def test_review_html_is_read_only(self) -> None:
        result = self.search.find_similar(SimilarFaceRequest(anchor_file_id=101, top_k=2))
        html = face_search_result_to_html(result)
        self.assertIn("Face search review", html)
        self.assertIn("disabled", html)
        self.assertIn("Confirm same person", html)

    def test_estimate_only_counts_without_loading_or_scoring_embeddings(self) -> None:
        db = ReadOnlySQLite(FIXTURE)
        search = FaceSearchRepository(db, batch_size=2)
        with mock.patch.object(search, "_anchor_vector", side_effect=AssertionError("anchor decoding must not run")):
            with mock.patch.object(
                search,
                "_iter_candidate_batches",
                side_effect=AssertionError("candidate embeddings must not load"),
            ):
                with mock.patch(
                    "library_manager.face_search.repository.cosine_similarity",
                    side_effect=AssertionError("cosine scoring must not run"),
                ):
                    result = search.find_similar(SimilarFaceRequest(anchor_file_id=101, estimate_only=True))
        self.assertEqual(result["status"], "estimated")
        self.assertEqual(result["candidate_count"], 8)
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["database_written"])
        face_queries = [entry.sql for entry in db.query_log if "face_embeddings" in entry.sql.lower()]
        self.assertTrue(face_queries)
        self.assertFalse(any("fe.embedding," in sql for sql in face_queries))

    def test_threshold_blocks_both_modes_before_embedding_work(self) -> None:
        cases = [
            ("similar", SimilarFaceRequest(anchor_file_id=101, large_search_threshold=1)),
            ("compatible", CompatibleFaceRequest(anchor_file_id=101, large_search_threshold=1)),
        ]
        for method_name, request in cases:
            with self.subTest(method=method_name):
                search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
                with mock.patch.object(search, "_anchor_vector", side_effect=AssertionError("decode must not run")):
                    with mock.patch.object(
                        search,
                        "_iter_candidate_batches",
                        side_effect=AssertionError("candidate rows must not load"),
                    ):
                        result = getattr(search, f"find_{method_name}")(request)
                self.assertEqual(result["status"], "blocked")
                self.assertTrue(result["would_exceed_threshold"])
                self.assertFalse(result["would_run"])
                self.assertEqual(result["scanned"], 0)
                self.assertEqual(result["returned"], 0)

    def test_allow_large_search_still_enforces_hard_candidate_limit(self) -> None:
        for request in (
            SimilarFaceRequest(
                anchor_file_id=101,
                top_k=3,
                candidate_limit=3,
                large_search_threshold=1,
                allow_large_search=True,
                minimum_similarity=-1,
            ),
            CompatibleFaceRequest(
                anchor_file_id=101,
                top_k=3,
                candidate_limit=3,
                large_search_threshold=1,
                allow_large_search=True,
                minimum_similarity=-1,
            ),
        ):
            with self.subTest(mode=request.search_mode):
                result = self.search.find_similar(request)
                self.assertEqual(result["status"], "partial")
                self.assertTrue(result["would_exceed_threshold"])
                self.assertTrue(result["candidate_pool_truncated"])
                self.assertGreater(result["candidate_count"], result["scanned"])
                self.assertEqual(result["scanned"], 3)
                self.assertEqual(result["candidate_limit"], 3)
                self.assertTrue(any("not exhaustive" in warning for warning in result["warnings"]))

    def test_compatible_search_reuses_one_bounded_candidate_scan(self) -> None:
        search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
        request = CompatibleFaceRequest(
            anchor_file_id=101,
            top_k=3,
            candidate_limit=3,
            large_search_threshold=1,
            allow_large_search=True,
            minimum_similarity=-1,
        )
        with mock.patch.object(search, "_candidate_count", wraps=search._candidate_count) as candidate_count:
            with mock.patch.object(search, "_iter_candidates", wraps=search._iter_candidates) as candidate_rows:
                result = search.find_compatible(request)
        candidate_count.assert_called_once()
        candidate_rows.assert_called_once()
        self.assertEqual(result["scanned"], 3)

    def test_candidate_selection_is_deterministic_and_always_limited(self) -> None:
        db = ReadOnlySQLite(FIXTURE)
        result = FaceSearchRepository(db, batch_size=2).find_similar(
            SimilarFaceRequest(anchor_file_id=101, top_k=3, candidate_limit=3, minimum_similarity=-1)
        )
        self.assertEqual(result["scanned"], 3)
        candidate_queries = [
            " ".join(entry.sql.split())
            for entry in db.query_log
            if "fe.embedding," in entry.sql and "FROM face_embeddings fe" in entry.sql
        ]
        self.assertEqual(len(candidate_queries), 1)
        self.assertIn("ORDER BY f.file_id LIMIT ?", candidate_queries[0])

    def test_result_limit_cannot_exceed_effective_candidate_cap(self) -> None:
        search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
        with mock.patch.object(search, "_load_anchor", side_effect=AssertionError("anchor query must not run")):
            result = search.find_similar(
                SimilarFaceRequest(anchor_file_id=101, top_k=4, candidate_limit=3, minimum_similarity=-1)
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["validation_errors"][0]["code"], "invalid_request")
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)

    def test_direct_service_malformed_values_fail_closed(self) -> None:
        malformed_requests = [
            SimilarFaceRequest.model_construct(anchor_file_id=101, candidate_limit=MAX_FACE_SEARCH_CANDIDATES + 1),
            SimilarFaceRequest.model_construct(anchor_file_id=101, candidate_limit="invalid"),
            SimilarFaceRequest.model_construct(anchor_file_id=101, large_search_threshold=-1),
        ]
        for request in malformed_requests:
            with self.subTest(candidate_limit=repr(request.candidate_limit), threshold=request.large_search_threshold):
                search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
                with mock.patch.object(search, "_load_anchor", side_effect=AssertionError("anchor query must not run")):
                    result = search.find_similar(request)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["validation_errors"], [{"code": "invalid_request", "message": "Face search request could not be normalized."}])
                self.assertEqual(result["scanned"], 0)
                self.assertEqual(result["returned"], 0)
                self.assertTrue(result["read_only"])
                self.assertFalse(result["database_written"])

    def test_missing_anchor_blocks_before_candidate_work(self) -> None:
        search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
        with mock.patch.object(search, "_load_anchor") as load_anchor:
            with mock.patch.object(search, "_candidate_count") as candidate_count:
                result = search.find_similar(SimilarFaceRequest())
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["validation_errors"][0]["code"], "invalid_request")
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["database_written"])
        load_anchor.assert_not_called()
        candidate_count.assert_not_called()

    def test_conflicting_anchors_block_both_modes_before_all_search_work(self) -> None:
        anchor_path = r"G:\private\do-not-echo\anchor.jpg"
        cases = [
            ("find_similar", SimilarFaceRequest(anchor_file_id=101, anchor_path=anchor_path)),
            ("find_compatible", CompatibleFaceRequest(anchor_file_id=101, anchor_path=anchor_path)),
        ]
        for method_name, request in cases:
            with self.subTest(method=method_name):
                search = FaceSearchRepository(ReadOnlySQLite(FIXTURE), batch_size=2)
                with mock.patch.object(search, "_load_anchor") as load_anchor:
                    with mock.patch.object(search, "_candidate_count") as candidate_count:
                        with mock.patch.object(search, "_anchor_vector") as anchor_vector:
                            with mock.patch.object(search, "_iter_candidate_batches") as candidate_batches:
                                with mock.patch(
                                    "library_manager.face_search.repository.cosine_similarity"
                                ) as cosine_similarity_mock:
                                    result = getattr(search, method_name)(request)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(
                    result["validation_errors"],
                    [{"code": "invalid_request", "message": "anchor_file_id and anchor_path are mutually exclusive."}],
                )
                self.assertEqual(result["scanned"], 0)
                self.assertEqual(result["returned"], 0)
                self.assertTrue(result["read_only"])
                self.assertFalse(result["database_written"])
                self.assertNotIn(anchor_path, str(result))
                load_anchor.assert_not_called()
                candidate_count.assert_not_called()
                anchor_vector.assert_not_called()
                candidate_batches.assert_not_called()
                cosine_similarity_mock.assert_not_called()

    def test_anchor_path_only_remains_valid(self) -> None:
        anchor_path = self.search.db.fetch_one("SELECT path FROM files WHERE file_id = ?", (101,))["path"]
        result = self.search.find_similar(
            SimilarFaceRequest(anchor_path=anchor_path, top_k=2, candidate_limit=2, minimum_similarity=-1)
        )
        self.assertIn(result["status"], {"ok", "partial"})
        self.assertEqual(result["anchor"]["file_id"], 101)
        self.assertEqual(result["scanned"], 2)

    def test_request_schema_rejects_malformed_bounds_and_unknown_fields(self) -> None:
        for payload in (
            {"anchor_file_id": 101, "candidate_limit": 0},
            {"anchor_file_id": 101, "candidate_limit": -1},
            {"anchor_file_id": 101, "candidate_limit": MAX_FACE_SEARCH_CANDIDATES + 1},
            {"anchor_file_id": 101, "large_search_threshold": -1},
            {"anchor_file_id": 101, "embedding_provider": "unknown"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    SimilarFaceRequest.model_validate(payload)

    def test_api_estimate_and_threshold_block_use_shared_service(self) -> None:
        client = TestClient(create_app())
        estimate = client.post(
            "/face-search/similar?profile=fixture",
            json={"anchor_file_id": 101, "estimate_only": True},
        )
        blocked = client.post(
            "/face-search/compatible?profile=fixture",
            json={"anchor_file_id": 101, "large_search_threshold": 1},
        )
        self.assertEqual(estimate.status_code, 200)
        self.assertTrue(estimate.json()["ok"])
        self.assertEqual(estimate.json()["errors"], [])
        self.assertEqual(estimate.json()["data"]["validation_errors"], [])
        self.assertEqual(estimate.json()["data"]["status"], "estimated")
        self.assertEqual(estimate.json()["data"]["scanned"], 0)
        self.assertEqual(blocked.status_code, 200)
        self.assertTrue(blocked.json()["ok"])
        self.assertEqual(blocked.json()["errors"], [])
        self.assertEqual(blocked.json()["data"]["validation_errors"], [])
        self.assertEqual(blocked.json()["data"]["status"], "blocked")
        self.assertEqual(blocked.json()["data"]["scanned"], 0)
        invalid = client.post(
            "/face-search/similar?profile=fixture",
            json={"anchor_file_id": 101, "candidate_limit": MAX_FACE_SEARCH_CANDIDATES + 1},
        )
        self.assertEqual(invalid.status_code, 422)

        get_estimate = client.get(
            "/faces/101/neighbors?profile=fixture&estimate_only=true&candidate_limit=3&top_k=3",
        )
        self.assertEqual(get_estimate.status_code, 200)
        self.assertTrue(get_estimate.json()["ok"])
        self.assertEqual(get_estimate.json()["data"]["status"], "estimated")
        self.assertEqual(get_estimate.json()["data"]["candidate_limit"], 3)

        compatible_get_estimate = client.get(
            "/faces/101/compatible?profile=fixture&estimate_only=true&candidate_limit=3&top_k=3",
        )
        self.assertEqual(compatible_get_estimate.status_code, 200)
        self.assertTrue(compatible_get_estimate.json()["ok"])
        self.assertEqual(compatible_get_estimate.json()["data"]["status"], "estimated")

    def test_json_routes_forward_anchor_validation_errors_to_envelope(self) -> None:
        client = TestClient(create_app())
        anchor_path = r"G:\private\do-not-echo\anchor.jpg"
        cases = [
            ("/face-search/similar?profile=fixture", {}),
            (
                "/face-search/similar?profile=fixture",
                {"anchor_file_id": 101, "anchor_path": anchor_path},
            ),
            (
                "/face-search/compatible?profile=fixture",
                {"anchor_file_id": 101, "anchor_path": anchor_path},
            ),
        ]
        with mock.patch.object(FaceSearchRepository, "_load_anchor") as load_anchor:
            with mock.patch.object(FaceSearchRepository, "_candidate_count") as candidate_count:
                with mock.patch.object(FaceSearchRepository, "_anchor_vector") as anchor_vector:
                    with mock.patch(
                        "library_manager.face_search.repository.cosine_similarity"
                    ) as cosine_similarity_mock:
                        responses = [client.post(path, json=body) for path, body in cases]
        for response in responses:
            with self.subTest(response=response.json()):
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["errors"][0]["code"], "invalid_request")
                self.assertEqual(payload["data"]["status"], "blocked")
                self.assertEqual(payload["data"]["scanned"], 0)
                self.assertEqual(payload["data"]["returned"], 0)
                self.assertTrue(payload["data"]["read_only"])
                self.assertFalse(payload["data"]["database_written"])
                self.assertNotIn(anchor_path, response.text)
        load_anchor.assert_not_called()
        candidate_count.assert_not_called()
        anchor_vector.assert_not_called()
        cosine_similarity_mock.assert_not_called()

    def test_conflicting_anchor_review_blocks_without_artifacts_or_path_echo(self) -> None:
        client = TestClient(create_app())
        anchor_path = r"G:\private\do-not-echo\anchor.jpg"
        with mock.patch(
            "library_manager.api.face_search.attach_review_artifacts",
            side_effect=AssertionError("validation block must not generate artifacts"),
        ):
            response = client.post(
                "/face-search/similar/review-html?profile=fixture&include_images=true",
                json={"anchor_file_id": 101, "anchor_path": anchor_path},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Face search blocked", response.text)
        self.assertIn("mutually exclusive", response.text)
        self.assertNotIn(anchor_path, response.text)
        self.assertNotIn("<table", response.text)

    def test_blocked_review_html_does_not_generate_image_artifacts(self) -> None:
        client = TestClient(create_app())
        with mock.patch(
            "library_manager.api.face_search.attach_review_artifacts",
            side_effect=AssertionError("blocked review must not generate artifacts"),
        ):
            response = client.post(
                "/face-search/similar/review-html?profile=fixture&include_images=true",
                json={"anchor_file_id": 101, "large_search_threshold": 1},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Face search blocked", response.text)
        self.assertIn("eligible candidates", response.text)
        self.assertNotIn("<table", response.text)

    def test_estimate_review_html_is_preflight_not_success_results(self) -> None:
        client = TestClient(create_app())
        with mock.patch(
            "library_manager.api.face_search.attach_review_artifacts",
            side_effect=AssertionError("estimate review must not generate artifacts"),
        ):
            response = client.post(
                "/face-search/compatible/review-html?profile=fixture&include_images=true",
                json={"anchor_file_id": 101, "estimate_only": True},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Face search estimate", response.text)
        self.assertIn("eligible candidates", response.text)
        self.assertNotIn("<table", response.text)


if __name__ == "__main__":
    unittest.main()
