from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.config import AppConfig, CONFIG_ENV_VAR, load_config, resolve_config_path
from library_manager.root_config import DuplicateRootIdError, DuplicateRootPathError, LocalConfigStore, RootPathUnavailableError
from library_manager.tools.root_config_utility import main as root_config_main


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class ConfigPathTests(unittest.TestCase):
    def test_default_uses_local_app_data_and_env_override_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"LOCALAPPDATA": tmp}
            self.assertEqual(resolve_config_path(environ=env, prefer_existing=False), Path(tmp) / "FiftyOneFifty" / "config.json")
            override = Path(tmp) / "custom.json"
            env[CONFIG_ENV_VAR] = str(override)
            self.assertEqual(resolve_config_path(environ=env), override)

    def test_load_missing_config_returns_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.json"
            config = load_config(path)
            self.assertEqual(config.config_path, path)
            self.assertEqual(config.library_roots, [])
            self.assertTrue(str(config.database.production_path).endswith("library_index.sqlite"))


class RootOperationTests(unittest.TestCase):
    def test_atomic_save_backup_and_root_operations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "root-a"
            root_b = Path(tmp) / "root-b"
            root_a.mkdir()
            root_b.mkdir()
            config_path = Path(tmp) / "config.json"
            store = LocalConfigStore(config_path)
            store.initialize(production_path=FIXTURE, fixture_path=FIXTURE)
            store.add_root(root_id="ig", path=root_a, name="IG", role="identity_registry")
            self.assertTrue(config_path.exists())
            self.assertTrue(config_path.with_name("config.json.bak").exists())

            store.edit_root("ig", name="Instagram", role="archive", notes="local only")
            store.set_enabled("ig", False)
            store.change_location("ig", root_b)
            root = store.list_roots()[0]
            self.assertEqual(root.root_id, "ig")
            self.assertEqual(root.root_name, "Instagram")
            self.assertEqual(root.path, root_b)
            self.assertFalse(root.enabled)

            store.set_enabled("ig", True)
            store.unregister("ig")
            self.assertTrue(root_b.exists())
            self.assertEqual(store.list_roots(), [])

    def test_duplicate_id_and_path_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "root-a"
            root_b = Path(tmp) / "root-b"
            root_a.mkdir()
            root_b.mkdir()
            store = LocalConfigStore(Path(tmp) / "config.json")
            store.add_root(root_id="ig", path=root_a)
            with self.assertRaises(DuplicateRootIdError):
                store.add_root(root_id="ig", path=root_b)
            with self.assertRaises(DuplicateRootPathError):
                store.add_root(root_id="other", path=root_a)

    def test_missing_path_requires_explicit_allowance_and_root_id_survives_drive_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalConfigStore(Path(tmp) / "config.json")
            missing_g = Path(r"G:\example\ig")
            missing_h = Path(r"H:\example\ig")
            with self.assertRaises(RootPathUnavailableError):
                store.add_root(root_id="ig", path=missing_g)
            store.add_root(root_id="ig", path=missing_g, allow_unavailable=True)
            store.change_location("ig", missing_h, allow_unavailable=True)
            root = store.list_roots()[0]
            self.assertEqual(root.root_id, "ig")
            self.assertEqual(root.path, missing_h)

    def test_reorder_and_cli_logic_without_gui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "a"
            root_b = Path(tmp) / "b"
            root_a.mkdir()
            root_b.mkdir()
            config_path = Path(tmp) / "config.json"
            store = LocalConfigStore(config_path)
            store.add_root(root_id="a", path=root_a)
            store.add_root(root_id="b", path=root_b)
            store.reorder(["b", "a"])
            self.assertEqual([root.root_id for root in store.list_roots()], ["b", "a"])
            self.assertEqual(root_config_main(["--config", str(config_path), "list"]), 0)

    def test_normalization_preserves_provider_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = {
                "database": {"production_path": str(FIXTURE), "fixture_path": str(FIXTURE)},
                "library_roots": [{"root_id": "ig", "root_name": "ig", "path": str(Path(tmp)), "role": "archive"}],
                "providers": [
                    {
                        "provider_id": "cloud_test",
                        "provider_type": "openai_compatible",
                        "enabled": True,
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "LIBRARY_MANAGER_TEST_KEY",
                        "local": False,
                    }
                ],
            }
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            config = load_config(path)
            self.assertEqual(config.library_roots[0].root_name, "ig")
            self.assertEqual(config.providers[0].provider_id, "cloud_test")
            self.assertEqual(config.providers[0].api_key_env, "LIBRARY_MANAGER_TEST_KEY")

    def test_config_changes_do_not_write_sqlite(self) -> None:
        before = FIXTURE.stat()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            store = LocalConfigStore(Path(tmp) / "config.json")
            store.initialize(production_path=FIXTURE, fixture_path=FIXTURE)
            store.add_root(root_id="fixture", path=root)
            store.unregister("fixture")
        after = FIXTURE.stat()
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)


class RootApiStatusTests(unittest.TestCase):
    def test_service_distinguishes_configured_and_sqlite_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            present = Path(tmp) / "present"
            configured_only = Path(tmp) / "configured-only"
            present.mkdir()
            configured_only.mkdir()
            config_path = Path(tmp) / "config.json"
            payload = AppConfig.from_dict(
                {
                    "database": {"production_path": str(FIXTURE), "fixture_path": str(FIXTURE)},
                    "library_roots": [
                        {"root_id": "ig", "name": "IG", "path": str(present), "role": "archive"},
                        {"root_id": "missing_root", "name": "Missing", "path": str(Path(tmp) / "missing"), "role": "archive"},
                        {"root_id": "configured_only", "name": "Configured Only", "path": str(configured_only), "role": "scratch"},
                    ],
                },
                config_path=config_path,
            )
            LocalConfigStore(config_path).save(payload)
            with patch.dict(os.environ, {CONFIG_ENV_VAR: str(config_path)}, clear=False):
                client = TestClient(create_app())
                response = client.get("/roots?profile=fixture")
                self.assertEqual(response.status_code, 200)
                rows = {item["root_id"]: item for item in response.json()["data"]}
            self.assertEqual(rows["ig"]["source"], "configured_and_sqlite")
            self.assertEqual(rows["ig"]["path_status"], "available")
            self.assertEqual(rows["missing_root"]["source"], "configured_only")
            self.assertEqual(rows["missing_root"]["path_status"], "missing")
            self.assertEqual(rows["configured_only"]["source"], "configured_only")
            sqlite_only = next(item for item in response.json()["data"] if item["database_root_name"] == "erome2")
            self.assertIsNone(sqlite_only["logical_root_id"])
            self.assertEqual(sqlite_only["source"], "sqlite_only")

    def test_explicit_database_root_name_round_trips_without_becoming_display_or_path_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_path = Path(tmp) / "library"
            root_path.mkdir()
            config_path = Path(tmp) / "config.json"
            config = AppConfig.from_dict(
                {
                    "database": {"production_path": str(FIXTURE), "fixture_path": str(FIXTURE)},
                    "library_roots": [
                        {
                            "root_id": "ig",
                            "name": "Instagram Library",
                            "database_root_name": "instagram_registered",
                            "path": str(root_path),
                        }
                    ],
                },
                config_path=config_path,
            )
            LocalConfigStore(config_path).save(config)
            loaded = load_config(config_path).library_roots[0]
            self.assertEqual(loaded.root_id, "ig")
            self.assertEqual(loaded.root_name, "Instagram Library")
            self.assertEqual(loaded.database_root_name, "instagram_registered")
            self.assertEqual(loaded.path, root_path)


if __name__ == "__main__":
    unittest.main()
