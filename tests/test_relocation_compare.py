from __future__ import annotations

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from library_manager import relocation_compare
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.relocation_compare import (
    HashVerificationOptions,
    LogicalRootMapping,
    RelocationCheckpointError,
    RelocationComparisonError,
    RelocationComparisonRequest,
    WINDOWS_EXTENDED_PATH_PREFIX,
    _InventoryEntry,
    _add_entry,
    _filesystem_operation_path,
    _reparse_type,
    compare_relocation_trees,
    inspect_comparison_root,
    write_comparison_reports,
)
from tools import compare_relocation as compare_relocation_cli


class RelocationComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.source = self.workspace / "source"
        self.destination = self.workspace / "destination"
        self.source.mkdir()
        self.destination.mkdir()
        self.db_path = self.workspace / "fixture.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _assert_normalization_rejected_before_io(
        self,
        supplied: str,
        *,
        artifact: bool,
    ) -> None:
        patch_targets = (
            "library_manager.relocation_compare.os.path.abspath",
            "library_manager.relocation_compare.os.lstat",
            "library_manager.relocation_compare.os.scandir",
            "library_manager.relocation_compare.os.open",
            "builtins.open",
            "library_manager.relocation_compare.os.makedirs",
            "library_manager.relocation_compare.os.path.exists",
            "library_manager.relocation_compare._resolve_filesystem_path",
            "library_manager.relocation_compare.tempfile.mkstemp",
            "library_manager.relocation_compare.os.replace",
            "library_manager.relocation_compare._atomic_write_text",
        )
        with ExitStack() as stack:
            patched = {
                target: stack.enter_context(mock.patch(target))
                for target in patch_targets
            }
            with self.assertRaises(RelocationComparisonError):
                if artifact:
                    RelocationComparisonRequest(
                        self.source,
                        self.destination,
                        inventory_limit=None,
                        artifact_paths=(supplied,),
                        artifact_file_paths=(supplied,),
                    ).normalized()
                else:
                    RelocationComparisonRequest(
                        supplied,
                        self.destination,
                        inventory_limit=None,
                    ).normalized()
        for inspected in patched.values():
            inspected.assert_not_called()

    def test_empty_explicit_database_path_fails_before_path_construction(self) -> None:
        with mock.patch.object(relocation_compare, "Path") as constructed, mock.patch(
            "library_manager.relocation_compare.os.path.abspath"
        ) as made_absolute, mock.patch(
            "library_manager.relocation_compare.os.lstat"
        ) as inspected:
            with self.assertRaisesRegex(
                RelocationComparisonError,
                "database path must not be empty",
            ):
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    database_path="",
                ).normalized()

        constructed.assert_not_called()
        made_absolute.assert_not_called()
        inspected.assert_not_called()

    def test_empty_artifact_and_checkpoint_paths_fail_before_path_preprocessing(
        self,
    ) -> None:
        requests = {
            "artifact": RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=("",),
            ),
            "artifact file": RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_file_paths=("",),
            ),
            "artifact directory": RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_directory_paths=("",),
            ),
            "checkpoint": RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                hash_options=HashVerificationOptions(
                    mode="source-destination",
                    limit=1,
                    checkpoint_path="",
                ),
            ),
        }

        for label, request in requests.items():
            with self.subTest(label=label), ExitStack() as stack:
                preprocessing = (
                    stack.enter_context(mock.patch.object(relocation_compare, "Path")),
                    stack.enter_context(
                        mock.patch.object(relocation_compare, "PureWindowsPath")
                    ),
                    stack.enter_context(
                        mock.patch.object(relocation_compare.ntpath, "splitdrive")
                    ),
                    stack.enter_context(
                        mock.patch.object(relocation_compare.ntpath, "normpath")
                    ),
                    stack.enter_context(
                        mock.patch.object(relocation_compare.os.path, "abspath")
                    ),
                )
                with self.assertRaisesRegex(
                    RelocationComparisonError,
                    rf"{label} path must not be empty",
                ):
                    request.normalized()

            for inspected in preprocessing:
                inspected.assert_not_called()

    def test_empty_report_output_rejects_before_path_construction(self) -> None:
        with mock.patch.object(
            relocation_compare,
            "Path",
        ) as constructed, mock.patch.object(
            relocation_compare.os.path,
            "abspath",
        ) as made_absolute:
            with self.assertRaisesRegex(
                RelocationComparisonError,
                "output directory path must not be empty",
            ):
                write_comparison_reports({}, "")

        constructed.assert_not_called()
        made_absolute.assert_not_called()

    def test_empty_checkpoint_options_reject_before_semantic_gating_or_paths(
        self,
    ) -> None:
        cases = (
            HashVerificationOptions(checkpoint_path="", resume=True),
            HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path="",
                resume=True,
            ),
            HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path="",
                overwrite_checkpoint=True,
            ),
            HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path="",
                resume=True,
                overwrite_checkpoint=True,
            ),
        )

        for options in cases:
            with self.subTest(options=options), mock.patch.object(
                relocation_compare,
                "Path",
            ) as constructed, mock.patch.object(
                relocation_compare.os.path,
                "abspath",
            ) as made_absolute:
                with self.assertRaisesRegex(
                    RelocationComparisonError,
                    "checkpoint path must not be empty",
                ):
                    options.normalized()

            constructed.assert_not_called()
            made_absolute.assert_not_called()

    def test_omitted_and_valid_checkpoint_options_preserve_presence_semantics(
        self,
    ) -> None:
        omitted = HashVerificationOptions(
            mode="source-destination",
            limit=1,
            checkpoint_path=None,
        ).normalized()
        self.assertIsNone(omitted.checkpoint_path)
        self.assertFalse(omitted.resume)
        self.assertFalse(omitted.overwrite_checkpoint)

        for supplied in (
            Path("checkpoints") / "relocation.json",
            self.workspace / "absolute-checkpoint.json",
        ):
            expected = Path(os.path.abspath(supplied))
            for option_name in ("resume", "overwrite_checkpoint"):
                with self.subTest(supplied=supplied, option_name=option_name):
                    normalized = HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        checkpoint_path=supplied,
                        **{option_name: True},
                    ).normalized()

                    self.assertEqual(normalized.checkpoint_path, expected)
                    self.assertTrue(getattr(normalized, option_name))

    def test_platform_relative_and_absolute_database_paths_normalize_without_io(
        self,
    ) -> None:
        cases = (
            Path("fixture.sqlite"),
            Path("fixtures") / "nested" / "library.sqlite",
            self.db_path,
        )

        for supplied in cases:
            with self.subTest(supplied=supplied), mock.patch(
                "library_manager.relocation_compare.os.lstat"
            ) as inspected, mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned, mock.patch(
                "library_manager.relocation_compare._resolve_filesystem_path"
            ) as resolved:
                normalized = RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    database_path=str(supplied),
                ).normalized()

                self.assertEqual(normalized.database_path, supplied)
                inspected.assert_not_called()
                scanned.assert_not_called()
                resolved.assert_not_called()

    def test_identical_complete_trees_compare_without_hashing(self) -> None:
        self._write_pair("a/one.jpg", b"one")
        self._write_pair("b/two.jpg", b"two")

        result = self._compare()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["completion_status"], "complete")
        self.assertTrue(result["comparison_complete"])
        self.assertEqual(result["source_inventory"]["file_count"], 2)
        self.assertEqual(result["destination_inventory"]["file_count"], 2)
        self.assertEqual(result["comparison"]["difference_count"], 0)
        self.assertEqual(result["hash_verification"]["mode"], "none")
        self.assertTrue(result["hash_verification"]["complete"])
        self.assertTrue(result["hash_verification"]["processing_complete"])
        self.assertTrue(result["hash_verification"]["verification_successful"])
        self._assert_read_only_invariants(result)

    def test_filesystem_operation_path_allowlists_windows_drive_and_unc_paths(self) -> None:
        long_local = r"C:\library" + (r"\segment" * 40) + r"\image.jpg"
        long_extended_local = WINDOWS_EXTENDED_PATH_PREFIX + long_local
        self.assertGreater(len(long_local), 260)
        accepted = (
            (
                "ordinary drive absolute",
                r"C:\library\folder\image.jpg",
                r"\\?\C:\library\folder\image.jpg",
            ),
            ("ordinary drive root", "C:\\", "\\\\?\\C:\\"),
            (
                "extended drive absolute",
                r"\\?\C:\library\folder\image.jpg",
                r"\\?\C:\library\folder\image.jpg",
            ),
            ("extended drive root", "\\\\?\\C:\\", "\\\\?\\C:\\"),
            (
                "ordinary UNC",
                r"\\server\share\folder\image.jpg",
                r"\\?\UNC\server\share\folder\image.jpg",
            ),
            (
                "ordinary UNC share root",
                r"\\server\share",
                r"\\?\UNC\server\share",
            ),
            (
                "ordinary UNC dot-prefixed share",
                r"\\server\.share\folder\image.jpg",
                r"\\?\UNC\server\.share\folder\image.jpg",
            ),
            (
                "extended UNC",
                r"\\?\UNC\server\share\folder\image.jpg",
                r"\\?\UNC\server\share\folder\image.jpg",
            ),
            (
                "extended UNC share root",
                r"\\?\UNC\server\share",
                r"\\?\UNC\server\share",
            ),
            (
                "extended UNC double-dot-prefixed share",
                r"\\?\UNC\server\..share\folder\image.jpg",
                r"\\?\UNC\server\..share\folder\image.jpg",
            ),
            (
                "mixed drive separators",
                r"C:/library\folder/image.jpg",
                r"\\?\C:\library\folder\image.jpg",
            ),
            ("mixed drive root separators", "C:/", "\\\\?\\C:\\"),
            (
                "mixed extended drive separators",
                r"//?/C:/library\folder/image.jpg",
                r"\\?\C:\library\folder\image.jpg",
            ),
            (
                "mixed UNC separators",
                r"//server/share\folder/image.jpg",
                r"\\?\UNC\server\share\folder\image.jpg",
            ),
            (
                "mixed extended UNC separators",
                r"//?/uNc/server/share\folder/image.jpg",
                r"\\?\UNC\server\share\folder\image.jpg",
            ),
            (
                "ordinary question-mark-like filename text",
                r"C:\library\question-mark-like-text.txt",
                r"\\?\C:\library\question-mark-like-text.txt",
            ),
            (
                "UNC question-mark-like filename text",
                r"\\server\share\question-mark-like-text.txt",
                r"\\?\UNC\server\share\question-mark-like-text.txt",
            ),
            ("long drive absolute", long_local, long_extended_local),
        )
        rejected = (
            (
                "GLOBALROOT namespace",
                r"\\?\GLOBALROOT\Device\HarddiskVolume1\library",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "volume GUID namespace",
                r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\library",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "ordinary drive relative",
                r"C:folder",
                "must be absolute",
            ),
            (
                "extended drive relative",
                r"\\?\C:folder",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "extended relative",
                r"\\?\relative",
                "Unsupported Windows extended-length path namespace",
            ),
            ("ordinary UNC without share", r"\\server", "server and share"),
            ("ordinary UNC empty share", "\\\\server\\", "server and share"),
            ("ordinary UNC empty server", r"\\\share", "server and share"),
            ("extended UNC marker only", r"\\?\UNC", "server and share"),
            ("extended UNC empty body", "\\\\?\\UNC\\", "server and share"),
            (
                "extended UNC without share",
                r"\\?\UNC\server",
                "server and share",
            ),
            (
                "extended UNC empty share",
                "\\\\?\\UNC\\server\\",
                "server and share",
            ),
            (
                "extended UNC empty server",
                r"\\?\UNC\\share",
                "server and share",
            ),
            (
                "extended UNC empty middle share",
                r"\\?\UNC\server\\folder",
                "server and share",
            ),
            ("relative", r"relative\image.jpg", "must be absolute"),
            ("rooted without drive", r"\library\image.jpg", "must be absolute"),
            (
                "dot segment",
                r"C:\library\.\image.jpg",
                "dot or traversal",
            ),
            (
                "parent traversal",
                r"C:\library\..\outside\image.jpg",
                "dot or traversal",
            ),
            (
                "mixed parent traversal",
                r"C:/library/../outside/image.jpg",
                "dot or traversal",
            ),
            ("DOS device path", r"\\.\PhysicalDrive0", "device paths"),
            ("mixed DOS device path", r"//./PhysicalDrive0", "device paths"),
            (
                "unsupported pipe namespace",
                r"\\?\PIPE\library",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "malformed extended UNC marker",
                r"\\?\UNCserver\share\image.jpg",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "malformed extended UNC marker missing separator",
                r"\\?UNC\server\share",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "mixed malformed extended UNC marker missing separator",
                r"//?uNc/server\share",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "repeated extended marker separator",
                r"\\?\\UNC\server\share",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "mixed repeated extended marker separator",
                r"//?//uNc/server/share",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "partial extended UNC marker",
                r"\\?\UN\server\share",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "malformed pipe marker missing separator",
                r"\\?pipe\name",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "mixed malformed pipe marker missing separator",
                r"//?PiPe/name",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "mixed-case unsupported extended pipe namespace",
                r"//?/pIpE/name",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "malformed doubled question marker",
                r"\\??\C:\file",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "mixed malformed doubled question marker",
                r"//??/C:/file",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "partial extended marker",
                r"\\?",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "drive alternate stream",
                r"C:\file:stream",
                "drive-designator colon",
            ),
            (
                "drive doubled alternate stream separator",
                r"C:\file::stream",
                "drive-designator colon",
            ),
            (
                "mixed drive alternate stream",
                r"C:/folder\file:stream",
                "drive-designator colon",
            ),
            (
                "extended drive alternate stream",
                r"\\?\C:\file:stream",
                "drive-designator colon",
            ),
            (
                "mixed extended drive alternate stream",
                r"//?/c:/folder\file:stream",
                "drive-designator colon",
            ),
            (
                "ordinary UNC share colon",
                r"\\server\share:name",
                "may not contain colons",
            ),
            (
                "ordinary UNC server colon",
                r"\\server:name\share",
                "may not contain colons",
            ),
            (
                "ordinary UNC descendant alternate stream",
                r"\\server\share\file:stream",
                "may not contain colons",
            ),
            (
                "mixed ordinary UNC descendant alternate stream",
                r"//server/share\folder/file:stream",
                "may not contain colons",
            ),
            (
                "extended UNC share colon",
                r"\\?\UNC\server\share:name",
                "may not contain colons",
            ),
            (
                "extended UNC server colon",
                r"\\?\uNc\server:name\share",
                "may not contain colons",
            ),
            (
                "mixed extended UNC descendant alternate stream",
                r"//?/uNc/server/share/folder\file:stream",
                "may not contain colons",
            ),
            (
                "ordinary namespace-like question server",
                r"\\?server\share\file",
                "Unsupported Windows extended-length path namespace",
            ),
            (
                "ordinary namespace-like dot server",
                r"\\.\share\file",
                "device paths",
            ),
            (
                "malformed drive designator",
                r"1:\library\image.jpg",
                "must be absolute",
            ),
        )

        with mock.patch.object(relocation_compare.os, "name", "nt"):
            for label, supplied, expected in accepted:
                with self.subTest(label=label):
                    self.assertEqual(_filesystem_operation_path(supplied), expected)
            for label, supplied, message in rejected:
                with self.subTest(label=label):
                    with self.assertRaisesRegex(RelocationComparisonError, message):
                        _filesystem_operation_path(supplied)

    def test_filesystem_operation_path_is_noop_off_windows(self) -> None:
        value = "/tmp/library/../literal/image.jpg"
        with mock.patch.object(relocation_compare.os, "name", "posix"):
            self.assertEqual(_filesystem_operation_path(value), value)

    @unittest.skipUnless(os.name == "nt", "Windows extended-path normalization coverage")
    def test_malformed_nested_extended_unc_roots_fail_before_filesystem_io(self) -> None:
        malformed = (
            r"\\?\UNC\?\C:\Windows",
            r"\\?\UNC\?\UNC\server\share",
            r"//?/uNc/?/C:/Windows",
            r"//?/UNC/?/uNc/server/share",
            r"\\?\UNC\.\C:\Windows",
            r"\\?\UNC\server\?\Windows",
        )
        before = tuple(self.workspace.iterdir())

        for supplied in malformed:
            with self.subTest(supplied=supplied), mock.patch(
                "library_manager.relocation_compare.os.lstat"
            ) as inspected, mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned, mock.patch(
                "library_manager.relocation_compare.os.makedirs"
            ) as created, mock.patch(
                "library_manager.relocation_compare._resolve_filesystem_path"
            ) as resolved, mock.patch(
                "library_manager.relocation_compare._atomic_write_text"
            ) as written:
                with self.assertRaises(RelocationComparisonError):
                    RelocationComparisonRequest(
                        supplied,
                        self.destination,
                        inventory_limit=None,
                    ).normalized()
                inspected.assert_not_called()
                scanned.assert_not_called()
                created.assert_not_called()
                resolved.assert_not_called()
                written.assert_not_called()

        self.assertEqual(tuple(self.workspace.iterdir()), before)

    @unittest.skipUnless(os.name == "nt", "Windows extended-path normalization coverage")
    def test_malformed_nested_extended_unc_artifacts_fail_before_normalization_or_io(
        self,
    ) -> None:
        malformed = (
            r"\\?\UNC\?\C:\Windows\report.json",
            r"\\?\UNC\?\UNC\server\share\report.json",
            r"//?/uNc/?/C:/Windows/report.json",
            r"//?/UNC/?/uNc/server/share/report.json",
            r"\\?\UNC\server\.\report.json",
            r"\\?\UNC\server\?\report.json",
        )
        before = tuple(self.workspace.iterdir())

        for supplied in malformed:
            with self.subTest(supplied=supplied), mock.patch(
                "library_manager.relocation_compare.os.path.abspath"
            ) as made_absolute, mock.patch(
                "library_manager.relocation_compare.os.lstat"
            ) as inspected, mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned, mock.patch(
                "library_manager.relocation_compare.os.makedirs"
            ) as created, mock.patch(
                "library_manager.relocation_compare.tempfile.mkstemp"
            ) as temporary, mock.patch(
                "library_manager.relocation_compare._atomic_write_text"
            ) as written:
                with self.assertRaises(RelocationComparisonError):
                    RelocationComparisonRequest(
                        self.source,
                        self.destination,
                        inventory_limit=None,
                        artifact_paths=(supplied,),
                        artifact_file_paths=(supplied,),
                    ).normalized()
                made_absolute.assert_not_called()
                inspected.assert_not_called()
                scanned.assert_not_called()
                created.assert_not_called()
                temporary.assert_not_called()
                written.assert_not_called()

        self.assertEqual(tuple(self.workspace.iterdir()), before)

    @unittest.skipUnless(os.name == "nt", "Windows extended-path normalization coverage")
    def test_nested_namespace_markers_fail_through_all_windows_path_routes(self) -> None:
        malformed = (
            r"\\?\C:\library\?\UNC\server\share",
            r"\\?\UNC\server\share\?\UNC\other\share",
            r"\\?\UNC\server\share\\?\UNC\other\share",
            r"//?/c:/library/?/uNc/server/share",
            r"//?/uNc/server/share/?/uNc/other/share",
            r"//?/UNC/server/share//?/UNC/other/share",
        )
        before = tuple(self.workspace.iterdir())

        for supplied in malformed:
            with self.subTest(route="root", supplied=supplied):
                self._assert_normalization_rejected_before_io(
                    supplied,
                    artifact=False,
                )

            with self.subTest(route="artifact", supplied=supplied):
                self._assert_normalization_rejected_before_io(
                    supplied,
                    artifact=True,
                )

            with self.subTest(route="renderer", supplied=supplied):
                with self.assertRaises(RelocationComparisonError):
                    _filesystem_operation_path(supplied)

        self.assertEqual(tuple(self.workspace.iterdir()), before)

    @unittest.skipUnless(os.name == "nt", "Windows absolute-path normalization coverage")
    def test_malformed_ordinary_windows_paths_fail_before_normalization_or_io(self) -> None:
        malformed = (
            r"\\.server\share\report.json",
            r"//.server/share/report.json",
            r"\\?server\share\report.json",
            r"\\server\?share\report.json",
            r"//server/?share/report.json",
            r"\\server\.\report.json",
            r"\\server\..\report.json",
            r"\\?\UNC\server\.\report.json",
            r"\\?\UNC\server\..\report.json",
            r"//server/./report.json",
            r"//?/UNC/server/../report.json",
            r"C:\reports\..\report.json",
            r"C:/reports/../report.json",
            r"C:\reports\.\report.json",
            r"\\server\share\folder\..\report.json",
            r"//server/share/folder/./report.json",
            r"C:reports\report.json",
            r"\reports\report.json",
            r"relative\comparison-root",
        )
        before = tuple(self.workspace.iterdir())

        for supplied in malformed:
            with self.subTest(route="root", supplied=supplied):
                self._assert_normalization_rejected_before_io(
                    supplied,
                    artifact=False,
                )

        malformed_artifacts = malformed[:-1]
        for supplied in malformed_artifacts:
            with self.subTest(route="artifact", supplied=supplied):
                self._assert_normalization_rejected_before_io(
                    supplied,
                    artifact=True,
                )

        self.assertEqual(tuple(self.workspace.iterdir()), before)

    @unittest.skipUnless(os.name == "nt", "Windows UNC share normalization coverage")
    def test_dot_prefixed_unc_share_names_normalize_without_filesystem_access(self) -> None:
        cases = (
            (r"\\server\.share\source", r"\\server\.share\source"),
            (
                r"\\?\UNC\server\.share\source",
                r"\\server\.share\source",
            ),
            ("//server/.share/source", r"\\server\.share\source"),
            (
                "//?/uNc/server/.share/source",
                r"\\server\.share\source",
            ),
            (r"\\server\..share\source", r"\\server\..share\source"),
            (
                r"\\?\UNC\server\..share\source",
                r"\\server\..share\source",
            ),
            (r"\\server\...\source", r"\\server\...\source"),
        )

        for supplied, expected in cases:
            with self.subTest(supplied=supplied), mock.patch(
                "library_manager.relocation_compare.os.lstat"
            ) as inspected, mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned, mock.patch(
                "library_manager.relocation_compare._resolve_filesystem_path"
            ) as resolved:
                normalized = RelocationComparisonRequest(
                    supplied,
                    self.destination,
                    inventory_limit=None,
                ).normalized()

                self.assertEqual(
                    os.path.normcase(str(normalized.source_root)),
                    os.path.normcase(expected),
                )
                inspected.assert_not_called()
                scanned.assert_not_called()
                resolved.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows relative-artifact normalization coverage")
    def test_relative_artifact_and_checkpoint_traversal_fail_before_normalization_or_io(
        self,
    ) -> None:
        relative_parent = f"relocation-review-{self.workspace.name}"
        requested_parent = Path.cwd() / relative_parent
        self.assertFalse(requested_parent.exists())
        malformed = (
            rf"{relative_parent}\.\report.json",
            rf"{relative_parent}\..\report.json",
            f"{relative_parent}/./report.json",
            f"{relative_parent}/../report.json",
            rf"{relative_parent}\\.\report.json",
            f"{relative_parent}//../report.json",
        )
        patch_targets = (
            "library_manager.relocation_compare.os.path.abspath",
            "library_manager.relocation_compare._resolve_filesystem_path",
            "library_manager.relocation_compare.os.lstat",
            "library_manager.relocation_compare.os.scandir",
            "library_manager.relocation_compare.os.open",
            "builtins.open",
            "library_manager.relocation_compare.os.makedirs",
            "library_manager.relocation_compare.os.path.exists",
            "library_manager.relocation_compare.tempfile.mkstemp",
            "library_manager.relocation_compare.os.replace",
            "library_manager.relocation_compare._atomic_write_text",
        )

        for supplied in malformed:
            requests = {
                "artifact": RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    artifact_paths=(supplied,),
                ),
                "artifact-file": RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    artifact_file_paths=(supplied,),
                ),
                "artifact-directory": RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    artifact_directory_paths=(supplied,),
                ),
                "checkpoint": RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        checkpoint_path=supplied,
                    ),
                ),
            }
            for route, request in requests.items():
                with self.subTest(route=route, supplied=supplied), ExitStack() as stack:
                    patched = {
                        target: stack.enter_context(mock.patch(target))
                        for target in patch_targets
                    }
                    with self.assertRaisesRegex(
                        RelocationComparisonError,
                        "dot or traversal",
                    ):
                        request.normalized()
                for inspected in patched.values():
                    inspected.assert_not_called()

        self.assertFalse(requested_parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows relative-artifact normalization coverage")
    def test_safe_relative_artifact_and_checkpoint_paths_remain_supported(self) -> None:
        artifact = Path("reports") / "nested" / "comparison.json"
        checkpoint = Path("checkpoints") / "nested" / "relocation.json"

        normalized = RelocationComparisonRequest(
            self.source,
            self.destination,
            inventory_limit=None,
            artifact_paths=(artifact,),
            artifact_file_paths=(artifact,),
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path=checkpoint,
            ),
        ).normalized()

        self.assertEqual(
            normalized.artifact_paths,
            ((Path.cwd() / artifact).absolute(),),
        )
        self.assertEqual(
            normalized.artifact_file_paths,
            ((Path.cwd() / artifact).absolute(),),
        )
        self.assertEqual(
            normalized.hash_options.checkpoint_path,
            (Path.cwd() / checkpoint).absolute(),
        )

    @unittest.skipUnless(os.name == "nt", "Windows extended-path normalization coverage")
    def test_valid_windows_roots_and_relative_artifacts_retain_logical_identity(self) -> None:
        root_pairs = (
            ("C:\\", "\\\\?\\C:\\"),
            (r"C:\library\folder", r"\\?\C:\library\folder"),
            (r"C:/library\folder", r"//?/C:/library\folder"),
            (r"\\server\share", r"\\?\UNC\server\share"),
            (
                r"\\server\share\folder",
                r"\\?\uNc\server\share\folder",
            ),
            (
                r"//server/share\folder",
                r"//?/UNC/server/share\folder",
            ),
        )

        for ordinary, extended in root_pairs:
            with self.subTest(ordinary=ordinary, extended=extended):
                ordinary_request = RelocationComparisonRequest(
                    ordinary,
                    self.destination,
                ).normalized()
                extended_request = RelocationComparisonRequest(
                    extended,
                    self.destination,
                ).normalized()
                self.assertEqual(
                    os.path.normcase(str(ordinary_request.source_root)),
                    os.path.normcase(str(extended_request.source_root)),
                )

        relative_artifact = Path("reports") / "relocation" / "comparison.json"
        normalized = RelocationComparisonRequest(
            self.source,
            self.destination,
            artifact_paths=(relative_artifact,),
        ).normalized()
        self.assertEqual(
            normalized.artifact_paths,
            ((Path.cwd() / relative_artifact).absolute(),),
        )

        ordinary_checkpoint = self.workspace / "checkpoint.json"
        extended_source = Path(_filesystem_operation_path(self.source))
        extended_checkpoint = Path(_filesystem_operation_path(ordinary_checkpoint))
        ordinary_identity = RelocationComparisonRequest(
            self.source,
            self.destination,
            inventory_limit=None,
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path=ordinary_checkpoint,
            ),
        ).normalized()
        extended_identity = RelocationComparisonRequest(
            extended_source,
            self.destination,
            inventory_limit=None,
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path=extended_checkpoint,
            ),
        ).normalized()
        self.assertEqual(
            os.path.normcase(str(ordinary_identity.source_root)),
            os.path.normcase(str(extended_identity.source_root)),
        )
        self.assertEqual(
            os.path.normcase(str(ordinary_identity.hash_options.checkpoint_path)),
            os.path.normcase(str(extended_identity.hash_options.checkpoint_path)),
        )

    @unittest.skipUnless(os.name == "nt", "Windows long-path filesystem coverage")
    def test_windows_long_path_inventory_and_source_destination_hash_match(self) -> None:
        relative = self._long_relative_path()
        source_path = self.source / relative
        destination_path = self.destination / relative
        payload = b"long-path-identical-content"
        captured_inventories: list[object] = []
        real_scan = relocation_compare._scan_tree

        def capture_scan(*args, **kwargs):
            inventory = real_scan(*args, **kwargs)
            captured_inventories.append(inventory)
            return inventory

        try:
            self._write_filesystem_path(source_path, payload)
            self._write_filesystem_path(destination_path, payload)
            self.assertGreater(len(str(source_path)), 260)
            with mock.patch(
                "library_manager.relocation_compare._scan_tree",
                side_effect=capture_scan,
            ):
                result = compare_relocation_trees(
                    RelocationComparisonRequest(
                        source_root=Path(_filesystem_operation_path(self.source)),
                        destination_root=Path(_filesystem_operation_path(self.destination)),
                        inventory_limit=None,
                        hash_options=HashVerificationOptions(
                            mode="source-destination",
                            limit=1,
                            batch_size=1,
                        ),
                    ),
                    repository_root=self.workspace,
                )
            ordinary_result = self._compare(
                hash_options=HashVerificationOptions(
                    mode="source-destination",
                    limit=1,
                    batch_size=1,
                )
            )
        finally:
            self._cleanup_long_path(relative)

        expected_relative = str(relative)
        expected_key = relocation_compare._normalized_relative_key(expected_relative)
        self.assertEqual(len(captured_inventories), 2)
        for inventory in captured_inventories:
            entry = inventory.files[expected_key]
            self.assertEqual(entry.relative_path, expected_relative)
            self.assertNotIn("\\\\?\\", entry.relative_path)
            self.assertEqual(entry.size_bytes, len(payload))
            self.assertFalse(inventory.errors)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["comparison_complete"])
        self.assertEqual(result["source_inventory"]["file_count"], 1)
        self.assertEqual(result["destination_inventory"]["file_count"], 1)
        self.assertEqual(result["source_inventory"]["permission_or_read_error_count"], 0)
        self.assertEqual(result["destination_inventory"]["permission_or_read_error_count"], 0)
        self.assertEqual(result["comparison"]["source_only_file_count"], 0)
        self.assertEqual(result["comparison"]["destination_only_file_count"], 0)
        self.assertEqual(result["comparison"]["file_directory_type_mismatch_count"], 0)
        self.assertEqual(result["comparison"]["size_mismatch_count"], 0)
        self.assertEqual(result["hash_verification"]["matched"], 1)
        self.assertEqual(result["hash_verification"]["mismatched"], 0)
        self.assertEqual(result["hash_verification"]["failed"], 0)
        self.assertTrue(result["hash_verification"]["verification_successful"])
        self.assertEqual(
            result["hash_verification"]["checkpoint_fingerprint"],
            ordinary_result["hash_verification"]["checkpoint_fingerprint"],
        )
        self.assertNotIn("\\\\?\\", json.dumps(result, sort_keys=True))
        self.assertNotIn("\\\\?\\", relocation_compare.render_comparison_markdown(result))

    @unittest.skipUnless(os.name == "nt", "Windows long-path filesystem coverage")
    def test_windows_long_path_same_size_content_difference_is_hashed(self) -> None:
        relative = self._long_relative_path()
        try:
            self._write_filesystem_path(self.source / relative, b"abc")
            self._write_filesystem_path(self.destination / relative, b"xyz")
            result = self._compare(
                hash_options=HashVerificationOptions(
                    mode="source-destination",
                    limit=1,
                    batch_size=1,
                )
            )
        finally:
            self._cleanup_long_path(relative)

        self.assertEqual(result["status"], "differences_found")
        self.assertTrue(result["comparison_complete"])
        self.assertEqual(result["comparison"]["size_mismatch_count"], 0)
        self.assertEqual(result["hash_verification"]["matched"], 0)
        self.assertEqual(result["hash_verification"]["mismatched"], 1)
        self.assertEqual(result["hash_verification"]["failed"], 0)
        self.assertFalse(result["hash_verification"]["verification_successful"])

    @unittest.skipUnless(os.name == "nt", "Windows long-path filesystem coverage")
    def test_windows_long_path_missing_entry_remains_source_only(self) -> None:
        relative = self._long_relative_path()
        destination_path = self.destination / relative
        try:
            self._write_filesystem_path(self.source / relative, b"present")
            self._write_filesystem_path(destination_path, b"present")
            os.unlink(_filesystem_operation_path(destination_path))
            result = self._compare()
        finally:
            self._cleanup_long_path(relative)

        expected_relative = str(relative)
        self.assertEqual(result["status"], "differences_found")
        self.assertTrue(result["comparison_complete"])
        self.assertEqual(result["comparison"]["source_only_file_count"], 1)
        self.assertEqual(result["comparison"]["destination_only_file_count"], 0)
        self.assertEqual(
            result["comparison"]["source_only_file_samples"][0]["relative_path"],
            expected_relative,
        )
        self.assertEqual(result["source_inventory"]["permission_or_read_error_count"], 0)
        self.assertEqual(result["destination_inventory"]["permission_or_read_error_count"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows long-path filesystem coverage")
    def test_windows_long_path_file_not_found_during_inspection_remains_error(self) -> None:
        relative = self._long_relative_path()
        source_path = self.source / relative
        rendered_source = _filesystem_operation_path(source_path)
        original_lstat = os.lstat
        raised = False

        def disappear(path):
            nonlocal raised
            if (
                not raised
                and os.path.normcase(os.fspath(path))
                == os.path.normcase(rendered_source)
            ):
                raised = True
                raise FileNotFoundError(2, "synthetic disappearance", os.fspath(path))
            return original_lstat(path)

        try:
            self._write_filesystem_path(source_path, b"present")
            self._write_filesystem_path(self.destination / relative, b"present")
            with mock.patch(
                "library_manager.relocation_compare.os.lstat",
                side_effect=disappear,
            ):
                result = self._compare()
        finally:
            self._cleanup_long_path(relative)

        self.assertTrue(raised)
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["comparison_complete"])
        self.assertEqual(result["source_inventory"]["permission_or_read_error_count"], 1)
        self.assertEqual(
            result["source_inventory"]["permission_or_read_error_samples"][0]["error_type"],
            "FileNotFoundError",
        )

    def test_source_only_destination_only_and_size_mismatches(self) -> None:
        self._write(self.source / "source-only.jpg", b"source")
        self._write(self.destination / "destination-only.jpg", b"destination")
        self._write(self.source / "different.jpg", b"short")
        self._write(self.destination / "different.jpg", b"longer")

        result = self._compare()

        comparison = result["comparison"]
        self.assertEqual(result["status"], "differences_found")
        self.assertEqual(comparison["source_only_file_count"], 1)
        self.assertEqual(comparison["destination_only_file_count"], 1)
        self.assertEqual(comparison["size_mismatch_count"], 1)

    def test_file_directory_type_mismatches_are_separate(self) -> None:
        self._write(self.source / "file-there", b"x")
        (self.destination / "file-there").mkdir()
        (self.source / "directory-there").mkdir()
        self._write(self.destination / "directory-there", b"x")

        result = self._compare()

        self.assertEqual(result["comparison"]["file_directory_type_mismatch_count"], 2)
        self.assertEqual(len(result["comparison"]["type_mismatch_samples"]), 2)

    def test_registered_and_unregistered_counts_use_query_only_sqlite(self) -> None:
        self._write_pair("registered.jpg", b"registered")
        self._write_pair("unregistered.jpg", b"unregistered")
        self._seed_db([("registered.jpg", b"registered")])
        before = self.db_path.read_bytes()
        before_mtime = self.db_path.stat().st_mtime_ns
        db = ReadOnlySQLite(self.db_path)

        result = self._compare(db=db, mappings=self._mappings())

        registration = result["registration"]
        self.assertTrue(registration["available"])
        self.assertTrue(registration["query_only"])
        self.assertTrue(registration["assessment_complete"])
        self.assertEqual(registration["registered_file_count"], 1)
        self.assertEqual(registration["source_present_count"], 1)
        self.assertEqual(registration["destination_present_count"], 1)
        self.assertEqual(registration["source_physical_unregistered_count"], 1)
        self.assertEqual(registration["destination_physical_unregistered_count"], 1)
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.db_path.stat().st_mtime_ns, before_mtime)
        self.assertTrue(all(entry.sql.lstrip().lower().startswith("select") for entry in db.query_log))

    def test_registered_missing_counts_are_exact_only_after_complete_scan(self) -> None:
        self._write_pair("present.jpg", b"present")
        self._write_pair("unregistered.jpg", b"unregistered")
        self._seed_db([("present.jpg", b"present"), ("missing.jpg", b"missing")])

        complete = self._compare(db=ReadOnlySQLite(self.db_path), mappings=self._mappings())
        partial = self._compare(
            db=ReadOnlySQLite(self.db_path),
            mappings=self._mappings(),
            inventory_limit=1,
        )

        self.assertEqual(complete["registration"]["source_missing_count"], 1)
        self.assertEqual(complete["registration"]["destination_missing_count"], 1)
        self.assertIsNone(partial["registration"]["source_missing_count"])
        self.assertIsNone(partial["registration"]["destination_missing_count"])

    def test_casefold_collision_is_detected_portably(self) -> None:
        entries: dict[str, _InventoryEntry] = {}
        collisions: list[dict[str, object]] = []
        first = _InventoryEntry("Folder\\Name.jpg", "folder\\name.jpg", "file", 1, 1)
        second = _InventoryEntry("folder\\name.JPG", "folder\\name.jpg", "file", 1, 1)

        self.assertTrue(_add_entry(entries, first, collisions))
        self.assertFalse(_add_entry(entries, second, collisions))
        self.assertEqual(len(collisions), 1)

    def test_bounded_or_interrupted_scan_never_claims_complete_counts(self) -> None:
        for index in range(5):
            self._write_pair(f"{index}.jpg", str(index).encode("ascii"))

        bounded = self._compare(inventory_limit=2)
        calls = {"count": 0}

        def cancel() -> bool:
            calls["count"] += 1
            return calls["count"] > 3

        interrupted = compare_relocation_trees(
            RelocationComparisonRequest(self.source, self.destination, inventory_limit=None),
            scan_cancel_check=cancel,
        )

        self.assertEqual(bounded["completion_status"], "partial")
        self.assertFalse(bounded["comparison_complete"])
        self.assertIsNone(bounded["comparison"]["difference_count"])
        self.assertTrue(bounded["source_inventory"]["inventory_capped"])
        self.assertEqual(interrupted["completion_status"], "partial")
        self.assertTrue(
            interrupted["source_inventory"]["inventory_interrupted"]
            or interrupted["destination_inventory"]["inventory_interrupted"]
        )

    def test_lexical_traversal_root_is_rejected_before_scan(self) -> None:
        unsafe = self.source / ".." / self.source.name

        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned:
            with self.assertRaisesRegex(RelocationComparisonError, "traversal"):
                compare_relocation_trees(
                    RelocationComparisonRequest(
                        unsafe,
                        self.destination,
                        inventory_limit=None,
                    )
                )
        scanned.assert_not_called()

    def test_equal_and_overlapping_roots_block_before_enumeration(self) -> None:
        nested = self.source / "nested-destination"
        nested.mkdir()
        cases = (
            (self.source, self.source),
            (self.source, nested),
            (nested, self.source),
        )
        for source, destination in cases:
            with self.subTest(source=source, destination=destination), mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned:
                result = compare_relocation_trees(
                    RelocationComparisonRequest(source, destination, inventory_limit=None)
                )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["comparison_complete"])
            scanned.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows case-alias coverage")
    def test_case_alias_of_same_root_blocks_before_enumeration(self) -> None:
        alias = Path(str(self.source).swapcase())
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned:
            result = compare_relocation_trees(
                RelocationComparisonRequest(self.source, alias, inventory_limit=None)
            )
        self.assertEqual(result["status"], "blocked")
        scanned.assert_not_called()

    def test_normalization_alias_root_blocks_before_enumeration(self) -> None:
        alias = self.source / "unused" / ".."
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned:
            with self.assertRaisesRegex(RelocationComparisonError, "traversal"):
                compare_relocation_trees(
                    RelocationComparisonRequest(
                        alias,
                        self.destination,
                        inventory_limit=None,
                    )
                )
        scanned.assert_not_called()

    def test_artifact_targets_inside_comparison_trees_block_without_writes(self) -> None:
        targets = (
            self.source,
            self.destination,
            self.source / "new" / "report.json",
            self.destination / "new" / "checkpoint.json",
            self.workspace / "outside" / ".." / self.source.name / "traversal.json",
        )
        for target in targets:
            with self.subTest(target=target), mock.patch(
                "library_manager.relocation_compare.os.scandir"
            ) as scanned:
                request = RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    artifact_paths=(target,),
                )
                if ".." in target.parts:
                    with self.assertRaisesRegex(RelocationComparisonError, "traversal"):
                        compare_relocation_trees(request)
                else:
                    result = compare_relocation_trees(request)
                    self.assertEqual(result["status"], "blocked")
            scanned.assert_not_called()
        self.assertFalse((self.source / "new").exists())
        self.assertFalse((self.destination / "new").exists())

    def test_checkpoint_inside_comparison_tree_blocks_before_enumeration_or_creation(self) -> None:
        checkpoint = self.destination / "new" / "checkpoint.json"
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned:
            result = compare_relocation_trees(
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        checkpoint_path=checkpoint,
                    ),
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(checkpoint.parent.exists())
        scanned.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows case-alias coverage")
    def test_case_alias_artifact_target_inside_tree_is_blocked(self) -> None:
        target = Path(str(self.source).swapcase()) / "new" / "report.json"
        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(target,),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse((self.source / "new").exists())

    def test_report_inside_comparison_tree_is_rejected_without_parent_creation(self) -> None:
        self._write_pair("one.jpg", b"one")
        result = self._compare()
        output = self.destination / "new" / "reports"
        with self.assertRaisesRegex(ValueError, "outside"):
            write_comparison_reports(result, output)
        self.assertFalse(output.parent.exists())

    def test_external_reports_and_checkpoint_are_counted_without_tree_writes(self) -> None:
        self._write_pair("one.jpg", b"one")
        checkpoint = self.workspace / "external" / "checkpoint.json"
        result = self._compare(
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                batch_size=1,
                checkpoint_path=checkpoint,
            )
        )
        self.assertTrue(result["files_written"])
        self.assertEqual(result["artifacts"]["artifact_files_written"], 1)
        self.assertFalse(result["source_files_written"])
        self.assertFalse(result["destination_files_written"])
        output = self.workspace / "external" / "reports"
        write_comparison_reports(result, output)
        self.assertEqual(result["artifacts"]["artifact_files_written"], 3)
        self.assertTrue(result["files_written"])
        self.assertFalse(result["source_files_written"])
        self.assertFalse(result["destination_files_written"])

    def test_artifact_file_collisions_block_before_scan_hash_or_writes(self) -> None:
        output = self.workspace / "not-created" / "reports"
        manifest = output / "relocation_comparison.json"
        checkpoint = manifest
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned, mock.patch(
            "library_manager.relocation_compare._sha256_stable_file"
        ) as hashed:
            result = compare_relocation_trees(
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        checkpoint_path=checkpoint,
                    ),
                    artifact_paths=(output, manifest),
                    artifact_file_paths=(manifest, checkpoint),
                    artifact_directory_paths=(output,),
                )
            )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["completion_status"], "blocked")
        self.assertFalse(result["files_written"])
        self.assertFalse(result["artifacts"]["checkpoint_written"])
        self.assertEqual(result["artifacts"]["artifact_files_written"], 0)
        self.assertFalse(output.parent.exists())
        scanned.assert_not_called()
        hashed.assert_not_called()

    def test_artifact_file_target_cannot_equal_output_directory(self) -> None:
        output = self.workspace / "not-created" / "reports"
        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(output,),
                artifact_file_paths=(output,),
                artifact_directory_paths=(output,),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(output.parent.exists())

    def test_artifact_file_ancestor_of_output_directory_blocks_before_scan_hash_or_writes(self) -> None:
        checkpoint = self.workspace / "not-created" / "artifact"
        output = checkpoint / "reports"
        manifest = output / "relocation_comparison.json"
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned, mock.patch(
            "library_manager.relocation_compare._sha256_stable_file"
        ) as hashed:
            result = compare_relocation_trees(
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        checkpoint_path=checkpoint,
                    ),
                    artifact_paths=(output, manifest),
                    artifact_file_paths=(manifest, checkpoint),
                    artifact_directory_paths=(output,),
                )
            )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["completion_status"], "blocked")
        self.assertFalse(result["files_written"])
        self.assertFalse(result["artifacts"]["checkpoint_written"])
        self.assertEqual(result["artifacts"]["artifact_files_written"], 0)
        self.assertFalse(checkpoint.exists())
        self.assertFalse(output.exists())
        scanned.assert_not_called()
        hashed.assert_not_called()

    def test_normalized_artifact_file_ancestor_of_output_directory_is_blocked(self) -> None:
        checkpoint = self.workspace / "not-created" / "artifact"
        output = checkpoint / "nested" / ".." / "reports"
        with mock.patch("library_manager.relocation_compare.os.scandir") as scanned:
            with self.assertRaisesRegex(RelocationComparisonError, "traversal"):
                compare_relocation_trees(
                    RelocationComparisonRequest(
                        self.source,
                        self.destination,
                        inventory_limit=None,
                        artifact_paths=(output,),
                        artifact_file_paths=(checkpoint,),
                        artifact_directory_paths=(output,),
                    )
                )
        scanned.assert_not_called()
        self.assertFalse(checkpoint.exists())

    def test_output_directory_ancestor_of_distinct_artifact_files_is_allowed(self) -> None:
        output = self.workspace / "external" / "reports"
        checkpoint = output / "checkpoint.json"
        manifest = output / "relocation_comparison.json"
        markdown = output / "relocation_comparison.md"
        relocation_compare.validate_distinct_artifact_targets(
            (checkpoint, manifest, markdown),
            directory_paths=(output,),
        )
        self.assertFalse(output.exists())

    @unittest.skipUnless(os.name == "nt", "Windows case-alias coverage")
    def test_case_alias_artifact_file_ancestor_of_output_directory_is_blocked(self) -> None:
        output = self.workspace / "not-created" / "Reports"
        checkpoint = Path(str(output.parent).swapcase())
        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(output,),
                artifact_file_paths=(checkpoint,),
                artifact_directory_paths=(output,),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(output.parent.exists())

    def test_existing_hardlink_artifact_aliases_are_blocked(self) -> None:
        artifact_root = self.workspace / "artifacts"
        artifact_root.mkdir()
        first = artifact_root / "first.json"
        second = artifact_root / "second.json"
        first.write_text("sentinel", encoding="utf-8")
        try:
            os.link(first, second)
        except OSError:
            self.skipTest("Hard-link creation is unavailable")
        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(first, second),
                artifact_file_paths=(first, second),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(first.read_text(encoding="utf-8"), "sentinel")

    def test_permission_error_is_partial_and_reported(self) -> None:
        self._write_pair("one.jpg", b"one")
        original = os.scandir

        def guarded(path: os.PathLike[str] | str):
            if os.path.samefile(path, self.destination):
                raise PermissionError("blocked for test")
            return original(path)

        with mock.patch("library_manager.relocation_compare.os.scandir", side_effect=guarded):
            result = self._compare()

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["destination_inventory"]["permission_or_read_error_count"], 1)
        self.assertIsNone(result["comparison"]["difference_count"])

    def test_reparse_type_classification_covers_mount_and_other_tags(self) -> None:
        mount = mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400, st_reparse_tag=0xA0000003)
        symlink = mock.Mock(st_mode=stat.S_IFLNK, st_file_attributes=0x400, st_reparse_tag=0xA000000C)
        other = mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400, st_reparse_tag=0xA000001D)

        self.assertEqual(_reparse_type(mount), "junction_or_mount_point")
        self.assertEqual(_reparse_type(symlink), "symbolic_link")
        self.assertIn("other_reparse_point", _reparse_type(other))

    def test_symlink_beneath_destination_is_rejected_without_following(self) -> None:
        outside = self.workspace / "outside"
        outside.mkdir()
        self._write(outside / "secret.jpg", b"secret")
        link = self.destination / "linked"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlink creation is unavailable")

        result = self._compare()

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["destination_inventory"]["reparse_point_count"], 1)
        self.assertEqual(result["destination_inventory"]["file_count"], 0)
        self.assertFalse(result["containment"]["reparse_free_traversal_proven"])

    def test_comparison_root_or_intermediate_symlink_is_blocked(self) -> None:
        real = self.workspace / "real"
        real.mkdir()
        link = self.workspace / "root-link"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlink creation is unavailable")

        root_result = inspect_comparison_root(link)
        child = link / "child"
        child.mkdir()
        child_result = inspect_comparison_root(child)

        self.assertFalse(root_result["containment_safe"])
        self.assertEqual(root_result["reparse_type"], "symbolic_link")
        self.assertFalse(child_result["containment_safe"])
        self.assertEqual(Path(child_result["reparse_component"]), link)

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_windows_junction_beneath_destination_is_rejected(self) -> None:
        outside = self.workspace / "outside-junction"
        outside.mkdir()
        junction = self.destination / "junction"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            self.skipTest("Junction creation is unavailable")

        result = self._compare()

        self.assertEqual(result["destination_inventory"]["reparse_point_count"], 1)
        self.assertEqual(
            result["destination_inventory"]["reparse_point_types"].get("junction_or_mount_point"),
            1,
        )
        self.assertFalse(result["comparison_complete"])

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_windows_junction_root_and_intermediate_component_are_blocked(self) -> None:
        real = self.workspace / "real-junction-root"
        (real / "child").mkdir(parents=True)
        junction = self.workspace / "root-junction"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            self.skipTest("Junction creation is unavailable")

        root_result = inspect_comparison_root(junction)
        child_result = inspect_comparison_root(junction / "child")

        self.assertFalse(root_result["containment_safe"])
        self.assertEqual(root_result["reparse_type"], "junction_or_mount_point")
        self.assertFalse(child_result["containment_safe"])
        self.assertEqual(Path(child_result["reparse_component"]), junction)

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_artifact_path_through_junction_into_tree_is_rejected_without_creation(self) -> None:
        artifact_parent = self.workspace / "artifact-parent"
        artifact_parent.mkdir()
        junction = artifact_parent / "linked-source"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(self.source)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            self.skipTest("Junction creation is unavailable")
        target = junction / "not-created" / "report.json"

        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(target,),
            )
        )

        self.assertEqual(result["status"], "blocked")
        self.assertFalse((self.source / "not-created").exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_root_replaced_after_validation_discards_escaped_inventory(self) -> None:
        outside = self.workspace / "outside-root-race"
        outside.mkdir()
        self._write(outside / "escaped.jpg", b"escaped")
        saved = self.workspace / "saved-source"
        replaced = {"done": False}

        def replace_root(path: Path) -> None:
            if path != self.source or replaced["done"]:
                return
            self.source.rename(saved)
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(self.source), str(outside)],
                capture_output=True,
                text=True,
            )
            if completed.returncode != 0:
                saved.rename(self.source)
                self.skipTest("Junction creation is unavailable")
            replaced["done"] = True

        try:
            result = compare_relocation_trees(
                RelocationComparisonRequest(self.source, self.destination, inventory_limit=None),
                scan_before_directory_open=replace_root,
            )
        finally:
            if replaced["done"]:
                os.rmdir(self.source)
                saved.rename(self.source)

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["source_inventory"]["file_count"], 0)
        self.assertGreaterEqual(result["source_inventory"]["reparse_point_count"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_queued_directory_replaced_before_descent_discards_escaped_inventory(self) -> None:
        queued = self.source / "queued"
        queued.mkdir()
        self._write(queued / "local.jpg", b"local")
        outside = self.workspace / "outside-queued-race"
        outside.mkdir()
        self._write(outside / "escaped.jpg", b"escaped")
        saved = self.workspace / "saved-queued"
        replaced = {"done": False}

        def replace_queued(path: Path) -> None:
            if path != queued or replaced["done"]:
                return
            queued.rename(saved)
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(queued), str(outside)],
                capture_output=True,
                text=True,
            )
            if completed.returncode != 0:
                saved.rename(queued)
                self.skipTest("Junction creation is unavailable")
            replaced["done"] = True

        try:
            result = compare_relocation_trees(
                RelocationComparisonRequest(self.source, self.destination, inventory_limit=None),
                scan_before_directory_open=replace_queued,
            )
        finally:
            if replaced["done"]:
                os.rmdir(queued)
                saved.rename(queued)

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["source_inventory"]["file_count"], 0)
        self.assertGreaterEqual(result["source_inventory"]["reparse_point_count"], 1)

    def test_stored_hash_checkpoint_resume_revalidates_completed_entry(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        self._seed_db([("a.jpg", b"a"), ("b.jpg", b"b")])
        checkpoint = self.workspace / "hash-checkpoint.json"
        first_options = HashVerificationOptions(
            mode="stored-destination",
            limit=2,
            batch_size=1,
            checkpoint_path=checkpoint,
        )
        resumed_options = HashVerificationOptions(
            mode="stored-destination",
            limit=2,
            batch_size=1,
            checkpoint_path=checkpoint,
            resume=True,
        )

        with mock.patch(
            "library_manager.relocation_compare._sha256_stable_file",
            wraps=relocation_compare._sha256_stable_file,
        ) as hashed:
            first = self._compare(
                db=ReadOnlySQLite(self.db_path),
                mappings=self._mappings(),
                hash_options=first_options,
            )
            resumed = self._compare(
                db=ReadOnlySQLite(self.db_path),
                mappings=self._mappings(),
                hash_options=resumed_options,
            )

        self.assertFalse(first["hash_verification"]["complete"])
        self.assertEqual(first["hash_verification"]["processed"], 1)
        self.assertEqual(first["hash_verification"]["remaining"], 1)
        self.assertTrue(resumed["hash_verification"]["complete"])
        self.assertEqual(resumed["hash_verification"]["processed"], 2)
        self.assertEqual(resumed["hash_verification"]["matched"], 2)
        self.assertEqual(resumed["hash_verification"]["resume_revalidated_count"], 1)
        self.assertEqual(hashed.call_count, 3)
        self.assertFalse(any(path.suffix == ".tmp" for path in self.workspace.iterdir()))

    def test_hash_interrupt_preserves_checkpointed_progress(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        self._seed_db([("a.jpg", b"a"), ("b.jpg", b"b")])
        checkpoint = self.workspace / "interrupted.json"
        calls = {"count": 0}

        def cancel() -> bool:
            calls["count"] += 1
            return calls["count"] > 1

        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                logical_root_mappings=self._mappings(),
                hash_options=HashVerificationOptions(
                    mode="stored-destination",
                    limit=2,
                    batch_size=2,
                    checkpoint_path=checkpoint,
                ),
            ),
            db=ReadOnlySQLite(self.db_path),
            hash_cancel_check=cancel,
        )
        persisted = json.loads(checkpoint.read_text(encoding="utf-8"))

        self.assertFalse(result["hash_verification"]["complete"])
        self.assertTrue(result["hash_verification"]["interrupted"])
        self.assertEqual(result["hash_verification"]["processed"], 1)
        self.assertEqual(persisted["next_index"], 1)

    def test_changed_file_rejects_stale_checkpoint(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        self._seed_db([("a.jpg", b"a"), ("b.jpg", b"b")])
        checkpoint = self.workspace / "stale.json"
        first = HashVerificationOptions(
            mode="stored-destination",
            limit=2,
            batch_size=1,
            checkpoint_path=checkpoint,
        )
        self._compare(db=ReadOnlySQLite(self.db_path), mappings=self._mappings(), hash_options=first)
        self._write(self.destination / "b.jpg", b"changed-size")
        resume = HashVerificationOptions(
            mode="stored-destination",
            limit=2,
            batch_size=1,
            checkpoint_path=checkpoint,
            resume=True,
        )

        with self.assertRaises(RelocationCheckpointError):
            self._compare(
                db=ReadOnlySQLite(self.db_path),
                mappings=self._mappings(),
                hash_options=resume,
            )

    def test_stored_hash_resume_cannot_reuse_same_size_same_mtime_destination_match(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        self._seed_db([("a.jpg", b"a"), ("b.jpg", b"b")])
        checkpoint = self.workspace / "stored-stale.json"
        self._compare(
            db=ReadOnlySQLite(self.db_path),
            mappings=self._mappings(),
            hash_options=HashVerificationOptions(
                mode="stored-destination",
                limit=2,
                batch_size=1,
                checkpoint_path=checkpoint,
            ),
        )
        target = self.destination / "a.jpg"
        original = target.stat()
        target.write_bytes(b"x")
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))

        resumed = self._compare(
            db=ReadOnlySQLite(self.db_path),
            mappings=self._mappings(),
            hash_options=HashVerificationOptions(
                mode="stored-destination",
                limit=2,
                batch_size=1,
                checkpoint_path=checkpoint,
                resume=True,
            ),
        )

        self.assertFalse(resumed["hash_verification"]["verification_successful"])
        self.assertGreaterEqual(resumed["hash_verification"]["mismatched"], 1)
        self.assertGreaterEqual(resumed["hash_verification"]["resume_revalidated_count"], 1)

    def test_source_destination_resume_revalidates_same_metadata_changes_on_both_sides(self) -> None:
        for changed_side in ("source", "destination"):
            with self.subTest(changed_side=changed_side):
                case = self.workspace / changed_side
                source = case / "source"
                destination = case / "destination"
                source.mkdir(parents=True)
                destination.mkdir()
                for name, payload in (("a.jpg", b"a"), ("b.jpg", b"b")):
                    self._write(source / name, payload)
                    self._write(destination / name, payload)
                checkpoint = case / "checkpoint.json"
                compare_relocation_trees(
                    RelocationComparisonRequest(
                        source,
                        destination,
                        inventory_limit=None,
                        hash_options=HashVerificationOptions(
                            mode="source-destination",
                            limit=2,
                            batch_size=1,
                            checkpoint_path=checkpoint,
                        ),
                    )
                )
                target = (source if changed_side == "source" else destination) / "a.jpg"
                original = target.stat()
                target.write_bytes(b"x")
                os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))

                resumed = compare_relocation_trees(
                    RelocationComparisonRequest(
                        source,
                        destination,
                        inventory_limit=None,
                        hash_options=HashVerificationOptions(
                            mode="source-destination",
                            limit=2,
                            batch_size=1,
                            checkpoint_path=checkpoint,
                            resume=True,
                        ),
                    )
                )

                self.assertFalse(resumed["hash_verification"]["verification_successful"])
                self.assertGreaterEqual(resumed["hash_verification"]["mismatched"], 1)
                self.assertGreaterEqual(resumed["hash_verification"]["resume_revalidated_count"], 1)

    def test_incompatible_checkpoint_version_is_rejected(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._seed_db([("a.jpg", b"a")])
        checkpoint = self.workspace / "incompatible.json"
        first = HashVerificationOptions(
            mode="stored-destination",
            limit=1,
            batch_size=1,
            checkpoint_path=checkpoint,
        )
        self._compare(db=ReadOnlySQLite(self.db_path), mappings=self._mappings(), hash_options=first)
        payload = json.loads(checkpoint.read_text(encoding="utf-8"))
        payload["checkpoint_version"] = 999
        checkpoint.write_text(json.dumps(payload), encoding="utf-8")
        resume = HashVerificationOptions(
            mode="stored-destination",
            limit=1,
            batch_size=1,
            checkpoint_path=checkpoint,
            resume=True,
        )

        with self.assertRaisesRegex(RelocationCheckpointError, "version"):
            self._compare(
                db=ReadOnlySQLite(self.db_path),
                mappings=self._mappings(),
                hash_options=resume,
            )

    def test_hash_failure_is_checkpointed_without_losing_progress(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        self._seed_db([("a.jpg", b"a"), ("b.jpg", b"b")])
        checkpoint = self.workspace / "failure.json"
        options = HashVerificationOptions(
            mode="stored-destination",
            limit=2,
            batch_size=2,
            checkpoint_path=checkpoint,
        )
        real_hash = relocation_compare._sha256_stable_file

        def fail_second(
            path: Path,
            expected: object,
            root: Path,
            before_file_open: object,
        ) -> str:
            if path.name == "b.jpg":
                raise PermissionError("test")
            return real_hash(path, expected, root, before_file_open)

        with mock.patch("library_manager.relocation_compare._sha256_stable_file", side_effect=fail_second):
            result = self._compare(
                db=ReadOnlySQLite(self.db_path),
                mappings=self._mappings(),
                hash_options=options,
            )
        persisted = json.loads(checkpoint.read_text(encoding="utf-8"))

        self.assertFalse(result["hash_verification"]["complete"])
        self.assertTrue(result["hash_verification"]["processing_complete"])
        self.assertFalse(result["hash_verification"]["verification_successful"])
        self.assertEqual(result["hash_verification"]["matched"], 1)
        self.assertEqual(result["hash_verification"]["failed"], 1)
        self.assertEqual(persisted["counts"]["processed"], 2)
        self.assertEqual(persisted["counts"]["failed"], 1)

    def test_source_destination_hash_mismatch_is_recorded(self) -> None:
        self._write(self.source / "same-size.jpg", b"abc")
        self._write(self.destination / "same-size.jpg", b"xyz")
        result = self._compare(
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                batch_size=1,
            )
        )

        self.assertTrue(result["hash_verification"]["complete"])
        self.assertEqual(result["hash_verification"]["mismatched"], 1)
        self.assertEqual(result["comparison"]["size_mismatch_count"], 0)

    def test_hash_candidate_replaced_before_open_is_failed_not_accepted(self) -> None:
        self._write_pair("a.jpg", b"a")
        target = self.destination / "a.jpg"
        saved = self.workspace / "saved-a.jpg"
        replaced = {"done": False}

        def replace_candidate(path: Path) -> None:
            if path != target or replaced["done"]:
                return
            original = path.stat()
            path.rename(saved)
            path.write_bytes(b"a")
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            replaced["done"] = True

        try:
            result = compare_relocation_trees(
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        batch_size=1,
                    ),
                ),
                hash_before_file_open=replace_candidate,
            )
        finally:
            if replaced["done"]:
                target.unlink()
                saved.rename(target)

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["hash_verification"]["failed"], 1)
        self.assertFalse(result["hash_verification"]["verification_successful"])

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_hash_parent_replaced_by_junction_is_failed_not_accepted(self) -> None:
        self._write_pair("folder/a.jpg", b"a")
        destination_parent = self.destination / "folder"
        target = destination_parent / "a.jpg"
        saved = self.workspace / "saved-destination-folder"
        outside = self.workspace / "outside-hash-parent"
        outside.mkdir()
        self._write(outside / "a.jpg", b"a")
        replaced = {"done": False}

        def replace_parent(path: Path) -> None:
            if path != target or replaced["done"]:
                return
            destination_parent.rename(saved)
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(destination_parent), str(outside)],
                capture_output=True,
                text=True,
            )
            if completed.returncode != 0:
                saved.rename(destination_parent)
                self.skipTest("Junction creation is unavailable")
            replaced["done"] = True

        try:
            result = compare_relocation_trees(
                RelocationComparisonRequest(
                    self.source,
                    self.destination,
                    inventory_limit=None,
                    hash_options=HashVerificationOptions(
                        mode="source-destination",
                        limit=1,
                        batch_size=1,
                    ),
                ),
                hash_before_file_open=replace_parent,
            )
        finally:
            if replaced["done"]:
                os.rmdir(destination_parent)
                saved.rename(destination_parent)

        self.assertEqual(result["completion_status"], "partial")
        self.assertEqual(result["hash_verification"]["failed"], 1)
        self.assertFalse(result["hash_verification"]["verification_successful"])

    def test_random_hash_sampling_is_repeatable_and_requires_complete_inventory(self) -> None:
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self._write_pair(name, name.encode("ascii"))
        options = HashVerificationOptions(
            mode="source-destination",
            limit=2,
            sampling="random",
            random_seed=44,
            batch_size=2,
        )

        first = self._compare(hash_options=options)
        second = self._compare(hash_options=options)

        self.assertEqual(
            first["hash_verification"]["checkpoint_fingerprint"],
            second["hash_verification"]["checkpoint_fingerprint"],
        )
        with self.assertRaisesRegex(ValueError, "Random hash sampling requires complete"):
            self._compare(inventory_limit=2, hash_options=options)

    def test_markdown_makes_bounded_hash_population_coverage_explicit(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        result = self._compare(
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                batch_size=1,
            )
        )

        markdown = relocation_compare.render_comparison_markdown(result)

        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["hash_verification"]["selection_complete"])
        self.assertEqual(result["hash_verification"]["eligible_total"], 2)
        self.assertIn("Eligible total: `2`", markdown)
        self.assertIn("Selected total: `1`", markdown)
        self.assertIn("Selection complete: `False`", markdown)
        self.assertIn("FULL ELIGIBLE CONTENT COVERAGE WAS NOT VERIFIED", markdown)

    def test_atomic_json_and_markdown_reports_refuse_implicit_overwrite(self) -> None:
        self._write_pair("one.jpg", b"one")
        result = self._compare()
        output = self.workspace / "reports" / "run-1"

        manifest, markdown = write_comparison_reports(result, output)

        self.assertTrue(manifest.exists())
        self.assertTrue(markdown.exists())
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(payload["manifest_version"], 1)
        self.assertTrue(payload["files_written"])
        self.assertFalse(payload["source_files_written"])
        self.assertFalse(payload["destination_files_written"])
        self.assertEqual(payload["artifacts"]["artifact_files_written"], 2)
        self.assertIn("Apply enabled: `False`", markdown.read_text(encoding="utf-8"))
        self.assertFalse(list(output.glob("*.tmp")))
        with self.assertRaises(FileExistsError):
            write_comparison_reports(result, output)

    def test_no_reports_or_checkpoints_exist_without_explicit_paths(self) -> None:
        self._write_pair("one.jpg", b"one")

        result = self._compare()

        self.assertEqual(result["artifacts"]["artifact_files_written"], 0)
        self.assertEqual(set(self.workspace.iterdir()), {self.source, self.destination})

    def test_hashing_without_checkpoint_preserves_omitted_checkpoint_behavior(
        self,
    ) -> None:
        self._write_pair("one.jpg", b"one")

        result = self._compare(
            hash_options=HashVerificationOptions(
                mode="source-destination",
                limit=1,
                checkpoint_path=None,
            )
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["hash_verification"]["processed"], 1)
        self.assertFalse(result["hash_verification"]["checkpoint_enabled"])
        self.assertIsNone(result["hash_verification"]["checkpoint_path"])
        self.assertFalse(result["hash_verification"]["checkpoint_written"])
        self.assertEqual(result["artifacts"]["artifact_files_written"], 0)

    def test_cli_requires_explicit_inventory_scope_and_runs_read_only_summary(self) -> None:
        self._write_pair("one.jpg", b"one")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        invalid_config = self.workspace / "must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")
        profile_free_environment = {
            **os.environ,
            "LIBRARY_MANAGER_CONFIG": str(invalid_config),
        }
        missing_scope = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.destination),
            ],
            capture_output=True,
            text=True,
            env=profile_free_environment,
        )
        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.destination),
                "--complete-inventory",
                "--summary",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=profile_free_environment,
        )
        payload = json.loads(completed.stdout)

        self.assertNotEqual(missing_scope.returncode, 0)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["comparison_complete"])
        self.assertTrue(payload["read_only"])
        self.assertFalse(payload["apply_enabled"])
        self.assertFalse(payload["database_written"])

    def test_cli_exit_codes_distinguish_clean_differences_partial_blocked_and_operational(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        self._write_pair("a.jpg", b"a")

        def run(*extra: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    sys.executable,
                    str(tool),
                    "--source",
                    str(self.source),
                    "--destination",
                    str(self.destination),
                    *extra,
                    "--summary",
                ],
                capture_output=True,
                text=True,
            )

        clean = run("--complete-inventory")
        self._write(self.source / "source-only.jpg", b"source")
        differences = run("--complete-inventory")
        partial = run("--inventory-limit", "1")
        blocked = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.source),
                "--complete-inventory",
                "--summary",
            ],
            capture_output=True,
            text=True,
        )
        missing_checkpoint = self.workspace / "missing-checkpoint.json"
        operational = run(
            "--complete-inventory",
            "--hash-mode",
            "source-destination",
            "--hash-limit",
            "1",
            "--checkpoint",
            str(missing_checkpoint),
            "--resume",
        )

        self.assertEqual(clean.returncode, 0)
        self.assertEqual(differences.returncode, 3)
        self.assertEqual(partial.returncode, 4)
        self.assertEqual(blocked.returncode, 5)
        self.assertEqual(operational.returncode, 6)
        self.assertEqual(json.loads(differences.stdout)["status"], "differences_found")
        self.assertEqual(json.loads(partial.stdout)["completion_status"], "partial")
        self.assertEqual(json.loads(blocked.stdout)["status"], "blocked")
        self.assertEqual(operational.stdout, "")
        operational_payload = json.loads(operational.stderr)
        self.assertEqual(operational_payload["status"], "operational_failure")
        self.assertEqual(
            operational_payload["error_type"],
            "RelocationCheckpointError",
        )
        self.assertIn("checkpoint does not exist", operational_payload["message"])

    def test_cli_empty_output_and_checkpoint_matrix_blocks_before_all_activity(
        self,
    ) -> None:
        parser = compare_relocation_cli.build_parser()
        cases = (
            ("output", ["--output-dir", ""], "output directory"),
            (
                "output-overwrite",
                ["--output-dir", "", "--overwrite-output"],
                "output directory",
            ),
            (
                "checkpoint",
                ["--checkpoint", ""],
                "checkpoint",
            ),
            (
                "checkpoint-resume",
                ["--checkpoint", "", "--resume"],
                "checkpoint",
            ),
            (
                "checkpoint-overwrite",
                ["--checkpoint", "", "--overwrite-checkpoint"],
                "checkpoint",
            ),
            (
                "checkpoint-resume-overwrite",
                [
                    "--checkpoint",
                    "",
                    "--resume",
                    "--overwrite-checkpoint",
                ],
                "checkpoint",
            ),
        )
        initial_entries = set(self.workspace.iterdir())

        for label, path_args, reason_fragment in cases:
            stdout = StringIO()
            stderr = StringIO()
            with self.subTest(label=label), ExitStack() as stack:
                built_parser = stack.enter_context(
                    mock.patch.object(
                        compare_relocation_cli,
                        "build_parser",
                        return_value=parser,
                    )
                )
                inactive = {
                    "cli_path": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "Path")
                    ),
                    "shared_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "Path")
                    ),
                    "pure_windows_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "PureWindowsPath")
                    ),
                    "splitdrive": stack.enter_context(
                        mock.patch.object(relocation_compare.ntpath, "splitdrive")
                    ),
                    "normpath": stack.enter_context(
                        mock.patch.object(relocation_compare.ntpath, "normpath")
                    ),
                    "abspath": stack.enter_context(
                        mock.patch.object(relocation_compare.os.path, "abspath")
                    ),
                    "resolve": stack.enter_context(
                        mock.patch.object(
                            relocation_compare,
                            "_resolve_filesystem_path",
                        )
                    ),
                    "config": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "load_config")
                    ),
                    "sqlite": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "ReadOnlySQLite")
                    ),
                    "sqlite_open": stack.enter_context(
                        mock.patch(
                            "library_manager.db.readonly.sqlite3.connect",
                        )
                    ),
                    "preflight": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "validate_comparison_paths",
                        )
                    ),
                    "artifact_preflight": stack.enter_context(
                        mock.patch.object(
                            relocation_compare,
                            "validate_external_artifact_path",
                        )
                    ),
                    "collision_preflight": stack.enter_context(
                        mock.patch.object(
                            relocation_compare,
                            "validate_distinct_artifact_targets",
                        )
                    ),
                    "comparison": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "compare_relocation_trees",
                        )
                    ),
                    "scan": stack.enter_context(
                        mock.patch.object(relocation_compare, "_scan_tree")
                    ),
                    "hash": stack.enter_context(
                        mock.patch.object(relocation_compare, "_sha256_stable_file")
                    ),
                    "checkpoint": stack.enter_context(
                        mock.patch.object(relocation_compare, "_prepare_checkpoint")
                    ),
                    "lstat": stack.enter_context(
                        mock.patch.object(relocation_compare.os, "lstat")
                    ),
                    "scandir": stack.enter_context(
                        mock.patch.object(relocation_compare.os, "scandir")
                    ),
                    "os_open": stack.enter_context(
                        mock.patch.object(relocation_compare.os, "open")
                    ),
                    "open": stack.enter_context(mock.patch("builtins.open")),
                    "exists": stack.enter_context(
                        mock.patch.object(relocation_compare.os.path, "exists")
                    ),
                    "makedirs": stack.enter_context(
                        mock.patch.object(relocation_compare.os, "makedirs")
                    ),
                    "temporary": stack.enter_context(
                        mock.patch.object(relocation_compare.tempfile, "mkstemp")
                    ),
                    "replace": stack.enter_context(
                        mock.patch.object(relocation_compare.os, "replace")
                    ),
                    "atomic_write": stack.enter_context(
                        mock.patch.object(relocation_compare, "_atomic_write_text")
                    ),
                    "reports": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "write_comparison_reports",
                        )
                    ),
                }
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = compare_relocation_cli.main(
                        [
                            "--source",
                            str(self.source),
                            "--destination",
                            str(self.destination),
                            "--complete-inventory",
                            "--profile",
                            "production",
                            "--hash-mode",
                            "source-destination",
                            "--hash-limit",
                            "1",
                            *path_args,
                        ]
                    )

            self.assertEqual(exit_code, 5)
            self.assertEqual(stderr.getvalue(), "")
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "blocked")
            self.assertEqual(payload["completion_status"], "blocked")
            self.assertFalse(payload["files_written"])
            self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
            self.assertTrue(
                any(
                    reason_fragment in reason.lower()
                    for reason in payload["blocked_reasons"]
                )
            )
            built_parser.assert_called_once_with()
            for inspected in inactive.values():
                inspected.assert_not_called()
            self.assertEqual(set(self.workspace.iterdir()), initial_entries)

    def test_cli_absolute_output_checkpoint_overwrite_and_resume_remain_supported(
        self,
    ) -> None:
        self._write_pair("a.jpg", b"a")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        output = self.workspace / "absolute-reports"
        checkpoint = self.workspace / "absolute-checkpoint.json"
        base_args = [
            sys.executable,
            str(tool),
            "--source",
            str(self.source),
            "--destination",
            str(self.destination),
            "--complete-inventory",
            "--hash-mode",
            "source-destination",
            "--hash-limit",
            "1",
            "--checkpoint",
            str(checkpoint),
        ]
        environment = {
            **os.environ,
            "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
        }

        initial = subprocess.run(
            [*base_args, "--output-dir", str(output)],
            capture_output=True,
            text=True,
            env=environment,
        )
        overwritten = subprocess.run(
            [
                *base_args,
                "--overwrite-checkpoint",
                "--output-dir",
                str(output),
                "--overwrite-output",
            ],
            capture_output=True,
            text=True,
            env=environment,
        )
        resumed = subprocess.run(
            [*base_args, "--resume"],
            capture_output=True,
            text=True,
            env=environment,
        )

        for completed in (initial, overwritten, resumed):
            with self.subTest(arguments=completed.args):
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stderr, "")
                self.assertEqual(json.loads(completed.stdout)["status"], "ok")
        self.assertTrue(checkpoint.is_file())
        self.assertTrue((output / "relocation_comparison.json").is_file())
        self.assertTrue((output / "relocation_comparison.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI path-boundary coverage")
    def test_cli_rejects_raw_incomplete_extended_unc_before_path_construction_or_io(
        self,
    ) -> None:
        malformed = (
            r"\\?\UNC\\server\share",
            "//?/UNC//server/share",
        )
        artifact_parent = self.workspace / "must-not-be-created"
        patch_targets = (
            "ntpath.join",
            "library_manager.relocation_compare.os.path.abspath",
            "library_manager.relocation_compare.ntpath.normpath",
            "library_manager.relocation_compare._resolve_filesystem_path",
            "library_manager.relocation_compare.os.lstat",
            "library_manager.relocation_compare.os.scandir",
            "library_manager.relocation_compare.os.open",
            "builtins.open",
            "library_manager.relocation_compare.os.makedirs",
            "library_manager.relocation_compare.os.path.exists",
            "library_manager.relocation_compare.tempfile.mkstemp",
            "library_manager.relocation_compare.os.replace",
            "library_manager.relocation_compare._atomic_write_text",
        )

        for supplied in malformed:
            stdout = StringIO()
            stderr = StringIO()
            with self.subTest(supplied=supplied), ExitStack() as stack:
                patched = {
                    target: stack.enter_context(mock.patch(target))
                    for target in patch_targets
                }
                cli_spies = {
                    "cli_path": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "Path")
                    ),
                    "shared_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "Path")
                    ),
                    "shared_pure_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "PureWindowsPath")
                    ),
                    "config": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "load_config")
                    ),
                    "sqlite": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "ReadOnlySQLite")
                    ),
                    "preflight": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "validate_comparison_paths",
                        )
                    ),
                    "comparison": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "compare_relocation_trees",
                        )
                    ),
                    "mappings": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "derive_logical_root_mappings",
                        )
                    ),
                    "reports": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "write_comparison_reports",
                        )
                    ),
                }
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = compare_relocation_cli.main(
                        [
                            "--source",
                            supplied,
                            "--destination",
                            str(self.destination),
                            "--complete-inventory",
                            "--profile",
                            "production",
                            "--hash-mode",
                            "source-destination",
                            "--hash-limit",
                            "1",
                            "--checkpoint",
                            str(artifact_parent / "checkpoint.json"),
                            "--output-dir",
                            str(artifact_parent / "reports"),
                            "--summary",
                        ]
                    )

            self.assertEqual(exit_code, 5)
            self.assertEqual(stderr.getvalue(), "")
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "blocked")
            self.assertTrue(
                any(
                    "server and share" in reason.lower()
                    for reason in payload["blocked_reasons"]
                )
            )
            for inspected in (*patched.values(), *cli_spies.values()):
                inspected.assert_not_called()

        self.assertFalse(artifact_parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI path-boundary coverage")
    def test_cli_rejects_raw_incomplete_extended_unc_database_path_before_any_io(
        self,
    ) -> None:
        malformed = (
            r"\\?\UNC\\server\share",
            "//?/UNC//server/share",
        )
        artifact_parent = self.workspace / "database-path-must-not-be-created"
        patch_targets = (
            "ntpath.join",
            "library_manager.relocation_compare.ntpath.splitdrive",
            "library_manager.db.readonly.Path",
            "library_manager.db.readonly.sqlite3.connect",
            "library_manager.relocation_compare.os.path.abspath",
            "library_manager.relocation_compare.ntpath.normpath",
            "library_manager.relocation_compare._resolve_filesystem_path",
            "library_manager.relocation_compare.os.lstat",
            "library_manager.relocation_compare.os.scandir",
            "library_manager.relocation_compare.os.open",
            "builtins.open",
            "library_manager.relocation_compare.os.makedirs",
            "library_manager.relocation_compare.os.path.exists",
            "library_manager.relocation_compare.tempfile.mkstemp",
            "library_manager.relocation_compare.os.replace",
            "library_manager.relocation_compare._atomic_write_text",
        )
        parser = compare_relocation_cli.build_parser()

        for supplied in malformed:
            stdout = StringIO()
            stderr = StringIO()
            with self.subTest(supplied=supplied), ExitStack() as stack:
                built_parser = stack.enter_context(
                    mock.patch.object(
                        compare_relocation_cli,
                        "build_parser",
                        return_value=parser,
                    )
                )
                patched = {
                    target: stack.enter_context(mock.patch(target))
                    for target in patch_targets
                }
                cli_spies = {
                    "cli_path": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "Path")
                    ),
                    "shared_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "Path")
                    ),
                    "shared_pure_path": stack.enter_context(
                        mock.patch.object(relocation_compare, "PureWindowsPath")
                    ),
                    "config": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "load_config")
                    ),
                    "sqlite": stack.enter_context(
                        mock.patch.object(compare_relocation_cli, "ReadOnlySQLite")
                    ),
                    "preflight": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "validate_comparison_paths",
                        )
                    ),
                    "comparison": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "compare_relocation_trees",
                        )
                    ),
                    "mappings": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "derive_logical_root_mappings",
                        )
                    ),
                    "reports": stack.enter_context(
                        mock.patch.object(
                            compare_relocation_cli,
                            "write_comparison_reports",
                        )
                    ),
                }
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = compare_relocation_cli.main(
                        [
                            "--source",
                            str(self.source),
                            "--destination",
                            str(self.destination),
                            "--complete-inventory",
                            "--db-path",
                            supplied,
                            "--hash-mode",
                            "source-destination",
                            "--hash-limit",
                            "1",
                            "--checkpoint",
                            str(artifact_parent / "checkpoint.json"),
                            "--output-dir",
                            str(artifact_parent / "reports"),
                            "--summary",
                        ]
                    )

            self.assertEqual(exit_code, 5)
            self.assertEqual(stderr.getvalue(), "")
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "blocked")
            self.assertTrue(
                any(
                    "server and share" in reason.lower()
                    for reason in payload["blocked_reasons"]
                )
            )
            built_parser.assert_called_once_with()
            for inspected in (*patched.values(), *cli_spies.values()):
                inspected.assert_not_called()

        self.assertFalse(artifact_parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI path-boundary coverage")
    def test_cli_preserves_valid_raw_windows_roots_until_shared_normalization(
        self,
    ) -> None:
        long_source = r"C:\library" + (r"\segment" * 40)
        cases = (
            (r"C:\library\source", r"D:\library\destination", r"C:\library\source"),
            (r"\\?\C:\library\source", r"D:\library\destination", r"C:\library\source"),
            (r"\\server\share\source", r"C:\destination", r"\\server\share\source"),
            (
                r"\\?\UNC\server\share\source",
                r"C:\destination",
                r"\\server\share\source",
            ),
            (r"C:/library\source", r"D:/library/destination", r"C:\library\source"),
            (long_source, r"D:\library\destination", long_source),
        )
        clean_result = {
            "status": "ok",
            "completion_status": "complete",
            "comparison_complete": True,
            "read_only": True,
            "apply_enabled": False,
            "database_written": False,
            "files_written": False,
            "source_files_written": False,
            "destination_files_written": False,
            "artifacts": {},
            "warnings": [],
            "blocked_reasons": [],
        }

        for source, destination, expected_source in cases:
            stdout = StringIO()
            stderr = StringIO()
            with self.subTest(source=source), mock.patch.object(
                compare_relocation_cli,
                "validate_comparison_paths",
                return_value={"safe": True},
            ) as preflight, mock.patch.object(
                compare_relocation_cli,
                "compare_relocation_trees",
                return_value=clean_result,
            ) as compared, redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = compare_relocation_cli.main(
                    [
                        "--source",
                        source,
                        "--destination",
                        destination,
                        "--complete-inventory",
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual(stderr.getvalue(), "")
            normalized_source = preflight.call_args.args[0]
            self.assertEqual(
                os.path.normcase(str(normalized_source)),
                os.path.normcase(expected_source),
            )
            downstream_request = compared.call_args.args[0]
            self.assertEqual(downstream_request.source_root, normalized_source)

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI path-boundary coverage")
    def test_cli_preserves_valid_explicit_database_paths_after_shared_normalization(
        self,
    ) -> None:
        cases = (
            ("fixture.sqlite", "fixture.sqlite"),
            ("fixtures/library.sqlite", r"fixtures\library.sqlite"),
            (r"C:\library\fixture.sqlite", r"C:\library\fixture.sqlite"),
            (
                r"\\?\C:\library\fixture.sqlite",
                r"C:\library\fixture.sqlite",
            ),
            (
                r"\\server\share\fixture.sqlite",
                r"\\server\share\fixture.sqlite",
            ),
            (
                "//?/UNC/server/share/fixture.sqlite",
                r"\\server\share\fixture.sqlite",
            ),
        )
        clean_result = {
            "status": "ok",
            "completion_status": "complete",
            "comparison_complete": True,
            "read_only": True,
            "apply_enabled": False,
            "database_written": False,
            "files_written": False,
            "source_files_written": False,
            "destination_files_written": False,
            "artifacts": {},
            "warnings": [],
            "blocked_reasons": [],
        }

        for supplied, expected in cases:
            stdout = StringIO()
            stderr = StringIO()
            with self.subTest(supplied=supplied), mock.patch.object(
                compare_relocation_cli,
                "validate_comparison_paths",
                return_value={"safe": True},
            ) as preflight, mock.patch.object(
                compare_relocation_cli,
                "load_config",
            ) as configured, mock.patch.object(
                compare_relocation_cli,
                "ReadOnlySQLite",
            ) as sqlite_adapter, mock.patch.object(
                compare_relocation_cli,
                "derive_logical_root_mappings",
                return_value=(),
            ) as mappings, mock.patch.object(
                compare_relocation_cli,
                "compare_relocation_trees",
                return_value=clean_result,
            ) as compared, redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = compare_relocation_cli.main(
                    [
                        "--source",
                        str(self.source),
                        "--destination",
                        str(self.destination),
                        "--complete-inventory",
                        "--db-path",
                        supplied,
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual(stderr.getvalue(), "")
            preflight.assert_called_once()
            configured.assert_called_once()
            sqlite_adapter.assert_called_once()
            mappings.assert_called_once()
            normalized_database_path = sqlite_adapter.call_args.args[0]
            self.assertEqual(
                os.path.normcase(str(normalized_database_path)),
                os.path.normcase(expected),
            )
            downstream_request = compared.call_args.args[0]
            self.assertEqual(
                downstream_request.database_path,
                normalized_database_path,
            )

    def test_cli_valid_database_path_retains_operational_configuration_failure(
        self,
    ) -> None:
        stdout = StringIO()
        stderr = StringIO()
        with mock.patch.object(
            compare_relocation_cli,
            "validate_comparison_paths",
            return_value={"safe": True},
        ) as preflight, mock.patch.object(
            compare_relocation_cli,
            "load_config",
            side_effect=RuntimeError("synthetic configuration failure"),
        ) as configured, mock.patch.object(
            compare_relocation_cli,
            "ReadOnlySQLite",
        ) as sqlite_adapter, redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = compare_relocation_cli.main(
                [
                    "--source",
                    str(self.source),
                    "--destination",
                    str(self.destination),
                    "--complete-inventory",
                    "--db-path",
                    "fixture.sqlite",
                ]
            )

        self.assertEqual(exit_code, 6)
        self.assertEqual(stdout.getvalue(), "")
        payload = json.loads(stderr.getvalue())
        self.assertEqual(payload["status"], "operational_failure")
        self.assertEqual(payload["error_type"], "RuntimeError")
        self.assertEqual(payload["message"], "synthetic configuration failure")
        preflight.assert_called_once()
        configured.assert_called_once()
        sqlite_adapter.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI subprocess coverage")
    def test_cli_subprocess_rejects_raw_incomplete_extended_unc_before_preflight(
        self,
    ) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        invalid_config = self.workspace / "must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")
        malformed = (
            r"\\?\UNC\\server\share",
            "//?/UNC//server/share",
        )

        for index, supplied in enumerate(malformed):
            artifact_parent = self.workspace / f"raw-unc-{index}"
            output = artifact_parent / "reports"
            checkpoint = artifact_parent / "checkpoint.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(tool),
                    "--source",
                    supplied,
                    "--destination",
                    str(self.destination),
                    "--complete-inventory",
                    "--profile",
                    "production",
                    "--hash-mode",
                    "source-destination",
                    "--hash-limit",
                    "1",
                    "--checkpoint",
                    str(checkpoint),
                    "--output-dir",
                    str(output),
                    "--summary",
                ],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "LIBRARY_MANAGER_CONFIG": str(invalid_config),
                    "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
                },
            )

            with self.subTest(supplied=supplied):
                self.assertEqual(completed.returncode, 5, completed.stderr)
                self.assertEqual(completed.stderr, "")
                payload = json.loads(completed.stdout)
                self.assertEqual(payload["status"], "blocked")
                self.assertTrue(
                    any(
                        "server and share" in reason.lower()
                        for reason in payload["blocked_reasons"]
                    )
                )
                self.assertFalse(payload["files_written"])
                self.assertFalse(payload["artifacts"]["checkpoint_written"])
                self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
                self.assertFalse(artifact_parent.exists())
                self.assertFalse(output.exists())
                self.assertFalse(checkpoint.exists())

    @unittest.skipUnless(os.name == "nt", "Windows raw CLI subprocess coverage")
    def test_cli_subprocess_rejects_raw_incomplete_extended_unc_database_path(
        self,
    ) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        invalid_config = self.workspace / "database-path-config-must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")
        malformed = (
            r"\\?\UNC\\server\share",
            "//?/UNC//server/share",
        )

        for index, supplied in enumerate(malformed):
            artifact_parent = self.workspace / f"raw-database-unc-{index}"
            output = artifact_parent / "reports"
            checkpoint = artifact_parent / "checkpoint.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(tool),
                    "--source",
                    str(self.source),
                    "--destination",
                    str(self.destination),
                    "--complete-inventory",
                    "--db-path",
                    supplied,
                    "--hash-mode",
                    "source-destination",
                    "--hash-limit",
                    "1",
                    "--checkpoint",
                    str(checkpoint),
                    "--output-dir",
                    str(output),
                    "--summary",
                ],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "LIBRARY_MANAGER_CONFIG": str(invalid_config),
                    "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            )

            with self.subTest(supplied=supplied):
                self.assertEqual(completed.returncode, 5, completed.stderr)
                self.assertEqual(completed.stderr, "")
                payload = json.loads(completed.stdout)
                self.assertEqual(payload["status"], "blocked")
                self.assertTrue(
                    any(
                        "server and share" in reason.lower()
                        for reason in payload["blocked_reasons"]
                    )
                )
                self.assertFalse(payload["files_written"])
                self.assertFalse(payload["artifacts"]["checkpoint_written"])
                self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
                self.assertFalse(artifact_parent.exists())
                self.assertFalse(output.exists())
                self.assertFalse(checkpoint.exists())

    def test_cli_malformed_request_is_blocked_before_artifacts_or_config_access(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        artifact_parent = self.workspace / "malformed-request-artifacts"
        output = artifact_parent / "reports"
        checkpoint = artifact_parent / "checkpoint.json"
        invalid_config = self.workspace / "must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")

        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                r"\\?\UNC\?\C:\Windows",
                "--destination",
                str(self.destination),
                "--complete-inventory",
                "--profile",
                "production",
                "--hash-mode",
                "source-destination",
                "--hash-limit",
                "1",
                "--checkpoint",
                str(checkpoint),
                "--output-dir",
                str(output),
                "--summary",
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "LIBRARY_MANAGER_CONFIG": str(invalid_config),
                "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
            },
        )

        self.assertEqual(completed.returncode, 5, completed.stderr)
        self.assertEqual(completed.stderr, "")
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["completion_status"], "blocked")
        self.assertFalse(payload["comparison_complete"])
        self.assertFalse(payload["files_written"])
        self.assertFalse(payload["artifacts"]["checkpoint_written"])
        self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
        self.assertTrue(
            any("namespace marker" in reason.lower() for reason in payload["blocked_reasons"])
        )
        self.assertFalse(artifact_parent.exists())
        self.assertFalse(output.exists())
        self.assertFalse(checkpoint.exists())

    def test_cli_relative_artifact_and_checkpoint_traversal_are_blocked(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        cases = (
            (
                "output-directory-dot",
                [
                    "--output-dir",
                    r"relative-output\.\reports",
                ],
                self.workspace / "relative-output",
            ),
            (
                "checkpoint-parent",
                [
                    "--hash-mode",
                    "source-destination",
                    "--hash-limit",
                    "1",
                    "--checkpoint",
                    r"relative-checkpoint\sub\..\checkpoint.json",
                ],
                self.workspace / "relative-checkpoint",
            ),
        )

        for label, extra, requested_parent in cases:
            with self.subTest(label=label):
                completed = subprocess.run(
                    [
                        sys.executable,
                        str(tool),
                        "--source",
                        str(self.source),
                        "--destination",
                        str(self.destination),
                        "--complete-inventory",
                        *extra,
                        "--summary",
                    ],
                    capture_output=True,
                    text=True,
                    cwd=self.workspace,
                    env={
                        **os.environ,
                        "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
                    },
                )

                self.assertEqual(completed.returncode, 5, completed.stderr)
                self.assertEqual(completed.stderr, "")
                payload = json.loads(completed.stdout)
                self.assertEqual(payload["status"], "blocked")
                self.assertTrue(
                    any(
                        "dot or traversal" in reason.lower()
                        for reason in payload["blocked_reasons"]
                    )
                )
                self.assertFalse(payload["files_written"])
                self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
                self.assertFalse(requested_parent.exists())

    def test_cli_safe_nested_relative_output_and_checkpoint_paths(self) -> None:
        self._write_pair("a.jpg", b"a")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        output = self.workspace / "reports" / "nested"
        checkpoint = self.workspace / "checkpoints" / "nested" / "relocation.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.destination),
                "--complete-inventory",
                "--hash-mode",
                "source-destination",
                "--hash-limit",
                "1",
                "--checkpoint",
                r"checkpoints\nested/relocation.json",
                "--output-dir",
                r"reports/nested",
                "--summary",
            ],
            capture_output=True,
            text=True,
            cwd=self.workspace,
            env={
                **os.environ,
                "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
            },
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(checkpoint.is_file())
        self.assertTrue((output / "relocation_comparison.json").is_file())
        self.assertTrue((output / "relocation_comparison.md").is_file())

    def test_cli_complete_bounded_hash_sample_is_clean_but_reports_population_warning(self) -> None:
        self._write_pair("a.jpg", b"a")
        self._write_pair("b.jpg", b"b")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.destination),
                "--complete-inventory",
                "--hash-mode",
                "source-destination",
                "--hash-limit",
                "1",
                "--hash-batch-size",
                "1",
                "--summary",
            ],
            capture_output=True,
            text=True,
        )
        payload = json.loads(completed.stdout)

        self.assertEqual(completed.returncode, 0)
        self.assertFalse(payload["hash_verification"]["selection_complete"])
        self.assertTrue(
            any("FULL ELIGIBLE CONTENT COVERAGE" in warning for warning in payload["warnings"])
        )

    def test_cli_blocks_checkpoint_report_collisions_without_artifacts_or_config_access(self) -> None:
        self._write_pair("a.jpg", b"a")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        invalid_config = self.workspace / "must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")
        environment = {**os.environ, "LIBRARY_MANAGER_CONFIG": str(invalid_config)}
        cases = (
            "relocation_comparison.json",
            "relocation_comparison.md",
            str(Path("nested") / ".." / "relocation_comparison.json"),
            str(Path("nested") / ".." / "relocation_comparison.md"),
        )
        if os.name == "nt":
            cases += ("RELOCATION_COMPARISON.JSON", "RELOCATION_COMPARISON.MD")
        for index, relative_checkpoint in enumerate(cases):
            output = self.workspace / f"collision-{index}" / "reports"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(tool),
                    "--source",
                    str(self.source),
                    "--destination",
                    str(self.destination),
                    "--complete-inventory",
                    "--profile",
                    "none",
                    "--hash-mode",
                    "source-destination",
                    "--hash-limit",
                    "1",
                    "--checkpoint",
                    str(output / relative_checkpoint),
                    "--output-dir",
                    str(output),
                    "--overwrite-output",
                    "--summary",
                ],
                capture_output=True,
                text=True,
                env=environment,
            )
            with self.subTest(checkpoint=relative_checkpoint):
                self.assertEqual(completed.returncode, 5, completed.stderr)
                payload = json.loads(completed.stdout)
                self.assertEqual(payload["status"], "blocked")
                self.assertFalse(payload["files_written"])
                self.assertFalse(payload["artifacts"]["checkpoint_written"])
                self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
                self.assertFalse(output.parent.exists())

    def test_cli_blocks_checkpoint_ancestor_of_output_directory_without_config_access(self) -> None:
        self._write_pair("a.jpg", b"a")
        tool = Path(__file__).resolve().parents[1] / "tools" / "compare_relocation.py"
        invalid_config = self.workspace / "must-not-be-read.json"
        invalid_config.write_text("{not valid json", encoding="utf-8")
        output = self.workspace / "not-created" / "artifact" / "reports"
        checkpoint = output.parent
        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--source",
                str(self.source),
                "--destination",
                str(self.destination),
                "--complete-inventory",
                "--profile",
                "none",
                "--hash-mode",
                "source-destination",
                "--hash-limit",
                "1",
                "--checkpoint",
                str(checkpoint),
                "--output-dir",
                str(output),
                "--summary",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "LIBRARY_MANAGER_CONFIG": str(invalid_config)},
        )
        payload = json.loads(completed.stdout)

        self.assertEqual(completed.returncode, 5, completed.stderr)
        self.assertEqual(payload["status"], "blocked")
        self.assertFalse(payload["comparison_complete"])
        self.assertFalse(payload["files_written"])
        self.assertFalse(payload["artifacts"]["checkpoint_written"])
        self.assertEqual(payload["artifacts"]["artifact_files_written"], 0)
        self.assertFalse(checkpoint.exists())
        self.assertFalse(output.exists())

    @unittest.skipUnless(os.name == "nt", "Windows case-alias coverage")
    def test_case_alias_artifact_files_block_before_parent_creation(self) -> None:
        output = self.workspace / "not-created" / "reports"
        manifest = output / "relocation_comparison.json"
        alias = Path(str(manifest).swapcase())
        result = compare_relocation_trees(
            RelocationComparisonRequest(
                self.source,
                self.destination,
                inventory_limit=None,
                artifact_paths=(output, manifest, alias),
                artifact_file_paths=(manifest, alias),
                artifact_directory_paths=(output,),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(output.parent.exists())

    def _compare(
        self,
        *,
        inventory_limit: int | None = None,
        db: ReadOnlySQLite | None = None,
        mappings: tuple[LogicalRootMapping, ...] = (),
        hash_options: HashVerificationOptions | None = None,
    ) -> dict[str, object]:
        return compare_relocation_trees(
            RelocationComparisonRequest(
                source_root=self.source,
                destination_root=self.destination,
                inventory_limit=inventory_limit,
                logical_root_mappings=mappings,
                hash_options=hash_options or HashVerificationOptions(),
            ),
            db=db,
            repository_root=self.workspace,
        )

    def _mappings(self) -> tuple[LogicalRootMapping, ...]:
        return (LogicalRootMapping("test_root", "test_root", ""),)

    def _seed_db(self, rows: list[tuple[str, bytes]]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    root_name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    size_bytes INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER,
                    hash_algorithm TEXT,
                    content_hash TEXT,
                    status TEXT
                )
                """
            )
            for file_id, (relative, payload) in enumerate(rows, start=1):
                conn.execute(
                    "INSERT INTO files (file_id, root_name, relative_path, size_bytes) VALUES (?, ?, ?, ?)",
                    (file_id, "test_root", relative, len(payload)),
                )
                conn.execute(
                    "INSERT INTO asset_hashes (file_id, hash_algorithm, content_hash, status) VALUES (?, 'sha256', ?, 'ok')",
                    (file_id, hashlib.sha256(payload).hexdigest()),
                )
            conn.commit()

    def _write_pair(self, relative: str, payload: bytes) -> None:
        self._write(self.source / relative, payload)
        self._write(self.destination / relative, payload)

    def _write(self, path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    def _long_relative_path(self) -> Path:
        return (
            Path(*[f"segment_{index}_{'x' * 32}" for index in range(6)])
            / "long-file.jpg"
        )

    def _write_filesystem_path(self, path: Path, payload: bytes) -> None:
        os.makedirs(_filesystem_operation_path(path.parent), exist_ok=True)
        with open(_filesystem_operation_path(path), "wb") as handle:
            handle.write(payload)

    def _cleanup_long_path(self, relative: Path) -> None:
        for root in (self.source, self.destination):
            anchor = root / relative.parts[0]
            rendered = _filesystem_operation_path(anchor)
            if os.path.lexists(rendered):
                shutil.rmtree(rendered)

    def _assert_read_only_invariants(self, result: dict[str, object]) -> None:
        self.assertTrue(result["read_only"])
        self.assertFalse(result["apply_enabled"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["files_written"])
        self.assertFalse(result["source_files_written"])
        self.assertFalse(result["destination_files_written"])


if __name__ == "__main__":
    unittest.main()
