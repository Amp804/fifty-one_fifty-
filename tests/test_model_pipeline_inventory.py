from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.model_pipeline_inventory import (
    MAX_SCRIPT_DIGEST_BYTES,
    collect_inventory,
    discover_model_artifacts,
    discover_script_inventory,
    render_markdown,
    _redact_text,
)
from tools.inventory_model_pipeline import main as inventory_main


REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_scripts_fixture(root: Path) -> Path:
    _write_text(root / "yolo26n-pose.pt", "pose checkpoint")
    _write_text(root / "scan_library_incremental.py", "def main():\n    return 'scan'\n")
    _write_text(root / "build_asset_hashes.py", "import hashlib\nHASH = hashlib.sha256\n")
    _write_text(root / "hash_summary.md", "hash summary\n")
    _write_text(root / "ordinary_maintenance.py", "def helper():\n    return None\n")
    _write_text(root / "IG_tag_scan" / "ig_tag_scan.py", "import subprocess\nEXIFTOOL = True\n")
    _write_text(root / "censor_nudenet" / "censor_nudenet.py", "from nudenet import NudeDetector\n")
    _write_text(root / "tools" / "run_face_queue.py", "from insightface.app import FaceAnalysis\nMODEL_NAME = 'buffalo_l'\n")
    _write_text(root / "tools" / "build_dinov3_visual_embeddings.py", "import torch\nMODEL_REPOSITORY = 'facebook/dinov3-vitl16-pretrain-lvd1689m'\n")
    _write_text(root / "tools" / "run_image_embed_queue.py", "from transformers import AutoModel\nMODEL_NAME = 'google/siglip2-so400m-patch14-384'\n")
    _write_text(root / "tools" / "build_identity_foundation.py", "import sqlite3\nSQL = 'INSERT INTO file_identity_links VALUES (?)'\n")
    _write_text(root / "tools" / "run_person_pose_production_chunk.py", "import onnxruntime\nPOSE = 'rtmw_pose384_yolo26n_det'\n")
    _write_text(root / "tools" / "validate_person_pose_chunk_run.ps1", "Write-Host 'pose'\n")
    _write_text(root / "tools" / "Run-IG-SigLIP2-embeddings.bat", "@echo off\r\npython run_image_embed_queue.py\r\n")
    _write_text(root / "tools" / "export_perceptual_review.py", "review = True\n")
    return root


def _build_model_fixture(root: Path) -> tuple[Path, Path, Path]:
    scripts_root = root / "library_index"
    pose_root = root / "pose_pipeline"
    hf_root = root / "hf_cache"
    _write_text(scripts_root / "yolo26n-pose.pt", "pose checkpoint")
    _write_text(pose_root / "hub" / "checkpoints" / "rtmw-dw-x-l_simcc-cocktail14_270e-384x288_20231122.onnx", "rtmw")
    _write_text(pose_root / "hub" / "checkpoints" / "yolox_m_8xb8-300e_humanart-c2c7a14a.onnx", "yolox")
    _write_text(pose_root / "hub" / "checkpoints" / "yolo26n-pose.pt", "pose checkpoint")
    siglip = hf_root / "hub" / "models--google--siglip2-so400m-patch14-384" / "snapshots" / "e8e487298228002f3d8a82e0cd5c8ea9c567f57f"
    _write_text(siglip / "config.json", "{}")
    _write_text(siglip / "model.safetensors", "siglip")
    _write_text(siglip / "preprocessor_config.json", "{}")
    dino = hf_root / "models--facebook--dinov3-vitl16-pretrain-lvd1689m" / "snapshots" / "ea8dc2863c51be0a264bab82070e3e8836b02d51"
    _write_text(dino / "config.json", "{}")
    _write_text(dino / "model.safetensors", "dino")
    _write_text(dino / "preprocessor_config.json", "{}")
    return scripts_root, pose_root, hf_root


