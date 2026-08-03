from __future__ import annotations

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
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
import library_manager.llm_search_preview as preview_module
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.llm_tool_projection import TOOL_RESULT_FIELDS, project_executor_result


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class LLMSearchPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.tmp.name).resolve()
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

    def test_replacement_between_batch_resolution_and_thumbnail_open_creates_no_thumbnail(self) -> None:
        original_open = preview_module.CurrentFileLocationResolver.open_resolved
        replaced = False

        def replace_then_open(resolver, location):
            nonlocal replaced
            if location.file_id == 101 and not replaced:
                replaced = True
                before = self.image_101.stat()
                replacement = self.image_101.with_suffix(".replacement")
                replacement.write_bytes(self.image_101.read_bytes())
                os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                os.replace(replacement, self.image_101)
            return original_open(resolver, location)

        with mock.patch.object(
            preview_module.CurrentFileLocationResolver,
            "open_resolved",
            new=replace_then_open,
        ):
            response, _ = self._execute(preview=True, rows=self._rows(101))
        data = response.json()["data"]
        self.assertEqual(data["preview_status"], "partially_available")
        self.assertEqual(data["preview_thumbnail_count"], 0)
        self.assertEqual(list(self.preview_root.rglob("*.jpg")), [])
        self.assertEqual(list(self.preview_root.rglob("*.tmp")), [])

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
        openapi = app.openapi()
        openapi_inventory = {
            (method.upper(), path)
            for path, operations in openapi["paths"].items()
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
        openapi_text = json.dumps(openapi, sort_keys=True)
        self.assertNotIn("preview_ttl", openapi_text)
        self.assertNotIn("preview_max_active", openapi_text)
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

    def test_expired_preview_is_unavailable_unregistered_and_cleaned(self) -> None:
        clock = _FakeClock()
        app = self._app(preview_ttl_seconds=10, preview_clock=clock)
        client = TestClient(app)
        response, _ = self._execute(preview=True, rows=self._rows(101), client=client)
        data = response.json()["data"]
        preview_id = data["review_url"].rstrip("/").rsplit("/", 1)[-1]
        artifact_dir = self.preview_root / preview_id
        self.assertEqual(client.get(data["review_url"]).status_code, 200)
        self.assertEqual(client.get(data["review_url"] + "thumbnail/1").status_code, 200)
        self.assertTrue(artifact_dir.is_dir())
        self.assertEqual(app.state.preview_store.active_count, 1)

        clock.advance(10)
        expired = client.get(data["review_url"])
        unknown = client.get("/tools/library-search/previews/" + ("f" * 48) + "/")
        self.assertEqual(expired.status_code, 404)
        self.assertEqual(expired.json(), unknown.json())
        self.assertEqual(client.get(data["review_url"] + "thumbnail/1").status_code, 404)
        self.assertEqual(app.state.preview_store.active_count, 0)
        self.assertEqual(app.state.preview_store.active_preview_ids(), ())
        self.assertFalse(artifact_dir.exists())

    def test_active_preview_cap_evicts_oldest_deterministically(self) -> None:
        clock = _FakeClock()
        app = self._app(preview_ttl_seconds=60, preview_max_active=2, preview_clock=clock)
        client = TestClient(app)
        responses = []
        for file_id in (101, 103, 101):
            response, _ = self._execute(preview=True, rows=self._rows(file_id), client=client)
            responses.append(response.json()["data"])
            clock.advance(1)

        preview_ids = [item["review_url"].rstrip("/").rsplit("/", 1)[-1] for item in responses]
        self.assertEqual(app.state.preview_store.active_count, 2)
        self.assertEqual(app.state.preview_store.active_preview_ids(), tuple(preview_ids[1:]))
        self.assertEqual(client.get(responses[0]["review_url"]).status_code, 404)
        self.assertFalse((self.preview_root / preview_ids[0]).exists())
        for item, preview_id in zip(responses[1:], preview_ids[1:], strict=True):
            self.assertEqual(client.get(item["review_url"]).status_code, 200)
            self.assertTrue((self.preview_root / preview_id).is_dir())

    def test_cleanup_rejects_unproven_sibling_parent_absolute_and_traversal_targets(self) -> None:
        token = "a" * 48
        outside = self.temp_root / "outside"
        sibling = self.reports_root / token
        absolute = outside / token
        self.preview_root.mkdir(parents=True)
        for directory in (sibling, absolute):
            directory.mkdir(parents=True)
            (directory / "sentinel.txt").write_text("keep", encoding="utf-8")
        candidates = (
            sibling,
            self.preview_root,
            absolute,
            self.preview_root / token / ".." / ("b" * 48),
            Path("relative") / token,
        )
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                self.assertFalse(preview_module._remove_preview_directory(self.preview_root, candidate))
        self.assertTrue((sibling / "sentinel.txt").is_file())
        self.assertTrue((absolute / "sentinel.txt").is_file())

    def test_cleanup_refuses_reparse_points_without_following_targets(self) -> None:
        token = "c" * 48
        target = self.preview_root / token
        nested = target / "nested"
        outside = self.temp_root / "outside-reparse-target"
        nested.mkdir(parents=True)
        outside.mkdir()
        (nested / "sentinel.txt").write_text("inside", encoding="utf-8")
        (outside / "sentinel.txt").write_text("outside", encoding="utf-8")
        original = preview_module._is_reparse_point

        def simulated_reparse(path: Path) -> bool:
            return Path(path) == nested or original(Path(path))

        with mock.patch.object(preview_module, "_is_reparse_point", side_effect=simulated_reparse):
            self.assertFalse(preview_module._remove_preview_directory(self.preview_root, target))
        self.assertTrue((nested / "sentinel.txt").is_file())
        self.assertTrue((outside / "sentinel.txt").is_file())

    def test_cleanup_failure_is_generic_and_does_not_break_search_response(self) -> None:
        clock = _FakeClock()
        app = self._app(preview_ttl_seconds=60, preview_max_active=1, preview_clock=clock)
        client = TestClient(app)
        first, _ = self._execute(preview=True, rows=self._rows(101), client=client)
        first_data = first.json()["data"]
        with self.assertLogs("library_manager.llm_search_preview", level="WARNING") as captured:
            with mock.patch.object(preview_module, "_remove_preview_directory", return_value=False):
                second, _ = self._execute(preview=True, rows=self._rows(103), client=client)
        second_data = second.json()["data"]
        self.assertTrue(second.json()["ok"])
        self.assertEqual(second_data["status"], "ok")
        self.assertEqual(second_data["preview_status"], "generated")
        self.assertEqual(second_data["returned"], 1)
        self.assertEqual(app.state.preview_store.active_count, 1)
        self.assertGreaterEqual(app.state.preview_store.cleanup_failures, 1)
        log_text = " ".join(captured.output)
        self.assertIn("failed closed", log_text)
        self.assertNotIn(str(self.temp_root), log_text)
        self.assertEqual(client.get(first_data["review_url"]).status_code, 404)

    def test_stale_unregistered_artifacts_are_cleaned_on_store_startup(self) -> None:
        token = "d" * 48
        stale_dir = self.preview_root / token
        stale_dir.mkdir(parents=True)
        (stale_dir / "review.html").write_text("stale", encoding="utf-8")
        os.utime(stale_dir, (100.0, 100.0))
        app = self._app(preview_ttl_seconds=10, preview_wall_clock=lambda: 1000.0)
        self.assertFalse(stale_dir.exists())
        self.assertEqual(app.state.preview_store.active_count, 0)

    def test_operator_visible_html_values_are_escaped(self) -> None:
        rows = self._rows(101)
        hostile = "<img onerror=alert(1)>.jpg"
        rows[0]["relative_path"] = "safe/" + hostile
        rows[0]["filename"] = hostile
        rows[0]["reason"] = "<script>alert(1)</script>"
        rows[0]["metadata"] = {
            "region_id": 101,
            "region_type": "<svg onload=alert(1)>",
            "bbox": {"x1": 5, "y1": 5, "x2": 50, "y2": 55},
        }
        response, client = self._execute(preview=True, rows=rows)
        html = client.get(response.json()["data"]["review_url"]).text
        self.assertNotIn(hostile, html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("<svg onload=alert(1)>", html)
        self.assertIn("&lt;img onerror=alert(1)&gt;.jpg", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;svg onload=alert(1)&gt;", html)

    def test_preview_response_security_headers_are_present(self) -> None:
        response, client = self._execute(preview=True, rows=self._rows(101))
        review_url = response.json()["data"]["review_url"]
        html = client.get(review_url)
        jpeg = client.get(review_url + "thumbnail/1")
        for result in (html, jpeg):
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertEqual(result.headers["x-content-type-options"], "nosniff")
            self.assertEqual(result.headers["referrer-policy"], "no-referrer")
        csp = html.headers["content-security-policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("img-src 'self'", csp)
        self.assertIn("style-src 'unsafe-inline'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn("content-security-policy", jpeg.headers)

    def test_default_lifecycle_is_fixed_and_concurrent_registration_remains_bounded(self) -> None:
        store = preview_module.SearchPreviewStore(
            self.preview_root,
            approved_reports_root=self.reports_root,
            max_active=4,
        )
        self.assertEqual(store.ttl_seconds, preview_module.DEFAULT_PREVIEW_TTL_SECONDS)
        self.assertEqual(preview_module.DEFAULT_PREVIEW_TTL_SECONDS, 900)
        self.assertEqual(preview_module.DEFAULT_MAX_ACTIVE_PREVIEWS, 32)
        db = ReadOnlySQLite(self.db_path)
        raw = _executor_result(rows=self._rows(101), candidate_count_estimate=None)
        projected = project_executor_result(raw)

        def create_one(_: int) -> dict[str, object]:
            return store.create_preview(
                db,
                raw_result=raw,
                projected_result=projected,
                base_url="http://127.0.0.1:8123",
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(create_one, range(12)))
        self.assertTrue(all(item["preview_status"] == "generated" for item in results))
        self.assertEqual(store.active_count, 4)
        self.assertEqual(len(set(store.active_preview_ids())), 4)
        artifact_dirs = [child for child in self.preview_root.iterdir() if child.is_dir()]
        self.assertEqual(len(artifact_dirs), 4)

    def _app(self, **overrides):
        parameters = {
            "profile": "fixture",
            "preview_root": self.preview_root,
            "approved_reports_root": self.reports_root,
            "preview_base_url": "http://127.0.0.1:8123",
        }
        parameters.update(overrides)
        return llm_tool_app.create_app(
            **parameters,
        )

    def _client(self) -> TestClient:
        return TestClient(self._app())

    def _execute(
        self,
        *,
        preview: bool,
        rows: list[dict[str, object]],
        request_limit: int | None = None,
        client: TestClient | None = None,
    ) -> tuple[object, TestClient]:
        estimate = _executor_result(rows=[], candidate_count_estimate=max(1, len(rows)))
        final = _executor_result(rows=rows, candidate_count_estimate=None)
        selected_client = client or self._client()
        request = {
            "search_mode": "body_crop_candidate_search",
            "limit": request_limit or min(25, max(1, len(rows))),
            "candidate_limit": 250,
        }
        if preview:
            request["preview"] = True
        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=[estimate, final]):
            response = selected_client.post("/tools/library-search/execute-small", json=request)
        return response, selected_client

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


class _FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)
