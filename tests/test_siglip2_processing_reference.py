"""Opt-in offline reference for the audited RTX 3090 stack and a synthetic JPEG."""
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import unittest

from library_manager.model_processing_contract import ModelProcessingConfig
from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
from library_manager.guarded_operation_checkpoint_v2 import install_guarded_operation_checkpoint_schema
from library_manager.siglip2_batch import (
    BATCH_ACKNOWLEDGEMENT, SigLIP2BatchExecutor, TransformersSigLIP2Runner,
    load_batch_manifest, manifest_digest,
)
from library_manager.siglip2_current_location import SigLIP2WholeImagePolicy, valid_l2_siglip2_embedding
import test_siglip2_batch as fixtures


@unittest.skipUnless(os.environ.get("RUN_SIGLIP2_GPU_REFERENCE") == "1", "explicit offline GPU reference only")
class SigLIP2ProcessingReferenceTests(unittest.TestCase):
    def test_synthetic_reference_and_normalized_receipt(self):
        self.assertEqual(os.environ.get("HF_HUB_OFFLINE"), "1")
        self.assertEqual(os.environ.get("TRANSFORMERS_OFFLINE"), "1")
        import torch
        self.assertIn("RTX 3090", torch.cuda.get_device_name(0))
        metadata = Path(__file__).parents[1] / "config" / "siglip2_whole_image_l2_v1.json"
        config = ModelProcessingConfig.from_dict(json.loads(metadata.read_text(encoding="utf-8")))
        policy = SigLIP2WholeImagePolicy.normalized(config)
        fixture = fixtures.BatchExecutorTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        db_path, app_config, image, asset_id = fixture._create_real_fixture()
        with closing(sqlite3.connect(db_path)) as conn:
            install_guarded_operation_checkpoint_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            install_file_location_namespace_generation_in_transaction(
                conn, installed_at="2026-12-28T00:00:00.000Z", checkpoint_version=2
            )
            conn.commit()
        entry = dict(file_id=1, asset_id=asset_id, content_sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
                     size_bytes=image.stat().st_size, root_name="ig", relative_path="image.jpg")
        payload = fixture._payload([entry])
        payload["policy"] = asdict(policy)
        payload["manifest_sha256"] = manifest_digest(payload)
        manifest = load_batch_manifest(fixture._write_manifest(payload))

        class ReferenceRunner(TransformersSigLIP2Runner):
            def infer_whole_image(inner, image, request):
                result = super().infer_whole_image(image, request)
                expected = "e660951a68c6ca076ea6f1f0c94a30177ccb5fac86f1a445a73c7020b0507c03"
                raw = struct.pack("<1152f", *result.values)
                self.assertEqual(hashlib.sha256(raw).hexdigest(), expected)
                return result

        executor = SigLIP2BatchExecutor(db_path, app_config)
        args = dict(acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                    progress_dir=fixture.base / "reference-receipts", limit=1)
        result = executor.apply(manifest, runner_factory=lambda p: ReferenceRunner(p, device="cuda:0"), **args)
        self.assertEqual(result.status, "complete", result.failure)
        self.assertEqual(result.completed, 1)
        with closing(sqlite3.connect(db_path)) as conn:
            embedding, digest = conn.execute("SELECT embedding,embedding_sha256 FROM siglip2_current_embedding_receipts").fetchone()
            self.assertTrue(valid_l2_siglip2_embedding(embedding))
            self.assertEqual(hashlib.sha256(embedding).hexdigest(), digest)
        self.assertEqual(executor.apply(manifest, runner_factory=lambda _: self.fail("completed receipt loaded a model"), **args).already_complete, 1)