def _build_inventory_db(path: Path, *, include_asset_hashes: bool = True, include_gap_views: bool = True) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            PRAGMA foreign_keys=OFF;
            CREATE TABLE files (
                file_id INTEGER PRIMARY KEY,
                path TEXT,
                root_name TEXT,
                relative_path TEXT,
                parent_folder TEXT,
                size_bytes INTEGER,
                mtime_ns INTEGER,
                width INTEGER,
                height INTEGER,
                missing INTEGER DEFAULT 0,
                needs_metadata INTEGER DEFAULT 0,
                needs_face_embedding INTEGER DEFAULT 0,
                needs_image_embedding INTEGER DEFAULT 0,
                needs_tag_normalization INTEGER DEFAULT 0,
                read_error TEXT,
                face_status TEXT
            );
            CREATE TABLE roots (
                root_name TEXT,
                path TEXT,
                role TEXT,
                enabled INTEGER DEFAULT 1
            );
            CREATE TABLE face_embeddings (
                file_id INTEGER,
                model TEXT,
                status TEXT,
                embedding BLOB
            );
            CREATE TABLE image_embeddings (
                file_id INTEGER,
                model TEXT,
                model_kind TEXT,
                status TEXT,
                embedding BLOB
            );
            CREATE TABLE file_visual_embeddings (
                file_id INTEGER,
                target_type TEXT,
                model_name TEXT,
                model_version TEXT,
                status TEXT,
                embedding BLOB
            );
            CREATE TABLE perceptual_hashes (
                file_id INTEGER,
                algorithm TEXT,
                model_version TEXT,
                status TEXT,
                hash_hex TEXT
            );
            CREATE TABLE image_regions (
                file_id INTEGER,
                region_type TEXT,
                region_usable INTEGER,
                usable_for_embedding INTEGER,
                detector_model TEXT,
                detector_version TEXT
            );
            CREATE TABLE region_embeddings (
                file_id INTEGER,
                model_name TEXT,
                model_version TEXT,
                status TEXT,
                embedding BLOB
            );
            CREATE TABLE person_pose_file_runs (
                file_id INTEGER,
                status TEXT
            );
            CREATE TABLE person_pose_results (
                file_id INTEGER,
                status TEXT
            );
            CREATE TABLE pose_derived_file_summaries (
                file_id INTEGER,
                status TEXT,
                derivation_policy_version TEXT
            );
            CREATE TABLE pose_derived_person_metrics (
                file_id INTEGER,
                status TEXT
            );
            CREATE TABLE pose_derived_regions (
                file_id INTEGER,
                region_type TEXT,
                region_usable INTEGER,
                usable_for_embedding INTEGER
            );
            CREATE TABLE pose_derived_labels (
                file_id INTEGER,
                status TEXT
            );
            CREATE TABLE watermark_annotations (
                file_id INTEGER,
                tag TEXT,
                source TEXT,
                status TEXT
            );
            CREATE TABLE image_tags (
                file_id INTEGER,
                tag TEXT,
                tag_norm TEXT,
                source TEXT,
                tag_type TEXT,
                is_manual INTEGER
            );
            CREATE TABLE file_identity_links (
                file_id INTEGER,
                identity_id INTEGER,
                source TEXT,
                link_type TEXT
            );
            CREATE TABLE identity_aliases (
                source_root TEXT,
                alias_type TEXT
            );
            CREATE TABLE candidate_identity_evidence (
                evidence_status TEXT
            );
            CREATE TABLE face_identity_matches (
                review_status TEXT,
                match_tier TEXT
            );
            CREATE TABLE ig_pose_region_coverage_summaries (
                folder_identifier TEXT,
                candidate_id TEXT,
                derivation_policy_version TEXT
            );
            """
        )
        if include_asset_hashes:
            conn.executescript(
                """
                CREATE TABLE asset_hashes (
                    hash_id INTEGER PRIMARY KEY,
                    file_id INTEGER,
                    hash_algorithm TEXT,
                    content_hash TEXT,
                    status TEXT
                );
                """
            )
        conn.executemany(
            "INSERT INTO roots (root_name, path, role, enabled) VALUES (?, ?, ?, ?)",
            [("ig", r"G:\\photo_data\\working_sets\\ig", "library", 1)],
        )
        conn.executemany(
            """
            INSERT INTO files (
                file_id, path, root_name, relative_path, parent_folder, size_bytes, mtime_ns, width, height, missing,
                needs_metadata, needs_face_embedding, needs_image_embedding, needs_tag_normalization, read_error, face_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, r"G:\photo_data\working_sets\ig\a\one.jpg", "ig", r"a\one.jpg", r"a", 100, 10, 100, 100, 0, 1, 0, 1, 1, None, "ready"),
                (2, r"G:\photo_data\working_sets\ig\a\two.jpg", "ig", r"a\two.jpg", r"a", 100, 20, 200, 300, 0, 1, 0, 1, 1, None, "ready"),
                (3, r"G:\photo_data\working_sets\ig\b\three.jpg", "ig", r"b\three.jpg", r"b", 100, 30, None, None, 0, 1, 0, 1, 1, None, "ready"),
                (4, r"G:\photo_data\working_sets\ig\c\four.jpg", "ig", r"c\four.jpg", r"c", 100, 40, None, None, 0, 1, 0, 1, 1, "decode failed", "ready"),
            ],
        )
        if include_asset_hashes:
            conn.executemany(
                "INSERT INTO asset_hashes (hash_id, file_id, hash_algorithm, content_hash, status) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, 1, "sha256", "a" * 64, "ok"),
                    (2, 1, "sha256", "b" * 64, "failed"),
                    (3, 2, "sha256", "", "ok"),
                    (4, 3, "sha256", "1234", "ok"),
                    (5, 999, "sha256", "c" * 64, "ok"),
                ],
            )
        conn.executemany(
            "INSERT INTO face_embeddings (file_id, model, status, embedding) VALUES (?, ?, ?, ?)",
            [
                (2, "buffalo_l", "face_found", b"face"),
                (3, "buffalo_l", "no_face", None),
                (4, "buffalo_l", "read_error", None),
            ],
        )
        conn.executemany(
            "INSERT INTO image_embeddings (file_id, model, model_kind, status, embedding) VALUES (?, ?, ?, ?, ?)",
            [
                (2, "google/siglip2-so400m-patch14-384", "siglip", "embedded", b"siglip"),
                (4, "google/siglip2-so400m-patch14-384", "siglip", "read_error", None),
            ],
        )
        conn.executemany(
            "INSERT INTO file_visual_embeddings (file_id, target_type, model_name, model_version, status, embedding) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (2, "full_image", "facebook/dinov3-vitl16-pretrain-lvd1689m", "dinov3_vitl16_lvd1689m_pooler_l2_bf16_ea8dc286_v1", "embedded", b"dino"),
                (4, "full_image", "facebook/dinov3-vitl16-pretrain-lvd1689m", "dinov3_vitl16_lvd1689m_pooler_l2_bf16_ea8dc286_v1", "read_error", None),
            ],
        )
        conn.executemany(
            "INSERT INTO perceptual_hashes (file_id, algorithm, model_version, status, hash_hex) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "phash64", "pil_numpy_exif_v1", "ok", "11" * 32),
                (2, "dhash64", "pil_numpy_exif_v1", "decode_error", None),
            ],
        )
        conn.executemany(
            "INSERT INTO person_pose_file_runs (file_id, status) VALUES (?, ?)",
            [(2, "posed"), (3, "no_person"), (4, "read_error")],
        )
        conn.executemany(
            "INSERT INTO person_pose_results (file_id, status) VALUES (?, ?)",
            [(2, "posed"), (4, "posed")],
        )
        conn.executemany(
            "INSERT INTO pose_derived_file_summaries (file_id, status, derivation_policy_version) VALUES (?, ?, ?)",
            [(2, "derived", "pose_regions_rtmw133_upright_v1")],
        )
        conn.executemany(
            "INSERT INTO pose_derived_person_metrics (file_id, status) VALUES (?, ?)",
            [(2, "derived")],
        )
        conn.executemany(
            "INSERT INTO pose_derived_regions (file_id, region_type, region_usable, usable_for_embedding) VALUES (?, ?, ?, ?)",
            [(2, "face", 1, 1), (2, "pelvis_buttocks_candidate", 0, 0)],
        )
        conn.executemany(
            "INSERT INTO pose_derived_labels (file_id, status) VALUES (?, ?)",
            [(2, "derived")],
        )
        conn.executemany(
            "INSERT INTO image_regions (file_id, region_type, region_usable, usable_for_embedding, detector_model, detector_version) VALUES (?, ?, ?, ?, ?, ?)",
            [(2, "person", 1, 1, "person_detector", "v1")],
        )
        conn.executemany(
            "INSERT INTO region_embeddings (file_id, model_name, model_version, status, embedding) VALUES (?, ?, ?, ?, ?)",
            [(2, "region_model", "v1", "embedded", b"region")],
        )
        conn.executemany(
            "INSERT INTO watermark_annotations (file_id, tag, source, status) VALUES (?, ?, ?, ?)",
            [(1, "wm", "folder_path", "bbox_needed"), (2, "nc", "folder_path", "bbox_needed")],
        )
        conn.executemany(
            "INSERT INTO image_tags (file_id, tag, tag_norm, source, tag_type, is_manual) VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "portrait", "portrait", "folder_path", "source_folder", 0), (2, "good", "good", "unexpected_source", "quality", 1)],
        )
        conn.executemany(
            "INSERT INTO file_identity_links (file_id, identity_id, source, link_type) VALUES (?, ?, ?, ?)",
            [(1, 10, "ig_parent_folder", "home_folder_member"), (2, 20, "unexpected_identity_source", "curated_override")],
        )
        conn.executemany(
            "INSERT INTO identity_aliases (source_root, alias_type) VALUES (?, ?)",
            [("ig", "folder_name"), ("ig", "ig_handle")],
        )
        conn.executemany(
            "INSERT INTO candidate_identity_evidence (evidence_status) VALUES (?)",
            [("mixed_or_ambiguous",), ("strong_folder_candidate",)],
        )
        conn.executemany(
            "INSERT INTO face_identity_matches (review_status, match_tier) VALUES (?, ?)",
            [("unreviewed", "strong_candidate"), ("unreviewed", "ambiguous")],
        )
        conn.executemany(
            "INSERT INTO ig_pose_region_coverage_summaries (folder_identifier, candidate_id, derivation_policy_version) VALUES (?, ?, ?)",
            [("ig", "candidate_a", "pose_regions_rtmw133_upright_v1")],
        )
        if include_gap_views:
            conn.executescript(
                """
                CREATE VIEW v_search_files AS
                SELECT
                    f.file_id,
                    f.path,
                    f.root_name,
                    f.relative_path,
                    CASE
                        WHEN f.file_id = 1 THEN 'missing_pose_summary'
                        WHEN f.file_id = 2 THEN 'face_only_human'
                        WHEN f.file_id = 3 THEN 'no_pose_person'
                        ELSE 'ready'
                    END AS search_processing_status
                FROM files AS f;

                CREATE VIEW v_search_processing_gaps AS
                SELECT * FROM v_search_files WHERE search_processing_status <> 'ready';
                """
            )
        conn.commit()
    finally:
        conn.close()


