from __future__ import annotations

import os
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from library_manager.api.app import create_app as create_read_only_app
import library_manager.api.writer_app as writer_app
import library_manager.llm_tool_app as llm_tool_app
from library_manager.tools import service


KNOWN_MUTATION_PATHS = {
    "/ingestion/register",
    "/ingestion/hashes/persist",
    "/people/{person_id}/aliases",
    "/identity-assignments/apply",
    "/identity-exclusions/apply",
    "/tags/normalize/apply",
    "/datasets/draft",
    "/datasets/{dataset_id}/versions",
    "/processing/queue-missing-embeddings",
    "/tombstones",
    "/files/move-apply",
}

STUDIO_APPLY_ROUTES = {
    ("POST", "/studio/person-previews/{scan_id}/prepare"),
    ("POST", "/studio/file-operations/{operation_id}/apply"),
    ("POST", "/studio/people-associations/apply"),
}


def route_inventory(app: FastAPI) -> set[tuple[str, str]]:
    inventory: set[tuple[str, str]] = set()
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            normalized = method.upper()
            if normalized in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                inventory.add((normalized, path))
    return inventory


class ApiWriteBoundaryTests(unittest.TestCase):
    def test_default_app_keeps_preflight_and_excludes_known_mutations(self) -> None:
        inventory = route_inventory(create_read_only_app())
        paths = {path for _, path in inventory}
        self.assertIn(("POST", "/ingestion/preflight"), inventory)
        self.assertNotIn(("POST", "/ingestion/register"), inventory)
        self.assertNotIn(("POST", "/ingestion/hashes/persist"), inventory)
        self.assertFalse(paths & KNOWN_MUTATION_PATHS)
        self.assertFalse({path for path in paths if path.endswith("/apply")})

    def test_face_search_remains_only_on_read_only_operator_api(self) -> None:
        read_only_inventory = route_inventory(create_read_only_app())
        face_routes = {
            ("POST", "/face-search/similar"),
            ("POST", "/face-search/compatible"),
            ("POST", "/face-search/similar/review-html"),
            ("POST", "/face-search/compatible/review-html"),
            ("GET", "/faces/{face_id}/neighbors"),
            ("GET", "/faces/{face_id}/compatible"),
        }
        self.assertTrue(face_routes <= read_only_inventory)
        self.assertFalse(face_routes & route_inventory(writer_app.create_app()))
        self.assertFalse(face_routes & route_inventory(llm_tool_app.create_app(profile="fixture")))

    def test_default_app_returns_404_for_writer_routes(self) -> None:
        client = TestClient(create_read_only_app())
        self.assertEqual(client.post("/ingestion/register?profile=fixture", json={}).status_code, 404)
        self.assertEqual(client.post("/ingestion/hashes/persist?profile=fixture", json={}).status_code, 404)

    def test_default_app_still_routes_ingestion_preflight(self) -> None:
        client = TestClient(create_read_only_app())
        with mock.patch.dict(os.environ, {writer_app.ACKNOWLEDGEMENT_ENV_VAR: "incorrect"}):
            response = client.post("/ingestion/preflight?profile=fixture", json={})
        self.assertEqual(response.status_code, 422)

    def test_default_app_does_not_mount_studio_fixture_routers_with_flags_set(self) -> None:
        with mock.patch.dict(os.environ, {
            "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "1",
            "STUDIO_ENABLE_FIXTURE_PEOPLE": "1",
        }):
            app = create_read_only_app()
            studio_families = {path.split("/")[2] for _, path in route_inventory(app)
                               if path.startswith("/studio/")}
            self.assertFalse(studio_families & {
                "file-operations", "people-associations", "people-edit",
                "image-classification", "person-attributes", "saved-searches",
            })
            with TestClient(app) as client:
                for _, path in sorted(STUDIO_APPLY_ROUTES):
                    url = path.replace("{operation_id}", "reviewed-operation").replace("{scan_id}", "reviewed-scan")
                    with self.subTest(url=url):
                        self.assertEqual(client.post(url, params={"profile": "fixture"}, json={}).status_code, 404)

    def test_fixture_service_explicitly_mounts_studio_apply_routes_on_loopback(self) -> None:
        with mock.patch.object(service.uvicorn, "run") as run, mock.patch.object(service, "_watch_fixture_launcher"):
            self.assertEqual(service.main(["--studio-fixture"]), 0)
            args, kwargs = run.call_args
            self.assertEqual(kwargs["host"], "127.0.0.1")
            self.assertTrue(STUDIO_APPLY_ROUTES <= route_inventory(args[0]))
            run.reset_mock()
            with self.assertRaisesRegex(SystemExit, "loopback"):
                service.main(["--studio-fixture", "--host", "0.0.0.0"])
            run.assert_not_called()

    def test_writer_app_exposes_only_controlled_ingestion_routes(self) -> None:
        self.assertEqual(
            route_inventory(writer_app.create_app()),
            {
                ("POST", "/ingestion/preflight"),
                ("POST", "/ingestion/register"),
                ("POST", "/ingestion/hashes/persist"),
            },
        )

    def test_writer_app_startup_requires_exact_acknowledgement(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(writer_app.ACKNOWLEDGEMENT_ENV_VAR, None)
            with self.assertRaises(RuntimeError):
                with TestClient(writer_app.create_app()):
                    pass
        with mock.patch.dict(os.environ, {writer_app.ACKNOWLEDGEMENT_ENV_VAR: "incorrect"}):
            with self.assertRaises(RuntimeError):
                with TestClient(writer_app.create_app()):
                    pass

    def test_writer_request_guard_blocks_clients_that_skip_lifespan(self) -> None:
        client = TestClient(writer_app.create_app())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(writer_app.ACKNOWLEDGEMENT_ENV_VAR, None)
            response = client.post("/ingestion/preflight?profile=fixture", json={})
        self._assert_writer_disabled(response)

    def test_writer_request_guard_blocks_services_before_invocation(self) -> None:
        client = TestClient(writer_app.create_app())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(writer_app.ACKNOWLEDGEMENT_ENV_VAR, None)
            with mock.patch("library_manager.api.ingestion.IngestionPreflightService") as preflight_service:
                preflight_response = client.post(
                    "/ingestion/preflight?profile=fixture",
                    json={"root_id": "fixture_root", "relative_path": "scope"},
                )
            with mock.patch("library_manager.api.ingestion.ControlledFileRegistrationService") as registration_service:
                registration_response = client.post(
                    "/ingestion/register?profile=fixture",
                    json={"root_id": "fixture_root", "relative_path": "scope"},
                )
            with mock.patch("library_manager.api.ingestion.ExactHashPersistenceService") as hash_service:
                hash_response = client.post(
                    "/ingestion/hashes/persist?profile=fixture",
                    json={
                        "root_id": "fixture_root",
                        "relative_path": "scope",
                        "file_ids": [1],
                        "operation_id": "test_operation",
                    },
                )
        self._assert_writer_disabled(preflight_response)
        self._assert_writer_disabled(registration_response)
        self._assert_writer_disabled(hash_response)
        preflight_service.assert_not_called()
        registration_service.assert_not_called()
        hash_service.assert_not_called()

    def test_writer_request_guard_rejects_incorrect_acknowledgement(self) -> None:
        client = TestClient(writer_app.create_app())
        with mock.patch.dict(os.environ, {writer_app.ACKNOWLEDGEMENT_ENV_VAR: "incorrect"}):
            response = client.post("/ingestion/register?profile=fixture", json={})
        self._assert_writer_disabled(response)

    def test_exact_acknowledgement_reaches_validation_and_services_without_lifespan(self) -> None:
        client = TestClient(writer_app.create_app())
        registration = mock.Mock()
        registration.register.return_value = {"status": "ok", "database_written": False}
        hash_persistence = mock.Mock()
        hash_persistence.persist.return_value = {"status": "ok", "database_written": False}
        with mock.patch.dict(
            os.environ,
            {writer_app.ACKNOWLEDGEMENT_ENV_VAR: writer_app.ACKNOWLEDGEMENT_VALUE},
        ):
            validation_response = client.post("/ingestion/preflight?profile=fixture", json={})
            with mock.patch(
                "library_manager.api.ingestion.ControlledFileRegistrationService",
                return_value=registration,
            ):
                registration_response = client.post(
                    "/ingestion/register?profile=fixture",
                    json={"root_id": "fixture_root", "relative_path": "scope"},
                )
            with mock.patch(
                "library_manager.api.ingestion.ExactHashPersistenceService",
                return_value=hash_persistence,
            ):
                hash_response = client.post(
                    "/ingestion/hashes/persist?profile=fixture",
                    json={
                        "root_id": "fixture_root",
                        "relative_path": "scope",
                        "file_ids": [1],
                        "operation_id": "test_operation",
                    },
                )
        self.assertEqual(validation_response.status_code, 422)
        self.assertEqual(registration_response.status_code, 200)
        self.assertEqual(hash_response.status_code, 200)
        registration.register.assert_called_once()
        hash_persistence.persist.assert_called_once()

    def test_removing_acknowledgement_after_startup_fails_closed(self) -> None:
        with mock.patch.dict(
            os.environ,
            {writer_app.ACKNOWLEDGEMENT_ENV_VAR: writer_app.ACKNOWLEDGEMENT_VALUE},
        ):
            with TestClient(writer_app.create_app()) as client:
                self.assertEqual(client.get("/openapi.json").status_code, 200)
                os.environ.pop(writer_app.ACKNOWLEDGEMENT_ENV_VAR, None)
                response = client.get("/openapi.json")
        self._assert_writer_disabled(response)

    def test_writer_app_starts_after_exact_acknowledgement(self) -> None:
        with mock.patch.dict(
            os.environ,
            {writer_app.ACKNOWLEDGEMENT_ENV_VAR: writer_app.ACKNOWLEDGEMENT_VALUE},
        ):
            with TestClient(writer_app.create_app()) as client:
                self.assertEqual(client.get("/openapi.json").status_code, 200)

    def test_writer_supported_startup_passes_only_safe_configuration(self) -> None:
        with mock.patch.dict(
            os.environ,
            {writer_app.ACKNOWLEDGEMENT_ENV_VAR: writer_app.ACKNOWLEDGEMENT_VALUE},
        ):
            with mock.patch.object(writer_app.uvicorn, "run") as run:
                self.assertEqual(writer_app.main(["--host", "localhost", "--port", "8123"]), 0)
        run.assert_called_once_with(
            writer_app.app,
            host="localhost",
            port=8123,
            reload=False,
            log_level="info",
        )

    def test_writer_host_validation_accepts_only_supported_loopback_hosts(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1"):
            with self.subTest(host=host):
                self.assertEqual(writer_app._validate_host(host), host)
        for host in ("0.0.0.0", "192.168.1.10", "example.com", "127.0.0.2", ""):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    writer_app._validate_host(host)

    def test_llm_tool_route_inventory_remains_unchanged(self) -> None:
        self.assertEqual(
            route_inventory(llm_tool_app.create_app(profile="fixture")),
            {
                ("GET", "/tools/library-search/context"),
                ("POST", "/tools/library-search/estimate"),
                ("POST", "/tools/library-search/execute-small"),
            },
        )

    def _assert_writer_disabled(self, response) -> None:
        self.assertEqual(response.status_code, 503)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "disabled")
        self.assertFalse(payload["data"]["writer_api_enabled"])
        self.assertFalse(payload["data"]["database_written"])
        self.assertEqual(payload["data"]["required_environment_variable"], writer_app.ACKNOWLEDGEMENT_ENV_VAR)
        self.assertEqual(payload["errors"][0]["code"], "writer_api_disabled")
        self.assertIn(writer_app.ACKNOWLEDGEMENT_ENV_VAR, payload["errors"][0]["message"])
        self.assertNotIn(writer_app.ACKNOWLEDGEMENT_VALUE, response.text)
        self.assertNotIn("confirmation_token", response.text)


if __name__ == "__main__":
    unittest.main()
