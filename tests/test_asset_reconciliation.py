from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import unicodedata
import uuid

from library_manager.asset_identity import (
    insert_asset_identity,
    install_asset_identity_schema,
)
from library_manager.asset_reconciliation import (
    AssetLocationReconciliationService,
    AssetReconciliationRequest,
    LocationSpec,
)
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.path_identity import (
    PathIdentityError,
    canonicalize_relative_path,
    path_is_equal_or_beneath,
)
from tools.preview_asset_reconciliation import main as reconciliation_cli


ASSET_ID = "12345678-1234-4234-9234-123456789abc"
OTHER_ASSET_ID = "87654321-4321-4321-a321-cba987654321"
UNKNOWN_ASSET_ID = "11111111-2222-4333-8444-555555555555"
RELATIVE_PATH = r"folder\image.jpg"


class AssetReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.current_root = self.base / "current"
        self.proposed_root = self.base / "proposed"
        self.review_root = self.base / "review"
        for root in (self.current_root, self.proposed_root, self.review_root):
            root.mkdir()
        self.db_path = self.base / "fixture.sqlite"
        self._seed_database(with_identity=True)
        self.config = self._config()
        self.config_path = self.base / "config.json"
        self.config_path.write_text(
            json.dumps(self.config.to_dict()),
            encoding="utf-8",
        )
        self.current_file = self._write(self.current_root, RELATIVE_PATH, b"same-content")
        self._sync_file_metadata(1, self.current_file)
        self._store_hash(1, b"same-content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_path_identity_handles_case_separator_and_unicode_aliases(self) -> None:
        composed = canonicalize_relative_path("Folder/Caf\u00e9.JPG")
        decomposed = canonicalize_relative_path(
            "folder\\" + unicodedata.normalize("NFD", "Caf\u00e9") + ".jpg"
        )
        self.assertEqual(composed.identity_key, decomposed.identity_key)
        self.assertEqual(
            canonicalize_relative_path(r"folder\.\image.jpg").identity_key,
            canonicalize_relative_path("FOLDER/image.JPG").identity_key,
        )
        for unsafe in (
            r"..\escape.jpg",
            r"C:\escape.jpg",
            r"\\server\share\escape.jpg",
            r"folder\name. ",
            r"folder\file.jpg:stream",
            r"CON.jpg",
        ):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(PathIdentityError):
                    canonicalize_relative_path(unsafe)
        drive_anchor = Path(self.base.anchor)
        self.assertTrue(path_is_equal_or_beneath(self.base, drive_anchor))

    def test_cached_absolute_path_never_overrides_root_reconstruction(self) -> None:
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            result["primary_classification"],
            "same_asset_recorded_location",
        )
        self.assertEqual(result["source"]["absolute_path"], str(self.current_file))
        self.assertEqual(result["destination"]["absolute_path"], str(self.current_file))
        self.assertEqual(
            result["recorded_location"]["legacy_cached_absolute_path"],
            r"G:\stale\library\folder\image.jpg",
        )
        self.assertFalse(
            result["recorded_location"][
                "cached_absolute_path_used_for_filesystem_decisions"
            ]
        )
        self.assertEqual(result["hashing"]["files_read"], 0)
        self._assert_no_write_invariants(result)

    def test_same_id_only_at_proposed_path_is_move_candidate(self) -> None:
        self.current_file.unlink()
        proposed = self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["source"]["status"], "missing")
        self.assertEqual(result["destination"]["absolute_path"], str(proposed))
        self.assertEqual(
            result["primary_classification"],
            "existing_asset_move_candidate",
        )
        self.assertEqual(result["identity"]["file_id"], 1)
        self.assertEqual(result["identity"]["asset_id"], ASSET_ID)

    def test_same_id_at_both_paths_is_copy_candidate(self) -> None:
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=ASSET_ID,
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "copy_or_duplicate_candidate",
        )
        self.assertEqual(result["status"], "review_required")

    def test_distinct_occupied_destination_without_identity_is_blocked(self) -> None:
        self._write(self.proposed_root, RELATIVE_PATH, b"unknown-occupant")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "destination_occupied_unregistered",
        )

    def test_matching_pair_hashes_classify_two_present_files_as_copy_candidate(self) -> None:
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DELETE FROM asset_hashes")
            conn.commit()
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                ),
                verify_sha256=True,
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "copy_or_duplicate_candidate",
        )
        self.assertIn("possible_exact_hash_match", result["classifications"])
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["hashing"]["files_read"], 2)

    def test_distinct_missing_destination_is_not_reported_as_completed_move(self) -> None:
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                ),
            )
        )
        self.assertEqual(result["destination"]["status"], "missing")
        self.assertEqual(
            result["primary_classification"],
            "weak_evidence_candidate",
        )
        self.assertEqual(result["status"], "review_required")

    def test_hardlink_alias_is_recognized_as_the_same_physical_file(self) -> None:
        alias_relative = r"folder\hardlink-alias.jpg"
        alias_path = self.current_root / "folder" / "hardlink-alias.jpg"
        try:
            os.link(self.current_file, alias_path)
        except OSError as exc:
            self.skipTest(f"Hard links are unavailable for this test: {exc}")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                source=LocationSpec(
                    root_id="library",
                    relative_path=alias_relative,
                    observed_asset_id=ASSET_ID,
                ),
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertNotEqual(
            result["source"]["absolute_path_key"],
            result["destination"]["absolute_path_key"],
        )
        self.assertEqual(
            result["primary_classification"],
            "same_asset_recorded_location",
        )

    def test_same_id_with_conflicting_pair_hashes_is_blocked(self) -> None:
        self._write(self.proposed_root, RELATIVE_PATH, b"different-content")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                source=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    observed_asset_id=ASSET_ID,
                ),
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                ),
                verify_sha256=True,
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "asset_id_content_conflict",
        )
        self.assertEqual(result["hashing"]["files_read"], 2)

    def test_unregistered_duplicate_embedded_id_with_conflicting_hashes_is_blocked(self) -> None:
        self._write(self.review_root, r"incoming\source-conflict.jpg", b"one")
        self._write(
            self.proposed_root,
            r"incoming\destination-conflict.jpg",
            b"two",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                source=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\source-conflict.jpg",
                    observed_asset_id=OTHER_ASSET_ID,
                ),
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\destination-conflict.jpg",
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=OTHER_ASSET_ID,
                ),
                verify_sha256=True,
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "asset_id_content_conflict",
        )

    def test_destination_registered_to_another_asset_is_blocked(self) -> None:
        target = self._write(self.review_root, RELATIVE_PATH, b"occupied")
        self._insert_file(
            2,
            root_name="review_db",
            relative_path=RELATIVE_PATH,
            cached_path=r"G:\stale\review\folder\image.jpg",
            physical_path=target,
            asset_id=OTHER_ASSET_ID,
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="review",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "destination_occupied_registered_asset",
        )
        self.assertEqual(result["destination_occupants"][0]["file_id"], 2)
        self.assertEqual(
            result["destination_occupants"][0]["asset_id"],
            OTHER_ASSET_ID,
        )

    def test_degraded_database_duplicate_asset_ids_are_blocked(self) -> None:
        duplicate_db = self.base / "duplicate-identities.sqlite"
        self._seed_database(path=duplicate_db, with_identity=False)
        with closing(sqlite3.connect(duplicate_db)) as conn:
            conn.execute(
                """
                INSERT INTO files (
                    file_id, path, root_name, relative_path, filename,
                    size_bytes, mtime_ns, missing
                ) VALUES (
                    2, 'G:\\stale\\library\\other.jpg', 'library_db',
                    'other.jpg', 'other.jpg', 1, 0, 0
                )
                """
            )
            conn.execute(
                "CREATE TABLE asset_identities (file_id INTEGER, asset_id TEXT)"
            )
            conn.executemany(
                "INSERT INTO asset_identities(file_id, asset_id) VALUES (?, ?)",
                ((1, ASSET_ID), (2, ASSET_ID)),
            )
            conn.commit()
        result = AssetLocationReconciliationService(
            ReadOnlySQLite(duplicate_db),
            config=self._config(database_path=duplicate_db),
        ).preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["primary_classification"], "duplicate_asset_id")

    def test_observed_and_database_asset_id_mismatch_is_blocked(self) -> None:
        self.current_file.unlink()
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=OTHER_ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "embedded_database_id_mismatch",
        )

    def test_requested_and_observed_asset_id_mismatch_is_blocked(self) -> None:
        candidate = self._write(
            self.review_root,
            r"incoming\unregistered.jpg",
            b"candidate",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                asset_id=ASSET_ID,
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\unregistered.jpg",
                    observed_asset_id=OTHER_ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["destination"]["absolute_path"], str(candidate))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "embedded_database_id_mismatch",
        )

    def test_unknown_requested_id_conflicting_with_observed_id_is_blocked(self) -> None:
        self._write(
            self.review_root,
            r"incoming\unknown-request.jpg",
            b"candidate",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                asset_id=UNKNOWN_ASSET_ID,
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\unknown-request.jpg",
                    observed_asset_id=OTHER_ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "embedded_database_id_mismatch",
        )

    def test_same_unregistered_embedded_id_at_two_paths_is_copy_candidate(self) -> None:
        source = self._write(
            self.review_root,
            r"incoming\source.jpg",
            b"candidate",
        )
        destination = self._write(
            self.proposed_root,
            r"incoming\destination.jpg",
            b"candidate",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                source=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\source.jpg",
                    observed_asset_id=OTHER_ASSET_ID,
                ),
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\destination.jpg",
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=OTHER_ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["source"]["absolute_path"], str(source))
        self.assertEqual(result["destination"]["absolute_path"], str(destination))
        self.assertEqual(
            result["primary_classification"],
            "copy_or_duplicate_candidate",
        )
        self.assertEqual(result["status"], "review_required")

    def test_missing_legacy_identity_is_reported_without_schema_creation(self) -> None:
        legacy_db = self.base / "legacy.sqlite"
        self._seed_database(path=legacy_db, with_identity=False)
        before = legacy_db.read_bytes()
        result = AssetLocationReconciliationService(
            ReadOnlySQLite(legacy_db),
            config=self._config(database_path=legacy_db),
        ).preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "missing_asset_id",
        )
        self.assertTrue(result["identity"]["migration_required"])
        self.assertFalse(result["identity"]["schema_ready"])
        self.assertEqual(before, legacy_db.read_bytes())
        with closing(sqlite3.connect(legacy_db)) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='asset_identities'"
            ).fetchone()
        self.assertIsNone(exists)

    def test_legacy_missing_id_with_matching_source_identifier_remains_reviewable(self) -> None:
        legacy_db = self.base / "legacy-identifiers.sqlite"
        self._seed_database(path=legacy_db, with_identity=False)
        self.current_file.unlink()
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        result = AssetLocationReconciliationService(
            ReadOnlySQLite(legacy_db),
            config=self._config(database_path=legacy_db),
        ).preview(
            AssetReconciliationRequest(
                file_id=1,
                source=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    source_identifiers=(("source_post", "abc-123"),),
                ),
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    source_identifiers=(("source_post", "abc-123"),),
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "missing_asset_id",
        )
        self.assertIn("weak_evidence_candidate", result["classifications"])
        self.assertNotIn(
            "destination_occupied_unregistered",
            result["classifications"],
        )
        self.assertEqual(result["status"], "review_required")

    def test_malformed_stored_hash_rows_are_ignored_without_crashing(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO asset_hashes (
                    file_id, hash_algorithm, content_hash, status
                ) VALUES (1, ?, ?, 'ok')
                """,
                (
                    ("sha256", "malformed"),
                    ("md5", "also-not-a-sha256"),
                ),
            )
            conn.commit()
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                ),
            )
        )
        self.assertEqual(result["status"], "ok")
        invalid_evidence = [
            item
            for item in result["evidence"]
            if item.get("kind") == "invalid_stored_sha256"
        ]
        self.assertEqual(len(invalid_evidence), 1)
        self.assertEqual(len(invalid_evidence[0]["rows"]), 1)

    def test_hash_only_match_is_reviewable_and_never_merged(self) -> None:
        unregistered = self._write(
            self.review_root,
            r"incoming\duplicate.jpg",
            b"same-content",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\duplicate.jpg",
                    observed_sha256=hashlib.sha256(b"same-content").hexdigest(),
                ),
            )
        )
        self.assertEqual(result["destination"]["absolute_path"], str(unregistered))
        self.assertEqual(
            result["primary_classification"],
            "possible_exact_hash_match",
        )
        self.assertEqual(result["possible_matches"][0]["file_id"], 1)
        self.assertEqual(result["possible_matches"][0]["asset_id"], ASSET_ID)
        self.assertIsNone(result["identity"]["file_id"])
        self.assertFalse(result["identity_allocated"])

    def test_exact_hash_match_results_are_counted_but_bounded(self) -> None:
        common_hash = hashlib.sha256(b"same-content").hexdigest()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            for file_id in range(100, 205):
                relative_path = f"bulk\\match-{file_id}.jpg"
                conn.execute(
                    """
                    INSERT INTO files (
                        file_id, path, root_name, relative_path, filename,
                        size_bytes, mtime_ns, missing
                    ) VALUES (?, ?, 'review_db', ?, ?, 12, 0, 0)
                    """,
                    (
                        file_id,
                        f"G:\\stale\\review\\{relative_path}",
                        relative_path,
                        f"match-{file_id}.jpg",
                    ),
                )
                insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=lambda: str(uuid.uuid4()),
                    assignment_source="bounded_hash_test",
                )
                conn.execute(
                    """
                    INSERT INTO asset_hashes (
                        file_id, hash_algorithm, content_hash, status
                    ) VALUES (?, 'sha256', ?, 'ok')
                    """,
                    (file_id, common_hash),
                )
            conn.commit()
        self._write(
            self.review_root,
            r"incoming\many-matches.jpg",
            b"candidate",
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\many-matches.jpg",
                    observed_sha256=common_hash,
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "ambiguous_exact_hash_matches",
        )
        self.assertEqual(result["possible_match_count"], 106)
        self.assertEqual(len(result["possible_matches"]), 100)
        self.assertTrue(result["possible_matches_truncated"])

    def test_unregistered_file_without_identity_or_hash_stays_unregistered(self) -> None:
        self._write(self.review_root, r"incoming\new.jpg", b"new")
        result = self._service().preview(
            AssetReconciliationRequest(
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\new.jpg",
                ),
            )
        )
        self.assertEqual(result["primary_classification"], "unregistered_file")
        self.assertEqual(result["status"], "review_required")

    def test_case_alias_destination_finds_registered_occupant(self) -> None:
        target = self._write(self.review_root, r"Alias\Target.JPG", b"occupied")
        self._insert_file(
            2,
            root_name="review_db",
            relative_path=r"Alias\Target.JPG",
            cached_path=r"G:\stale\review\Alias\Target.JPG",
            physical_path=target,
            asset_id=OTHER_ASSET_ID,
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="review",
                    relative_path="alias/target.jpg",
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "destination_occupied_registered_asset",
        )

    def test_unicode_normalized_database_alias_finds_registered_occupant(self) -> None:
        stored_relative = unicodedata.normalize("NFD", r"Alias\Café.JPG")
        target = self._write(self.review_root, stored_relative, b"occupied")
        self._insert_file(
            2,
            root_name="review_db",
            relative_path=stored_relative,
            cached_path=r"G:\stale\review\Alias\Café.JPG",
            physical_path=target,
            asset_id=OTHER_ASSET_ID,
        )
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="review",
                    relative_path="alias/café.jpg",
                ),
            )
        )
        self.assertEqual(
            result["primary_classification"],
            "destination_occupied_registered_asset",
        )

    def test_special_destination_fails_closed(self) -> None:
        special = self.review_root.joinpath("occupied")
        special.mkdir()
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="review",
                    relative_path="occupied",
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "filesystem_evidence_unavailable",
        )

    def test_reparse_source_fails_closed_when_symlinks_are_available(self) -> None:
        link_target = self.base / "link-target.jpg"
        link_target.write_bytes(b"same-content")
        self.current_file.unlink()
        try:
            self.current_file.symlink_to(link_target)
        except OSError as exc:
            self.skipTest(f"Symbolic links are unavailable for this test: {exc}")
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=ASSET_ID,
                ),
            )
        )
        self.assertEqual(result["source"]["status"], "reparse")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["primary_classification"],
            "filesystem_evidence_unavailable",
        )

    def test_workflow_transition_uses_configured_policy(self) -> None:
        config = self._workflow_config()
        review_file = self._write(
            self.review_root,
            r"incoming\review.jpg",
            b"review",
        )
        result = AssetLocationReconciliationService(
            ReadOnlySQLite(self.db_path),
            config=config,
        ).preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"incoming\review.jpg",
                ),
            )
        )
        self.assertEqual(result["destination"]["absolute_path"], str(review_file))
        transition = result["workflow_transition"]
        self.assertEqual(
            transition["classification"],
            "managed_to_managed_transition",
        )
        self.assertTrue(transition["allowed_by_source_stage"])
        self.assertEqual(transition["policy_decision"]["status"], "allowed")
        self.assertFalse(transition["automatic_registration_allowed"])
        self.assertTrue(transition["registration_candidate"])

        excluded = self._write(
            self.review_root,
            r"excluded\ignored.jpg",
            b"ignored",
        )
        result = AssetLocationReconciliationService(
            ReadOnlySQLite(self.db_path),
            config=config,
        ).preview(
            AssetReconciliationRequest(
                destination=LocationSpec(
                    root_id="review",
                    relative_path=r"excluded\ignored.jpg",
                ),
            )
        )
        self.assertEqual(result["destination"]["absolute_path"], str(excluded))
        transition = result["workflow_transition"]
        self.assertEqual(transition["classification"], "excluded_material")
        self.assertFalse(transition["automatic_registration_allowed"])
        self.assertFalse(transition["registration_candidate"])

    def test_traversal_blocks_before_database_or_filesystem_writes(self) -> None:
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=r"..\escape.jpg",
                ),
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["hashing"]["files_read"], 0)
        self._assert_no_write_invariants(result)

    def test_preview_leaves_database_and_both_trees_byte_for_byte_unchanged(self) -> None:
        self._write(self.proposed_root, RELATIVE_PATH, b"same-content")
        database_before = self.db_path.read_bytes()
        trees_before = self._tree_manifest()
        result = self._service().preview(
            AssetReconciliationRequest(
                file_id=1,
                destination=LocationSpec(
                    root_id="library",
                    relative_path=RELATIVE_PATH,
                    physical_root_override=str(self.proposed_root),
                    observed_asset_id=ASSET_ID,
                ),
                verify_sha256=True,
            )
        )
        self.assertEqual(database_before, self.db_path.read_bytes())
        self.assertEqual(trees_before, self._tree_manifest())
        self._assert_no_write_invariants(result)
        self.assertLessEqual(result["hashing"]["files_read"], 2)

    def test_cli_prints_json_only_and_has_no_apply_or_output_surface(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            exit_code = reconciliation_cli(
                [
                    "--db-path",
                    str(self.db_path),
                    "--config",
                    str(self.config_path),
                    "--file-id",
                    "1",
                    "--destination-root-id",
                    "library",
                    "--destination-relative-path",
                    RELATIVE_PATH,
                    "--summary",
                ]
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["read_only"])
        self.assertFalse(payload["database_written"])
        self.assertFalse(payload["filesystem_written"])
        self.assertFalse(payload["apply_enabled"])
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                reconciliation_cli(
                    [
                        "--db-path",
                        str(self.db_path),
                        "--config",
                        str(self.config_path),
                        "--destination-root-id",
                        "library",
                        "--destination-relative-path",
                        RELATIVE_PATH,
                        "--apply",
                    ]
                )

    def _service(self) -> AssetLocationReconciliationService:
        return AssetLocationReconciliationService(
            ReadOnlySQLite(self.db_path),
            config=self.config,
        )

    def _config(self, database_path: Path | None = None) -> AppConfig:
        db_path = database_path or self.db_path
        return AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(db_path),
                    "fixture_path": str(db_path),
                },
                "library_roots": [
                    {
                        "root_id": "library",
                        "name": "Library",
                        "database_root_name": "library_db",
                        "path": str(self.current_root),
                        "enabled": True,
                    },
                    {
                        "root_id": "review",
                        "name": "Review",
                        "database_root_name": "review_db",
                        "path": str(self.review_root),
                        "enabled": True,
                    },
                ],
            }
        )

    def _workflow_config(self) -> AppConfig:
        payload = self.config.to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "archive",
                "label": "Archive",
                "ownership": [{"root_id": "library"}],
                "management_policy": "managed",
                "registration_policy": "discovery",
                "human_review_required": False,
                "allowed_destination_stages": ["review"],
            },
            {
                "stage_key": "review",
                "label": "Review",
                "ownership": [
                    {
                        "root_id": "review",
                        "path_prefix": "incoming",
                        "precedence": 10,
                    }
                ],
                "management_policy": "managed",
                "registration_policy": "explicit_promotion",
                "human_review_required": True,
                "allowed_destination_stages": ["archive"],
            },
            {
                "stage_key": "excluded",
                "label": "Excluded",
                "ownership": [
                    {
                        "root_id": "review",
                        "path_prefix": "excluded",
                        "precedence": 10,
                    }
                ],
                "management_policy": "excluded",
                "registration_policy": "never",
                "human_review_required": True,
                "allowed_destination_stages": [],
            },
        ]
        return AppConfig.from_dict(payload)

    def _seed_database(
        self,
        *,
        path: Path | None = None,
        with_identity: bool,
    ) -> None:
        database = path or self.db_path
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT,
                    role TEXT,
                    enabled INTEGER
                );
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL,
                    root_name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX idx_files_path_identity
                ON files(path COLLATE BINARY);
                CREATE TABLE asset_hashes (
                    hash_id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT,
                    FOREIGN KEY(file_id) REFERENCES files(file_id)
                );
                """
            )
            conn.executemany(
                "INSERT INTO roots (root_name, path, role, enabled) VALUES (?, ?, ?, 1)",
                [
                    ("library_db", r"G:\stale\library", "library"),
                    ("review_db", r"G:\stale\review", "library"),
                ],
            )
            conn.execute(
                """
                INSERT INTO files (
                    file_id, path, root_name, relative_path, filename,
                    size_bytes, mtime_ns, missing
                ) VALUES (1, ?, 'library_db', ?, 'image.jpg', 0, 0, 0)
                """,
                (r"G:\stale\library\folder\image.jpg", RELATIVE_PATH),
            )
            if with_identity:
                conn.commit()
                install_asset_identity_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                insert_asset_identity(
                    conn,
                    1,
                    asset_id_factory=lambda: ASSET_ID,
                    assignment_source="test_fixture",
                )
            conn.commit()

    def _insert_file(
        self,
        file_id: int,
        *,
        root_name: str,
        relative_path: str,
        cached_path: str,
        physical_path: Path,
        asset_id: str,
    ) -> None:
        details = physical_path.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                INSERT INTO files (
                    file_id, path, root_name, relative_path, filename,
                    size_bytes, mtime_ns, missing
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    file_id,
                    cached_path,
                    root_name,
                    relative_path,
                    Path(relative_path).name,
                    details.st_size,
                    details.st_mtime_ns,
                ),
            )
            insert_asset_identity(
                conn,
                file_id,
                asset_id_factory=lambda: asset_id,
                assignment_source="test_fixture",
            )
            conn.commit()

    def _write(self, root: Path, relative_path: str, content: bytes) -> Path:
        path = root.joinpath(*Path(relative_path.replace("\\", "/")).parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _sync_file_metadata(self, file_id: int, path: Path) -> None:
        details = path.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE files SET size_bytes=?, mtime_ns=? WHERE file_id=?",
                (details.st_size, details.st_mtime_ns, file_id),
            )
            conn.commit()

    def _store_hash(self, file_id: int, content: bytes) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO asset_hashes (
                    file_id, hash_algorithm, content_hash, status
                ) VALUES (?, 'sha256', ?, 'ok')
                """,
                (file_id, hashlib.sha256(content).hexdigest()),
            )
            conn.commit()

    def _tree_manifest(self) -> list[tuple[str, str, int, int]]:
        rows: list[tuple[str, str, int, int]] = []
        for root in (self.current_root, self.proposed_root, self.review_root):
            for path in sorted(root.rglob("*")):
                details = path.lstat()
                rows.append(
                    (
                        str(path.relative_to(self.base)),
                        "directory" if path.is_dir() else "file",
                        int(details.st_size),
                        int(details.st_mtime_ns),
                    )
                )
        return rows

    def _assert_no_write_invariants(self, result: dict[str, object]) -> None:
        self.assertTrue(result["read_only"])
        for field in (
            "database_written",
            "filesystem_written",
            "source_files_written",
            "destination_files_written",
            "configuration_written",
            "schema_migrated",
            "identity_allocated",
            "apply_enabled",
        ):
            self.assertFalse(result[field], field)


if __name__ == "__main__":
    unittest.main()
