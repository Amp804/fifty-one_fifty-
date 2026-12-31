"""Disposable checkpoint-v2 registration and restart coverage."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import unicodedata
import unittest
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from library_manager.asset_identity import is_valid_asset_id
from library_manager.db.controlled_writer import ControlledSQLiteWriter
from library_manager.file_location import CurrentFileLocationResolver, open_verified_root_relative
from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
from library_manager import guarded_operation_checkpoint_v2 as checkpoint
from library_manager.ingestion_registration import IngestionRegistrationRequest, REGISTRATION_CONFIRMATION_TOKEN
import test_ingestion_registration as fixtures


class RegistrationCheckpointV2Tests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.IngestionRegistrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.path = self.fixture.db_path
        self.root = self.fixture.root
        self.request = IngestionRegistrationRequest(
            profile="fixture", root_id="ingest_root", relative_path="new_scope", compute_hashes=True,
            operation_id="fixture-v2-registration", requested_by="fixture", reason="verify v2 compatibility",
            sample_limit=30,
        )
        (self.root / "new_scope").mkdir()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            checkpoint.install_guarded_operation_checkpoint_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            install_file_location_namespace_generation_in_transaction(
                conn, installed_at="2026-12-28T00:00:00.000Z", checkpoint_version=2
            )
            conn.commit()

    def jpeg(self, name, color="red"):
        path = self.root / "new_scope" / name
        Image.new("RGB",(8,8),color).save(path, format="JPEG")
        return path

    def preview(self):
        return self.fixture._service().register(self.request)

    def apply(self, preview):
        ack = REGISTRATION_CONFIRMATION_TOKEN
        return self.fixture._service().register(replace(self.request,apply=True,
            confirmation_token=ack, preview_digest=preview["registration_preview_digest"]))

    def catalog_state(self):
        with closing(sqlite3.connect(self.path)) as c:
            return tuple(c.execute(sql).fetchall() for sql in (
                "SELECT file_id,path FROM files ORDER BY file_id",
                "SELECT file_id,asset_id FROM asset_identities ORDER BY file_id",
                "SELECT generation FROM file_location_namespace_state",
                "SELECT * FROM guarded_operations",
                "SELECT * FROM guarded_operation_checkpoints",
            ))

    def test_history_link_and_generation_roll_back_together(self):
        from library_manager.source_history import install_fixture_schema

        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            conn.commit()
        self.jpeg("evidence.jpg")
        before = self.catalog_state()
        review = self.preview()
        with patch("library_manager.source_history.bind_registered_item", side_effect=ValueError("stop")):
            blocked = self.apply(review)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.catalog_state(), before)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_inventories").fetchone()[0], 0)
        applied = self.apply(self.preview())
        self.assertEqual(applied["source_history"]["committed_links"], 1)
        self.assertEqual(self.catalog_state()[2][0][0], before[2][0][0]+1)
        self.assertTrue(self.apply(self.preview())["applied_noop"])

    def test_atomic_apply_restart_reuses_existing_ids(self):
        self.jpeg("first.jpg")
        preview = self.preview()
        self.assertTrue(preview["asset_identity_schema_ready"], preview.get("blocked_reasons"))
        before = self.catalog_state()
        applied = self.apply(preview)
        self.assertEqual(applied["inserted_count"], 1, applied.get("blocked_reasons"))
        pair = applied["inserted_id_pairs"][0]
        self.assertTrue(is_valid_asset_id(pair["asset_id"]))
        later = self.catalog_state()
        self.assertEqual(later[2][0][0], before[2][0][0]+1)
        self.assertEqual(later[3:], before[3:])
        restarted = self.apply(self.preview())
        self.assertTrue(restarted["applied_noop"], restarted.get("blocked_reasons"))
        self.assertEqual(self.catalog_state(), later)
        self.assertIn((pair["file_id"],pair["asset_id"]),later[1])

    def test_scope_duplicates_and_mismatched_extension_are_never_inserted(self):
        a=self.jpeg("copy1.jpg")
        (a.parent/"copy2.jpg").write_bytes(a.read_bytes())
        self.jpeg("looks_like_png.png","blue")
        self.jpeg("accepted.jpg","green")
        (a.parent/"video.mp4").write_bytes(b"not an image")
        preview=self.preview()
        review=preview["preview"]["registration_content_review"]
        self.assertEqual((review["same_scope_duplicate_group_count"],review["same_scope_new_duplicate_hold_count"],
                          review["known_signature_mismatch_count"]),(1,2,1))
        self.assertEqual([r["filename"] for r in preview["proposed_rows"]],["accepted.jpg"])
        self.assertEqual(self.apply(preview)["inserted_count"],1)
        self.assertTrue(all((a.parent/n).is_file() for n in ("copy1.jpg","copy2.jpg","looks_like_png.png","video.mp4")))

    def test_hashed_decomposed_name_round_trips_through_v2_registration_and_reads(self):
        literal = unicodedata.normalize("NFD", "Café.jpg")
        photo = self.jpeg(literal)
        composed = photo.with_name("Café.jpg")
        if composed.exists():
            self.skipTest("This filesystem aliases Unicode normalization forms.")
        expected_relative = f"new_scope\\{literal}"
        unverified = self.fixture._service().register(replace(self.request, compute_hashes=False))
        self.assertEqual(unverified["preview"]["registration_path_identity"]["conflict_count"], 1)

        preview = self.preview()
        self.assertEqual(preview["preview"]["registration_path_identity"]["conflict_count"], 0)
        self.assertEqual(preview["proposed_rows"][0]["relative_path"], expected_relative)
        applied = self.apply(preview)
        self.assertEqual(applied["inserted_count"], 1, applied.get("blocked_reasons"))
        file_id = applied["inserted_id_pairs"][0]["file_id"]

        service = self.fixture._service()
        resolver = CurrentFileLocationResolver(service.db, service.config)
        location = resolver.resolve_file_id(file_id)
        self.assertEqual(location.stored_relative_path, expected_relative)
        self.assertEqual(location.canonical_relative_path, "new_scope\\Café.jpg")
        self.assertEqual(location.path, photo)
        with resolver.open_resolved(location) as verified:
            self.assertEqual(verified.handle.read(), photo.read_bytes())
        with open_verified_root_relative(
            self.root, expected_relative, file_id=file_id, database_root_name="ingest_root"
        ) as verified:
            self.assertEqual(verified.handle.read(), photo.read_bytes())

        self.assertTrue(self.apply(self.preview())["applied_noop"])
        self.assertFalse(composed.exists())

    def test_distinct_unicode_spellings_collide_even_for_a_format_hold(self):
        composed = self.jpeg("Café.png")
        decomposed = composed.with_name(unicodedata.normalize("NFD", composed.name))
        if decomposed.exists():
            self.skipTest("This filesystem aliases Unicode normalization forms.")
        Image.new("RGB", (8, 8), "blue").save(decomposed, format="PNG")
        preview = self.preview()
        self.assertEqual(preview["preview"]["registration_path_identity"]["conflict_count"], 2)
        before = self.catalog_state()
        self.assertFalse(self.apply(preview)["database_written"])
        self.assertEqual(self.catalog_state(), before)

    def test_stale_preview_blocks_when_only_unicode_spelling_changes(self):
        photo = self.jpeg(unicodedata.normalize("NFD", "Café.jpg"))
        composed = photo.with_name("Café.jpg")
        if composed.exists():
            self.skipTest("This filesystem aliases Unicode normalization forms.")
        preview = self.preview()
        photo.rename(composed)
        before = self.catalog_state()
        result = self.apply(preview)
        self.assertFalse(result["database_written"])
        self.assertEqual(self.catalog_state(), before)

    def test_changed_bytes_and_filename_collision_block_stale_preview(self):
        p=self.jpeg("photo.jpg")
        preview=self.preview()
        self.jpeg("photo.jpg","blue")
        self.assertFalse(self.apply(preview)["database_written"])
        # A case-folded DB collision is distinct from filesystem case behavior.
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE files SET relative_path=? WHERE file_id=(SELECT min(file_id) FROM files WHERE root_name=?)",
                         (r"new_scope\PHOTO.JPG","ingest_root"))
            conn.commit()
        before=self.catalog_state()
        collision=self.preview()
        self.assertGreater(collision["preview"]["registration_path_identity"]["conflict_count"],0)
        result=self.apply(collision)
        self.assertFalse(result["database_written"])
        self.assertEqual(self.catalog_state(),before)
        self.assertTrue(p.exists())

    def test_interruption_rolls_back_both_ids_and_generation_then_restarts(self):
        self.jpeg("one.jpg"); self.jpeg("two.jpg","blue")
        preview=self.preview()
        before=self.catalog_state()
        def make_writer(*args,**kwargs):
            writer=ControlledSQLiteWriter(*args,**kwargs)
            def interrupted():
                raise RuntimeError("fixture interruption after one UUID")
            uuid_fn=iter([str(uuid4()),None])
            writer.asset_id_factory=lambda: next(uuid_fn) or interrupted()
            return writer
        with patch("library_manager.ingestion_registration.ControlledSQLiteWriter",side_effect=make_writer):
            with self.assertRaisesRegex(RuntimeError,"fixture interruption"):
                self.apply(preview)
        self.assertEqual(self.catalog_state(),before)
        result=self.apply(self.preview())
        self.assertEqual(result["inserted_count"],2,result.get("blocked_reasons"))
        self.assertEqual(self.catalog_state()[2][0][0],before[2][0][0]+2)

    def test_active_guarded_recovery_is_preserved(self):
        self.jpeg("candidate.jpg")
        with closing(sqlite3.connect(self.path)) as c:
            checkpoint.initialize_guarded_operation(c,operation_id=str(uuid4()),operation_kind="managed_file_move.v1",
                protected_scope="fixture-move",descriptor_sha256="1"*64,expected_batch_count=1,provenance="fixture")
        snapshot=self.catalog_state()
        answer=self.apply(self.preview())
        self.assertFalse(answer["database_written"])
        self.assertIn("must finish recovery"," ".join(answer["blocked_reasons"]))
        self.assertEqual(self.catalog_state(),snapshot)

    def test_corrupt_v2_schema_does_not_fall_back_to_v1(self):
        self.jpeg("candidate.jpg")
        with closing(sqlite3.connect(self.path)) as c:
            c.execute("DROP INDEX ux_guarded_operations_active_scope")
            c.commit()
        preview=self.preview()
        self.assertFalse(preview["asset_identity_schema_ready"])
        self.assertFalse(self.apply(preview)["database_written"])
