from __future__ import annotations

import os
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from library_manager.api.app import create_app as create_read_only_app
import library_manager.api.writer_app as writer_app
import library_manager.llm_tool_app as llm_tool_app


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

    def test_default_app_returns_404_for_writer_routes(self) -> None:
        client = TestClient(create_read_only_app())
        self.assertEqual(client.post("/ingestion/register?profile=fixture", json={}).status_code, 404)
        self.assertEqual(client.post("/ingestion/hashes/persist?profile=fixture", json={}).status_code, 404)

    def test_default_app_still_routes_ingestion_preflight(self) -> None:
        client = TestClient(create_read_only_app())
        response = client.post("/ingestion/preflight?profile=fixture", json={})
        self.assertEqual(response.status_code, 422)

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


if __name__ == "__main__":
    unittest.main()
