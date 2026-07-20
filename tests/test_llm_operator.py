from __future__ import annotations

from contextlib import redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from library_manager.llm_operator import (
    DEFAULT_CANDIDATE_LIMIT,
    DEFAULT_LIMIT,
    EXPECTED_OPERATIONS,
    OperatorRequestError,
    doctor_server,
    inspect_openapi_document,
    main,
    print_config,
    smoke_server,
)
from library_manager.llm_tool_app import create_app


class LLMOperatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.tmp.name)
        self.openapi = create_app(
            profile="fixture",
            preview_root=self.temp_root / "reports" / "llm_search_previews",
            approved_reports_root=self.temp_root / "reports",
            preview_base_url="http://127.0.0.1:8001",
        ).openapi()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_doctor_recognizes_exact_expected_contract_and_preview(self) -> None:
        result = doctor_server(requester=lambda method, url, payload, timeout: self.openapi)

        self.assertTrue(result["openapi_reachable"])
        self.assertEqual(result["contract_status"], "expected")
        self.assertTrue(result["operation_inventory_matches"])
        self.assertTrue(result["preview_advertised"])
        self.assertEqual(
            tuple((item["method"], item["path"], item["operation_id"]) for item in result["operations"]),
            EXPECTED_OPERATIONS,
        )

    def test_doctor_reports_unavailable_with_safe_remediation(self) -> None:
        def unavailable(method, url, payload, timeout):
            raise OperatorRequestError("private local detail")

        result = doctor_server(requester=unavailable)

        self.assertEqual(result["contract_status"], "unavailable")
        self.assertFalse(result["openapi_reachable"])
        self.assertGreaterEqual(len(result["remediation"]), 1)
        self.assertNotIn("private local detail", json.dumps(result))

    def test_doctor_detects_stale_contract_without_preview(self) -> None:
        document = copy.deepcopy(self.openapi)
        schema = document["components"]["schemas"]["LibrarySearchExecuteSmallBody"]
        schema["properties"].pop("preview")

        result = inspect_openapi_document(document, base_url="http://127.0.0.1:8001")

        self.assertEqual(result["contract_status"], "unexpected")
        self.assertTrue(result["operation_inventory_matches"])
        self.assertFalse(result["preview_advertised"])
        self.assertTrue(any("preview" in item for item in result["remediation"]))

    def test_doctor_detects_unexpected_public_route(self) -> None:
        document = copy.deepcopy(self.openapi)
        document["paths"]["/admin"] = {"get": {"operationId": "unexpected_admin"}}

        result = inspect_openapi_document(document, base_url="http://127.0.0.1:8001")

        self.assertEqual(result["contract_status"], "unexpected")
        self.assertFalse(result["operation_inventory_matches"])
        self.assertIn("/admin", {item["path"] for item in result["operations"]})

    def test_smoke_context_only_does_not_execute_or_open_browser(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []
        browser = mock.Mock()

        def requester(method, url, payload, timeout):
            calls.append((method, url, dict(payload) if payload else None))
            return self._context_envelope()

        result = smoke_server(requester=requester, browser_opener=browser)

        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].endswith("/tools/library-search/context"))
        self.assertIsNone(result["estimate"])
        self.assertIsNone(result["execute_small"])
        browser.assert_not_called()

    def test_smoke_estimate_is_not_mislabeled_as_execution(self) -> None:
        def requester(method, url, payload, timeout):
            if url.endswith("/context"):
                return self._context_envelope()
            return self._result_envelope(status="ok", scanned=0, returned=0, candidate_count_estimate=12)

        result = smoke_server(run_estimate=True, requester=requester)
        estimate = result["estimate"]

        self.assertEqual(estimate["phase"], "estimate")
        self.assertFalse(estimate["execution_performed"])
        self.assertFalse(estimate["scoring_execution"])
        self.assertEqual(estimate["scanned"], 0)
        self.assertEqual(estimate["returned"], 0)

    def test_execute_small_recognizes_execution_with_database_written_false(self) -> None:
        def requester(method, url, payload, timeout):
            if url.endswith("/context"):
                return self._context_envelope()
            return self._result_envelope(status="ok", scanned=19, returned=3)

        result = smoke_server(run_execute_small=True, requester=requester)
        execution = result["execute_small"]

        self.assertTrue(execution["execution_performed"])
        self.assertTrue(execution["scoring_execution"])
        self.assertTrue(execution["read_only"])
        self.assertFalse(execution["database_written"])
        self.assertEqual(execution["scanned"], 19)
        self.assertEqual(execution["returned"], 3)

    def test_smoke_extracts_preview_only_from_nested_data(self) -> None:
        browser = mock.Mock(return_value=True)

        def requester(method, url, payload, timeout):
            if url.endswith("/context"):
                return self._context_envelope()
            envelope = self._result_envelope(status="ok", scanned=5, returned=2)
            envelope.update(
                {
                    "preview_status": "wrong-outer-value",
                    "review_url": "http://127.0.0.1:8001/wrong-outer-url",
                }
            )
            envelope["data"].update(
                {
                    "preview_requested": True,
                    "preview_status": "generated",
                    "preview_result_count": 2,
                    "preview_thumbnail_count": 2,
                    "review_url": "http://127.0.0.1:8001/tools/library-search/previews/" + "a" * 48 + "/",
                }
            )
            return envelope

        result = smoke_server(
            run_execute_small=True,
            preview=True,
            open_review=True,
            requester=requester,
            browser_opener=browser,
        )
        preview = result["execute_small"]["preview"]

        self.assertEqual(preview["preview_status"], "generated")
        self.assertEqual(preview["preview_result_count"], 2)
        self.assertIn("/tools/library-search/previews/", preview["review_url"])
        browser.assert_called_once_with(preview["review_url"])

    def test_smoke_safe_defaults_caps_and_no_allow_large_search(self) -> None:
        payloads: list[dict] = []

        def requester(method, url, payload, timeout):
            if payload is not None:
                payloads.append(dict(payload))
            if url.endswith("/context"):
                return self._context_envelope()
            return self._result_envelope(status="ok", scanned=1, returned=1)

        smoke_server(run_estimate=True, run_execute_small=True, requester=requester)

        self.assertEqual(len(payloads), 2)
        for payload in payloads:
            self.assertEqual(payload["limit"], DEFAULT_LIMIT)
            self.assertEqual(payload["candidate_limit"], DEFAULT_CANDIDATE_LIMIT)
            self.assertNotIn("allow_large_search", payload)
            self.assertNotIn("profile", payload)
            self.assertNotIn("path", payload)
        self.assertNotIn("preview", payloads[0])
        self.assertFalse(payloads[1]["preview"])

    def test_smoke_rejects_unsafe_caps_and_preview_without_execution(self) -> None:
        with self.assertRaisesRegex(ValueError, "limit"):
            smoke_server(limit=26, requester=mock.Mock())
        with self.assertRaisesRegex(ValueError, "candidate limit"):
            smoke_server(candidate_limit=1001, requester=mock.Mock())
        with self.assertRaisesRegex(ValueError, "preview requires"):
            smoke_server(preview=True, requester=mock.Mock())

    def test_no_browser_opening_without_explicit_request(self) -> None:
        browser = mock.Mock()

        def requester(method, url, payload, timeout):
            if url.endswith("/context"):
                return self._context_envelope()
            envelope = self._result_envelope(status="ok", scanned=2, returned=1)
            envelope["data"].update(
                {
                    "preview_requested": True,
                    "preview_status": "generated",
                    "preview_result_count": 1,
                    "preview_thumbnail_count": 1,
                    "review_url": "http://127.0.0.1:8001/tools/library-search/previews/" + "b" * 48 + "/",
                }
            )
            return envelope

        smoke_server(run_execute_small=True, preview=True, requester=requester, browser_opener=browser)
        browser.assert_not_called()

    def test_explicit_browser_open_rejects_non_preview_loopback_url(self) -> None:
        browser = mock.Mock()

        def requester(method, url, payload, timeout):
            if url.endswith("/context"):
                return self._context_envelope()
            envelope = self._result_envelope(status="ok", scanned=1, returned=1)
            envelope["data"].update(
                {
                    "preview_requested": True,
                    "preview_status": "generated",
                    "preview_result_count": 1,
                    "preview_thumbnail_count": 1,
                    "review_url": "http://127.0.0.1:8001/not-a-preview",
                }
            )
            return envelope

        with self.assertRaisesRegex(ValueError, "token-scoped"):
            smoke_server(
                run_execute_small=True,
                preview=True,
                open_review=True,
                requester=requester,
                browser_opener=browser,
            )
        browser.assert_not_called()

    def test_print_config_preserves_loopback_and_explicit_origins(self) -> None:
        result = print_config(allowed_origins=["http://localhost:8080"])

        self.assertEqual(result["host"], "127.0.0.1")
        self.assertIn("--host 127.0.0.1", result["canonical_startup"])
        self.assertIn("--allow-origin http://localhost:8080", result["canonical_startup"])
        self.assertEqual(print_config(host="::1")["base_url"], "http://[::1]:8001")
        with self.assertRaisesRegex(ValueError, "localhost"):
            print_config(allowed_origins=["*"])
        with self.assertRaisesRegex(ValueError, "localhost"):
            print_config(allowed_origins=["http://192.168.1.2:8080"])

    def test_cli_writes_no_file_without_explicit_output(self) -> None:
        before = set(self.temp_root.iterdir())
        doctor_result = inspect_openapi_document(self.openapi, base_url="http://127.0.0.1:8001")
        output = io.StringIO()
        with mock.patch("library_manager.llm_operator.doctor_server", return_value=doctor_result):
            with redirect_stdout(output):
                exit_code = main(["doctor", "--json"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(set(self.temp_root.iterdir()), before)
        self.assertEqual(json.loads(output.getvalue())["contract_status"], "expected")

    def test_openapi_descriptions_preserve_exact_three_operations(self) -> None:
        result = inspect_openapi_document(self.openapi, base_url="http://127.0.0.1:8001")
        execute = self.openapi["paths"]["/tools/library-search/execute-small"]["post"]
        estimate = self.openapi["paths"]["/tools/library-search/estimate"]["post"]

        self.assertEqual(result["contract_status"], "expected")
        self.assertIn("data.review_url", execute["description"])
        self.assertIn("database_written=false", execute["description"])
        self.assertIn("without running scoring", estimate["description"])
        self.assertNotIn("/tools/library-search/previews/{preview_id}/", self.openapi["paths"])

    def test_powershell_launcher_print_mode_does_not_start_server(self) -> None:
        powershell = os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\WindowsPowerShell\v1.0\powershell.exe"
        if not Path(powershell).is_file():
            self.skipTest("Windows PowerShell is unavailable")
        launcher = Path(__file__).resolve().parents[1] / "tools" / "start_llm_search_tool.ps1"
        environment = os.environ.copy()
        environment["LIBRARY_MANAGER_PYTHON"] = sys.executable
        completed = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(launcher),
                "-Profile",
                "fixture",
                "-Port",
                "8137",
                "-PrintCommand",
            ],
            cwd=launcher.parents[1],
            env=environment,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("http://127.0.0.1:8137", completed.stdout)
        self.assertIn("Print-only mode; the server was not started.", completed.stdout)
        self.assertIn("--host 127.0.0.1", completed.stdout)

    @staticmethod
    def _context_envelope() -> dict:
        return {
            "ok": True,
            "data": {
                "read_only": True,
                "database_written": False,
                "execution_mode_count": 9,
            },
            "errors": [],
        }

    @staticmethod
    def _result_envelope(
        *,
        status: str,
        scanned: int,
        returned: int,
        candidate_count_estimate: int | None = None,
    ) -> dict:
        return {
            "ok": True,
            "data": {
                "status": status,
                "read_only": True,
                "database_written": False,
                "scanned": scanned,
                "returned": returned,
                "candidate_count": candidate_count_estimate,
                "candidate_count_estimate": candidate_count_estimate,
            },
            "errors": [],
        }


if __name__ == "__main__":
    unittest.main()
