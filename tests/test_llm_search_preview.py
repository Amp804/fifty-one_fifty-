from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

import library_manager.llm_tool_app as llm_tool_app
from library_manager.llm_tool_projection import TOOL_RESULT_FIELDS


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class LLMSearchPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.tmp.name)
        self.db_path = self.temp_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.reports_root = self.temp_root / "reports"
        self.preview_root = self.reports_root / "llm_search_previews"
        self.library_root = self.temp_root / "roots" / "ig"
        self.library_root.mkdir(parents=True)
        self.image_101 = self.library_root / "safe" / "one.jpg"
        self.image_103 = self.library_root / "safe" / "two.jpg"
        self.image_101.parent.mkdir(parents=True)
        Image.new("RGB", (80, 60), (200, 20, 20)).save(self.image_101, "JPEG")
        Image.new("RGB", (80, 60), (20, 200, 20)).save(self.image_103, "JPEG")
        missing_path = self.library_root / "safe" / "missing.jpg"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET path=?, relative_path='safe\\one.jpg', root_name='ig' WHERE file_id=101", (str(self.image_101),))
            conn.execute("UPDATE files SET path=?, relative_path='safe\\two.jpg', root_name='ig' WHERE file_id=103", (str(self.image_103),))
            conn.execute("UPDATE files SET path=?, relative_path='safe\\missing.jpg', root_name='ig' WHERE file_id=104", (str(missing_path),))
            conn.commit()
        self.config_path = self.temp_root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "paths": {"reports_dir": str(self.reports_root)},
                    "library_roots": [
                        {
                            "root_id": "ig",
                            "name": "Instagram",
                            "database_root_name": "ig",
                            "path": str(self.library_root),
                            "role": "library",
                            "enabled": True,
                            "order": 0,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def test_no_preview_preserves_existing_response_and_writes_no_artifacts(self) -> None:
        response, _ = self._execute(preview=False, rows=self._rows(101))
        data = response.json()["data"]
        self.assertEqual(set(data), set(TOOL_RESULT_FIELDS))
        self.assertNotIn("review_url", data)
        self.assertNotIn("preview_status", data)
        self.assertFalse(self.preview_root.exists())

    def test_preview_is_bounded_to_returned_ids_and_redacts_all_physical_paths(self) -> None:
        database_before = self.db_path.read_bytes()
        response, client = self._execute(preview=True, rows=self._rows(101, 103))
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["returned"], 2)
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(data["preview_status"], "generated")
        self.assertEqual(data["preview_result_count"], 2)
        self.assertEqual(data["preview_thumbnail_count"], 2)
        self.assertRegex(data["review_url"], r"^http://127\.0\.0\.1:8123/tools/library-search/previews/[0-9a-f]{48}/$")

        review = client.get(data["review_url"])
        self.assertEqual(review.status_code, 200)
        html = review.text
        self.assertIn(">101<", html)
        self.assertIn(">103<", html)
        self.assertNotIn(">104<", html)
        self.assertIn("ig/safe/one.jpg", html.replace("\\", "/"))
        self.assertNotIn(str(self.temp_root), html)
        self.assertNotIn(str(self.library_root), html)
        self.assertNotIn("G:\\private", html)
        self.assertNotIn("file://", html.lower())
        self.assertNotIn(str(self.temp_root), response.text)
        self.assertNotIn(str(self.library_root), response.text)
        self.assertEqual(client.get(data["review_url"] + "thumbnail/1").status_code, 200)
        self.assertEqual(client.get(data["review_url"] + "thumbnail/2").status_code, 200)
        self.assertEqual(client.get(data["review_url"] + "thumbnail/3").status_code, 404)
        self.assertEqual(self.db_path.read_bytes(), database_before)

        preview_id = data["review_url"].rstrip("/").rsplit("/", 1)[-1]
        report_path = self.preview_root / preview_id / "review.html"
        self.assertTrue(report_path.is_file())
        self.assertEqual(report_path.resolve().parents[1], self.preview_root.resolve())

    def test_source_paths_are_resolved_by_file_id_not_executor_path(self) -> None:
        rows = self._rows(101)
        rows[0]["path"] = str(self.temp_root / "caller-controlled-do-not-read.jpg")
        response, client = self._execute(preview=True, rows=rows)
        data = response.json()["data"]
        self.assertEqual(data["preview_status"], "generated")
        self.assertEqual(client.get(data["review_url"] + "thumbnail/1").status_code, 200)
        self.assertNotIn("caller-controlled", client.get(data["review_url"]).text)

    def test_missing_source_is_safe_and_does_not_change_search_counts(self) -> None:
        response, client = self._execute(preview=True, rows=self._rows(101, 104))
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["returned"], 2)
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(data["preview_status"], "partially_available")
        self.assertEqual(data["preview_result_count"], 2)
        self.assertEqual(data["preview_thumbnail_count"], 1)
        review = client.get(data["review_url"])
        self.assertEqual(review.status_code, 200)
        self.assertIn("Source image is unavailable or could not be decoded for preview.", review.text)
        self.assertEqual(client.get(data["review_url"] + "thumbnail/2").status_code, 404)

    def test_arbitrary_paths_and_malformed_preview_identifiers_fail_closed(self) -> None:
        client = self._client()
        for field in ("path", "preview_path", "source_path"):
            with self.subTest(field=field):
                response = client.post(
                    "/tools/library-search/execute-small",
                    json={
                        "search_mode": "body_crop_candidate_search",
                        "limit": 1,
                        "candidate_limit": 10,
                        "preview": True,
                        field: "G:\\private\\image.jpg",
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()["ok"])
                self.assertNotIn("G:\\private", response.text)
        for path in (
            "/tools/library-search/previews/not-a-token/",
            "/tools/library-search/previews/..%2F..%2Fwindows/",
            "/tools/library-search/previews/" + ("a" * 48) + "/thumbnail/not-an-integer",
        ):
            with self.subTest(path=path):
                malformed = client.get(path)
                self.assertIn(malformed.status_code, {200, 404, 422})
                if malformed.status_code == 200:
                    self.assertFalse(malformed.json()["ok"])
        self.assertFalse(self.preview_root.exists())

    def test_preview_fails_closed_when_projected_result_exceeds_cap(self) -> None:
        rows = self._rows(*([101] * 26))
        response, _ = self._execute(preview=True, rows=rows, request_limit=25)
        data = response.json()["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertEqual(data["returned"], 0)
        self.assertNotIn("review_url", data)
        self.assertFalse(self.preview_root.exists())

    def test_preview_fails_closed_on_result_count_or_id_mismatch(self) -> None:
        estimate = _executor_result(rows=[], candidate_count_estimate=2)
        final = _executor_result(rows=self._rows(101, 103), candidate_count_estimate=None)
        final["returned"] = 1
        client = self._client()
        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=[estimate, final]):
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "limit": 2,
                    "candidate_limit": 250,
                    "preview": True,
                },
            )
        data = response.json()["data"]
        self.assertEqual(data["returned"], 2)
        self.assertTrue(data["preview_requested"])
        self.assertEqual(data["preview_status"], "blocked")
        self.assertNotIn("review_url", data)
        self.assertFalse(self.preview_root.exists())

    def test_preview_routes_are_hidden_and_runtime_inventory_is_bounded(self) -> None:
        app = self._app()
        openapi_inventory = {
            (method.upper(), path)
            for path, operations in app.openapi()["paths"].items()
            for method in operations
            if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
        }
        self.assertEqual(
            openapi_inventory,
            {
                ("GET", "/tools/library-search/context"),
                ("POST", "/tools/library-search/estimate"),
                ("POST", "/tools/library-search/execute-small"),
            },
        )
        runtime_paths = {
            route.path
            for route in app.routes
            if route.path.startswith("/tools/library-search/")
        }
        self.assertEqual(
            runtime_paths,
            {
                "/tools/library-search/context",
                "/tools/library-search/estimate",
                "/tools/library-search/execute-small",
                "/tools/library-search/previews/{preview_id}/",
                "/tools/library-search/previews/{preview_id}/thumbnail/{position}",
            },
        )

    def test_preview_base_url_rejects_remote_or_path_bearing_origins(self) -> None:
        for value in (
            "http://0.0.0.0:8001",
            "http://192.168.1.2:8001",
            "https://127.0.0.1:8001",
            "http://127.0.0.1:8001/path",
            "http://user:pass@127.0.0.1:8001",
            "file:///G:/reports/review.html",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    llm_tool_app.create_app(
                        profile="fixture",
                        preview_root=self.preview_root,
                        approved_reports_root=self.reports_root,
                        preview_base_url=value,
                    )

    def test_default_preview_location_is_repo_ignored_reports_tree(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        expected_root = repo_root / "reports" / "llm_search_previews"
        self.assertEqual(llm_tool_app.DEFAULT_PREVIEW_ROOT.resolve(), expected_root.resolve())
        ignored = subprocess.run(
            ["git", "check-ignore", "reports/llm_search_previews/example/review.html"],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(ignored.returncode, 0, ignored.stderr)

    def _app(self):
        return llm_tool_app.create_app(
            profile="fixture",
            preview_root=self.preview_root,
            approved_reports_root=self.reports_root,
            preview_base_url="http://127.0.0.1:8123",
        )

    def _client(self) -> TestClient:
        return TestClient(self._app())

    def _execute(
        self,
        *,
        preview: bool,
        rows: list[dict[str, object]],
        request_limit: int | None = None,
    ) -> tuple[object, TestClient]:
        estimate = _executor_result(rows=[], candidate_count_estimate=max(1, len(rows)))
        final = _executor_result(rows=rows, candidate_count_estimate=None)
        client = self._client()
        request = {
            "search_mode": "body_crop_candidate_search",
            "limit": request_limit or min(25, max(1, len(rows))),
            "candidate_limit": 250,
        }
        if preview:
            request["preview"] = True
        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=[estimate, final]):
            response = client.post("/tools/library-search/execute-small", json=request)
        return response, client

    @staticmethod
    def _rows(*file_ids: int) -> list[dict[str, object]]:
        relative_paths = {101: "safe/one.jpg", 103: "safe/two.jpg", 104: "safe/missing.jpg"}
        return [
            {
                "file_id": file_id,
                "path": "G:\\private\\executor-path-must-not-be-used.jpg",
                "root_id": "ig",
                "logical_root_id": "ig",
                "relative_path": relative_paths.get(file_id, "safe/one.jpg"),
                "filename": relative_paths.get(file_id, "safe/one.jpg").rsplit("/", 1)[-1],
                "width": 80,
                "height": 60,
                "missing": file_id == 104,
                "score": 0.8,
                "reason": "Stored body-crop evidence matched.",
                "metadata": {"region_id": file_id, "bbox": {"x1": 5, "y1": 5, "x2": 50, "y2": 55}},
            }
            for file_id in file_ids
        ]


def _executor_result(
    *,
    rows: list[dict[str, object]],
    candidate_count_estimate: int | None,
) -> dict[str, object]:
    return {
        "search_id": "body_crop_candidate_search",
        "status": "ok",
        "read_only": True,
        "database_written": False,
        "returned": len(rows),
        "scanned": len(rows),
        "would_run": True,
        "would_exceed_threshold": False,
        "candidate_count": candidate_count_estimate,
        "candidate_count_estimate": candidate_count_estimate,
        "limit": min(25, max(1, len(rows))),
        "offset": 0,
        "candidate_limit": 250,
        "criteria": {"root_ids": ["ig"]},
        "results": rows,
        "blocked_reasons": [],
        "warnings": [],
        "suggestions": [],
        "timing_ms": {"total": 1.0},
    }
