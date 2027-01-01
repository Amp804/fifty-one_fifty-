"""Synthetic fixture-only Studio move tests; simulated cross-volume branch on one drive."""
from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import tempfile
import uuid
from pathlib import Path
from unittest import TestCase, mock, skipUnless

from tests import test_managed_file_move as fixture
from library_manager import studio_managed_move as transfer
from library_manager.file_location import filesystem_io_path
from library_manager.managed_file_move import MOVE_ACKNOWLEDGEMENT
from library_manager.studio_managed_move import StudioManagedMoveExecutor, detect_move_sidecars, validate_fixture_marker_roots


class StudioManagedMoveTests(TestCase):
    def setUp(self):
        fixture.ManagedFileMoveTests.setUp(self)
        (self.base / "studio_fixture_operations.json").write_text(json.dumps({
            "schema": "studio.fixture-file-operations.v1",
            "config": self.config.name,
            "database": self.db.name,
            "roots": {"source": self.source_root.name, "decided_good": self.destination_root.name},
        }), encoding="utf-8")
        self.destination = self.destination_root / "people" / "example" / "image.jpg"

    def tearDown(self):
        fixture.ManagedFileMoveTests.tearDown(self)

    _create_database = fixture.ManagedFileMoveTests._create_database
    _write_manifest = fixture.ManagedFileMoveTests._write_manifest
    _request = fixture.ManagedFileMoveTests._request
    _add_registered_file = fixture.ManagedFileMoveTests._add_registered_file

    def executor(self, *, cross=False, **kwargs):
        return StudioManagedMoveExecutor(
            self.base, volume_check=(lambda *_: False) if cross else None, **kwargs
        )

    def apply_request(self, executor):
        preview = executor.preview(self._request())
        self.assertEqual(preview["status"], "preview", preview)
        return preview, self._request(
            apply=True, preview_digest=preview["preview_digest"],
            acknowledgement=MOVE_ACKNOWLEDGEMENT,
        )

    def resume(self, executor, preview, blocked):
        return executor.resume(self._request(
            apply=True, resume=True, operation_id=blocked["operation_id"],
            preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT,
        ))

    def assert_preserved(self):
        self.assertFalse(self.source.exists())
        self.assertEqual(filesystem_io_path(self.destination).read_bytes(), b"fixture-image-content")
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute("SELECT path,root_name,relative_path FROM files WHERE file_id=1").fetchone()
            self.assertEqual(row, (str(self.destination), "decided_db", r"people\example\image.jpg"))
            self.assertEqual(
                conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=1").fetchone()[0],
                self.asset_id,
            )
            self.assertEqual(
                conn.execute("SELECT payload FROM fixture_model_outputs WHERE file_id=1").fetchone()[0],
                "preserved-model-row",
            )

    def test_same_volume_preview_and_apply(self):
        executor = self.executor()
        original_mtime = self.source.stat().st_mtime_ns
        preview, request = self.apply_request(executor)
        self.assertFalse((self.base / "studio_move_receipts").exists())
        self.assertEqual(preview["descriptor"]["moves"][0]["transfer"]["mode"], "same_volume")
        result = executor.apply(request)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.destination.stat().st_mtime_ns, original_mtime)
        self.assert_preserved()

    def test_sidecar_detection_and_late_conflict(self):
        executor = self.executor()
        sidecar = self.source.with_suffix(".xmp")
        sidecar.write_text("associated", encoding="utf-8")
        self.assertEqual(detect_move_sidecars(self.source), (sidecar,))
        blocked = executor.preview(self._request())
        self.assertEqual(blocked["failure_classification"], "sidecar_detected", blocked)
        sidecar.unlink()
        _, request = self.apply_request(executor)
        self.destination.write_bytes(b"do not replace")
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.destination.read_bytes(), b"do not replace")
        self.assertTrue(self.source.exists())

    def test_fixture_gate(self):
        executor = self.executor()
        blocked = executor.preview(self._request(profile="production"))
        self.assertEqual(blocked["failure_classification"], "studio_fixture_profile_required")
        (self.base / "studio_fixture_operations.json").unlink()
        self.assertEqual(executor.preview(self._request())["status"], "blocked")
        self.assertTrue(self.source.exists())

    def test_cancel_before_preparation_can_resume(self):
        executor = self.executor(cancelled=lambda: True)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["failure_classification"], "operation_cancelled", blocked)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())
        self.assertEqual(blocked["head_checkpoint_type"], "initialized")
        result = self.resume(self.executor(), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_complete(self):
        executor = self.executor(cross=True)
        original_mtime = self.source.stat().st_mtime_ns
        preview, request = self.apply_request(executor)
        self.assertEqual(preview["descriptor"]["moves"][0]["transfer"]["mode"], "cross_volume")
        result = executor.apply(request)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.destination.stat().st_mtime_ns, original_mtime)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_resume_owned_stage(self):
        def interrupt(stage, *_):
            if stage == "transfer_owned":
                raise OSError("interrupted after durable receipt")
        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())
        stage = next(self.destination.parent.glob(".studio-move-*.part"))
        stage.write_bytes(b"simulated incomplete stage bytes")
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(stage.exists())
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_resume_published_destination(self):
        def interrupt(stage, *_):
            if stage == "transfer_published":
                raise OSError("interrupted before source removal")
        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertTrue(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_unowned_destination_is_never_removed(self):
        def interrupt(stage, *_):
            if stage == "transfer_owned":
                raise OSError("interrupted")
        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.destination.write_bytes(b"unowned")
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.destination.read_bytes(), b"unowned")
        self.assertTrue(self.source.exists())


    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_cancel_between_batches_resumes(self):
        second = self._add_registered_file(
            2, self.source_root, "source_db", r"incoming\second.jpg", b"second"
        )
        self.manifest.write_text(json.dumps({"moves": [
            {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.jpg"},
            {"file_id": 2, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\second.jpg"},
        ]}), encoding="utf-8")
        stopped = False
        def progress(event):
            nonlocal stopped
            if event["phase"] == "committed" and event["batch_number"] == 1:
                stopped = True
        executor = self.executor(cross=True, progress=progress, cancelled=lambda: stopped)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["failure_classification"], "operation_cancelled", blocked)
        self.assertEqual(blocked["files_moved"], 1)
        self.assertTrue(second.exists())
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(result["files_moved"], 2)
        self.assertFalse(second.exists())
        self.assertEqual(self.destination.with_name("second.jpg").read_bytes(), b"second")
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_resume_after_source_removed(self):
        def interrupt(stage, *_):
            if stage == "source_removed":
                raise OSError("interrupted before SQL checkpoint")
        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertFalse(self.source.exists())
        self.assertEqual(filesystem_io_path(self.destination).read_bytes(), b"fixture-image-content")
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_space_preflight(self):
        with mock.patch("library_manager.studio_managed_move.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            blocked = self.executor(cross=True).preview(self._request())
        self.assertEqual(blocked["failure_classification"], "destination_insufficient_space", blocked)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_aggregate_space_preflight(self):
        second = self._add_registered_file(
            2, self.source_root, "source_db", r"incoming\second.jpg", b"second"
        )
        self.manifest.write_text(json.dumps({"moves": [
            {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.jpg"},
            {"file_id": 2, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\second.jpg"},
        ]}), encoding="utf-8")
        with mock.patch("library_manager.studio_managed_move.shutil.disk_usage") as usage:
            usage.return_value.free = max(self.source.stat().st_size, second.stat().st_size)
            result = self.executor(cross=True).preview(self._request())
        self.assertEqual(result["failure_classification"], "destination_insufficient_space", result)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertFalse(self.destination.exists())

    def test_unicode_long_extensionless_destination(self):
        self.destination = self.destination.with_name("例é-" + "b" * 175)
        self._write_manifest(relative=rf"people\example\{self.destination.name}")
        executor = self.executor()
        _, request = self.apply_request(executor)
        result = executor.apply(request)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(filesystem_io_path(self.destination).read_bytes(), b"fixture-image-content")
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute("SELECT filename,stem,extension FROM files WHERE file_id=1").fetchone()
        self.assertEqual(row, (self.destination.name, self.destination.name, ""))
        filesystem_io_path(self.destination).unlink()


    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_late_collision_keeps_both_files(self):
        def collide(stage, _source, destination):
            if stage == "transfer_copied":
                destination.write_bytes(b"late collision")
        executor = self.executor(cross=True, transfer_hook=collide)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        stage, = self.destination.parent.glob(".studio-move-*.part")
        receipt, = executor.receipt_root.glob("*.json")
        original = receipt.read_bytes()
        identity = json.loads(original)["object"]
        self.assertEqual(transfer._object_identity(stage.stat()), identity)
        again = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(again["failure_classification"], "transfer_stage_and_destination_both_exist", again)
        self.assertEqual(self.source.read_bytes(), b"fixture-image-content")
        self.assertEqual(self.destination.read_bytes(), b"late collision")
        self.assertEqual(stage.read_bytes(), self.source.read_bytes())
        # Remove the known synthetic competitor and recover the owned stage.
        self.destination.unlink()
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(stage.exists())
        self.assertEqual(transfer._object_identity(self.destination.stat()), identity)
        self.assertEqual(receipt.read_bytes(), original)
        repeated = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(repeated["status"], "already_complete", repeated)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_cross_volume_creation_time_drift_on_publish_survives_restart(self):
        rename = transfer.base._set_file_rename_relative
        mtime = self.source.stat().st_mtime_ns

        def tunnel(handle, parent, name):
            rename(handle, parent, name)
            # Force the NTFS behavior even if the host's tunnel cache is disabled.
            transfer._set_file_time(handle, mtime - 60_000_000_000, creation=True)

        def interrupt(phase, *_):
            if phase == "transfer_published":
                raise OSError("stop before source removal")

        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        with mock.patch.object(transfer.base, "_set_file_rename_relative", side_effect=tunnel):
            blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.destination.stat().st_mtime_ns, mtime)
        receipt, = executor.receipt_root.glob("*.json")
        self.assertEqual(transfer._object_identity(self.destination.stat()), json.loads(receipt.read_bytes())["object"])
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_cross_volume_creation_time_drift_without_continuous_lease_blocks(self):
        rename = transfer.base._set_file_rename_relative
        changed = self.source.stat().st_mtime_ns - 60_000_000_000

        def interrupted_rename(handle, parent, name):
            rename(handle, parent, name)
            transfer._set_file_time(handle, changed, creation=True)
            raise OSError("lost handle before creation time restoration")

        executor = self.executor(cross=True)
        preview, request = self.apply_request(executor)
        with mock.patch.object(transfer.base, "_set_file_rename_relative", side_effect=interrupted_rename):
            blocked = executor.apply(request)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        for _ in range(2):
            result = self.resume(self.executor(cross=True), preview, blocked)
            self.assertEqual(result["failure_classification"], "transfer_artifact_unowned", result)
            self.assertEqual(transfer._object_identity(self.destination.stat())["created_ns"], changed)
            self.assertEqual(self.source.read_bytes(), b"fixture-image-content")
            self.assertEqual(self.destination.read_bytes(), self.source.read_bytes())

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_cross_volume_replaced_stage_is_never_rewritten(self):
        def interrupt(phase, *_):
            if phase == "transfer_copied":
                raise OSError("stop before publication")

        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        stage, = self.destination.parent.glob(".studio-move-*.part")
        replacement = stage.with_name("unowned.part")
        replacement.write_bytes(b"unrelated partial file")
        os.replace(replacement, stage)
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["failure_classification"], "transfer_artifact_unowned", result)
        self.assertEqual(stage.read_bytes(), b"unrelated partial file")
        self.assertEqual(self.source.read_bytes(), b"fixture-image-content")
        self.assertFalse(self.destination.exists())

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_simulated_cross_volume_changed_published_object_blocks(self):
        def interrupt(stage, *_):
            if stage == "transfer_published":
                raise OSError("interrupted")
        executor = self.executor(cross=True, transfer_hook=interrupt)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        replacement = self.destination.with_name("unowned-replacement.jpg")
        replacement.write_bytes(self.destination.read_bytes())
        os.utime(replacement, ns=(self.destination.stat().st_atime_ns, self.destination.stat().st_mtime_ns))
        os.replace(replacement, self.destination)
        result = self.resume(self.executor(cross=True), preview, blocked)
        self.assertEqual(result["failure_classification"], "transfer_artifact_unowned", result)
        self.assertEqual(self.source.read_bytes(), b"fixture-image-content")
        self.assertEqual(self.destination.read_bytes(), b"fixture-image-content")

    def test_missing_source_blocks_without_writes(self):
        executor = self.executor()
        preview, request = self.apply_request(executor)
        self.source.unlink()
        blocked = executor.apply(request)
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertFalse(self.destination.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT path FROM files WHERE file_id=1").fetchone()[0], str(self.source))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)

    @skipUnless(os.name == "nt", "Windows source lease")
    def test_locked_source_apply_is_blocked(self):
        from library_manager import managed_file_move as mover
        executor = self.executor()
        _, request = self.apply_request(executor)
        handle = mover._create_file_handle(
            self.source, access=mover._GENERIC_READ, share=mover._FILE_SHARE_READ,
            flags=mover._FILE_ATTRIBUTE_NORMAL, classification="test_handle_failed",
        )
        try:
            blocked = executor.apply(request)
            self.assertEqual(blocked["status"], "blocked", blocked)
            self.assertTrue(self.source.exists())
            self.assertFalse(self.destination.exists())
        finally:
            mover._close_windows_handle(handle)

    def test_active_operation_blocks_competing_apply(self):
        executor = self.executor(cancelled=lambda: True)
        preview, request = self.apply_request(executor)
        blocked = executor.apply(request)
        self.assertEqual(blocked["failure_classification"], "operation_cancelled")
        second = self.executor().apply(request)
        self.assertEqual(second["failure_classification"], "active_operation_requires_resume", second)
        self.assertEqual(second["operation_id"], blocked["operation_id"])
        result = self.resume(self.executor(), preview, blocked)
        self.assertEqual(result["status"], "complete", result)
        self.assert_preserved()

    @skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_explicit_secondary_sandbox_and_marker_drift(self):
        with tempfile.TemporaryDirectory(dir=str(self.base.parent)) as directory:
            secondary = Path(directory)
            self.destination_root = secondary / "external_media"
            self.destination = self.destination_root / "people" / "example" / "image.jpg"
            self.destination.parent.mkdir(parents=True)
            config = json.loads(self.config.read_text(encoding="utf-8"))
            config["library_roots"][1]["path"] = str(self.destination_root)
            self.config.write_text(json.dumps(config), encoding="utf-8")
            with closing(sqlite3.connect(self.db)) as conn:
                conn.execute("UPDATE roots SET path=? WHERE root_name='decided_db'", (str(self.destination_root),))
                conn.commit()
            marker_path = self.base / "studio_fixture_operations.json"
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            fixture_id = str(uuid.uuid4())
            marker["fixture_id"] = fixture_id
            del marker["roots"]["decided_good"]
            marker["external_roots"] = {
                "decided_good": {"sandbox": str(secondary), "media": self.destination_root.name}
            }
            marker_path.write_text(json.dumps(marker), encoding="utf-8")
            executor = self.executor(cross=True)
            self.assertEqual(executor.preview(self._request())["status"], "blocked")
            secondary_marker = secondary / "studio_fixture_media.json"
            secondary_data = {
                "schema": "studio.fixture-media-root.v1",
                "fixture_id": fixture_id, "primary_fixture_root": str(self.base),
                "root_id": "decided_good", "media": self.destination_root.name,
            }
            secondary_marker.write_text(json.dumps(secondary_data), encoding="utf-8")
            self.assertEqual(validate_fixture_marker_roots(self.base), {
                "source": self.source_root, "decided_good": self.destination_root,
            })
            preview, request = self.apply_request(executor)
            # Even a semantically identical marker replacement invalidates the digest.
            secondary_marker.write_text(json.dumps(secondary_data, indent=2), encoding="utf-8")
            blocked = executor.apply(request)
            self.assertEqual(blocked["failure_classification"], "stale_preview", blocked)
            self.assertTrue(self.source.exists())
            self.assertFalse(self.destination.exists())
            secondary_marker.write_text(json.dumps(secondary_data), encoding="utf-8")
            result = executor.apply(request)
            self.assertEqual(result["status"], "complete", result)
            self.assert_preserved()
