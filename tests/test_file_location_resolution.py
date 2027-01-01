from __future__ import annotations

import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

from PIL import Image

from library_manager.config import (
    AppConfig,
    DatabaseConfig,
    LibraryRootConfig,
    PathsConfig,
)
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
from library_manager.face_search import artifacts as face_artifacts
from library_manager.face_search.artifacts import attach_review_artifacts
from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
)
from library_manager.image_io.broken_files import classify_decode_failure_rows
from library_manager.relocation_preflight import RelocationService
from library_manager.search_export import SearchThumbnailOptions, attach_search_thumbnails


class CurrentFileLocationResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.legacy_root = self.base / "legacy_G_equivalent"
        self.current_root = self.base / "configured_K_equivalent"
        self.relative = Path("folder") / "nested" / "image.png"
        self.legacy_file = self.legacy_root / self.relative
        self.current_file = self.current_root / self.relative
        self.legacy_file.parent.mkdir(parents=True)
        self.current_file.parent.mkdir(parents=True)
        Image.new("RGB", (64, 64), (220, 15, 15)).save(
            self.legacy_file, "PNG", compress_level=0
        )
        Image.new("RGB", (64, 64), (15, 220, 15)).save(
            self.current_file, "PNG", compress_level=0
        )
        self.db_path = self.base / "fixture.sqlite"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    role TEXT,
                    enabled INTEGER
                );
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    root_name TEXT,
                    relative_path TEXT,
                    parent_folder TEXT,
                    filename TEXT,
                    extension TEXT,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER DEFAULT 0,
                    read_error TEXT
                );
                """
            )
            details = self.current_file.stat()
            conn.execute(
                "INSERT INTO roots(root_name, path, role, enabled) VALUES (?, ?, 'library', 1)",
                ("ig", str(self.legacy_root)),
            )
            conn.execute(
                """
                INSERT INTO files(
                    file_id, path, root_name, relative_path, parent_folder,
                    filename, extension, size_bytes, mtime_ns, missing, read_error
                ) VALUES (1, ?, 'ig', ?, 'folder\\nested', 'image.png', '.png', ?, ?, 0, NULL)
                """,
                (
                    str(self.legacy_file),
                    r"folder\nested/image.png",
                    details.st_size,
                    details.st_mtime_ns,
                ),
            )
            conn.commit()
        self.config = self._config(
            [
                LibraryRootConfig(
                    root_id="ig-current",
                    root_name="Instagram current",
                    database_root_name="ig",
                    path=self.current_root,
                )
            ]
        )
        self.db = ReadOnlySQLite(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_resolves_only_configured_current_location_without_writes(self) -> None:
        database_before = _sha256(self.db_path)
        config_before = self.config.to_dict()
        resolver = CurrentFileLocationResolver(self.db, self.config)
        current = resolver.resolve_file_id(1)
        self.assertEqual(current.path, self.current_file.absolute())
        self.assertNotEqual(current.path, self.legacy_file.absolute())
        with resolver.open_resolved(current) as verified:
            with Image.open(verified.handle) as image:
                self.assertEqual(image.getpixel((0, 0)), (15, 220, 15))
        self.assertEqual(_sha256(self.db_path), database_before)
        self.assertEqual(self.config.to_dict(), config_before)

    def test_forty_six_legacy_separator_spellings_resolve(self) -> None:
        separators = ("\\", "/", "\\\\", "//", "\\/", "/\\", "\\\\\\", "///")
        spellings = []
        for first in separators:
            for second in separators:
                spelling = f"folder{first}nested{second}image.png"
                if spelling not in spellings:
                    spellings.append(spelling)
        self.assertGreaterEqual(len(spellings), 46)
        for spelling in spellings[:46]:
            with self.subTest(spelling=spelling):
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("UPDATE files SET relative_path=? WHERE file_id=1", (spelling,))
                    conn.commit()
                database_before = _sha256(self.db_path)
                resolved = CurrentFileLocationResolver(
                    ReadOnlySQLite(self.db_path),
                    self.config,
                ).resolve_file_id(1)
                self.assertEqual(resolved.path, self.current_file.absolute())
                self.assertEqual(_sha256(self.db_path), database_before)

    def test_unicode_and_long_current_paths_open_through_verified_descriptor(self) -> None:
        relative_paths = [
            "unicodé/图像.png",
            "/".join(["long-segment-" + ("x" * 35)] * 6) + "/image.png",
        ]
        for relative_path in relative_paths:
            with self.subTest(relative_path=relative_path):
                target = self.current_root.joinpath(*relative_path.split("/"))
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGB", (12, 12), (4, 5, 6)).save(target, "PNG")
                except OSError:
                    if len(str(target)) > 260:
                        self.skipTest("The fixture volume does not support this long-path spelling")
                    raise
                details = target.stat()
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute(
                        "UPDATE files SET relative_path=?, filename=?, size_bytes=?, mtime_ns=? WHERE file_id=1",
                        (relative_path, target.name, details.st_size, details.st_mtime_ns),
                    )
                    conn.commit()
                resolver = CurrentFileLocationResolver(ReadOnlySQLite(self.db_path), self.config)
                location = resolver.resolve_file_id(1)
                with resolver.open_resolved(location) as verified:
                    with Image.open(verified.handle) as image:
                        image.load()
                        self.assertEqual(image.size, (12, 12))

    def test_traversal_absolute_and_containment_escapes_fail_closed(self) -> None:
        for unsafe in (r"..\outside.png", r"G:\outside.png", r"\server\share\outside.png"):
            with self.subTest(unsafe=unsafe):
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("UPDATE files SET relative_path=? WHERE file_id=1", (unsafe,))
                    conn.commit()
                with self.assertRaises(CurrentFileLocationError) as caught:
                    CurrentFileLocationResolver(
                        ReadOnlySQLite(self.db_path),
                        self.config,
                    ).resolve_file_id(1)
                self.assertIn(caught.exception.code, {"unsafe_relative_path", "containment_escape"})

    def test_case_separator_and_unicode_normalization_conflicts_fail_closed(self) -> None:
        composed_relative = "folder/Caf\u00e9.png"
        composed = self.current_root / Path(composed_relative)
        composed.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (1, 2, 3)).save(composed, "PNG")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE files SET relative_path=? WHERE file_id=1",
                (composed_relative,),
            )
            conn.execute(
                """
                INSERT INTO files(file_id, path, root_name, relative_path, filename, extension)
                VALUES (2, ?, 'ig', ?, 'cafe.png', '.png')
                """,
                (str(self.legacy_root / "other.png"), "FOLDER\\Cafe\u0301.png"),
            )
            conn.commit()
        with self.assertRaises(CurrentFileLocationError) as caught:
            CurrentFileLocationResolver(ReadOnlySQLite(self.db_path), self.config).resolve_file_id(1)
        self.assertEqual(caught.exception.code, "ambiguous_relative_path")

    def test_all_accepted_separator_and_dot_aliases_fail_for_either_row(self) -> None:
        aliases = (
            r"folder\nested\image.png",
            r"folder\\nested\image.png",
            r"folder/nested\image.png",
            r"folder\.\nested\image.png",
            r".\folder///nested\\image.png",
            r"folder\/\.//nested\\\image.png",
        )
        for alias in aliases[1:]:
            with self.subTest(alias=alias):
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("DELETE FROM files WHERE file_id=2")
                    conn.execute(
                        "UPDATE files SET relative_path=? WHERE file_id=1",
                        (aliases[0],),
                    )
                    conn.execute(
                        """
                        INSERT INTO files(file_id, path, root_name, relative_path, filename, extension)
                        VALUES (2, ?, 'ig', ?, 'image.png', '.png')
                        """,
                        (str(self.legacy_root / f"alias-{len(alias)}.png"), alias),
                    )
                    conn.commit()
                for file_id in (1, 2):
                    with self.subTest(alias=alias, file_id=file_id):
                        with self.assertRaises(CurrentFileLocationError) as caught:
                            CurrentFileLocationResolver(
                                ReadOnlySQLite(self.db_path),
                                self.config,
                            ).resolve_file_id(file_id)
                        self.assertEqual(caught.exception.code, "ambiguous_relative_path")

    def test_root_collision_index_scans_each_root_once_and_file_lookup_uses_primary_key(self) -> None:
        resolver = CurrentFileLocationResolver(self.db, self.config)
        resolver.resolve_file_ids([1, 1])
        root_scans = [
            entry
            for entry in self.db.query_log
            if "SELECT file_id, relative_path" in entry.sql
            and "WHERE root_name = ?" in entry.sql
        ]
        self.assertEqual(len(root_scans), 1)
        with closing(sqlite3.connect(self.db_path)) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT file_id, root_name, relative_path FROM files WHERE file_id = ?",
                (1,),
            ).fetchall()
            root_plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT file_id, relative_path FROM files WHERE root_name = ?",
                ("ig",),
            ).fetchall()
        self.assertTrue(any("INTEGER PRIMARY KEY" in str(row).upper() for row in plan))
        self.assertTrue(any("SCAN FILES" in str(row).upper() for row in root_plan))

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 aliases are Windows-specific")
    def test_windows_short_name_root_alias_remains_blocked(self) -> None:
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(
            str(self.current_root),
            buffer,
            len(buffer),
        )
        if not length or length >= len(buffer):
            self.skipTest("A Windows short-name spelling is unavailable")
        short_root = Path(buffer.value)
        if os.path.normcase(str(short_root)) == os.path.normcase(str(self.current_root)):
            self.skipTest("The fixture volume did not produce a distinct 8.3 spelling")
        short_config = self._config(
            [
                LibraryRootConfig(
                    root_id="ig-current",
                    root_name="Instagram current",
                    database_root_name="ig",
                    path=short_root,
                )
            ]
        )
        with self.assertRaises(CurrentFileLocationError) as caught:
            CurrentFileLocationResolver(self.db, short_config).resolve_file_id(1)
        self.assertEqual(caught.exception.code, "filesystem_root_alias")

    def test_missing_and_ambiguous_root_identity_fail_closed(self) -> None:
        with self.assertRaises(CurrentFileLocationError) as missing:
            CurrentFileLocationResolver(
                self.db,
                self._config([]),
            ).resolve_file_id(1)
        self.assertEqual(missing.exception.code, "unresolved_database_root")

        duplicate = LibraryRootConfig(
            root_id="duplicate",
            root_name="Duplicate",
            database_root_name="ig",
            path=self.current_root,
        )
        with self.assertRaises(CurrentFileLocationError) as ambiguous:
            CurrentFileLocationResolver(
                self.db,
                self._config([*self.config.library_roots, duplicate]),
            ).resolve_file_id(1)
        self.assertEqual(ambiguous.exception.code, "ambiguous_database_root")

    def test_reparse_file_or_parent_fails_closed_where_supported(self) -> None:
        target = self.base / "outside.png"
        Image.new("RGB", (8, 8), (1, 1, 1)).save(target, "PNG")
        self.current_file.unlink()
        try:
            os.symlink(target, self.current_file)
        except (OSError, NotImplementedError):
            self.skipTest("Creating a symlink/reparse fixture is unavailable")
        with self.assertRaises(CurrentFileLocationError) as caught:
            CurrentFileLocationResolver(self.db, self.config).resolve_file_id(1)
        self.assertEqual(caught.exception.code, "reparse_path")

    def test_track_a_thumbnail_and_face_artifacts_never_open_legacy_path(self) -> None:
        resolver = CurrentFileLocationResolver(self.db, self.config)
        opened: list[Path] = []
        real_os_open = os.open

        def recording_open(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                opened.append(Path(path))
            return real_os_open(path, *args, **kwargs)

        manifest = {
            "export_safety": {},
            "results": [
                {
                    "file_id": 1,
                    "root_name": "ig",
                    "relative_path": r"folder\nested/image.png",
                    "path": str(self.legacy_file),
                    "metadata": {},
                }
            ],
        }
        with mock.patch("library_manager.file_location.os.open", side_effect=recording_open):
            enriched = attach_search_thumbnails(
                manifest,
                report_path=self.base / "search.html",
                options=SearchThumbnailOptions(self.base / "thumbs", size=32),
                location_resolver=resolver,
            )
        self.assertTrue(enriched["results"][0]["thumbnail"]["generated"])
        self.assertIn(self.current_file.absolute(), opened)
        self.assertNotIn(self.legacy_file.absolute(), opened)

        face_result = {
            "anchor": {
                "file_id": 1,
                "root_name": "ig",
                "relative_path": r"folder\nested/image.png",
                "absolute_path": str(self.legacy_file),
            },
            "candidates": [],
        }
        opened.clear()
        with mock.patch("library_manager.file_location.os.open", side_effect=recording_open):
            attach_review_artifacts(
                face_result,
                self.base / "face_review",
                location_resolver=resolver,
            )
        self.assertIn(self.current_file.absolute(), opened)
        self.assertNotIn(self.legacy_file.absolute(), opened)

    def test_broken_file_and_relocation_source_checks_use_current_location(self) -> None:
        resolver = CurrentFileLocationResolver(self.db, self.config)
        rows = [
            {
                "file_id": 1,
                "root_name": "ig",
                "relative_path": r"folder\nested/image.png",
                "absolute_path": str(self.legacy_file),
                "extension": ".png",
            }
        ]
        classified = classify_decode_failure_rows(
            rows,
            location_resolver=resolver,
        )
        evidence = classified[0]["broken_file_classification"]
        self.assertEqual(Path(evidence["path"]), self.current_file.absolute())
        self.assertTrue(evidence["pillow_ok"])

        checked = RelocationService(self.db, self.config)._source_checks(
            [{"root_id": "ig-current", "database_root_name": "ig"}],
            filesystem_check_limit=5,
        )
        row = checked["sample_rows"]["global"][0]
        self.assertEqual(row["absolute_path"], str(self.legacy_file))
        self.assertEqual(Path(row["filesystem_checked_path"]), self.current_file.absolute())
        self.assertTrue(row["exists"])
        self.assertTrue(row["readable"])

    def test_replacement_between_resolution_and_thumbnail_read_leaves_no_artifact(self) -> None:
        replaced = False

        def replace_after_precheck(stage: str, file_id: int, path: Path) -> None:
            nonlocal replaced
            if stage == "after_pre_open_validation" and not replaced:
                replaced = True
                self._replace_current_file_preserving_metadata()

        resolver = CurrentFileLocationResolver(
            self.db,
            self.config,
            verification_hook=replace_after_precheck,
        )
        thumbnail_dir = self.base / "replacement_thumbnails"
        enriched = attach_search_thumbnails(
            {
                "export_safety": {},
                "results": [{"file_id": 1, "metadata": {}}],
            },
            report_path=self.base / "replacement.html",
            options=SearchThumbnailOptions(thumbnail_dir, size=32),
            location_resolver=resolver,
        )
        self.assertFalse(enriched["results"][0]["thumbnail"]["generated"])
        self.assertEqual(list(thumbnail_dir.iterdir()), [])

    def test_root_and_parent_replacement_seams_fail_closed(self) -> None:
        for component in ("root", "parent"):
            with self.subTest(component=component):
                replaced = False

                def replace_component(stage: str, file_id: int, path: Path) -> None:
                    nonlocal replaced
                    if stage != "after_pre_open_validation" or replaced:
                        return
                    replaced = True
                    if component == "root":
                        original = self.current_root
                        displaced = self.base / "displaced_root"
                        os.replace(original, displaced)
                        self.current_file.parent.mkdir(parents=True)
                    else:
                        original = self.current_file.parent
                        displaced = original.with_name("displaced_parent")
                        os.replace(original, displaced)
                        self.current_file.parent.mkdir(parents=True)
                    Image.new("RGB", (64, 64), (15, 220, 15)).save(
                        self.current_file,
                        "PNG",
                        compress_level=0,
                    )

                resolver = CurrentFileLocationResolver(
                    ReadOnlySQLite(self.db_path),
                    self.config,
                    verification_hook=replace_component,
                )
                location = resolver.resolve_file_id(1)
                with self.assertRaises(CurrentFileLocationError) as caught:
                    resolver.open_resolved(location)
                self.assertEqual(caught.exception.code, "filesystem_identity_changed")
                details = self.current_file.stat()
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute(
                        "UPDATE files SET size_bytes=?, mtime_ns=? WHERE file_id=1",
                        (details.st_size, details.st_mtime_ns),
                    )
                    conn.commit()

    def test_replacement_blocks_face_artifacts_and_broken_file_inspection(self) -> None:
        for consumer in ("face", "broken"):
            with self.subTest(consumer=consumer):
                if not self.current_file.exists():
                    self.current_file.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGB", (64, 64), (15, 220, 15)).save(
                        self.current_file,
                        "PNG",
                        compress_level=0,
                    )
                details = self.current_file.stat()
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute(
                        "UPDATE files SET size_bytes=?, mtime_ns=? WHERE file_id=1",
                        (details.st_size, details.st_mtime_ns),
                    )
                    conn.commit()
                replaced = False

                def replace_after_precheck(stage: str, file_id: int, path: Path) -> None:
                    nonlocal replaced
                    if stage == "after_pre_open_validation" and not replaced:
                        replaced = True
                        self._replace_current_file_preserving_metadata()

                resolver = CurrentFileLocationResolver(
                    ReadOnlySQLite(self.db_path),
                    self.config,
                    verification_hook=replace_after_precheck,
                )
                if consumer == "face":
                    output = self.base / "replacement_face"
                    result = attach_review_artifacts(
                        {"anchor": {"file_id": 1}, "candidates": []},
                        output,
                        location_resolver=resolver,
                    )
                    self.assertIsNone(result["anchor"]["review_artifacts"]["thumbnail_path"])
                    self.assertEqual(list((output / "images").iterdir()), [])
                else:
                    result = classify_decode_failure_rows(
                        [{"file_id": 1, "extension": ".png"}],
                        location_resolver=resolver,
                    )
                    self.assertEqual(
                        result[0]["broken_file_classification"]["category"],
                        "current_location_unavailable",
                    )

    def test_replacement_during_face_consumption_publishes_no_artifact(self) -> None:
        replaced = False
        replacement_error: OSError | None = None
        original_crop_bbox = face_artifacts._crop_bbox

        def replace_during_crop(image: Image.Image, bbox: list[float]) -> Image.Image:
            nonlocal replaced, replacement_error
            if not replaced:
                replaced = True
                try:
                    self._replace_current_file_preserving_metadata()
                except OSError as exc:
                    replacement_error = exc
                    raise
            return original_crop_bbox(image, bbox)

        output = self.base / "replacement_during_face_consumption"
        with mock.patch.object(
            face_artifacts,
            "_crop_bbox",
            side_effect=replace_during_crop,
        ):
            result = attach_review_artifacts(
                {
                    "anchor": {
                        "file_id": 1,
                        "face_bounding_box": [4, 4, 48, 48],
                    },
                    "candidates": [],
                },
                output,
                location_resolver=CurrentFileLocationResolver(self.db, self.config),
            )
        artifacts = result["anchor"]["review_artifacts"]
        self.assertTrue(replaced)
        self.assertIsNone(artifacts["thumbnail_path"])
        self.assertIsNone(artifacts["face_crop_path"])
        if replacement_error is None:
            self.assertIn("changed", str(artifacts["error"]).lower())
        else:
            self.assertIn("source image read failed", str(artifacts["error"]).lower())
        self.assertEqual(list((output / "images").iterdir()), [])

    def test_final_identity_failure_publishes_no_artifact_and_removes_temporaries(self) -> None:
        final_checks = 0

        def fail_second_final_check(stage: str, file_id: int, path: Path) -> None:
            nonlocal final_checks
            if stage != "before_final_identity_check":
                return
            final_checks += 1
            if final_checks == 2:
                raise CurrentFileLocationError(
                    "fixture_final_identity_failure",
                    "Fixture final identity verification failed.",
                )

        output = self.base / "final_identity_failure"
        result = attach_review_artifacts(
            {
                "anchor": {
                    "file_id": 1,
                    "face_bounding_box": [4, 4, 48, 48],
                },
                "candidates": [],
            },
            output,
            location_resolver=CurrentFileLocationResolver(
                self.db,
                self.config,
                verification_hook=fail_second_final_check,
            ),
        )
        artifacts = result["anchor"]["review_artifacts"]
        self.assertEqual(final_checks, 2)
        self.assertIsNone(artifacts["thumbnail_path"])
        self.assertIsNone(artifacts["face_crop_path"])
        self.assertIn("final identity verification failed", str(artifacts["error"]).lower())
        self.assertEqual(list((output / "images").iterdir()), [])

    def test_partial_face_artifact_publication_failure_cleans_every_output(self) -> None:
        replacements = 0
        real_replace = os.replace

        def fail_second_publication(source, destination):
            nonlocal replacements
            replacements += 1
            if replacements == 2:
                raise PermissionError("fixture publication failure")
            return real_replace(source, destination)

        output = self.base / "partial_face_publication_failure"
        with mock.patch.object(
            face_artifacts.os,
            "replace",
            side_effect=fail_second_publication,
        ):
            result = attach_review_artifacts(
                {
                    "anchor": {
                        "file_id": 1,
                        "face_bounding_box": [4, 4, 48, 48],
                    },
                    "candidates": [],
                },
                output,
                location_resolver=CurrentFileLocationResolver(self.db, self.config),
            )
        artifacts = result["anchor"]["review_artifacts"]
        self.assertEqual(replacements, 2)
        self.assertIsNone(artifacts["thumbnail_path"])
        self.assertIsNone(artifacts["face_crop_path"])
        self.assertIn("fixture publication failure", str(artifacts["error"]).lower())
        self.assertEqual(list((output / "images").iterdir()), [])

    def test_relocation_source_replacement_is_reported_unavailable(self) -> None:
        replaced = False

        def replace_after_precheck(stage: str, file_id: int, path: Path) -> None:
            nonlocal replaced
            if stage == "after_pre_open_validation" and not replaced:
                replaced = True
                self._replace_current_file_preserving_metadata()

        resolver = CurrentFileLocationResolver(
            self.db,
            self.config,
            verification_hook=replace_after_precheck,
        )
        service = RelocationService(self.db, self.config)
        service.file_location_resolver = resolver
        checked = service._source_checks(
            [{"root_id": "ig-current", "database_root_name": "ig"}],
            filesystem_check_limit=5,
        )
        row = checked["sample_rows"]["global"][0]
        self.assertFalse(row["exists"])
        self.assertFalse(row["readable"])
        self.assertEqual(row["location_resolution_error"]["code"], "filesystem_identity_changed")

    def test_unicode_casefold_collision_blocks_both_ids_in_either_order(self) -> None:
        target = self.current_root / "folder" / "Straße.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (2, 3, 4)).save(target, "PNG")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE files SET relative_path=?, filename=? WHERE file_id=1",
                ("folder/Straße.png", "Straße.png"),
            )
            conn.execute(
                """
                INSERT INTO files(file_id, path, root_name, relative_path, filename, extension)
                VALUES (2, ?, 'ig', ?, 'STRASSE.png', '.png')
                """,
                (str(self.legacy_root / "casefold.png"), "FOLDER\\STRASSE.png"),
            )
            conn.commit()
        for order in ([1, 2], [2, 1]):
            with self.subTest(order=order):
                db = ReadOnlySQLite(self.db_path)
                batch = CurrentFileLocationResolver(db, self.config).resolve_file_ids_with_errors(order)
                self.assertEqual(set(batch.errors), {1, 2})
                self.assertTrue(all(error.code == "ambiguous_relative_path" for error in batch.errors.values()))
                root_scans = [
                    entry
                    for entry in db.query_log
                    if "SELECT file_id, relative_path" in entry.sql and "WHERE root_name = ?" in entry.sql
                ]
                self.assertEqual(len(root_scans), 1)

    def test_large_root_retained_memory_scales_with_requested_ids(self) -> None:
        row_count = 715_259
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO files(file_id, path, root_name, relative_path, filename, extension)
                VALUES (?, ?, 'ig', ?, ?, '.jpg')
                """,
                (
                    (file_id, f"legacy/{file_id}.jpg", f"bulk/{file_id}.jpg", f"{file_id}.jpg")
                    for file_id in range(2, row_count + 1)
                ),
            )
            conn.commit()
        db = ReadOnlySQLite(self.db_path, query_timeout_ms=120_000)
        resolver = CurrentFileLocationResolver(db, self.config)
        tracemalloc.start()
        started = time.perf_counter()
        resolved = resolver.resolve_file_ids([1])
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(resolved[1].path, self.current_file.absolute())
        self.assertLess(peak, 32 * 1024 * 1024)
        self.assertLess(elapsed, 120.0)
        root_scans = [
            entry
            for entry in db.query_log
            if "SELECT file_id, relative_path" in entry.sql and "WHERE root_name = ?" in entry.sql
        ]
        self.assertEqual(len(root_scans), 1)
        self.assertEqual(root_scans[0].row_count, row_count)
        self.assertFalse(hasattr(resolver, "_root_identity_indexes"))

    def test_concurrent_batch_resolvers_keep_only_requested_collision_state(self) -> None:
        def resolve() -> tuple[Path, int]:
            db = ReadOnlySQLite(self.db_path)
            resolver = CurrentFileLocationResolver(db, self.config)
            path = resolver.resolve_file_ids([1])[1].path
            scans = sum(
                1
                for entry in db.query_log
                if "SELECT file_id, relative_path" in entry.sql and "WHERE root_name = ?" in entry.sql
            )
            self.assertFalse(hasattr(resolver, "_root_identity_indexes"))
            return path, scans

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: resolve(), range(4)))
        self.assertEqual(results, [(self.current_file.absolute(), 1)] * 4)

    def test_collision_scan_failure_is_controlled_and_fail_closed(self) -> None:
        for failure in (
            sqlite3.OperationalError("fixture database failure"),
            QueryTimeoutError("fixture timeout/cancellation"),
            RuntimeError("fixture coordination failure"),
        ):
            with self.subTest(failure=type(failure).__name__):
                db = ReadOnlySQLite(self.db_path)
                resolver = CurrentFileLocationResolver(db, self.config)
                with mock.patch.object(db, "iter_all", side_effect=failure):
                    batch = resolver.resolve_file_ids_with_errors([1])
                self.assertEqual(batch.locations, {})
                self.assertEqual(batch.errors[1].code, "collision_check_failed")

    def _replace_current_file_preserving_metadata(self) -> None:
        before = self.current_file.stat()
        replacement = self.current_file.with_name(f"{self.current_file.name}.replacement")
        replacement.write_bytes(self.current_file.read_bytes())
        os.utime(
            replacement,
            ns=(before.st_atime_ns, before.st_mtime_ns),
        )
        os.replace(replacement, self.current_file)

    def _config(self, roots: list[LibraryRootConfig]) -> AppConfig:
        return AppConfig(
            database=DatabaseConfig(
                production_path=self.db_path,
                fixture_path=self.db_path,
            ),
            paths=PathsConfig(reports_dir=self.base / "reports"),
            library_roots=roots,
            config_path=self.base / "config.json",
        )


