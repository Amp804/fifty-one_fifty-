from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from library_manager.config import AppConfig
from library_manager.db.repositories import LibraryRepository
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.relocation_preflight import RelocationService
from library_manager.root_inventory import RootInventoryService
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver
from library_manager.search_execution import SearchExecutionOptions, execute_search


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class CanonicalRootResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "roots.sqlite"
        self.current_root = self.base / "H_drive" / "image_library" / "ig"
        self.current_root.mkdir(parents=True)
        self._seed_root_database(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_explicit_mapping_keeps_logical_identity_stable_across_drive_change(self) -> None:
        resolver = LibraryRootResolver(ReadOnlySQLite(self.db_path), self._config())
        resolved = resolver.resolve("ig")
        self.assertEqual(resolved.logical_root_id, "ig")
        self.assertEqual(resolved.display_name, "Instagram Library")
        self.assertEqual(resolved.configured_database_root_name, "instagram_registered")
        self.assertEqual(resolved.database_root_name, "instagram_registered")
        self.assertTrue(resolved.database_mapping_proven)
        self.assertEqual(resolved.filesystem_root, self.current_root)
        self.assertIn("configured_database_root_name", resolved.resolution_source)

        alias = resolver.resolve("Instagram Library")
        self.assertEqual(alias.logical_root_id, "ig")
        self.assertIn("configured_display_alias", alias.resolution_source)

    def test_unproven_explicit_mapping_is_inventory_only_and_omitted_from_reverse_map(self) -> None:
        config = self._config(database_root_name="instagram_registred")
        resolver = LibraryRootResolver(ReadOnlySQLite(self.db_path), config)

        with self.assertRaises(LibraryRootResolutionError) as caught:
            resolver.resolve("ig", require_database=True)
        self.assertEqual(caught.exception.code, "unproven_database_root")

        inspected = resolver.inspect_configured(config.library_roots[0])
        self.assertEqual(inspected.configured_database_root_name, "instagram_registred")
        self.assertIsNone(inspected.database_root_name)
        self.assertFalse(inspected.database_mapping_proven)
        self.assertTrue(any("blocked" in warning for warning in inspected.warnings))
        self.assertNotIn("instagram_registred", resolver.database_to_logical_map())

        inventory = RootInventoryService(LibraryRepository(ReadOnlySQLite(self.db_path)), config).list_roots()
        root = next(item for item in inventory if item.get("logical_root_id") == "ig")
        self.assertEqual(root["configured_database_root_name"], "instagram_registred")
        self.assertIsNone(root["database_root_name"])
        self.assertFalse(root["database_mapping_proven"])
        self.assertEqual(root["status"], "partially_available")
        self.assertTrue(any("blocked" in warning for warning in root["status_warnings"]))

    def test_unknown_ambiguous_disabled_and_duplicate_mappings_fail_closed(self) -> None:
        resolver = LibraryRootResolver(ReadOnlySQLite(self.db_path), self._config())
        with self.assertRaisesRegex(LibraryRootResolutionError, "not configured"):
            resolver.resolve("unknown")

        ambiguous = self._config(
            extra_roots=[
                {
                    "root_id": "other",
                    "name": "Instagram Library",
                    "database_root_name": "other_registered",
                    "path": str(self.base / "other"),
                }
            ]
        )
        with self.assertRaisesRegex(LibraryRootResolutionError, "ambiguous"):
            LibraryRootResolver(ReadOnlySQLite(self.db_path), ambiguous).resolve("Instagram Library")

        disabled = self._config(enabled=False)
        with self.assertRaisesRegex(LibraryRootResolutionError, "disabled"):
            LibraryRootResolver(ReadOnlySQLite(self.db_path), disabled).resolve("ig", require_enabled=True)

        duplicate = self._config(
            extra_roots=[
                {
                    "root_id": "other",
                    "name": "Other",
                    "database_root_name": "instagram_registered",
                    "path": str(self.base / "other"),
                }
            ]
        )
        with self.assertRaisesRegex(LibraryRootResolutionError, "claimed"):
            LibraryRootResolver(ReadOnlySQLite(self.db_path), duplicate).resolve("ig")

    def test_path_evidence_is_case_insensitive_but_not_required_after_explicit_mapping(self) -> None:
        path_config = self._config(database_root_name=None, filesystem_root=Path(r"g:\LIBRARY\IG"))
        resolved = LibraryRootResolver(ReadOnlySQLite(self.db_path), path_config).resolve("ig")
        self.assertEqual(resolved.database_root_name, "instagram_registered")
        self.assertIn("sqlite_filesystem_path", resolved.resolution_source)

    def test_root_location_outputs_keep_sqlite_path_as_legacy_evidence_after_configured_move(self) -> None:
        database_before = self.db_path.read_bytes()
        legacy_config = self._config(filesystem_root=Path(r"G:\library\ig"))
        current_config = self._config(filesystem_root=self.current_root)

        legacy_locations = RelocationService(
            ReadOnlySQLite(self.db_path),
            config=legacy_config,
        ).root_locations("ig")
        service = RelocationService(ReadOnlySQLite(self.db_path), config=current_config)
        current_locations = service.root_locations("ig")
        readiness = service.relocation_readiness("ig")

        self.assertEqual(legacy_locations["current_path"], r"G:\library\ig")
        self.assertEqual(current_locations["current_path"], str(self.current_root))
        self.assertEqual(readiness["current_path"], str(self.current_root))
        for payload in (legacy_locations, current_locations, readiness):
            self.assertEqual(payload["database_root_name"], "instagram_registered")
            self.assertEqual(payload["database_root_path_evidence"], r"G:\library\ig")
            self.assertEqual(payload["database_path_evidence_role"], "legacy_root_identity_evidence")
            self.assertEqual(payload["current_path_source"], "configuration")
            self.assertTrue(payload["current_path_authoritative"])
            self.assertFalse(payload["database_root_evidence"]["authoritative_current"])
            self.assertTrue(payload["root_identity_proven"])
            self.assertTrue(payload["current_resolution_available"])
        self.assertTrue(legacy_locations["database_path_matches_configured_current"])
        self.assertFalse(current_locations["database_path_matches_configured_current"])
        self.assertFalse(readiness["database_path_matches_configured_current"])
        self.assertEqual(current_locations["locations"], [])
        self.assertEqual(self.db_path.read_bytes(), database_before)

    def test_root_location_outputs_fail_closed_for_unproven_conflicting_and_ambiguous_identity(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, 'library', 2, 1, 0, 0, 0, '2026-07-18T00:00:00Z')
                """,
                ("other_registered", r"Z:\other"),
            )
            conn.commit()

        missing = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.db_path),
                    "fixture_path": str(self.db_path),
                },
                "library_roots": [],
            }
        )
        wrong_identity = self._config(
            database_root_name="other_registered",
            filesystem_root=Path(r"G:\library\ig"),
        )
        conflicting_claim = self._config(
            extra_roots=[
                {
                    "root_id": "other",
                    "name": "Other",
                    "database_root_name": "instagram_registered",
                    "path": str(self.base / "other"),
                }
            ]
        )
        ambiguous_logical = self._config(
            extra_roots=[
                {
                    "root_id": "ig",
                    "name": "Duplicate IG",
                    "database_root_name": "other_registered",
                    "path": str(self.base / "duplicate"),
                }
            ]
        )
        scenarios = (
            ("missing", missing, "unknown_logical_root"),
            ("wrong_identity", wrong_identity, "ambiguous_database_root"),
            ("conflicting_claim", conflicting_claim, "ambiguous_database_root"),
            ("ambiguous_logical", ambiguous_logical, "ambiguous_logical_root"),
        )
        for name, config, expected_code in scenarios:
            for method_name in ("root_locations", "relocation_readiness"):
                with self.subTest(name=name, method=method_name):
                    service = RelocationService(ReadOnlySQLite(self.db_path), config=config)
                    payload = getattr(service, method_name)("ig")
                    self.assertEqual(payload["status"], "blocked")
                    self.assertEqual(payload["validation_errors"][0]["code"], expected_code)
                    self.assertFalse(payload["root_identity_proven"])
                    self.assertFalse(payload["current_resolution_available"])
                    self.assertFalse(payload["current_path_authoritative"])
                    self.assertIsNone(payload["current_path"])
                    self.assertIsNone(payload["database_root_path_evidence"])

    def test_search_maps_logical_criteria_and_result_identity_before_execution(self) -> None:
        search_db = self.base / "search.sqlite"
        shutil.copy2(FIXTURE, search_db)
        config_path = self.base / "search-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(search_db), "fixture_path": str(search_db)},
                    "library_roots": [
                        {
                            "root_id": "instagram_library",
                            "name": "Instagram Library",
                            "database_root_name": "ig",
                            "path": r"H:\image_library\ig",
                            "enabled": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        captured: dict[str, SearchExecutionOptions] = {}

        def fake_execute(_db, options, _capability):
            captured["options"] = options
            return {
                "search_id": options.search_id,
                "status": "ok",
                "read_only": True,
                "database_written": False,
                "scanned": 1,
                "returned": 1,
                "results": [{"file_id": 101, "root_name": "ig", "relative_path": "person\\image.jpg"}],
            }

        try:
            with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=fake_execute):
                result = execute_search(
                    ReadOnlySQLite(search_db),
                    SearchExecutionOptions(
                        search_id="body_framing_search",
                        root_ids=("instagram_library",),
                    ),
                )
        finally:
            if previous is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous

        self.assertEqual(captured["options"].root_ids, ("instagram_library",))
        self.assertEqual(captured["options"].database_root_names, ("ig",))
        self.assertEqual(result["results"][0]["logical_root_id"], "instagram_library")
        self.assertEqual(result["results"][0]["database_root_name"], "ig")

    def test_unresolved_search_root_blocks_before_mode_execution(self) -> None:
        search_db = self.base / "unresolved-search.sqlite"
        shutil.copy2(FIXTURE, search_db)
        config_path = self.base / "unresolved-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(search_db), "fixture_path": str(search_db)},
                    "library_roots": [
                        {
                            "root_id": "unmapped",
                            "name": "Unmapped",
                            "database_root_name": "instagram_registred",
                            "path": r"H:\unmapped",
                            "enabled": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            with mock.patch(
                "library_manager.search_execution._execute_search_impl",
                side_effect=AssertionError("unresolved root reached search execution"),
            ):
                result = execute_search(
                    ReadOnlySQLite(search_db),
                    SearchExecutionOptions(search_id="body_framing_search", root_ids=("unmapped",)),
                )
        finally:
            if previous is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["validation_errors"][0]["code"], "unproven_database_root")

    def test_relocation_preflight_maps_destination_by_logical_root(self) -> None:
        destination = Path(r"H:\image_library\ig")
        inventory = RelocationService(ReadOnlySQLite(self.db_path), config=self._config()).inventory(
            root_ids=["ig"],
            proposed_root_paths={"ig": str(destination)},
            sample_limit=2,
            filesystem_check_limit=2,
        )
        self.assertEqual(inventory["status"], "ok")
        root = inventory["root_summaries"][0]
        self.assertEqual(root["logical_root_id"], "ig")
        self.assertEqual(root["database_root_name"], "instagram_registered")
        self.assertEqual(root["proposed_filesystem_root"], str(destination))
        self.assertTrue(root["identity_stable"])
        self.assertTrue(root["location_change_only"])
        self.assertFalse(inventory["database_written"])

    def test_unresolved_relocation_root_blocks_before_destination_validation(self) -> None:
        config = self._config(database_root_name="instagram_registred", filesystem_root=self.base / "unmapped")
        service = RelocationService(ReadOnlySQLite(self.db_path), config=config)
        with mock.patch.object(
            service,
            "_destination_validation",
            side_effect=AssertionError("unresolved root reached destination validation"),
        ):
            inventory = service.inventory(
                root_ids=["ig"],
                proposed_root_paths={"ig": r"H:\destination\ig"},
                destination_path=r"H:\destination\ig",
                mode="validate_destination",
            )
        self.assertEqual(inventory["status"], "blocked")
        self.assertEqual(inventory["registered_file_count"], 0)
        self.assertEqual(inventory["validation_errors"][0]["code"], "unproven_database_root")

    def _config(
        self,
        *,
        database_root_name: str | None = "instagram_registered",
        filesystem_root: Path | None = None,
        enabled: bool = True,
        extra_roots: list[dict[str, object]] | None = None,
    ) -> AppConfig:
        root: dict[str, object] = {
            "root_id": "ig",
            "name": "Instagram Library",
            "path": str(filesystem_root or self.current_root),
            "enabled": enabled,
            "role": "identity_registry",
        }
        if database_root_name is not None:
            root["database_root_name"] = database_root_name
        return AppConfig.from_dict(
            {
                "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                "library_roots": [root, *(extra_roots or [])],
            }
        )

    def _seed_root_database(self, path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT,
                    role TEXT,
                    priority INTEGER,
                    enabled INTEGER,
                    face_default INTEGER,
                    build_identity_centroids INTEGER,
                    read_exif_tags INTEGER,
                    last_config_seen TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL,
                    root_name TEXT,
                    relative_path TEXT,
                    parent_folder TEXT,
                    filename TEXT,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                INSERT INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, ?, 1, 1, 1, 1, 1, '2026-07-18T00:00:00Z')
                """,
                ("instagram_registered", r"G:\library\ig", "identity_registry"),
            )
            conn.execute(
                """
                INSERT INTO files (
                    file_id, path, root_name, relative_path, parent_folder, filename, size_bytes, mtime_ns, missing
                ) VALUES (1, ?, 'instagram_registered', 'person\\image.jpg', 'person', 'image.jpg', 10, 1, 0)
                """,
                (r"G:\library\ig\person\image.jpg",),
            )
            conn.commit()


if __name__ == "__main__":
    unittest.main()