class ModelPipelineInventoryTests(unittest.TestCase):
    def test_script_discovery_finds_python_batch_and_powershell_workflows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scripts_root = _build_scripts_fixture(Path(tmp))
            inventory = discover_script_inventory(scripts_root)
            kinds = {row["kind"] for row in inventory["entries"]}
            paths = {row["path"] for row in inventory["entries"]}
            counts = inventory["counts"]
            self.assertEqual(inventory["status"], "present")
            self.assertIn("python", kinds)
            self.assertIn("batch", kinds)
            self.assertIn("powershell", kinds)
            self.assertGreater(counts["executable_script_count"], 0)
            self.assertGreater(counts["documentation_count"], 0)
            self.assertEqual(
                counts["classified_executable_count"] + counts["unknown_executable_count"],
                counts["executable_script_count"],
            )
            self.assertEqual(counts["reference_file_count"], counts["documentation_count"])
            self.assertEqual(counts["unreadable_file_count"], 0)
            self.assertEqual(counts["total_count"], len(inventory["entries"]))
            self.assertGreater(counts["total_count"], counts["executable_script_count"])
            self.assertTrue(any("build_asset_hashes.py" in path for path in paths))
            self.assertTrue(any("scan_library_incremental.py" in path for path in paths))
            self.assertIn("ordinary_maintenance.py", paths)

    def test_script_root_is_exact_and_does_not_include_parent_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "scripts"
            exact_root = parent / "library_index"
            _write_text(exact_root / "plain.py", "def helper():\n    return None\n")
            _write_text(exact_root / "notes.md", "unrelated reference\n")
            _write_text(exact_root / "face_notes.md", "face reference\n")
            _write_text(parent / "captions" / "outside.py", "raise RuntimeError('outside scope')\n")
            inventory = discover_script_inventory(exact_root)
            paths = {row["path"] for row in inventory["entries"]}
            self.assertEqual(inventory["scope_mode"], "exact_root_recursive")
            self.assertIn("plain.py", paths)
            self.assertIn("face_notes.md", paths)
            self.assertNotIn("notes.md", paths)
            self.assertFalse(any("outside.py" in path for path in paths))
            self.assertEqual(inventory["counts"]["executable_script_count"], 1)
            self.assertEqual(inventory["counts"]["unknown_executable_count"], 1)
            self.assertEqual(inventory["counts"]["reference_file_count"], 1)
            self.assertEqual(inventory["counts"]["excluded_file_count"], 1)

    def test_model_artifact_discovery_groups_only_digest_proven_checkpoint_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scripts_root, pose_root, hf_root = _build_model_fixture(Path(tmp))
            inventory = discover_model_artifacts(scripts_root, pose_root, hf_root)
            entries = inventory["entries"]
            summary = inventory["summary"]
            self.assertEqual(inventory["status"], "present")
            self.assertEqual(inventory["discovery_mode"], "known_artifact_paths")
            self.assertEqual(len(entries), 10)
            self.assertEqual(summary["artifact_file_count"], 10)
            self.assertEqual(summary["unique_logical_model_count"], 5)
            self.assertEqual(summary["weight_file_count"], 6)
            self.assertEqual(summary["config_file_count"], 2)
            self.assertEqual(summary["preprocessor_file_count"], 2)
            self.assertEqual(summary["duplicate_copy_group_count"], 1)
            self.assertTrue(any(group["logical_model"] == "yolo26n-pose" and group["artifact_role"] == "weight" for group in summary["duplicate_copy_groups"]))
            self.assertTrue(any(entry["model"] == "google/siglip2-so400m-patch14-384" for entry in entries))
            self.assertTrue(any(entry["model"] == "facebook/dinov3-vitl16-pretrain-lvd1689m" for entry in entries))
            self.assertTrue(any(entry["path"].endswith("yolo26n-pose.pt") for entry in entries))
            self.assertFalse(any("library_index/library_index" in entry["path"] for entry in entries))
            self.assertTrue(all("bytes" in entry and entry["bytes"] > 0 for entry in entries))

    def test_missing_roots_return_not_supplied_or_partially_available(self) -> None:
        self.assertEqual(discover_script_inventory(None)["status"], "not_supplied")
        missing_root = discover_script_inventory(Path(tempfile.gettempdir()) / "definitely_missing_inventory_root")
        self.assertEqual(missing_root["status"], "partially_available")
        self.assertTrue(missing_root["warnings"])
        missing_models = discover_model_artifacts(None, None, None)
        self.assertEqual(missing_models["status"], "partially_available")
        self.assertTrue(missing_models["warnings"])

    def test_cli_without_scripts_env_reports_not_supplied_instead_of_defaulting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "inventory.sqlite"
            _build_inventory_db(db_path)
            output_md = tmp_path / "reports" / "inventory.md"
            with mock.patch.dict(os.environ, {}, clear=False):
                code = inventory_main([
                    "--db-path",
                    str(db_path),
                    "--output",
                    str(output_md),
                ])
            self.assertEqual(code, 0)
            markdown = output_md.read_text(encoding="utf-8")
            self.assertIn("scripts_root: `None`", markdown)
            self.assertIn("status: `not_supplied`", markdown)

    def test_inventory_measures_coverage_and_gap_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "inventory.sqlite"
            _build_inventory_db(db_path)
            scripts_root = _build_scripts_fixture(tmp_path / "scripts")
            _model_scripts_root, pose_root, hf_root = _build_model_fixture(tmp_path)
            db = ReadOnlySQLite(db_path)
            inventory = collect_inventory(
                db,
                repo_root=REPO_ROOT,
                scripts_root=scripts_root,
                pose_pipeline_root=pose_root,
                hf_cache_root=hf_root,
                case_file_ids=[1, 2],
            )
            exact = inventory["production_coverage"]["exact_hashes"]
            self.assertEqual(exact["status"], "present")
            self.assertEqual(exact["distinct_files_with_exact_hashes"], 1)
            self.assertEqual(exact["missing_or_blank_hash_rows"], 1)
            self.assertEqual(exact["invalid_hash_rows"], 1)
            self.assertEqual(exact["orphan_hash_rows"], 1)
            self.assertEqual(exact["failed_hash_rows"], 1)
            self.assertEqual(exact["coverage_percent"], 25.0)
            self.assertTrue(any(row["model"] == "buffalo_l" for row in inventory["production_coverage"]["face_embeddings"]["model_counts"]))
            self.assertTrue(any(row["model"] == "google/siglip2-so400m-patch14-384" for row in inventory["production_coverage"]["siglip_embeddings"]["model_counts"]))
            self.assertTrue(any(row["model_name"] == "facebook/dinov3-vitl16-pretrain-lvd1689m" for row in inventory["production_coverage"]["dino_embeddings"]["model_counts"]))
            gap = inventory["processing_gap_logic"]
            self.assertEqual(gap["status"], "present")
            self.assertEqual(gap["precedence"][1]["search_processing_status"], "missing_pose_summary")
            self.assertIn("missing_pose_summary", gap["explanation"])
            self.assertEqual(gap["workflow_decision"], "pose_deferred")
            pose_stage = next(row for row in inventory["stage_table"] if row["stage"] == "RTMW / YOLO pose pipeline")
            self.assertEqual(pose_stage["workflow_decision"], "defer")
            self.assertEqual(pose_stage["current_runnability"], "historical_or_quarantined")
            self.assertFalse(any("pose" in step.lower() and "processing" in step.lower() for step in inventory["proposed_incremental_sequence"]))
            capability_rows = {row["capability"]: row for row in inventory["capability_inventory"]}
            self.assertEqual(capability_rows["nsfw_nudity_detection"]["producer_found"], True)
            self.assertEqual(capability_rows["nsfw_nudity_detection"]["database_storage_found"], False)
            self.assertEqual(capability_rows["blur_scoring"]["producer_found"], False)
            self.assertEqual(capability_rows["image_quality_scoring"]["database_storage_found"], False)
            self.assertEqual(capability_rows["aesthetic_scoring"]["database_storage_found"], False)
            self.assertEqual(capability_rows["exif_windows_properties_metadata"]["database_storage_found"], False)
            self.assertEqual(capability_rows["body_crop_and_body_embedding_evidence"]["workflow_decision"], "include_historical_only")
            case_row = inventory["case_study"]["rows"][0]
            gap_row = inventory["case_study"]["artifact_gap_matrix"][0]
            self.assertEqual(case_row["file_id"], 1)
            self.assertEqual(case_row["search_processing_status"], "missing_pose_summary")
            self.assertFalse(case_row["artifact_presence"]["face_embeddings"])
            self.assertFalse(case_row["artifact_presence"]["siglip_embeddings"])
            self.assertFalse(case_row["artifact_presence"]["dino_embeddings"])
            self.assertEqual(gap_row["exact_hash_state"], "valid_present")
            self.assertEqual(gap_row["dimensions_basic_metadata_state"], "valid_present")
            self.assertEqual(gap_row["metadata_exif_state"], "unavailable")
            self.assertEqual(gap_row["face_embedding_state"], "missing")
            self.assertEqual(gap_row["siglip_state"], "missing")
            self.assertEqual(gap_row["dino_state"], "missing")
            self.assertEqual(gap_row["pose_summary_state"], "legacy_view_precedence_artifact_ignored")
            self.assertEqual(gap_row["pose_scheduling_state"], "historical_quarantined_not_scheduled")
            markdown = render_markdown(inventory)
            self.assertIn("## Scripts And Workflows", markdown)
            self.assertIn("## Models And Providers", markdown)
            self.assertIn("## Capability Inventory", markdown)
            self.assertIn("## Processing-Gap Logic", markdown)
            self.assertIn("RTMW / YOLO pose pipeline", markdown)
            self.assertNotIn("pose processing stays", markdown.lower())

    def test_missing_asset_hashes_table_is_reported_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "no_hashes.sqlite"
            _build_inventory_db(db_path, include_asset_hashes=False)
            db = ReadOnlySQLite(db_path)
            inventory = collect_inventory(db, repo_root=REPO_ROOT, scripts_root=tmp_path / "scripts")
            exact = inventory["production_coverage"]["exact_hashes"]
            self.assertEqual(exact["status"], "missing_table")
            self.assertEqual(exact["distinct_files_with_exact_hashes"], 0)
            self.assertEqual(exact["coverage_percent"], 0.0)
            self.assertTrue(exact["blockers"])
            self.assertTrue(exact["warnings"])
            contract = next(row for row in inventory["database_artifact_contracts"] if row["name"] == "asset_hashes")
            self.assertEqual(contract["status"], "missing_table")

    def test_markdown_and_json_reports_are_written_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "inventory.sqlite"
            _build_inventory_db(db_path)
            scripts_root = _build_scripts_fixture(tmp_path / "scripts")
            _scripts_root_model, pose_root, hf_root = _build_model_fixture(tmp_path)
            output_md = tmp_path / "reports" / "model_pipeline_inventory.md"
            output_json = tmp_path / "reports" / "model_pipeline_inventory.json"
            with mock.patch.dict(
                os.environ,
                {
                    "LIBRARY_MANAGER_SCRIPTS_ROOT": str(scripts_root),
                    "LIBRARY_MANAGER_POSE_PIPELINE_ROOT": str(pose_root),
                    "LIBRARY_MANAGER_HF_CACHE_ROOT": str(hf_root),
                },
                clear=False,
            ):
                code = inventory_main(
                    [
                        "--db-path",
                        str(db_path),
                        "--case-file-range",
                        "1",
                        "2",
                        "--output",
                        str(output_md),
                        "--summary",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertTrue(output_md.exists())
            markdown = output_md.read_text(encoding="utf-8")
            self.assertIn("## New-File Gap Case Study", markdown)
            self.assertNotIn(r"G:\Programs\scripts", markdown)
            self.assertNotIn(r"G:\Programs\pose_pipeline", markdown)
            self.assertIn("## Scripts And Workflows", markdown)
            self.assertIn("## Models And Providers", markdown)
            self.assertIn("build_asset_hashes.py", markdown)
            self.assertIn("yolo26n-pose.pt", markdown)
            self.assertEqual(_redact_text(r"D:\Users\alice\Documents\files\ig_folder_index.json"), "<user_documents>\\ig_folder_index.json")
            self.assertEqual(_redact_text(r"E:\Users\casey\Pictures\photo.jpg"), "<user_profile>\\Pictures\\photo.jpg")
            self.assertIn("<scripts_root>", render_markdown({"paths": {"scripts_root": r"G:\Programs\scripts", "pose_pipeline_root": r"G:\Programs\pose_pipeline", "hf_cache_root": r"G:\Programs\hf_cache"}}))
            with mock.patch.dict(
                os.environ,
                {
                    "LIBRARY_MANAGER_SCRIPTS_ROOT": str(scripts_root),
                    "LIBRARY_MANAGER_POSE_PIPELINE_ROOT": str(pose_root),
                    "LIBRARY_MANAGER_HF_CACHE_ROOT": str(hf_root),
                },
                clear=False,
            ):
                code = inventory_main(
                    [
                        "--db-path",
                        str(db_path),
                        "--case-file-range",
                        "1",
                        "2",
                        "--output",
                        str(output_json),
                        "--output-format",
                        "json",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertTrue(output_json.exists())
            payload = json.loads(output_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["inventory_type"], "model_pipeline_inventory")

    def test_collect_inventory_does_not_modify_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "inventory.sqlite"
            _build_inventory_db(db_path)
            scripts_root, pose_root, hf_root = _build_model_fixture(tmp_path)
            tracked = [path for path in (scripts_root, pose_root, hf_root) if path.exists()]
            before = {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in tracked}
            collect_inventory(ReadOnlySQLite(db_path), repo_root=REPO_ROOT, scripts_root=scripts_root, pose_pipeline_root=pose_root, hf_cache_root=hf_root)
            after = {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in tracked}
            self.assertEqual(before, after)

    def test_classification_requires_source_evidence_and_reports_unsafe_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_text(root / "run_image_embed_queue.py", "def helper():\n    return None\n")
            _write_text(
                root / "direct_tag_writer.py",
                "import sqlite3\nSQL = 'INSERT INTO image_tags (file_id) VALUES (?)'\n",
            )
            inventory = discover_script_inventory(root)
            rows = {row["path"]: row for row in inventory["entries"]}
            misleading = rows["run_image_embed_queue.py"]
            unsafe = rows["direct_tag_writer.py"]
            self.assertFalse(misleading["classification_source_supported"])
            self.assertEqual(misleading["recommended_status"], "unknown_requires_review")
            self.assertEqual(unsafe["recommended_status"], "unsafe_direct_writer")
            self.assertIn("image_tags", unsafe["sqlite_tables_written"])
            self.assertEqual(inventory["counts"]["direct_sqlite_writer_count"], 1)
            self.assertEqual(inventory["counts"]["unsafe_writer_or_source_mutator_count"], 1)

    def test_duplicate_scripts_are_grouped_without_executing_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = "raise RuntimeError('inventory must not execute me')\nMODEL_NAME = 'example'\n"
            _write_text(root / "face_queue_copy_a.py", source)
            _write_text(root / "face_queue_copy_b.py", source)
            inventory = discover_script_inventory(root)
            grouping = inventory["grouping"]
            self.assertEqual(grouping["duplicate_script_group_count"], 1)
            self.assertEqual(grouping["duplicate_script_count"], 2)
            self.assertEqual(len(inventory["entries"]), 2)

    def test_large_source_read_and_digest_are_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "large_unknown.py"
            path.write_text("x = 1\n" + ("# filler\n" * (MAX_SCRIPT_DIGEST_BYTES // 4)), encoding="utf-8")
            entry = discover_script_inventory(root)["entries"][0]
            self.assertEqual(entry["source_read_limit_chars"], 250_000)
            self.assertIsNone(entry["content_sha256"])
            self.assertEqual(entry["content_digest_scope"], "not_computed_file_exceeds_bound")

    def test_unreadable_executable_is_counted_without_aborting_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            readable = root / "readable.py"
            unreadable = root / "unreadable.py"
            _write_text(readable, "import sqlite3\n")
            _write_text(unreadable, "import sqlite3\n")
            original = __import__("library_manager.model_pipeline_inventory", fromlist=["_classify_script"])._classify_script

            def classify(path: Path, repo_root: Path):
                if path.name == "unreadable.py":
                    raise OSError("fixture unreadable")
                return original(path, repo_root)

            with mock.patch("library_manager.model_pipeline_inventory._classify_script", side_effect=classify):
                inventory = discover_script_inventory(root)
            self.assertEqual(inventory["counts"]["executable_script_count"], 1)
            self.assertEqual(inventory["counts"]["discovered_executable_count"], 2)
            self.assertEqual(inventory["counts"]["unreadable_file_count"], 1)
            self.assertEqual(inventory["unreadable_files"], ["unreadable.py"])

    def test_latest_file_gap_selection_is_bounded_deterministic_and_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "inventory.sqlite"
            _build_inventory_db(db_path)
            inventory = collect_inventory(
                ReadOnlySQLite(db_path),
                repo_root=REPO_ROOT,
                latest_file_limit=2,
            )
            case = inventory["case_study"]
            self.assertTrue(inventory["database"]["query_only"])
            self.assertEqual(case["selection_source"], "latest_registered_files")
            self.assertEqual(case["selection_limit"], 2)
            self.assertEqual(case["requested_file_ids"], [4, 3])
            self.assertEqual([row["file_id"] for row in case["artifact_gap_matrix"]], [4, 3])
            artifacts = {row["artifact"] for row in case["artifact_gap_summary"]}
            self.assertIn("exact_hash", artifacts)
            self.assertIn("global_image_embedding", artifacts)
            self.assertIn("nsfw", artifacts)
            self.assertTrue(all(row["pose_scheduling_state"] == "historical_quarantined_not_scheduled" for row in case["artifact_gap_matrix"]))

    def test_artifact_validity_requires_payload_status_and_specific_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "inventory.sqlite"
            _build_inventory_db(db_path)
            inventory = collect_inventory(
                ReadOnlySQLite(db_path),
                repo_root=REPO_ROOT,
                case_file_ids=[2, 4],
            )
            valid, invalid = inventory["case_study"]["artifact_gap_matrix"]
            self.assertEqual(valid["face_embedding_state"], "valid_present")
            self.assertEqual(valid["siglip_state"], "valid_present")
            self.assertEqual(valid["dino_state"], "valid_present")
            self.assertEqual(valid["body_crop_state"], "valid_present")
            self.assertEqual(valid["tag_state"], "valid_present")
            self.assertEqual(valid["identity_link_state"], "valid_present")
            self.assertEqual(valid["watermark_state"], "valid_present")
            self.assertEqual(valid["outfit_evidence_state"], "row_present_unvalidated")
            self.assertEqual(valid["setting_evidence_state"], "row_present_unvalidated")
            self.assertEqual(invalid["face_embedding_state"], "row_present_unvalidated")
            self.assertEqual(invalid["siglip_state"], "row_present_unvalidated")
            self.assertEqual(invalid["dino_state"], "row_present_unvalidated")
            self.assertNotIn("present", {state for key, state in invalid.items() if key.endswith("_state")})
            completion = inventory["case_study"]["rows"][0]["completion_qualified"]
            self.assertTrue(completion["face_embedding"])
            self.assertFalse(completion["outfit_evidence"])
            self.assertFalse(completion["setting_evidence"])

    def test_redaction_removes_credentials_and_general_absolute_paths(self) -> None:
        value = _redact_text(r"api_key=abc123 database=Z:\private\catalog.sqlite file:///C:/private/image.jpg")
        self.assertNotIn("abc123", value)
        self.assertNotIn(r"Z:\private", value)
        self.assertNotIn("C:/private", value)


if __name__ == "__main__":
    unittest.main()