class LegacyPathReadBoundaryGuardTests(unittest.TestCase):
    def test_known_filesystem_read_boundaries_require_current_location_resolution(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        required_markers = {
            "src/library_manager/search_export.py": "Image.open(verified.handle)",
            "src/library_manager/llm_search_preview.py": "CurrentFileLocationResolver",
            "src/library_manager/face_search/artifacts.py": "Image.open(verified.handle)",
            "src/library_manager/image_io/broken_files.py": "classify_verified_file(verified",
            "src/library_manager/relocation_preflight.py": "file_location_resolver.open_resolved(current)",
            "src/library_manager/ingestion_hash_persistence.py": "_sha256_verified_read(verified)",
            "src/library_manager/db/controlled_writer.py": "open_verified_root_relative(",
        }
        for relative, marker in required_markers.items():
            with self.subTest(relative=relative):
                source = (repo / relative).read_text(encoding="utf-8")
                self.assertIn(marker, source)

        reviewed_non_legacy_expressions = {
            ("src/library_manager/config.py", 'Path(str(item["path"]))'): 1,
            ("src/library_manager/ingestion_preflight.py", 'Path(row["path"])'): 1,
            ("src/library_manager/ingestion_preflight.py", 'Path(str(row["path"]))'): 1,
            ("src/library_manager/ingestion_registration.py", 'Path(str(row.get("path") or ""))'): 3,
            ("src/library_manager/llm_search_preview.py", 'Path(str(thumbnail["path"]))'): 1,
            # Registration dry-run preview_rows come from preflight's scandir
            # under the configured root. Catalog matches only annotate those
            # rows. _review reports or drops incomplete rows. The other uses
            # build a location URI, count observed objects, project a target,
            # batch metadata reads bracketed by stat checks, and look up claims.
            ("src/library_manager/studio_person_preview.py", 'Path(r["path"])'): 6,
            # SourceItem takes the relative path and stat evidence from the
            # same discovery rows, with registered identity linked separately.
            ("src/library_manager/studio_person_preview.py", 'Path(raw["path"])'): 1,
            # Consolidation receives those same rows after source_inventory()
            # revalidates them, then checks regular-file status and sidecars.
            ("src/library_manager/studio_consolidation.py", 'Path(raw["path"])'): 1,
        }
        violations: list[str] = []
        observed_reviewed: Counter[tuple[str, str]] = Counter()
        source_roots = (repo / "src" / "library_manager", repo / "tools")
        for source_root in source_roots:
            for path in sorted(source_root.rglob("*.py")):
                relative = path.relative_to(repo).as_posix()
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=str(path))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call) or not _legacy_path_call(node):
                        continue
                    expression = ast.get_source_segment(source, node) or ""
                    reviewed = (relative, expression)
                    if reviewed in reviewed_non_legacy_expressions:
                        observed_reviewed[reviewed] += 1
                    else:
                        violations.append(f"{relative}:{node.lineno}: {expression}")
        self.assertEqual(
            observed_reviewed,
            reviewed_non_legacy_expressions,
            "The expression-level allowlist must remain exact and fully exercised.",
        )
        self.assertEqual(violations, [], "Direct legacy-path filesystem reads require reviewed allowlisting")

        writer_source = (repo / "src/library_manager/db/controlled_writer.py").read_text(encoding="utf-8")
        self.assertIn(
            "join_root_relative_exact(root_real, stored_relative.filesystem_path)",
            writer_source,
        )
        self.assertNotIn('current_path = Path(str(payload.get("hashed_path")', writer_source)
        self.assertNotIn('root_real=Path(str(payload.get("resolved_filesystem_root")', writer_source)
        forbidden_consumer_reads = {
            "src/library_manager/search_export.py": ("Image.open(source_path)",),
            "src/library_manager/face_search/artifacts.py": ("Image.open(path)",),
            "src/library_manager/image_io/broken_files.py": ("classify_file(current.path",),
            "src/library_manager/ingestion_hash_persistence.py": ("content_hash = _sha256_file(path)",),
        }
        for relative, expressions in forbidden_consumer_reads.items():
            source = (repo / relative).read_text(encoding="utf-8")
            for expression in expressions:
                self.assertNotIn(expression, source)

        # This AST guard is intentionally a syntax-level regression backstop, not
        # whole-program taint analysis; deterministic replacement tests remain authoritative.
        verified_function_calls = {
            ("src/library_manager/search_export.py", "_thumbnail_for_item"): "Image.open(verified.handle)",
            ("src/library_manager/face_search/artifacts.py", "_artifacts_for_item"): "Image.open(verified.handle)",
            ("src/library_manager/image_io/broken_files.py", "classify_decode_failure_rows"): "classify_verified_file(verified, row.get(\"extension\"))",
            ("src/library_manager/relocation_preflight.py", "_source_checks"): "self.file_location_resolver.open_resolved(current)",
            ("src/library_manager/ingestion_hash_persistence.py", "_validate_and_hash_rows"): "_sha256_verified_read(verified)",
            ("src/library_manager/db/controlled_writer.py", "apply_sha256_hashes"): "open_verified_root_relative(",
        }
        for (relative, function_name), required_expression in verified_function_calls.items():
            source = (repo / relative).read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative)
            function = _named_function(tree, function_name)
            function_source = ast.get_source_segment(source, function) or ""
            self.assertIn(
                required_expression,
                function_source,
                f"{relative}:{function_name} must retain its verified-open read boundary.",
            )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _legacy_path_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name):
        call_name = node.func.id
    elif isinstance(node.func, ast.Attribute):
        call_name = node.func.attr
    else:
        return False
    if call_name not in {"Path", "open", "classify_file"}:
        return False
    for descendant in ast.walk(node):
        if isinstance(descendant, ast.Constant) and descendant.value in {"path", "absolute_path"}:
            return True
    return False


def _named_function(tree: ast.AST, name: str) -> ast.FunctionDef:
    matches = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(matches) != 1:
        raise AssertionError(f"Expected exactly one function named {name!r}; found {len(matches)}")
    return matches[0]


if __name__ == "__main__":
    unittest.main()
