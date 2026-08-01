from __future__ import annotations

import ast
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from PIL import Image

from library_manager.config import (
    AppConfig,
    DatabaseConfig,
    LibraryRootConfig,
    PathsConfig,
)
from library_manager.db.readonly import ReadOnlySQLite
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
        current = CurrentFileLocationResolver(self.db, self.config).resolve_file_id(1)
        self.assertEqual(current.path, self.current_file.absolute())
        self.assertNotEqual(current.path, self.legacy_file.absolute())
        with Image.open(current.path) as image:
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
        resolver.resolve_file_id(1)
        resolver.resolve_file_id(1)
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
        real_open = Image.open

        def recording_open(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                opened.append(Path(path))
            return real_open(path, *args, **kwargs)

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
        with mock.patch("library_manager.search_export.Image.open", side_effect=recording_open):
            enriched = attach_search_thumbnails(
                manifest,
                report_path=self.base / "search.html",
                options=SearchThumbnailOptions(self.base / "thumbs", size=32),
                location_resolver=resolver,
            )
        self.assertTrue(enriched["results"][0]["thumbnail"]["generated"])
        self.assertEqual(opened, [self.current_file.absolute()])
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
        with mock.patch("library_manager.face_search.artifacts.Image.open", side_effect=recording_open):
            attach_review_artifacts(
                face_result,
                self.base / "face_review",
                location_resolver=resolver,
            )
        self.assertEqual(opened, [self.current_file.absolute()])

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
            "src/library_manager/search_export.py": "location_resolver.resolve",
            "src/library_manager/llm_search_preview.py": "CurrentFileLocationResolver",
            "src/library_manager/face_search/artifacts.py": "location_resolver.resolve",
            "src/library_manager/image_io/broken_files.py": "location_resolver.resolve",
            "src/library_manager/relocation_preflight.py": "file_location_resolver.resolve",
            "src/library_manager/ingestion_hash_persistence.py": "file_location_resolver.resolve",
            "src/library_manager/db/controlled_writer.py": "current_path = self._authoritative_current_path(",
        }
        for relative, marker in required_markers.items():
            with self.subTest(relative=relative):
                source = (repo / relative).read_text(encoding="utf-8")
                self.assertIn(marker, source)

        reviewed_non_legacy_expressions = {
            ("src/library_manager/config.py", 'Path(str(item["path"]))'),
            ("src/library_manager/ingestion_preflight.py", 'Path(row["path"])'),
            ("src/library_manager/ingestion_preflight.py", 'Path(str(row["path"]))'),
            ("src/library_manager/ingestion_registration.py", 'Path(str(row.get("path") or ""))'),
            ("src/library_manager/llm_search_preview.py", 'Path(str(thumbnail["path"]))'),
        }
        violations: list[str] = []
        observed_reviewed: set[tuple[str, str]] = set()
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
                        observed_reviewed.add(reviewed)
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
            "join_root_relative(root_real, stored_relative.canonical_path)",
            writer_source,
        )
        self.assertNotIn('current_path = Path(str(payload.get("hashed_path")', writer_source)
        self.assertNotIn('root_real=Path(str(payload.get("resolved_filesystem_root")', writer_source)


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


if __name__ == "__main__":
    unittest.main()
