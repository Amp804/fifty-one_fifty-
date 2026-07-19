from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from collections import Counter, defaultdict
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from .db.readonly import ReadOnlySQLite
from .db.schema_catalog import schema_summary

DEFAULT_REPORT_BASENAME = "current_capability_inventory"
DEFAULT_REPO_SCAN_DIRS = ("src", "tools", "tests", "docs")

IG_FOLDER_INDEX_ENV_VAR = "LIBRARY_MANAGER_IG_FOLDER_INDEX"

SCRIPT_EXTENSIONS = {".py", ".bat", ".cmd", ".ps1", ".sh", ".md", ".txt"}
EXECUTABLE_SCRIPT_EXTENSIONS = {".py", ".bat", ".cmd", ".ps1", ".sh"}
REFERENCE_FILE_EXTENSIONS = {".md", ".txt"}
MAX_SCRIPT_SOURCE_CHARS = 250_000
MAX_SCRIPT_DIGEST_BYTES = 1_000_000
SCRIPT_EXCLUDE_DIRS = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "reports",
    "logs",
    "output",
    "output_batches",
    "input",
    "hf_cache",
    "site-packages",
}

MODEL_FILE_EXTENSIONS = {".onnx", ".pt", ".safetensors", ".bin", ".json"}
REDACTION_PATTERNS = (
    (re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\]+\\Documents\\files"), "<user_documents>"),
    (re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\]+"), "<user_profile>"),
    (re.compile(r"(?i)\b[A-Z]:\\Programs\\scripts\\library_index"), "<library_index_root>"),
    (re.compile(r"(?i)\b[A-Z]:\\Programs\\scripts"), "<scripts_root>"),
    (re.compile(r"(?i)\b[A-Z]:\\Programs\\pose_pipeline"), "<pose_pipeline_root>"),
    (re.compile(r"(?i)\b[A-Z]:\\Programs\\hf_cache"), "<hf_cache_root>"),
    (re.compile(r"(?i)\b[A-Z]:\\photo_data\\working_sets"), "<working_sets>"),
    (re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret|password)\b\s*[:=]\s*[^\s,;]+"), "credential=<redacted>"),
    (re.compile(r"(?i)file:///?[A-Z]:/[^\s\"']+"), "<file_uri>"),
    (re.compile(r"(?i)\\\\[^\\\s]+\\[^\s\"']+"), "<unc_path>"),
    (re.compile(r"(?i)\b[A-Z]:\\[^\r\n\"']+"), "<absolute_path>"),
)

KEYWORD_HINTS = (
    "hash",
    "face",
    "siglip",
    "dino",
    "pose",
    "censor",
    "nudenet",
    "identity",
    "tag",
    "watermark",
    "caption",
    "review",
    "embedding",
    "duplicate",
    "monitor",
    "scan",
    "queue",
    "export",
    "summary",
    "preview",
    "validate",
    "benchmark",
    "audit",
    "label",
    "vlm",
)

RECOMMENDED_STATUSES = {
    "ready_for_reviewed_adapter",
    "usable_manually",
    "producer_present_storage_missing",
    "storage_present_producer_unclear",
    "missing_dependency",
    "duplicate_or_variant",
    "superseded",
    "historical_quarantined",
    "unsafe_direct_writer",
    "documentation_only",
    "unknown_requires_review",
}

APPROXIMATE_STAGES = {
    "decode/validation",
    "metadata/EXIF extraction",
    "face detection/crop",
    "face embedding",
    "body crop/region",
    "global image embedding",
    "outfit embedding",
    "setting embedding",
    "watermark evidence",
    "blur/quality scoring",
    "NSFW evidence",
    "duplicate/hash evidence",
    "identity evidence",
    "export/report",
    "historical pose",
    "other",
}

MAX_LATEST_FILE_LIMIT = 100


@dataclass(frozen=True)
class InventoryReportPaths:
    markdown_path: Path
    json_path: Path | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "markdown": str(self.markdown_path),
            "json": str(self.json_path) if self.json_path else None,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_text(path: Path, limit: int | None = None) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        return handle.read(limit) if limit is not None else handle.read()


def _redact_text(text: str) -> str:
    result = str(text)
    for pattern, replacement in REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def _redact_path(path: str | Path, base: Path | None = None) -> str:
    value = Path(path)
    if base is not None:
        try:
            return str(value.resolve().relative_to(base.resolve())).replace("\\", "/")
        except Exception:
            pass
    return _redact_text(str(value))


def _table_exists(db: ReadOnlySQLite, table_name: str) -> bool:
    return db.table_exists(table_name)


def _view_exists(db: ReadOnlySQLite, view_name: str) -> bool:
    return db.view_exists(view_name)


def _object_exists(db: ReadOnlySQLite, name: str) -> bool:
    return db.object_exists(name, ("table", "view"))


def _count(db: ReadOnlySQLite, name: str) -> int:
    if not _object_exists(db, name):
        return 0
    row = db.fetch_one(f"SELECT COUNT(*) AS row_count FROM {name}")
    return int(row["row_count"]) if row else 0


def _table_columns(db: ReadOnlySQLite, name: str) -> list[str]:
    if not _object_exists(db, name):
        return []
    rows = db.fetch_all(f"PRAGMA table_info({name})")
    return [str(row["name"]) for row in rows]


def _sql_preview(sql: str | None) -> str:
    if not sql:
        return ""
    return " ".join(str(sql).split())[:500]


def _sorted_unique(values: Iterable[Any]) -> list[str]:
    return sorted({str(value).strip() for value in values if value is not None and str(value).strip()}, key=str.lower)


def _extract_argparse_arguments(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _sorted_unique(
            match.group(1)
            for match in re.finditer(r"add_argument\(\s*[rubfRUBF]*[\"']([^\"']+)[\"']", text)
        )
    arguments: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "add_argument":
            continue
        for argument in node.args:
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                arguments.append(argument.value)
    return _sorted_unique(arguments)


def _extract_sql_tables(text: str) -> tuple[list[str], list[str]]:
    reads = re.findall(r"(?i)\b(?:FROM|JOIN)\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)", text)
    writes: list[str] = []
    patterns = (
        r"(?i)\bINSERT(?:\s+OR\s+\w+)?\s+INTO\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)",
        r"(?i)\bUPDATE\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)",
        r"(?i)\bDELETE\s+FROM\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)",
        r"(?i)\b(?:CREATE|ALTER|DROP)\s+TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)",
    )
    for pattern in patterns:
        writes.extend(re.findall(pattern, text))
    excluded = {"select", "where", "set", "values", "temp", "sqlite_schema", "sqlite_master"}
    return (
        [value for value in _sorted_unique(reads) if value.lower() not in excluded],
        [value for value in _sorted_unique(writes) if value.lower() not in excluded],
    )


def _source_operations(text: str) -> dict[str, Any]:
    lower = text.lower()
    operations: list[str] = []
    for token, label in (
        (".write_text(", "write_text"),
        (".write_bytes(", "write_bytes"),
        (".save(", "image_or_workbook_save"),
        ("cv2.imwrite", "opencv_image_write"),
        ("json.dump", "json_write"),
        ("csv.writer", "csv_write"),
        ("shutil.copy", "filesystem_copy"),
        ("shutil.move", "filesystem_move"),
        (".unlink(", "filesystem_delete"),
        ("os.remove", "filesystem_delete"),
        (".rename(", "filesystem_rename"),
    ):
        if token in lower:
            operations.append(label)
    write_mode = bool(re.search(r"(?i)\bopen\([^\n]{0,240},\s*[\"'][wax+]+[\"']", text))
    if write_mode:
        operations.append("file_open_write_mode")
    exif_write = bool(
        re.search(r"(?i)piexif\.(?:insert|remove|dump)|exiftool[^\n]{0,240}(?:-[A-Za-z0-9_:.-]+=|-overwrite_original)", text)
    )
    source_mutation = "none"
    if any(item in operations for item in ("filesystem_move", "filesystem_delete", "filesystem_rename")):
        source_mutation = "high"
    elif any(item in operations for item in ("image_or_workbook_save", "opencv_image_write")):
        source_mutation = "possible_derivative_or_source_write"
    return {
        "operations": _sorted_unique(operations),
        "source_image_mutation_risk": source_mutation,
        "exif_xmp_mutation_risk": "high" if exif_write else "none_detected",
    }


def _supported_image_types(text: str) -> list[str]:
    extensions = re.findall(r"(?i)\.(?:jpe?g|png|webp|bmp|gif|tiff?|heic|avif)", text)
    return _sorted_unique(value.lower() for value in extensions)


def _capability_ids_for_script(relative_path: str, text: str, info: dict[str, Any]) -> list[str]:
    rel = relative_path.lower()
    lower = text.lower()
    capability_ids: list[str] = []

    def add(capability_id: str) -> None:
        if capability_id not in capability_ids:
            capability_ids.append(capability_id)

    if "pose" in rel or "rtmw" in lower or "mmpose" in lower:
        add("historical_pose")
    if "build_asset_hashes" in rel or "hashlib.sha256" in lower:
        add("exact_sha256")
    if "perceptual_hash" in rel or "phash" in lower or "dhash" in lower:
        add("perceptual_duplicate_evidence")
    if "run_face_queue" in rel or "faceanalysis" in lower or "buffalo_l" in lower:
        add("face_detection_embedding")
    if "face_crop" in rel:
        add("face_crop_embedding")
    if "run_image_embed_queue" in rel or "build_dinov3_visual_embeddings" in rel:
        add("global_image_embedding")
    if "outfit" in rel or ("outfit" in lower and "embedding" in lower):
        add("outfit_embedding")
    if "identity" in rel or any(table.startswith("identity") or table == "file_identity_links" for table in info.get("db_writes", [])):
        add("identity_evidence")
    if "watermark_annotations" in lower:
        add("watermark_evidence")
    if "image_tags" in lower or "label_provenance" in rel or "incremental_labels" in rel:
        add("tags_and_labels")
    if "ig_tag_scan" in rel or "exiftool" in lower:
        add("exif_windows_properties_metadata")
    if "nudenet" in lower or "nsfw" in rel:
        add("nsfw_nudity_detection")
    if "blur" in rel or "laplacian" in lower:
        add("blur_scoring")
    if "quality" in rel:
        add("image_quality_scoring")
    if "aesthetic" in rel:
        add("aesthetic_scoring")
    if "caption" in rel or "caption" in lower and "model" in lower:
        add("captions")
    if info.get("workflow_role") in {"summary", "review_export", "preflight", "validator"} or any(
        token in rel for token in ("summary", "audit", "export", "review", "monitor", "preflight", "benchmark")
    ):
        add("export_report")
    if "scan_library_incremental" in rel:
        add("decode_validation")
        add("dimensions_basic_metadata")
    if any(token in rel for token in ("flatten_rename", "group_by_size", "move and rename")):
        add("filesystem_organization")
    if any(token in rel for token in ("apply_approved_sqlite_indexes", "build_sqlite_search_views")):
        add("database_schema_admin")
    return capability_ids


def _approximate_stage(capability_ids: Sequence[str]) -> str:
    stages = {
        "decode_validation": "decode/validation",
        "dimensions_basic_metadata": "decode/validation",
        "exif_windows_properties_metadata": "metadata/EXIF extraction",
        "face_detection_embedding": "face embedding",
        "face_crop_embedding": "face detection/crop",
        "body_crop_and_body_embedding_evidence": "body crop/region",
        "global_image_embedding": "global image embedding",
        "outfit_embedding": "outfit embedding",
        "setting_embedding": "setting embedding",
        "watermark_evidence": "watermark evidence",
        "blur_scoring": "blur/quality scoring",
        "image_quality_scoring": "blur/quality scoring",
        "aesthetic_scoring": "blur/quality scoring",
        "nsfw_nudity_detection": "NSFW evidence",
        "exact_sha256": "duplicate/hash evidence",
        "perceptual_duplicate_evidence": "duplicate/hash evidence",
        "identity_evidence": "identity evidence",
        "tags_and_labels": "identity evidence",
        "export_report": "export/report",
        "historical_pose": "historical pose",
    }
    for capability_id in capability_ids:
        if capability_id in stages:
            return stages[capability_id]
    return "other"


def _enrich_script_entry(info: dict[str, Any], path: Path, root: Path, text: str) -> dict[str, Any]:
    relative_path = _redact_path(path, root)
    sql_reads, sql_writes = _extract_sql_tables(text)
    info["db_reads"] = _sorted_unique([*(info.get("db_reads") or []), *sql_reads])
    info["db_writes"] = _sorted_unique([*(info.get("db_writes") or []), *sql_writes])
    arguments = _extract_argparse_arguments(text)
    operations = _source_operations(text)
    has_main = bool(re.search(r"(?m)^\s*if\s+__name__\s*==\s*[\"']__main__[\"']\s*:", text))
    batch_targets = _sorted_unique(re.findall(r"(?im)\bpython(?:\.exe)?\b[^\r\n]*?([A-Za-z0-9_./\\ -]+\.py)\b", text))
    if info.get("kind") == "python":
        executable_entry_point = f"python {relative_path}" if has_main else None
    elif info.get("kind") in {"batch", "powershell", "shell"}:
        executable_entry_point = relative_path
    else:
        executable_entry_point = None
    capability_ids = _capability_ids_for_script(relative_path, text, info)
    model_reference_in_source = bool(info.get("model") and str(info["model"]).lower() in text.lower())
    source_supported = bool(
        batch_targets
        or arguments
        or sql_reads
        or sql_writes
        or operations["operations"]
        or info.get("imports")
        or model_reference_in_source
    )
    confidence = "high" if has_main and source_supported else "medium" if source_supported else "low"
    if info.get("category") == "documentation":
        recommended_status = "documentation_only"
    elif not source_supported:
        recommended_status = "unknown_requires_review"
    elif "historical_pose" in capability_ids:
        recommended_status = "historical_quarantined"
    elif operations["source_image_mutation_risk"] == "high" or operations["exif_xmp_mutation_risk"] == "high":
        recommended_status = "unsafe_direct_writer"
    elif info["db_writes"]:
        recommended_status = "superseded" if info.get("status") == "deprecated" else "unsafe_direct_writer"
    elif info.get("workflow_role") in {"summary", "review_export", "preflight", "validator", "scanner"}:
        recommended_status = "usable_manually"
    elif confidence == "low" or not capability_ids:
        recommended_status = "unknown_requires_review"
    else:
        recommended_status = "usable_manually"
    source_evidence = []
    if arguments:
        source_evidence.append("argparse options: " + ", ".join(arguments))
    if info["db_reads"]:
        source_evidence.append("SQLite reads: " + ", ".join(info["db_reads"]))
    if info["db_writes"]:
        source_evidence.append("SQLite writes: " + ", ".join(info["db_writes"]))
    if operations["operations"]:
        source_evidence.append("filesystem operations: " + ", ".join(operations["operations"]))
    if info.get("model"):
        source_evidence.append("model constant/reference detected")
    if has_main:
        source_evidence.append("Python __main__ entry point detected")
    if batch_targets:
        source_evidence.append("wrapper invokes Python script")
    execution_scope = "unknown"
    lower = text.lower()
    if any(token in lower for token in ("rglob(", "os.walk(", "--batch-size", "--limit", "select file_id")):
        execution_scope = "batch"
    if any(argument in arguments for argument in ("--file", "--file-id", "--image", "--input-file")):
        execution_scope = "single_or_batch" if execution_scope == "batch" else "single"
    compute_expectation = "GPU preferred/required" if any(token in lower for token in ("torch.cuda", "cudaexecutionprovider", 'device = "cuda"')) else "CPU" if info.get("kind") == "python" else "wrapper/unknown"
    content_sha256: str | None = None
    digest_scope = "not_computed_file_exceeds_bound"
    if path.stat().st_size <= MAX_SCRIPT_DIGEST_BYTES:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            remaining = MAX_SCRIPT_DIGEST_BYTES
            while remaining > 0:
                chunk = handle.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
        content_sha256 = digest.hexdigest()
        digest_scope = "complete_file_within_bound"
    info.update(
        {
            "script_id": re.sub(r"[^a-z0-9]+", "_", relative_path.lower()).strip("_"),
            "display_name": path.stem.replace("_", " ").replace("-", " ").strip().title(),
            "script_type": info.get("kind"),
            "executable_entry_point": executable_entry_point,
            "command_line_arguments": arguments,
            "expected_inputs": list(info.get("inputs") or []),
            "produced_outputs": list(info.get("outputs") or []),
            "model_dependencies": _sorted_unique([info.get("model"), *re.findall(r"(?i)[A-Za-z0-9_.-]+\.(?:onnx|pt|safetensors|bin)", text)]),
            "python_package_dependencies": list(info.get("imports") or []),
            "sqlite_tables_read": list(info["db_reads"]),
            "sqlite_tables_written": list(info["db_writes"]),
            "filesystem_files_read": list(info.get("filesystem_reads") or []),
            "filesystem_files_written": _sorted_unique([*(info.get("filesystem_writes") or []), *operations["operations"]]),
            "source_image_mutation_risk": operations["source_image_mutation_risk"],
            "exif_xmp_mutation_risk": operations["exif_xmp_mutation_risk"],
            "supported_image_types": _supported_image_types(text),
            "batch_single_behavior": execution_scope,
            "resume_idempotency_evidence": info.get("resume_behavior") or "not statically established",
            "compute_expectation": compute_expectation,
            "approximate_stage": _approximate_stage(capability_ids),
            "classification_confidence": confidence,
            "classification_source_supported": source_supported,
            "classification_evidence": _sorted_unique([*(info.get("evidence") or []), *source_evidence]),
            "recommended_status": recommended_status,
            "capability_ids": capability_ids,
            "wrapper_targets": batch_targets,
            "source_read_limit_chars": MAX_SCRIPT_SOURCE_CHARS,
            "content_sha256": content_sha256,
            "content_digest_scope": digest_scope,
        }
    )
    return info


def _classify_script(path: Path, repo_root: Path) -> dict[str, Any]:
    rel = path.relative_to(repo_root).as_posix().lower() if path.is_relative_to(repo_root) else path.name.lower()
    stem = path.stem.lower()
    suffix = path.suffix.lower()
    text = _read_text(path, limit=MAX_SCRIPT_SOURCE_CHARS)
    imports = sorted(set(re.findall(r"^\s*(?:from\s+([a-zA-Z0-9_.]+)\s+import|import\s+([a-zA-Z0-9_.]+))", text, flags=re.MULTILINE)))
    import_names = sorted({item for pair in imports for item in pair if item})

    info: dict[str, Any] = {
        "path": _redact_path(path, repo_root),
        "kind": "python" if suffix == ".py" else "batch" if suffix in {".bat", ".cmd"} else "powershell" if suffix == ".ps1" else "shell" if suffix == ".sh" else "markdown" if suffix == ".md" else "text",
        "workflow_role": "helper",
        "workflow_stage": "unknown",
        "status": "unknown",
        "purpose": "Relevant script discovered in the local image-processing toolchain.",
        "inputs": [],
        "outputs": [],
        "db_reads": [],
        "db_writes": [],
        "filesystem_reads": [],
        "filesystem_writes": [],
        "provider": None,
        "model": None,
        "environment": None,
        "invocation": None,
        "resume_behavior": None,
        "safe_to_rerun": "unknown",
        "modifies_source_images": "unknown",
        "belongs_in_incremental_workflow": "unknown",
        "evidence": [],
        "imports": import_names[:12],
    }

    def evidence(*items: str):
        for item in items:
            if item and item not in info["evidence"]:
                info["evidence"].append(item)

    def set_common(
        *,
        role: str,
        stage: str,
        status: str,
        purpose: str,
        inputs: Sequence[str] = (),
        outputs: Sequence[str] = (),
        db_reads: Sequence[str] = (),
        db_writes: Sequence[str] = (),
        filesystem_reads: Sequence[str] = (),
        filesystem_writes: Sequence[str] = (),
        provider: str | None = None,
        model: str | None = None,
        environment: str | None = None,
        invocation: str | None = None,
        resume_behavior: str | None = None,
        safe_to_rerun: str = "yes",
        modifies_source_images: str = "no",
        belongs_in_incremental_workflow: str = "yes",
    ) -> None:
        info.update(
            {
                "workflow_role": role,
                "workflow_stage": stage,
                "status": status,
                "purpose": purpose,
                "inputs": list(inputs),
                "outputs": list(outputs),
                "db_reads": list(db_reads),
                "db_writes": list(db_writes),
                "filesystem_reads": list(filesystem_reads),
                "filesystem_writes": list(filesystem_writes),
                "provider": provider,
                "model": model,
                "environment": environment,
                "invocation": invocation,
                "resume_behavior": resume_behavior,
                "safe_to_rerun": safe_to_rerun,
                "modifies_source_images": modifies_source_images,
                "belongs_in_incremental_workflow": belongs_in_incremental_workflow,
            }
        )

    if "build_asset_hashes.py" in rel:
        set_common(
            role="producer",
            stage="exact_hash",
            status="active",
            purpose="Bounded exact-file hashing and exact-hash family construction.",
            inputs=["files", "filesystem bytes"],
            outputs=["asset_hashes", "asset_families", "asset_family_members"],
            db_reads=["files", "asset_hashes", "asset_families"],
            db_writes=["asset_hashes", "asset_families", "asset_family_members"],
            filesystem_reads=["source image files"],
            provider="sha256/blake3",
            model="exact file hash",
            environment="Python 3.11",
            invocation="python build_asset_hashes.py --db ...",
            resume_behavior="bounded batch commits; exact duplicate families can be recomputed incrementally.",
        )
        evidence("asset_hashes", "asset_families", "asset_family_members", "sha256", "blake3")
    elif "build_perceptual_hashes.py" in rel:
        set_common(
            role="producer",
            stage="perceptual_hash",
            status="active",
            purpose="Compute pHash/dHash evidence and duplicate candidates.",
            inputs=["files", "source image files"],
            outputs=["perceptual_hashes", "perceptual_duplicate_candidates"],
            db_reads=["files", "perceptual_hashes", "asset_families"],
            db_writes=["perceptual_hashes", "perceptual_duplicate_candidates"],
            filesystem_reads=["source image files"],
            provider="Pillow/NumPy",
            model="pil_numpy_exif_v1",
            environment="Python 3.11",
            invocation="python build_perceptual_hashes.py --db ...",
            resume_behavior="threaded bounded batches with resumable commits.",
        )
        evidence("perceptual_hashes", "perceptual_duplicate_candidates", "phash64", "dhash64")
    elif "run_face_queue.py" in rel:
        set_common(
            role="producer",
            stage="face_detection",
            status="active",
            purpose="Detect faces and persist Buffalo-L face embeddings.",
            inputs=["files", "source image files"],
            outputs=["face_embeddings", "files.face_status", "files.face_count"],
            db_reads=["files", "face_embeddings"],
            db_writes=["face_embeddings", "files.face_status", "files.face_count"],
            filesystem_reads=["source image files"],
            provider="InsightFace",
            model="buffalo_l",
            environment="Python 3.11 + torch + onnxruntime",
            invocation="python run_face_queue.py --root ...",
            resume_behavior="bounded queue processing with incremental commits.",
        )
        evidence("FaceAnalysis", "buffalo_l", "onnxruntime", "torch", "insightface")
    elif "build_face_crop_embeddings.py" in rel:
        set_common(
            role="producer",
            stage="face_crop_siglip",
            status="active",
            purpose="Build face-primary SigLIP2 embeddings and region records.",
            inputs=["files", "face_embeddings", "image_regions", "source image files"],
            outputs=["image_regions", "region_embeddings"],
            db_reads=["files", "face_embeddings", "image_regions"],
            db_writes=["image_regions", "region_embeddings", "files.face_status"],
            filesystem_reads=["source image files"],
            provider="Transformers / SigLIP2",
            model="google/siglip2-so400m-patch14-384",
            environment="Python 3.11 + torch + transformers",
            invocation="python build_face_crop_embeddings.py --roots ...",
            resume_behavior="bounded batch processing with commit checkpoints.",
        )
        evidence("SigLIP2", "image_regions", "region_embeddings", "face_primary")
    elif "run_image_embed_queue.py" in rel:
        set_common(
            role="producer",
            stage="global_siglip",
            status="active",
            purpose="Queue and write full-image SigLIP embeddings.",
            inputs=["files", "source image files"],
            outputs=["image_embeddings"],
            db_reads=["files", "image_embeddings"],
            db_writes=["image_embeddings"],
            filesystem_reads=["source image files"],
            provider="Transformers / SigLIP2",
            model="google/siglip2-so400m-patch14-384",
            environment="Python 3.11 + torch + transformers",
            invocation="python run_image_embed_queue.py --root ig ...",
            resume_behavior="bounded queue processing and resumable writes.",
        )
        evidence("image_embeddings", "siglip2")
    elif "build_dinov3_visual_embeddings.py" in rel:
        set_common(
            role="producer",
            stage="global_dino",
            status="active",
            purpose="Build full-image and face-primary DINOv3 visual embeddings.",
            inputs=["files", "face_embeddings", "image_regions", "source image files"],
            outputs=["file_visual_embeddings", "region_embeddings"],
            db_reads=["files", "face_embeddings", "image_regions", "file_visual_embeddings"],
            db_writes=["file_visual_embeddings", "region_embeddings"],
            filesystem_reads=["source image files"],
            provider="Transformers / DINOv3",
            model="facebook/dinov3-vitl16-pretrain-lvd1689m",
            environment="Python 3.11 + torch + transformers",
            invocation="python build_dinov3_visual_embeddings.py --roots ...",
            resume_behavior="bounded batch processing with checkpointed commits.",
        )
        evidence("file_visual_embeddings", "region_embeddings", "dinov3", "facebook/dinov3-vitl16-pretrain-lvd1689m")
    elif "build_identity_foundation.py" in rel:
        set_common(
            role="producer",
            stage="identity_foundation",
            status="active",
            purpose="Build identity aliases, centroids, and folder-to-identity evidence.",
            inputs=["face_embeddings", "image_tags", "files", "folder evidence"],
            outputs=["identities", "identity_aliases", "identity_centroids", "file_identity_links"],
            db_reads=["files", "face_embeddings", "image_tags", "file_identity_links", "identities", "identity_centroids"],
            db_writes=["identities", "identity_aliases", "identity_centroids", "file_identity_links", "face_identity_matches", "candidate_identity_evidence"],
            filesystem_reads=[],
            provider="NumPy / sqlite3",
            model="mean_unit_norm_v1",
            environment="Python 3.11",
            invocation="python build_identity_foundation.py --db ...",
            resume_behavior="idempotent foundation pass over existing evidence.",
        )
        evidence("identities", "identity_aliases", "identity_centroids", "file_identity_links")
    elif "build_person_pose_queue.py" in rel:
        set_common(
            role="producer",
            stage="pose_queue",
            status="active",
            purpose="Write bounded person-pose queue rows for later production chunks.",
            inputs=["files", "face_embeddings", "source image files"],
            outputs=["person_pose_file_runs", "person_instances", "person_pose_results"],
            db_reads=["files", "face_embeddings", "person_pose_file_runs"],
            db_writes=["person_pose_file_runs", "person_instances", "person_pose_results"],
            filesystem_reads=["source image files"],
            provider="RTMW whole-body pose pipeline",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11 + torch + mmpose + ultralytics + rtmlib",
            invocation="python build_person_pose_queue.py --db ...",
            resume_behavior="bounded queue writes and resumable commits.",
        )
        evidence("person_pose_file_runs", "person_instances", "person_pose_results", "rtmw_pose384_yolo26n_det")
    elif "pose_pipeline_preflight.py" in rel:
        set_common(
            role="preflight",
            stage="pose_preflight",
            status="read_only",
            purpose="Probe a small live sample of pose candidates without writing the database.",
            inputs=["files", "face_embeddings", "candidate runtimes"],
            outputs=["json report"],
            db_reads=["files", "face_embeddings"],
            db_writes=[],
            filesystem_reads=["source image files"],
            provider="torch / onnxruntime / ultralytics / mmpose",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11 + pose_pipeline venv",
            invocation="python pose_pipeline_preflight.py --verbose",
            resume_behavior="sample-only probe; no production writes.",
            belongs_in_incremental_workflow="yes",
        )
        evidence("preflight", "read_only")
    elif "create_person_pose_production_manifests.py" in rel:
        set_common(
            role="manifest",
            stage="pose_manifest",
            status="active",
            purpose="Freeze deterministic person-pose production manifests for reviewed chunks.",
            inputs=["files", "person_pose_file_runs"],
            outputs=["production_manifests/*.csv", "manifest_metadata.json", "manifest_sha256.txt"],
            db_reads=["files", "person_pose_file_runs"],
            db_writes=[],
            filesystem_reads=["source image files", "existing person_pose_file_runs"],
            provider="sqlite3",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11",
            invocation="python create_person_pose_production_manifests.py --db ...",
            resume_behavior="deterministic, repeatable manifest generation.",
        )
        evidence("production_manifests", "manifest_metadata.json")
    elif "run_person_pose_production_chunk.py" in rel:
        set_common(
            role="producer",
            stage="pose_production",
            status="active",
            purpose="Run bounded production person-pose chunks with resumable commits and validation.",
            inputs=["manifest CSV", "face_embeddings", "source image files"],
            outputs=["person_pose_file_runs", "person_instances", "person_pose_results", "pose-derived summaries"],
            db_reads=["files", "face_embeddings", "person_pose_file_runs", "person_pose_results"],
            db_writes=["person_pose_file_runs", "person_instances", "person_pose_results", "pose_derived_file_summaries", "pose_derived_person_metrics", "pose_derived_regions", "pose_derived_labels"],
            filesystem_reads=["manifest CSV", "source image files"],
            provider="RTMW whole-body pose pipeline",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11 + pose_pipeline venv",
            invocation="python run_person_pose_production_chunk.py --manifest-csv ...",
            resume_behavior="chunked commits with recovery-friendly status rows.",
        )
        evidence("person_pose_file_runs", "pose_derived_file_summaries", "pose_derived_labels")
    elif "validate_person_pose_chunk_run.py" in rel:
        set_common(
            role="validator",
            stage="pose_validation",
            status="read_only",
            purpose="Validate the latest pose production chunk report and live quick_check status.",
            inputs=["chunk report JSON", "manifest CSV", "database"],
            outputs=["stdout validation summary"],
            db_reads=["person_pose_file_runs", "person_pose_results"],
            db_writes=[],
            filesystem_reads=["run_report.json", "manifest CSV"],
            provider="sqlite3",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11",
            invocation="python validate_person_pose_chunk_run.py --db ...",
            resume_behavior="repeatable validation-only read path.",
        )
        evidence("quick_check", "run_report.json")
    elif "derive_pose_regions_and_coverage.py" in rel:
        set_common(
            role="producer",
            stage="pose_derivation",
            status="active",
            purpose="Derive pose-region crops, body coverage, and region usability summaries.",
            inputs=["person_pose_results", "person_instances", "source image files"],
            outputs=["pose_derived_file_summaries", "pose_derived_person_metrics", "pose_derived_regions", "ig_pose_region_coverage_summaries"],
            db_reads=["files", "person_pose_results", "person_instances", "pose_derived_file_summaries", "pose_derived_person_metrics", "pose_derived_regions"],
            db_writes=["pose_derived_file_summaries", "pose_derived_person_metrics", "pose_derived_regions", "ig_pose_region_coverage_summaries"],
            filesystem_reads=["source image files", "review sheets"],
            provider="NumPy / PIL / sqlite3",
            model="rtmw_pose384_yolo26n_det",
            environment="Python 3.11",
            invocation="python derive_pose_regions_and_coverage.py --db ...",
            resume_behavior="incremental derivation with checkpointed commits.",
        )
        evidence("pose_derived_regions", "pose_derived_person_metrics", "pose_derived_file_summaries")
    elif "derive_pose_orientation_labels.py" in rel or "preview_pose_orientation_labels_v2.py" in rel or "preview_pose_labels_v2_final_r2.py" in rel:
        set_common(
            role="preview" if "preview" in rel else "producer",
            stage="pose_labels",
            status="active" if "derive_pose_orientation_labels.py" in rel else "experimental",
            purpose="Derive or preview conservative pose labels from existing RTMW pose evidence.",
            inputs=["person_pose_results", "pose_derived_person_metrics", "pose_derived_regions"],
            outputs=["pose_label_policies", "pose_derived_labels", "HTML/CSV review previews"],
            db_reads=["pose_derived_person_metrics", "pose_derived_regions", "pose_derived_labels", "person_pose_results"],
            db_writes=["pose_derived_labels"] if "derive_pose_orientation_labels.py" in rel else [],
            filesystem_reads=["review assets", "scratch database"],
            provider="sqlite3 + PIL",
            model="pose_orientation_rtmw133_geometry_v1",
            environment="Python 3.11",
            invocation="python derive_pose_orientation_labels.py --db ...",
            resume_behavior="idempotent derivation; preview scripts stay scratch-only.",
            belongs_in_incremental_workflow="yes" if "derive" in rel else "deferred",
        )
        evidence("pose_derived_labels", "pose_label_policies")
    elif "person_pose_summary.py" in rel or "face_status_summary.py" in rel or "asset_hash_summary.py" in rel or "perceptual_hash_summary.py" in rel or "face_crop_embedding_summary.py" in rel or "dinov3_visual_embedding_summary.py" in rel or "identity_match_summary.py" in rel or "identity_registry_summary.py" in rel:
        set_common(
            role="summary",
            stage="coverage_summary",
            status="read_only",
            purpose="Summarize current coverage, queue counts, or identity/hash status for operators.",
            inputs=["SQLite database"],
            outputs=["stdout summary"],
            db_reads=["files"],
            db_writes=[],
            filesystem_reads=[],
            provider="sqlite3",
            model=None,
            environment="Python 3.11",
            invocation=f"python {path.name} --db ...",
            resume_behavior="safe to rerun; read-only reporting only.",
        )
        evidence("summary", "read_only")
    elif "export_pose_review.py" in rel or "export_perceptual_review.py" in rel:
        set_common(
            role="review_export",
            stage="review_export",
            status="read_only",
            purpose="Export HTML/CSV review artifacts for human decision making.",
            inputs=["SQLite review evidence"],
            outputs=["HTML review bundles", "CSV decision manifests"],
            db_reads=["files", "pose_derived_labels", "perceptual_duplicate_candidates", "person_label_assertions"],
            db_writes=[],
            filesystem_reads=["SQLite database"],
            filesystem_writes=["ignored report directories"],
            provider="sqlite3 + HTML/CSV rendering",
            environment="Python 3.11",
            invocation=f"python {path.name} --db ...",
            resume_behavior="report-only, safe to regenerate.",
        )
        evidence("HTML", "CSV")
    elif "build_embedding_review_queue_step5.py" in rel or "convert_review_queue_to_assertions.py" in rel:
        set_common(
            role="review_queue",
            stage="label_provenance_queue",
            status="provisional",
            purpose="Build a review queue or convert review selections into assertion CSVs.",
            inputs=["existing review queue CSV", "embedding evidence"],
            outputs=["review queue CSV", "manual assertion CSV"],
            db_reads=["person_pose_results", "pose_derived_labels", "face_embeddings", "image_embeddings"],
            db_writes=[],
            filesystem_reads=["queue CSV", "report folders"],
            filesystem_writes=["CSV review exports"],
            provider="NumPy / sqlite3 / HTML",
            environment="Python 3.11",
            invocation=f"python {path.name} --input ...",
            resume_behavior="deterministic local queue conversion.",
            belongs_in_incremental_workflow="yes",
        )
        evidence("step 5", "review queue")
    elif "apply_label_provenance_step4.py" in rel or "import_incremental_labels.py" in rel:
        set_common(
            role="writer",
            stage="label_provenance",
            status="write_enabled",
            purpose="Append label-provenance assertions and import incremental labels.",
            inputs=["CSV assertions", "provenance metadata"],
            outputs=["label_sources", "label_runs", "person_label_assertions"],
            db_reads=["person_instances", "pose_derived_labels", "label_sources"],
            db_writes=["label_sources", "label_runs", "label_type_registry", "person_label_assertions"],
            filesystem_reads=["CSV assertion files"],
            provider="sqlite3",
            environment="Python 3.11",
            invocation=f"python {path.name} --csv ...",
            resume_behavior="append-only assertions with replay protection.",
            belongs_in_incremental_workflow="yes",
        )
        evidence("label_sources", "person_label_assertions", "append-only")
    elif "ig_tag_scan.py" in rel:
        set_common(
            role="scanner",
            stage="ig_folder_index",
            status="active",
            purpose="Bulk-scan IG folders with ExifTool and export the folder index JSON/XLSX.",
            inputs=["IG image folders", "ExifTool metadata"],
            outputs=["ig_folder_index.json", "ig_folder_index.xlsx"],
            db_reads=[],
            db_writes=[],
            filesystem_reads=["source images", "ExifTool"],
            filesystem_writes=["folder index JSON", "XLSX workbook"],
            provider="ExifTool",
            environment="Python 3.11 + openpyxl",
            invocation="python ig_tag_scan.py --root ... --output ...",
            resume_behavior="local scan export; timestamped output copies preserved externally.",
            belongs_in_incremental_workflow="yes",
        )
        evidence("ExifTool", "Keywords", "XPKeywords", "Subject", "Category")
    elif "scan_library_incremental.py" in rel:
        set_common(
            role="legacy_scan",
            stage="legacy_root_scan",
            status="deprecated",
            purpose="Historical full-library scan/import that creates and mutates SQLite schema directly.",
            inputs=["library roots", "filesystem"],
            outputs=["files", "roots", "scan_runs", "aliases", "tombstones"],
            db_reads=["files", "roots", "scan_runs", "tombstones"],
            db_writes=["files", "roots", "scan_runs", "aliases", "tombstones"],
            filesystem_reads=["source image files"],
            provider="PIL / sqlite3",
            environment="Python 3.x",
            invocation="python scan_library_incremental.py",
            resume_behavior="historical scan script; not part of the future incremental workflow.",
            safe_to_rerun="partial",
            modifies_source_images="no",
            belongs_in_incremental_workflow="no",
        )
        evidence("legacy", "CREATE TABLE IF NOT EXISTS", "scan_runs")
    elif "vlm_visible_only_pilot_step6.py" in rel or "Run-VLM-Visible-Only" in rel:
        set_common(
            role="experimental",
            stage="vlm_visible_only_pilot",
            status="experimental",
            purpose="Read-only local VLM pilot that asks for visible-only body framing labels and does not touch SQLite.",
            inputs=["Step 5 R2 queue CSV", "Ollama Qwen3-VL"],
            outputs=["CSV", "JSONL", "HTML", "markdown report"],
            db_reads=[],
            db_writes=[],
            filesystem_reads=["queue CSV", "report folders"],
            filesystem_writes=["ignored report folders"],
            provider="Ollama / Qwen3-VL",
            model="qwen3-vl:8b",
            environment="Python 3.11 + local Ollama",
            invocation="python vlm_visible_only_pilot_step6.py",
            resume_behavior="manual confirmation and local-only report generation.",
            belongs_in_incremental_workflow="deferred",
        )
        evidence("Ollama", "qwen3-vl:8b", "visible-only")
    else:
        evidence(path.name, rel)

    if not info["provider"]:
        if "siglip" in text.lower():
            info["provider"] = "SigLIP / Transformers"
        elif "dino" in text.lower():
            info["provider"] = "DINOv3 / Transformers"
        elif "buffalo_l" in text.lower():
            info["provider"] = "InsightFace"
        elif "exiftool" in text.lower():
            info["provider"] = "ExifTool"
        elif "rtmw" in text.lower() or "pose" in text.lower():
            info["provider"] = "RTMW whole-body pose pipeline"

    if not info["model"]:
        model_matches = re.findall(r'(?im)\b(?:MODEL_NAME|MODEL_REPOSITORY|MODEL_VERSION|DEFAULT_MODEL|MODEL)\s*=\s*[\"\\\']([^\"\\\']+)[\"\\\']', text)
        if model_matches:
            info["model"] = model_matches[0]

    info["category"] = _script_category(str(info["kind"]), path)
    return _enrich_script_entry(info, path, repo_root, text)


def _script_category(kind: str, path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".py", ".bat", ".cmd", ".ps1", ".sh"}:
        return "executable_script"
    if suffix in {".ipynb"}:
        return "notebook"
    if suffix in {".json", ".ini", ".cfg", ".yaml", ".yml", ".toml"}:
        return "configuration"
    if suffix in {".md", ".txt", ".rst"}:
        return "documentation"
    if kind == "text":
        return "documentation"
    return "unknown_relevant"


def _is_executable_script_entry(entry: dict[str, Any]) -> bool:
    return entry.get("category") == "executable_script"


def _script_inventory_counts(
    entries: Sequence[dict[str, Any]],
    *,
    excluded_file_count: int = 0,
    unreadable_file_count: int = 0,
    unreadable_executable_count: int = 0,
) -> dict[str, int]:
    counts = Counter(entry.get("category", "unknown_relevant") for entry in entries)
    executable = [entry for entry in entries if _is_executable_script_entry(entry)]
    unknown_executable_count = sum(
        entry.get("recommended_status") == "unknown_requires_review"
        for entry in executable
    )
    direct_writer_paths = {
        str(entry.get("path"))
        for entry in executable
        if entry.get("classification_source_supported") and entry.get("sqlite_tables_written")
    }
    source_mutator_paths = {
        str(entry.get("path"))
        for entry in executable
        if entry.get("source_image_mutation_risk") == "high" or entry.get("exif_xmp_mutation_risk") == "high"
    }
    return {
        "executable_script_count": len(executable),
        "discovered_executable_count": len(executable) + unreadable_executable_count,
        "classified_executable_count": len(executable) - unknown_executable_count,
        "unknown_executable_count": unknown_executable_count,
        "reference_file_count": int(counts.get("documentation", 0)),
        "excluded_file_count": excluded_file_count,
        "unreadable_file_count": unreadable_file_count,
        "direct_sqlite_writer_count": len(direct_writer_paths),
        "source_mutator_count": len(source_mutator_paths),
        "unsafe_writer_or_source_mutator_count": len(direct_writer_paths | source_mutator_paths),
        "notebook_count": int(counts.get("notebook", 0)),
        "configuration_count": int(counts.get("configuration", 0)),
        "documentation_count": int(counts.get("documentation", 0)),
        "unknown_relevant_count": int(counts.get("unknown_relevant", 0)),
        "total_count": len(entries),
    }


def _script_grouping(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    executable = [entry for entry in entries if _is_executable_script_entry(entry)]
    by_digest: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_capability: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in executable:
        digest = str(entry.get("content_sha256") or "")
        if digest:
            by_digest[digest].append(entry)
        for capability_id in entry.get("capability_ids") or []:
            by_capability[str(capability_id)].append(entry)
    duplicate_groups = [
        {
            "content_sha256": digest,
            "script_count": len(group),
            "paths": sorted(str(entry.get("path")) for entry in group),
        }
        for digest, group in by_digest.items()
        if len(group) > 1
    ]
    duplicate_paths = {path for group in duplicate_groups for path in group["paths"]}
    variant_groups = []
    variant_script_paths: set[str] = set()
    for capability_id, group in sorted(by_capability.items()):
        paths = sorted(str(entry.get("path")) for entry in group)
        if len(paths) > 1:
            variant_script_paths.update(paths)
            variant_groups.append(
                {
                    "capability_id": capability_id,
                    "script_count": len(paths),
                    "paths": paths,
                }
            )
        for entry in group:
            if str(entry.get("path")) in duplicate_paths or entry.get("kind") in {"batch", "powershell", "shell"}:
                if entry.get("recommended_status") not in {"historical_quarantined", "unsafe_direct_writer", "superseded"}:
                    entry["recommended_status"] = "duplicate_or_variant"
    capability_ids = sorted(by_capability)
    return {
        "logical_capability_count": len(capability_ids),
        "logical_capability_ids": capability_ids,
        "script_variant_count": len(variant_script_paths),
        "additional_capability_implementation_count": sum(max(len(group) - 1, 0) for group in by_capability.values()),
        "variant_group_count": len(variant_groups),
        "variant_groups": variant_groups,
        "duplicate_script_group_count": len(duplicate_groups),
        "duplicate_script_count": sum(group["script_count"] for group in duplicate_groups),
        "duplicate_script_groups": sorted(duplicate_groups, key=lambda item: item["paths"]),
    }


def discover_script_inventory(scripts_root: str | Path | None) -> dict[str, Any]:
    if not scripts_root:
        return {
            "status": "not_supplied",
            "root": None,
            "entries": [],
            "counts": _script_inventory_counts([]),
            "grouping": _script_grouping([]),
            "warnings": ["Scripts root not supplied."],
        }

    root = Path(scripts_root)
    if not root.exists():
        return {
            "status": "partially_available",
            "root": _redact_path(root),
            "entries": [],
            "counts": _script_inventory_counts([]),
            "grouping": _script_grouping([]),
            "warnings": [f"Scripts root not found: {_redact_path(root)}"],
        }

    entries: list[dict[str, Any]] = []
    excluded_file_count = 0
    unreadable_files: list[str] = []
    unreadable_executable_count = 0
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in SCRIPT_EXTENSIONS:
            continue
        relative_path = path.relative_to(root)
        suffix = path.suffix.lower()
        if suffix in REFERENCE_FILE_EXTENSIONS:
            relative_text = relative_path.as_posix().lower()
            if any(part.lower() in SCRIPT_EXCLUDE_DIRS for part in relative_path.parts[:-1]) or not any(
                token in relative_text for token in KEYWORD_HINTS
            ):
                excluded_file_count += 1
                continue
        try:
            entries.append(_classify_script(path, root))
        except OSError:
            unreadable_files.append(_redact_path(path, root))
            if suffix in EXECUTABLE_SCRIPT_EXTENSIONS:
                unreadable_executable_count += 1

    entries.sort(key=lambda item: item["path"].lower())
    grouping = _script_grouping(entries)
    counts = _script_inventory_counts(
        entries,
        excluded_file_count=excluded_file_count,
        unreadable_file_count=len(unreadable_files),
        unreadable_executable_count=unreadable_executable_count,
    )
    warnings: list[str] = []
    if not entries:
        warnings.append("No relevant script files were discovered under the requested scripts root.")
    return {
        "status": "present" if entries else "empty",
        "root": _redact_path(root),
        "scope_mode": "exact_root_recursive",
        "count": len(entries),
        "counts": counts,
        "grouping": grouping,
        "entries": entries,
        "unreadable_files": unreadable_files,
        "warnings": warnings,
    }


def discover_model_artifacts(
    scripts_root: str | Path | None,
    pose_pipeline_root: str | Path | None,
    hf_cache_root: str | Path | None,
) -> dict[str, Any]:
    scripts_root_path = Path(scripts_root) if scripts_root else None
    pose_root = Path(pose_pipeline_root) if pose_pipeline_root else None
    hf_root = Path(hf_cache_root) if hf_cache_root else None
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []

    def add_file(path: Path, root: Path, *, kind: str, provider: str, model: str | None, notes: str) -> None:
        if not path.exists() or not path.is_file():
            return
        st = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        entries.append(
            {
                "path": _redact_path(path, root),
                "kind": kind,
                "provider": provider,
                "model": model,
                "bytes": int(st.st_size),
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
                "content_sha256": digest.hexdigest(),
                "notes": notes,
            }
        )

    if pose_root and pose_root.exists():
        ckpt = pose_root / "hub" / "checkpoints"
        add_file(ckpt / "rtmw-dw-x-l_simcc-cocktail14_270e-384x288_20231122.onnx", pose_root, kind="pose_detector_checkpoint", provider="RTMW / ONNX", model="rtmw-dw-x-l_simcc-cocktail14_270e-384x288_20231122", notes="Whole-body RTMW detector checkpoint used by the pose pipeline.")
        add_file(ckpt / "yolox_m_8xb8-300e_humanart-c2c7a14a.onnx", pose_root, kind="pose_detector_checkpoint", provider="YOLOX / ONNX", model="yolox_m_8xb8-300e_humanart-c2c7a14a", notes="Auxiliary detector checkpoint used by the pose pipeline.")
        add_file(ckpt / "yolo26n-pose.pt", pose_root, kind="pose_detector_checkpoint", provider="Ultralytics YOLO", model="yolo26n-pose", notes="Local YOLO pose checkpoint used by the pose pipeline.")
    else:
        warnings.append("Pose pipeline checkpoint root is missing or not supplied.")

    if scripts_root_path and scripts_root_path.exists():
        add_file(
            scripts_root_path / "yolo26n-pose.pt",
            scripts_root_path,
            kind="pose_detector_checkpoint",
            provider="Ultralytics YOLO",
            model="yolo26n-pose",
            notes="Pose checkpoint referenced from the local scripts/library_index workspace.",
        )

    if hf_root and hf_root.exists():
        siglip_snapshot = hf_root / "hub" / "models--google--siglip2-so400m-patch14-384" / "snapshots" / "e8e487298228002f3d8a82e0cd5c8ea9c567f57f"
        add_file(siglip_snapshot / "config.json", hf_root, kind="siglip_snapshot", provider="Transformers", model="google/siglip2-so400m-patch14-384", notes="SigLIP2 model config snapshot.")
        add_file(siglip_snapshot / "model.safetensors", hf_root, kind="siglip_snapshot", provider="Transformers", model="google/siglip2-so400m-patch14-384", notes="SigLIP2 checkpoint weights.")
        add_file(siglip_snapshot / "preprocessor_config.json", hf_root, kind="siglip_snapshot", provider="Transformers", model="google/siglip2-so400m-patch14-384", notes="SigLIP2 preprocessor config.")

        dino_snapshot = hf_root / "models--facebook--dinov3-vitl16-pretrain-lvd1689m" / "snapshots" / "ea8dc2863c51be0a264bab82070e3e8836b02d51"
        add_file(dino_snapshot / "config.json", hf_root, kind="dino_snapshot", provider="Transformers", model="facebook/dinov3-vitl16-pretrain-lvd1689m", notes="DINOv3 model config snapshot.")
        add_file(dino_snapshot / "model.safetensors", hf_root, kind="dino_snapshot", provider="Transformers", model="facebook/dinov3-vitl16-pretrain-lvd1689m", notes="DINOv3 checkpoint weights.")
        add_file(dino_snapshot / "preprocessor_config.json", hf_root, kind="dino_snapshot", provider="Transformers", model="facebook/dinov3-vitl16-pretrain-lvd1689m", notes="DINOv3 preprocessor config.")
    else:
        warnings.append("HF cache root is missing or not supplied.")

    entries.sort(key=lambda item: item["path"].lower())
    return {
        "status": "present" if entries else "partially_available",
        "discovery_mode": "known_artifact_paths",
        "entries": entries,
        "summary": _model_inventory_summary(entries),
        "warnings": warnings,
    }


def _model_artifact_family(entry: dict[str, Any]) -> str:
    model = str(entry.get("model") or "")
    kind = str(entry.get("kind") or "")
    if model:
        return model
    if "pose" in kind:
        return "pose"
    return kind or "unknown"


def _model_artifact_role(entry: dict[str, Any]) -> str:
    kind = str(entry.get("kind") or "")
    path = str(entry.get("path") or "").lower()
    if "preprocessor" in path:
        return "preprocessor"
    if path.endswith(".safetensors") or path.endswith(".onnx") or path.endswith(".pt") or "weights" in kind:
        return "weight"
    if path.endswith("config.json") or "config" in path:
        return "config"
    return "artifact"


def _model_inventory_summary(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    logical_models: dict[str, dict[str, Any]] = {}
    duplicate_groups: list[dict[str, Any]] = []
    family_counts = Counter()
    role_counts = Counter()
    provider_counts = Counter()
    for entry in entries:
        family = _model_artifact_family(entry)
        role = _model_artifact_role(entry)
        provider = str(entry.get("provider") or "unknown")
        family_counts[family] += 1
        role_counts[role] += 1
        provider_counts[provider] += 1
        model_entry = logical_models.setdefault(
            family,
            {
                "logical_model": family,
                "provider": provider,
                "artifact_count": 0,
                "weight_files": 0,
                "config_files": 0,
                "preprocessor_files": 0,
                "other_files": 0,
                "paths": [],
                "_role_digests": defaultdict(lambda: defaultdict(list)),
            },
        )
        model_entry["artifact_count"] += 1
        model_entry["paths"].append(entry.get("path"))
        model_entry["_role_digests"][role][str(entry.get("content_sha256") or "")].append(entry.get("path"))
        if role == "weight":
            model_entry["weight_files"] += 1
        elif role == "config":
            model_entry["config_files"] += 1
        elif role == "preprocessor":
            model_entry["preprocessor_files"] += 1
        else:
            model_entry["other_files"] += 1

    for model, payload in logical_models.items():
        for role, digest_paths in payload["_role_digests"].items():
            for digest, paths in digest_paths.items():
                if digest and len(paths) > 1:
                    duplicate_groups.append(
                        {
                            "logical_model": model,
                            "artifact_role": role,
                            "artifact_count": len(paths),
                            "content_sha256": digest,
                            "paths": paths,
                        }
                    )
        payload.pop("_role_digests", None)

    return {
        "unique_logical_model_count": len(logical_models),
        "artifact_file_count": len(entries),
        "weight_file_count": int(role_counts.get("weight", 0)),
        "config_file_count": int(role_counts.get("config", 0)),
        "preprocessor_file_count": int(role_counts.get("preprocessor", 0)),
        "duplicate_copy_group_count": len(duplicate_groups),
        "duplicate_copy_groups": duplicate_groups,
        "logical_models": sorted(logical_models.values(), key=lambda item: item["logical_model"].lower()),
        "provider_counts": [{"provider": key, "artifact_count": value} for key, value in sorted(provider_counts.items())],
    }


def _capability_inventory(db: ReadOnlySQLite, script_inventory: dict[str, Any], model_inventory: dict[str, Any]) -> list[dict[str, Any]]:
    definitions = [
        ("exact_sha256", "Exact SHA-256", "duplicate/hash evidence", ("asset_hashes",), ("asset_hashes",), True),
        ("decode_validation", "Decode / Valid Image Evidence", "decode/validation", ("files",), ("v_search_files",), False),
        ("dimensions_basic_metadata", "Dimensions And Basic Metadata", "decode/validation", ("files",), ("v_search_files",), False),
        ("exif_windows_properties_metadata", "EXIF / Windows Metadata", "metadata/EXIF extraction", ("metadata_observations",), (), False),
        ("face_detection_embedding", "Face Detection And Buffalo-L Embedding", "face embedding", ("face_embeddings",), ("face_embeddings",), False),
        ("face_crop_embedding", "Face Crop Embedding", "face detection/crop", ("image_regions", "region_embeddings"), ("region_embeddings",), False),
        ("body_crop_and_body_embedding_evidence", "Body Crop / Region Evidence", "body crop/region", ("pose_derived_regions",), ("v_search_body_regions",), False),
        ("global_image_embedding", "Global Image Embedding", "global image embedding", ("image_embeddings", "file_visual_embeddings"), ("image_embeddings", "file_visual_embeddings"), False),
        ("outfit_embedding", "Outfit Embedding Evidence", "outfit embedding", ("region_embeddings",), (), False),
        ("setting_embedding", "Setting Embedding Evidence", "setting embedding", ("image_embeddings", "file_visual_embeddings"), (), False),
        ("watermark_evidence", "Watermark Evidence", "watermark evidence", ("watermark_annotations",), ("watermark_annotations",), False),
        ("blur_scoring", "Blur Scoring", "blur/quality scoring", ("blur_scores",), (), False),
        ("image_quality_scoring", "Image Quality Scoring", "blur/quality scoring", ("image_quality_scores", "quality_scores"), (), False),
        ("aesthetic_scoring", "Aesthetic Scoring", "blur/quality scoring", ("aesthetic_scores",), (), False),
        ("nsfw_nudity_detection", "NSFW / Nudity Evidence", "NSFW evidence", ("nsfw_annotations", "nudity_scores"), (), False),
        ("perceptual_duplicate_evidence", "Perceptual Duplicate Evidence", "duplicate/hash evidence", ("perceptual_hashes",), ("perceptual_hashes",), False),
        ("identity_evidence", "Identity Evidence", "identity evidence", ("file_identity_links", "identity_centroids", "face_identity_matches"), ("file_identity_links", "face_identity_matches"), False),
        ("tags_and_labels", "Tags And Manual Labels", "identity evidence", ("image_tags",), ("image_tags",), False),
        ("captions", "Caption Generation", "other", ("caption_versions", "caption_runs"), (), False),
        ("export_report", "Review / Export Reports", "export/report", (), (), False),
        ("historical_pose", "Historical Pose / Stick-Figure Evidence", "historical pose", ("person_pose_file_runs", "person_pose_results", "pose_derived_file_summaries", "pose_derived_regions"), ("v_search_pose_labels",), False),
    ]
    executable_entries = [
        entry
        for entry in script_inventory.get("entries", [])
        if _is_executable_script_entry(entry) and entry.get("classification_confidence") in {"high", "medium"}
    ]
    capabilities: list[dict[str, Any]] = []
    for capability_id, display_name, stage, storage_names, search_names, safe_adapter_exists in definitions:
        producers = [
            entry
            for entry in executable_entries
            if capability_id in (entry.get("capability_ids") or [])
            and entry.get("workflow_role") not in {"summary", "preview", "review_queue", "review_export", "manifest", "preflight", "validator"}
        ]
        active_producers = [entry for entry in producers if entry.get("recommended_status") != "historical_quarantined"]
        historical_producers = [entry for entry in producers if entry.get("recommended_status") == "historical_quarantined"]
        observed_storage = [name for name in storage_names if _object_exists(db, name)]
        row_counts = {name: _count(db, name) for name in observed_storage}
        production_rows_exist = any(value > 0 for value in row_counts.values())
        search_evidence = [name for name in search_names if _object_exists(db, name)]
        model_versions = _sorted_unique(
            dependency
            for entry in producers
            for dependency in entry.get("model_dependencies") or []
        )
        unsafe_writers = [
            str(entry.get("path"))
            for entry in producers
            if entry.get("recommended_status") == "unsafe_direct_writer"
        ]
        if capability_id == "historical_pose":
            recommended_status = "historical_quarantined"
            current_usability = "historical_only"
            workflow_decision = "defer"
        elif capability_id == "body_crop_and_body_embedding_evidence" and observed_storage and not active_producers:
            recommended_status = "storage_present_producer_unclear"
            current_usability = "historical_evidence_only"
            workflow_decision = "include_historical_only"
        elif capability_id == "export_report" and producers:
            recommended_status = "usable_manually"
            current_usability = "manual"
            workflow_decision = "optional_manual"
        elif active_producers and observed_storage:
            recommended_status = "usable_manually" if safe_adapter_exists else "ready_for_reviewed_adapter"
            current_usability = "searchable" if search_evidence and production_rows_exist else "stored_not_searchable"
            workflow_decision = "include_after_reviewed_adapter"
        elif active_producers and not observed_storage:
            recommended_status = "producer_present_storage_missing"
            current_usability = "manual_or_report_only"
            workflow_decision = "defer_storage_contract"
        elif observed_storage:
            recommended_status = "storage_present_producer_unclear"
            current_usability = "searchable" if search_evidence and production_rows_exist else "storage_only"
            workflow_decision = "review_producer"
        else:
            recommended_status = "unknown_requires_review"
            current_usability = "unavailable"
            workflow_decision = "defer"
        if recommended_status not in RECOMMENDED_STATUSES:
            recommended_status = "unknown_requires_review"
        capability = {
            "capability_id": capability_id,
            "capability": capability_id,
            "display_name": display_name,
            "approximate_stage": stage,
            "producer_exists": bool(active_producers),
            "producer_found": bool(active_producers),
            "producer_scripts": [str(entry.get("path")) for entry in active_producers],
            "historical_producer_scripts": [str(entry.get("path")) for entry in historical_producers],
            "script_variants": max(len(producers) - 1, 0),
            "storage_schema_exists": bool(observed_storage),
            "database_storage_found": bool(observed_storage),
            "storage_objects": observed_storage,
            "production_rows_exist": production_rows_exist,
            "production_row_counts": row_counts,
            "production_coverage": "measured" if observed_storage else "unavailable",
            "coverage_measurable": bool(observed_storage and _object_exists(db, "files")),
            "search_usable": bool(search_evidence and production_rows_exist and capability_id != "historical_pose"),
            "search_evidence": search_evidence,
            "evidence_version_known": bool(model_versions),
            "model_versions": model_versions,
            "processing_gap_query_exists": capability_id not in {"captions", "export_report"} and _object_exists(db, "files"),
            "safe_adapter_exists": safe_adapter_exists,
            "unsafe_direct_writers": unsafe_writers,
            "current_usability": current_usability,
            "workflow_decision": workflow_decision,
            "recommended_status": recommended_status,
            "classification_confidence": "high" if producers or observed_storage else "medium",
            "evidence": _sorted_unique(
                [
                    *(f"producer:{entry.get('path')}" for entry in producers),
                    *(f"storage:{name}" for name in observed_storage),
                    *(f"search:{name}" for name in search_evidence),
                ]
            ),
            "notes": (
                "Pose/stick-figure evidence is historical and must not schedule new processing."
                if capability_id == "historical_pose"
                else "Producer, storage, production rows, search usability, version evidence, gap query, and adapter safety are reported independently."
            ),
        }
        capabilities.append(capability)
    return capabilities


def _safe_count_query(db: ReadOnlySQLite, sql: str, params: Sequence[Any] = ()) -> int:
    row = db.fetch_one(sql, params)
    if not row:
        return 0
    if isinstance(row, dict):
        return int(next(iter(row.values())))
    return int(list(row.values())[0])


def _hash_coverage(db: ReadOnlySQLite) -> dict[str, Any]:
    if not _table_exists(db, "asset_hashes"):
        return {
            "status": "missing_table",
            "total_files": _count(db, "files"),
            "distinct_files_with_exact_hashes": 0,
            "coverage_percent": 0.0,
            "missing_or_blank_hash_rows": 0,
            "invalid_hash_rows": 0,
            "orphan_hash_rows": 0,
            "failed_hash_rows": 0,
            "duplicate_hash_groups": 0,
            "files_in_duplicate_hash_groups": 0,
            "algorithm_counts": [],
            "blockers": ["asset_hashes table is missing."],
            "warnings": ["Exact-hash coverage is unavailable until asset_hashes exists."],
        }

    total_files = _count(db, "files")
    distinct_valid = _safe_count_query(
        db,
        """
        SELECT COUNT(DISTINCT ah.file_id) AS count_rows
        FROM asset_hashes AS ah
        WHERE ah.file_id IN (SELECT file_id FROM files)
          AND ah.content_hash IS NOT NULL
          AND TRIM(ah.content_hash) <> ''
          AND LENGTH(TRIM(ah.content_hash)) = 64
          AND LOWER(COALESCE(ah.status, '')) = 'ok'
        """,
    )
    missing_or_blank = _safe_count_query(
        db,
        "SELECT COUNT(*) AS count_rows FROM asset_hashes WHERE content_hash IS NULL OR TRIM(content_hash) = ''",
    )
    invalid = _safe_count_query(
        db,
        "SELECT COUNT(*) AS count_rows FROM asset_hashes WHERE content_hash IS NOT NULL AND TRIM(content_hash) <> '' AND LENGTH(TRIM(content_hash)) <> 64",
    )
    orphan = _safe_count_query(
        db,
        "SELECT COUNT(*) AS count_rows FROM asset_hashes WHERE file_id NOT IN (SELECT file_id FROM files)",
    )
    failed = _safe_count_query(
        db,
        "SELECT COUNT(*) AS count_rows FROM asset_hashes WHERE LOWER(COALESCE(status, '')) <> 'ok'",
    )
    duplicate_groups = _safe_count_query(
        db,
        """
        SELECT COUNT(*) AS count_rows
        FROM (
            SELECT content_hash
            FROM asset_hashes
            WHERE file_id IN (SELECT file_id FROM files)
              AND content_hash IS NOT NULL
              AND TRIM(content_hash) <> ''
              AND LENGTH(TRIM(content_hash)) = 64
              AND LOWER(COALESCE(status, '')) = 'ok'
            GROUP BY content_hash
            HAVING COUNT(DISTINCT file_id) > 1
        )
        """,
    )
    duplicate_rows = _safe_count_query(
        db,
        """
        SELECT COALESCE(SUM(member_count - 1), 0) AS count_rows
        FROM (
            SELECT content_hash, COUNT(DISTINCT file_id) AS member_count
            FROM asset_hashes
            WHERE file_id IN (SELECT file_id FROM files)
              AND content_hash IS NOT NULL
              AND TRIM(content_hash) <> ''
              AND LENGTH(TRIM(content_hash)) = 64
              AND LOWER(COALESCE(status, '')) = 'ok'
            GROUP BY content_hash
            HAVING COUNT(DISTINCT file_id) > 1
        )
        """,
    )
    rows = db.fetch_all(
        """
        SELECT hash_algorithm, COUNT(*) AS row_count
        FROM asset_hashes
        WHERE LOWER(COALESCE(status, '')) = 'ok'
        GROUP BY hash_algorithm
        ORDER BY row_count DESC, hash_algorithm
        """
    )
    algorithm_counts = [
        {"hash_algorithm": str(row["hash_algorithm"]), "row_count": int(row["row_count"])}
        for row in rows
    ]
    coverage = round((distinct_valid / total_files * 100.0) if total_files else 0.0, 1)
    return {
        "status": "present",
        "total_files": total_files,
        "distinct_files_with_exact_hashes": distinct_valid,
        "coverage_percent": coverage,
        "missing_or_blank_hash_rows": missing_or_blank,
        "invalid_hash_rows": invalid,
        "orphan_hash_rows": orphan,
        "failed_hash_rows": failed,
        "duplicate_hash_groups": duplicate_groups,
        "files_in_duplicate_hash_groups": duplicate_rows,
        "algorithm_counts": algorithm_counts,
        "blockers": [] if distinct_valid else ["No valid exact hashes were found."],
        "warnings": [
            "Only content_hash values that are nonblank, 64 characters long, status=ok, and attached to an existing file_id are counted as stable exact hashes."
        ],
    }


def _coverage_table(
    db: ReadOnlySQLite,
    table_name: str,
    *,
    group_sql: str,
    count_alias: str,
    status: str = "present",
) -> dict[str, Any]:
    if not _object_exists(db, table_name):
        return {"status": "missing_table", "rows": [], "warnings": [f"{table_name} is missing."]}
    rows = db.fetch_all(group_sql)
    return {
        "status": status,
        "rows": [{k: row[k] for k in row.keys()} for row in rows],
        "warnings": [],
        count_alias: _count(db, table_name),
    }


def _collect_provenance_summary(db: ReadOnlySQLite) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    if _object_exists(db, "image_tags"):
        summary["image_tags"] = [
            {
                "source": str(row["source"]),
                "tag_type": str(row["tag_type"]),
                "is_manual": int(row["is_manual"]),
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT source, tag_type, is_manual, COUNT(*) AS row_count
                FROM image_tags
                GROUP BY source, tag_type, is_manual
                ORDER BY row_count DESC, source, tag_type, is_manual
                """
            )
        ]
    else:
        summary["image_tags"] = []

    if _object_exists(db, "file_identity_links"):
        summary["file_identity_links"] = [
            {
                "source": str(row["source"]),
                "link_type": str(row["link_type"]),
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT source, link_type, COUNT(*) AS row_count
                FROM file_identity_links
                GROUP BY source, link_type
                ORDER BY row_count DESC, source, link_type
                """
            )
        ]
    else:
        summary["file_identity_links"] = []

    if _object_exists(db, "identity_aliases"):
        summary["identity_aliases"] = [
            {
                "source_root": str(row["source_root"]) if row["source_root"] is not None else None,
                "alias_type": str(row["alias_type"]) if row["alias_type"] is not None else None,
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT source_root, alias_type, COUNT(*) AS row_count
                FROM identity_aliases
                GROUP BY source_root, alias_type
                ORDER BY row_count DESC, source_root, alias_type
                """
            )
        ]
    else:
        summary["identity_aliases"] = []

    if _object_exists(db, "candidate_identity_evidence"):
        summary["candidate_identity_evidence"] = [
            {
                "evidence_status": str(row["evidence_status"]),
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT evidence_status, COUNT(*) AS row_count
                FROM candidate_identity_evidence
                GROUP BY evidence_status
                ORDER BY row_count DESC, evidence_status
                """
            )
        ]
    else:
        summary["candidate_identity_evidence"] = []

    if _object_exists(db, "face_identity_matches"):
        summary["face_identity_matches"] = [
            {
                "review_status": str(row["review_status"]),
                "match_tier": str(row["match_tier"]),
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT review_status, match_tier, COUNT(*) AS row_count
                FROM face_identity_matches
                GROUP BY review_status, match_tier
                ORDER BY row_count DESC, review_status, match_tier
                """
            )
        ]
    else:
        summary["face_identity_matches"] = []

    if _object_exists(db, "watermark_annotations"):
        summary["watermark_annotations"] = [
            {
                "tag": str(row["tag"]),
                "source": str(row["source"]),
                "status": str(row["status"]),
                "row_count": int(row["row_count"]),
            }
            for row in db.fetch_all(
                """
                SELECT tag, source, status, COUNT(*) AS row_count
                FROM watermark_annotations
                GROUP BY tag, source, status
                ORDER BY row_count DESC, tag, source, status
                """
            )
        ]
    else:
        summary["watermark_annotations"] = []
    return summary


def _production_coverage(db: ReadOnlySQLite) -> dict[str, Any]:
    files_total = _count(db, "files")
    face_total = _count(db, "face_embeddings")
    siglip_total = _count(db, "image_embeddings")
    dino_total = _count(db, "file_visual_embeddings")
    pose_run_total = _count(db, "person_pose_file_runs")
    pose_result_total = _count(db, "person_pose_results")
    pose_summary_total = _count(db, "pose_derived_file_summaries")
    pose_metrics_total = _count(db, "pose_derived_person_metrics")
    pose_regions_total = _count(db, "pose_derived_regions")
    pose_labels_total = _count(db, "pose_derived_labels")
    watermark_total = _count(db, "watermark_annotations")

    face_status = [
        {"status": str(row["status"]), "row_count": int(row["row_count"]), "with_embedding": int(row["with_blob"])}
        for row in db.fetch_all(
            """
            SELECT status, COUNT(*) AS row_count, SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END) AS with_blob
            FROM face_embeddings
            GROUP BY status
            ORDER BY row_count DESC, status
            """
        )
    ] if _object_exists(db, "face_embeddings") else []
    face_model_counts = [
        {"model": str(row["model"]), "status": str(row["status"]), "row_count": int(row["row_count"])}
        for row in db.fetch_all(
            """
            SELECT model, status, COUNT(*) AS row_count
            FROM face_embeddings
            GROUP BY model, status
            ORDER BY row_count DESC, model, status
            """
        )
    ] if _object_exists(db, "face_embeddings") else []
    siglip_status = [
        {"status": str(row["status"]), "row_count": int(row["row_count"]), "with_embedding": int(row["with_blob"])}
        for row in db.fetch_all(
            """
            SELECT status, COUNT(*) AS row_count, SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END) AS with_blob
            FROM image_embeddings
            GROUP BY status
            ORDER BY row_count DESC, status
            """
        )
    ] if _object_exists(db, "image_embeddings") else []
    siglip_model_counts = [
        {
            "model": str(row["model"]),
            "model_kind": str(row["model_kind"]) if row["model_kind"] is not None else None,
            "status": str(row["status"]),
            "row_count": int(row["row_count"]),
        }
        for row in db.fetch_all(
            """
            SELECT model, model_kind, status, COUNT(*) AS row_count
            FROM image_embeddings
            GROUP BY model, model_kind, status
            ORDER BY row_count DESC, model, model_kind, status
            """
        )
    ] if _object_exists(db, "image_embeddings") else []
    dino_status = [
        {
            "target_type": str(row["target_type"]),
            "status": str(row["status"]),
            "row_count": int(row["row_count"]),
            "with_embedding": int(row["with_blob"]),
        }
        for row in db.fetch_all(
            """
            SELECT target_type, status, COUNT(*) AS row_count, SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END) AS with_blob
            FROM file_visual_embeddings
            GROUP BY target_type, status
            ORDER BY row_count DESC, target_type, status
            """
        )
    ] if _object_exists(db, "file_visual_embeddings") else []
    dino_model_counts = [
        {
            "target_type": str(row["target_type"]),
            "model_name": str(row["model_name"]),
            "model_version": str(row["model_version"]),
            "status": str(row["status"]),
            "row_count": int(row["row_count"]),
        }
        for row in db.fetch_all(
            """
            SELECT target_type, model_name, model_version, status, COUNT(*) AS row_count
            FROM file_visual_embeddings
            GROUP BY target_type, model_name, model_version, status
            ORDER BY row_count DESC, target_type, model_name, model_version, status
            """
        )
    ] if _object_exists(db, "file_visual_embeddings") else []
    pose_status = [
        {"status": str(row["status"]), "row_count": int(row["row_count"])}
        for row in db.fetch_all(
            """
            SELECT status, COUNT(*) AS row_count
            FROM person_pose_file_runs
            GROUP BY status
            ORDER BY row_count DESC, status
            """
        )
    ] if _object_exists(db, "person_pose_file_runs") else []
    pose_result_status = [
        {"status": str(row["status"]), "row_count": int(row["row_count"])}
        for row in db.fetch_all(
            """
            SELECT status, COUNT(*) AS row_count
            FROM person_pose_results
            GROUP BY status
            ORDER BY row_count DESC, status
            """
        )
    ] if _object_exists(db, "person_pose_results") else []
    perceptual_status = [
        {
            "algorithm": str(row["algorithm"]),
            "model_version": str(row["model_version"]),
            "status": str(row["status"]),
            "row_count": int(row["row_count"]),
            "with_hash": int(row["with_hash"]),
        }
        for row in db.fetch_all(
            """
            SELECT algorithm, model_version, status, COUNT(*) AS row_count, SUM(CASE WHEN hash_hex IS NOT NULL THEN 1 ELSE 0 END) AS with_hash
            FROM perceptual_hashes
            GROUP BY algorithm, model_version, status
            ORDER BY row_count DESC, algorithm, status
            """
        )
    ] if _object_exists(db, "perceptual_hashes") else []

    return {
        "files_total": files_total,
        "exact_hashes": _hash_coverage(db),
        "face_embeddings": {
            "total_rows": face_total,
            "coverage_percent": round((face_status[0]["row_count"] / files_total * 100.0) if files_total and face_status else 0.0, 1),
            "status_counts": face_status,
            "model_counts": face_model_counts,
        },
        "siglip_embeddings": {
            "total_rows": siglip_total,
            "coverage_percent": round((siglip_status[0]["row_count"] / files_total * 100.0) if files_total and siglip_status else 0.0, 1),
            "status_counts": siglip_status,
            "model_counts": siglip_model_counts,
        },
        "dino_embeddings": {
            "total_rows": dino_total,
            "coverage_percent": round((dino_status[0]["row_count"] / files_total * 100.0) if files_total and dino_status else 0.0, 1),
            "status_counts": dino_status,
            "model_counts": dino_model_counts,
        },
        "perceptual_hashes": {
            "total_rows": _count(db, "perceptual_hashes"),
            "status_counts": perceptual_status,
        },
        "person_pose_file_runs": {
            "total_rows": pose_run_total,
            "coverage_percent": round((pose_status[0]["row_count"] / files_total * 100.0) if files_total and pose_status else 0.0, 1),
            "status_counts": pose_status,
        },
        "person_pose_results": {
            "total_rows": pose_result_total,
            "coverage_percent": round((pose_result_status[0]["row_count"] / files_total * 100.0) if files_total and pose_result_status else 0.0, 1),
            "status_counts": pose_result_status,
        },
        "pose_derived_file_summaries": {
            "total_rows": pose_summary_total,
            "coverage_percent": round((pose_summary_total / files_total * 100.0) if files_total else 0.0, 1),
            "status_counts": [
                {"status": str(row["status"]), "row_count": int(row["row_count"])}
                for row in db.fetch_all(
                    """
                    SELECT status, COUNT(*) AS row_count
                    FROM pose_derived_file_summaries
                    GROUP BY status
                    ORDER BY row_count DESC, status
                    """
                )
            ] if _object_exists(db, "pose_derived_file_summaries") else [],
        },
        "pose_derived_person_metrics": {
            "total_rows": pose_metrics_total,
            "coverage_percent": round((pose_metrics_total / files_total * 100.0) if files_total else 0.0, 1),
        },
        "pose_derived_regions": {
            "total_rows": pose_regions_total,
            "coverage_percent": round((pose_regions_total / files_total * 100.0) if files_total else 0.0, 1),
            "usable_region_groups": [
                {
                    "region_type": str(row["region_type"]),
                    "region_usable": int(row["region_usable"]),
                    "usable_for_embedding": int(row["usable_for_embedding"]),
                    "row_count": int(row["row_count"]),
                }
                for row in db.fetch_all(
                    """
                    SELECT region_type, region_usable, usable_for_embedding, COUNT(*) AS row_count
                    FROM pose_derived_regions
                    GROUP BY region_type, region_usable, usable_for_embedding
                    ORDER BY row_count DESC, region_type, region_usable, usable_for_embedding
                    """
                )
            ] if _object_exists(db, "pose_derived_regions") else [],
        },
        "pose_derived_labels": {
            "total_rows": pose_labels_total,
            "coverage_percent": round((pose_labels_total / files_total * 100.0) if files_total else 0.0, 1),
        },
        "watermark_annotations": {
            "total_rows": watermark_total,
            "coverage_percent": round((watermark_total / files_total * 100.0) if files_total else 0.0, 1),
        },
    }


def _database_artifact_contracts(db: ReadOnlySQLite) -> list[dict[str, Any]]:
    specs = [
        ("files", "table", "authoritative file inventory and per-file processing flags", ["file_id", "path", "root_name", "relative_path", "missing", "needs_metadata", "needs_face_embedding", "needs_image_embedding", "needs_tag_normalization", "face_status"], "scan/import and registration paths", "present"),
        ("roots", "table", "logical root configuration", ["root_name", "path", "role", "priority", "enabled"], "configuration and registration", "present"),
        ("asset_hashes", "table", "exact hash evidence", ["file_id", "hash_algorithm", "content_hash", "status"], "build_asset_hashes.py", "present"),
        ("asset_families", "table", "exact-hash duplicate families", ["family_type", "family_key", "representative_file_id", "member_count"], "build_asset_hashes.py", "present"),
        ("face_embeddings", "table", "InsightFace face embeddings", ["file_id", "model", "embedding_dim", "status"], "run_face_queue.py", "present"),
        ("image_embeddings", "table", "SigLIP full-image embeddings", ["file_id", "model", "model_kind", "status"], "run_image_embed_queue.py", "present"),
        ("file_visual_embeddings", "table", "DINOv3 full-image and face-primary embeddings", ["file_id", "target_type", "model_name", "model_version", "status"], "build_dinov3_visual_embeddings.py", "present"),
        ("image_tags", "table", "current flat source-folder tags", ["file_id", "tag", "tag_norm", "tag_type", "source", "is_manual"], "IG_tag_scan.py / folder-path tagging", "present"),
        ("identity_aliases", "table", "identity alias evidence", ["identity_id", "alias_text", "alias_type", "source_root", "source_path"], "build_identity_foundation.py", "present"),
        ("file_identity_links", "table", "file-to-identity links", ["file_id", "identity_id", "link_type", "source", "confidence"], "build_identity_foundation.py", "present"),
        ("candidate_identity_evidence", "table", "folder/group identity evidence", ["candidate_root", "candidate_parent_folder", "identity_id", "evidence_status"], "build_identity_foundation.py", "present"),
        ("face_identity_matches", "table", "face-to-centroid matches", ["file_id", "identity_id", "match_tier", "review_status"], "build_identity_foundation.py", "present"),
        ("person_pose_file_runs", "table", "pose file-level run status", ["file_id", "candidate_id", "status", "person_count"], "run_person_pose_production_chunk.py", "present"),
        ("person_pose_results", "table", "whole-body pose blobs and labels", ["person_instance_id", "candidate_id", "status", "pose_label", "visibility_coverage"], "run_person_pose_production_chunk.py", "present"),
        ("pose_derived_file_summaries", "table", "file-level pose summary rows", ["file_id", "candidate_id", "derivation_policy_version", "status"], "derive_pose_regions_and_coverage.py", "present"),
        ("pose_derived_person_metrics", "table", "derived per-person pose metrics", ["person_instance_id", "file_id", "candidate_id", "pose_usable"], "derive_pose_regions_and_coverage.py", "present"),
        ("pose_derived_regions", "table", "derived usable body/crop regions", ["derived_region_id", "region_type", "region_usable", "usable_for_embedding"], "derive_pose_regions_and_coverage.py", "present"),
        ("pose_derived_labels", "table", "derived pose labels", ["pose_label_id", "file_id", "candidate_id", "posture_label", "orientation_label", "crop_label"], "derive_pose_orientation_labels.py", "present"),
        ("watermark_annotations", "table", "watermark evidence and crop flags", ["file_id", "tag", "source", "status", "bbox_x", "bbox_y", "crop_safe"], "external review / manual annotation", "present"),
        ("perceptual_hashes", "table", "pHash/dHash evidence", ["file_id", "algorithm", "hash_hex", "model_version", "status"], "build_perceptual_hashes.py", "present"),
        ("perceptual_duplicate_candidates", "table", "perceptual duplicate review pairs", ["file_id_a", "file_id_b", "relationship_tier", "review_status"], "find_perceptual_duplicates.py / export_perceptual_review.py", "present"),
        ("label_sources", "table", "label provenance source registry", ["source_key", "source_type", "source_name", "policy_version"], "apply_label_provenance_step4.py", "present"),
        ("label_type_registry", "table", "label type vocabulary", ["label_type", "description", "value_semantics"], "apply_label_provenance_step4.py", "present"),
        ("person_label_assertions", "table", "append-only label assertions", ["person_instance_id", "label_type", "label_value", "assertion_status", "review_status"], "import_incremental_labels.py", "empty" if _count(db, "person_label_assertions") == 0 else "present"),
        ("v_search_files", "view", "search-oriented file projection and processing status", ["file_id", "path", "root_name", "relative_path", "search_processing_status"], "derived view", "present"),
        ("v_search_processing_gaps", "view", "gap-only search projection", ["file_id", "search_processing_status"], "derived view", "present"),
        ("v_person_label_overrides_core_wide", "view", "resolved per-file label overrides", ["person_instance_id", "file_id"], "derived view", "present"),
        ("v_person_label_history", "view", "label history view", ["origin_table", "origin_id"], "derived view", "present"),
        ("v_person_labels_resolved", "view", "resolved current label state", ["person_instance_id", "file_id"], "derived view", "present"),
        ("ig_pose_region_coverage_summaries", "table", "folder-level pose coverage summaries", ["folder_identifier", "candidate_id", "derivation_policy_version"], "derive_pose_regions_and_coverage.py", "present"),
    ]
    contracts: list[dict[str, Any]] = []
    for object_name, object_type, purpose, key_columns, producer, default_status in specs:
        exists = _object_exists(db, object_name)
        row_count = _count(db, object_name) if exists and object_type == "table" else _count(db, object_name) if exists else 0
        status = default_status
        if not exists:
            status = "missing_table" if object_type == "table" else "missing_view"
        elif object_type == "table" and row_count == 0 and default_status != "empty":
            status = "empty"
        contracts.append(
            {
                "name": object_name,
                "type": object_type,
                "exists": exists,
                "status": status,
                "row_count": row_count,
                "key_columns": key_columns,
                "purpose": purpose,
                "producer": producer,
                "columns": _table_columns(db, object_name) if exists else [],
            }
        )
    return contracts


def _processing_gap_logic(db: ReadOnlySQLite) -> dict[str, Any]:
    if not _view_exists(db, "v_search_files"):
        return {
            "status": "missing_view",
            "precedence": [],
            "search_processing_status_counts": [],
            "warnings": ["v_search_files is missing."],
        }
    sql = db.fetch_one("SELECT sql FROM sqlite_schema WHERE type='view' AND name='v_search_files'")
    sql_text = str(sql["sql"]) if sql and sql.get("sql") else ""
    precedence = [
        {"search_processing_status": "source_missing", "condition": "files.missing = 1"},
        {"search_processing_status": "missing_pose_summary", "condition": "pose_derived_file_summaries row absent"},
        {"search_processing_status": "face_only_human", "condition": "person_count = 0 and human_present_combined = 1"},
        {"search_processing_status": "no_pose_person", "condition": "person_count = 0"},
        {"search_processing_status": "ready", "condition": "all of the above absent"},
    ]
    rows = db.fetch_all(
        """
        SELECT search_processing_status, COUNT(*) AS row_count
        FROM v_search_processing_gaps
        GROUP BY search_processing_status
        ORDER BY row_count DESC, search_processing_status
        """
    ) if _view_exists(db, "v_search_processing_gaps") else []
    status_counts = [
        {"search_processing_status": str(row["search_processing_status"]), "row_count": int(row["row_count"])}
        for row in rows
    ]
    return {
        "status": "present",
        "v_search_files_sql_preview": _sql_preview(sql_text),
        "v_search_processing_gaps_sql_preview": _sql_preview(
            db.fetch_one("SELECT sql FROM sqlite_schema WHERE type='view' AND name='v_search_processing_gaps'").get("sql")
            if _view_exists(db, "v_search_processing_gaps") else ""
        ),
        "precedence": precedence,
        "search_processing_status_counts": status_counts,
        "explanation": (
            "v_search_processing_gaps is a thin WHERE-filter over v_search_files. "
            "The view reports missing_pose_summary whenever pose_derived_file_summaries has no row for a file, "
            "even if face, SigLIP, and DINO embeddings are also absent. This is a legacy view-precedence artifact and must not be used to schedule a pose job. "
            "The current needs_* file flags are advisory; derived artifact rows determine the gap state."
        ),
        "workflow_decision": "pose_deferred",
    }


def _latest_file_ids(db: ReadOnlySQLite, limit: int) -> list[int]:
    bounded_limit = max(0, min(int(limit), MAX_LATEST_FILE_LIMIT))
    if bounded_limit == 0 or not _table_exists(db, "files"):
        return []
    rows = db.fetch_all(
        "SELECT file_id FROM files ORDER BY file_id DESC LIMIT ?",
        (bounded_limit,),
    )
    return [int(row["file_id"]) for row in rows]


def _case_study(
    db: ReadOnlySQLite,
    file_ids: Sequence[int],
    *,
    selection_source: str = "explicit_file_ids",
    selection_limit: int | None = None,
) -> dict[str, Any]:
    ids = [int(file_id) for file_id in file_ids]
    if not ids:
        return {
            "selection_source": selection_source,
            "selection_limit": selection_limit,
            "requested_file_ids": [],
            "rows": [],
            "artifact_gap_matrix": [],
            "artifact_gap_summary": [],
            "warnings": [],
        }
    placeholders = ",".join("?" for _ in ids)
    files_columns = set(_table_columns(db, "files"))
    table_columns = {
        table: set(_table_columns(db, table))
        for table in (
            "asset_hashes",
            "face_embeddings",
            "image_embeddings",
            "file_visual_embeddings",
            "image_regions",
            "region_embeddings",
            "file_identity_links",
            "image_tags",
            "watermark_annotations",
            "perceptual_hashes",
            "pose_derived_file_summaries",
            "person_pose_file_runs",
            "pose_derived_person_metrics",
            "pose_derived_regions",
            "pose_derived_labels",
        )
    }

    def file_column(name: str, fallback: str = "NULL") -> str:
        return f"f.{name}" if name in files_columns else fallback

    def required_column(table: str, alias: str, column: str, predicate: str) -> str:
        return predicate.format(alias=alias, column=column) if column in table_columns[table] else "0"

    def optional_column(table: str, alias: str, column: str, predicate: str) -> str:
        return predicate.format(alias=alias, column=column) if column in table_columns[table] else "1"

    def artifact_state_sql(table: str, alias: str, valid_predicate: str) -> str:
        if not _table_exists(db, table) or "file_id" not in table_columns[table]:
            return "'unavailable'"
        row_scope = f"{alias}.file_id = f.file_id"
        return (
            "CASE "
            f"WHEN EXISTS(SELECT 1 FROM {table} {alias} WHERE {row_scope} AND ({valid_predicate})) THEN 'valid_present' "
            f"WHEN EXISTS(SELECT 1 FROM {table} {alias} WHERE {row_scope}) THEN 'row_present_unvalidated' "
            "ELSE 'missing' END"
        )

    exact_hash_valid = " AND ".join(
        [
            required_column("asset_hashes", "ah", "hash_algorithm", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'sha256'"),
            required_column("asset_hashes", "ah", "content_hash", "LENGTH(TRIM(COALESCE({alias}.{column}, ''))) = 64"),
            required_column("asset_hashes", "ah", "content_hash", "TRIM({alias}.{column}) NOT GLOB '*[^0-9A-Fa-f]*'"),
            required_column("asset_hashes", "ah", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'ok'"),
        ]
    )
    face_valid = " AND ".join(
        [
            required_column("face_embeddings", "fe", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'face_found'"),
            required_column("face_embeddings", "fe", "embedding", "LENGTH({alias}.{column}) > 0"),
            required_column("face_embeddings", "fe", "model", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("face_embeddings", "fe", "embedding_dim", "COALESCE({alias}.{column}, 0) > 0"),
        ]
    )
    siglip_valid = " AND ".join(
        [
            required_column("image_embeddings", "ie", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'embedded'"),
            required_column("image_embeddings", "ie", "embedding", "LENGTH({alias}.{column}) > 0"),
            required_column("image_embeddings", "ie", "model", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("image_embeddings", "ie", "embedding_dim", "COALESCE({alias}.{column}, 0) > 0"),
        ]
    )
    dino_valid = " AND ".join(
        [
            required_column("file_visual_embeddings", "fve", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'embedded'"),
            required_column("file_visual_embeddings", "fve", "embedding", "LENGTH({alias}.{column}) > 0"),
            required_column("file_visual_embeddings", "fve", "model_name", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("file_visual_embeddings", "fve", "model_version", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("file_visual_embeddings", "fve", "target_type", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'full_image'"),
            optional_column("file_visual_embeddings", "fve", "embedding_dim", "COALESCE({alias}.{column}, 0) > 0"),
        ]
    )
    identity_valid = " AND ".join(
        [
            required_column("file_identity_links", "fil", "identity_id", "{alias}.{column} IS NOT NULL"),
            required_column("file_identity_links", "fil", "link_type", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("file_identity_links", "fil", "source", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
        ]
    )
    tag_value_column = "tag_norm" if "tag_norm" in table_columns["image_tags"] else "tag"
    tag_valid = " AND ".join(
        [
            required_column("image_tags", "it", tag_value_column, "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("image_tags", "it", "source", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("image_tags", "it", "tag_type", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
        ]
    )
    watermark_valid = " AND ".join(
        [
            required_column("watermark_annotations", "wa", "tag", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("watermark_annotations", "wa", "source", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("watermark_annotations", "wa", "status", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
        ]
    )
    image_region_valid_parts = [
        required_column("image_regions", "ir", "region_type", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) IN ('person', 'full_person', 'upper_body', 'torso', 'legs')"),
    ]
    if "region_usable" in table_columns["image_regions"]:
        image_region_valid_parts.append("COALESCE(ir.region_usable, 0) = 1")
    elif {"bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2"}.issubset(table_columns["image_regions"]):
        image_region_valid_parts.extend(["ir.bbox_x2 > ir.bbox_x1", "ir.bbox_y2 > ir.bbox_y1"])
    else:
        image_region_valid_parts.append("0")
    if {"crop_width", "crop_height"}.issubset(table_columns["image_regions"]):
        image_region_valid_parts.extend(["COALESCE(ir.crop_width, 0) > 0", "COALESCE(ir.crop_height, 0) > 0"])
    image_region_valid_parts.extend(
        [
            optional_column("image_regions", "ir", "detector_model", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("image_regions", "ir", "detector_version", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
        ]
    )
    image_region_valid = " AND ".join(image_region_valid_parts)
    perceptual_valid = " AND ".join(
        [
            required_column("perceptual_hashes", "ph", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'ok'"),
            required_column("perceptual_hashes", "ph", "hash_hex", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("perceptual_hashes", "ph", "algorithm", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            required_column("perceptual_hashes", "ph", "model_version", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
        ]
    )
    generic_region_state_sql = "'unavailable'"
    region_columns = table_columns["region_embeddings"]
    image_region_columns = table_columns["image_regions"]
    region_valid = " AND ".join(
        [
            required_column("region_embeddings", "re", "status", "LOWER(TRIM(COALESCE({alias}.{column}, ''))) = 'embedded'"),
            required_column("region_embeddings", "re", "embedding", "LENGTH({alias}.{column}) > 0"),
            required_column("region_embeddings", "re", "model_name", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("region_embeddings", "re", "model_version", "TRIM(COALESCE({alias}.{column}, '')) <> ''"),
            optional_column("region_embeddings", "re", "embedding_dim", "COALESCE({alias}.{column}, 0) > 0"),
        ]
    )
    if _table_exists(db, "region_embeddings") and "file_id" in region_columns:
        generic_region_state_sql = artifact_state_sql("region_embeddings", "re", region_valid)
    elif (
        _table_exists(db, "region_embeddings")
        and _table_exists(db, "image_regions")
        and "region_id" in region_columns
        and "region_id" in image_region_columns
        and "file_id" in image_region_columns
    ):
        generic_region_state_sql = (
            "CASE "
            "WHEN EXISTS(SELECT 1 FROM image_regions ire JOIN region_embeddings re ON re.region_id = ire.region_id "
            f"WHERE ire.file_id = f.file_id AND ({region_valid})) THEN 'valid_present' "
            "WHEN EXISTS(SELECT 1 FROM image_regions ire JOIN region_embeddings re ON re.region_id = ire.region_id "
            "WHERE ire.file_id = f.file_id) THEN 'row_present_unvalidated' "
            "ELSE 'missing' END"
        )
    gap_status_sql = "COALESCE(g.search_processing_status, 'ready')" if _view_exists(db, "v_search_processing_gaps") else "'unavailable'"
    gap_join_sql = "LEFT JOIN v_search_processing_gaps AS g ON g.file_id = f.file_id" if _view_exists(db, "v_search_processing_gaps") else ""
    query = f"""
        SELECT
            f.file_id,
            {file_column('root_name')} AS root_name,
            {file_column('relative_path')} AS relative_path,
            {file_column('path')} AS path,
            {file_column('size_bytes')} AS size_bytes,
            {file_column('mtime_ns')} AS mtime_ns,
            {file_column('read_error')} AS read_error,
            {file_column('width')} AS width,
            {file_column('height')} AS height,
            {file_column('needs_metadata')} AS needs_metadata,
            {file_column('needs_face_embedding')} AS needs_face_embedding,
            {file_column('needs_image_embedding')} AS needs_image_embedding,
            {file_column('needs_tag_normalization')} AS needs_tag_normalization,
            {gap_status_sql} AS search_processing_status,
            {artifact_state_sql('asset_hashes', 'ah', exact_hash_valid)} AS exact_hash_state,
            {artifact_state_sql('face_embeddings', 'fe', face_valid)} AS face_embedding_state,
            {artifact_state_sql('image_embeddings', 'ie', siglip_valid)} AS siglip_state,
            {artifact_state_sql('file_visual_embeddings', 'fve', dino_valid)} AS dino_state,
            {artifact_state_sql('file_identity_links', 'fil', identity_valid)} AS identity_link_state,
            {artifact_state_sql('image_tags', 'it', tag_valid)} AS tag_state,
            {artifact_state_sql('watermark_annotations', 'wa', watermark_valid)} AS watermark_state,
            {artifact_state_sql('image_regions', 'ir', image_region_valid)} AS body_crop_state,
            {generic_region_state_sql} AS generic_region_embedding_state,
            {artifact_state_sql('perceptual_hashes', 'ph', perceptual_valid)} AS perceptual_hash_state
        FROM files AS f
        {gap_join_sql}
        WHERE f.file_id IN ({placeholders})
    """
    rows_by_id = {int(row["file_id"]): row for row in db.fetch_all(query, ids)}
    rows = [rows_by_id[file_id] for file_id in ids if file_id in rows_by_id]
    row_payloads: list[dict[str, Any]] = []
    artifact_gap_matrix: list[dict[str, Any]] = []
    for row in rows:
        needs_metadata = int(row["needs_metadata"]) if row["needs_metadata"] is not None else None
        exact_hash_state = str(row["exact_hash_state"])
        face_embedding_state = str(row["face_embedding_state"])
        siglip_state = str(row["siglip_state"])
        dino_state = str(row["dino_state"])
        identity_link_state = str(row["identity_link_state"])
        tag_state = str(row["tag_state"])
        watermark_state = str(row["watermark_state"])
        body_crop_state = str(row["body_crop_state"])
        generic_region_embedding_state = str(row["generic_region_embedding_state"])
        perceptual_hash_state = str(row["perceptual_hash_state"])
        read_error = str(row["read_error"]) if row["read_error"] else None
        dimensions_available = "width" in files_columns and "height" in files_columns
        dimensions_known = dimensions_available and (row["width"] or 0) > 0 and (row["height"] or 0) > 0
        basic_metadata_available = "size_bytes" in files_columns and "mtime_ns" in files_columns
        basic_metadata_known = basic_metadata_available and row["size_bytes"] is not None and row["mtime_ns"] is not None
        decode_validation_state = (
            "unavailable"
            if not dimensions_available and "read_error" not in files_columns
            else "valid_present"
            if not read_error and dimensions_known
            else "row_present_unvalidated"
        )
        dimensions_basic_metadata_state = (
            "unavailable"
            if not dimensions_available and not basic_metadata_available
            else "valid_present"
            if dimensions_known
            else "row_present_unvalidated"
            if basic_metadata_known
            else "missing"
        )
        global_image_embedding_state = (
            "valid_present"
            if "valid_present" in {siglip_state, dino_state}
            else "row_present_unvalidated"
            if "row_present_unvalidated" in {siglip_state, dino_state}
            else "unavailable"
            if siglip_state == dino_state == "unavailable"
            else "missing"
        )
        outfit_evidence_state = (
            "row_present_unvalidated"
            if generic_region_embedding_state in {"valid_present", "row_present_unvalidated"}
            else generic_region_embedding_state
        )
        setting_evidence_state = (
            "row_present_unvalidated"
            if global_image_embedding_state in {"valid_present", "row_present_unvalidated"}
            else global_image_embedding_state
        )
        artifact_gap_matrix.append(
            {
                "file_id": int(row["file_id"]),
                "relative_path": str(row["relative_path"]) if row["relative_path"] is not None else None,
                "exact_hash_state": exact_hash_state,
                "decode_validation_state": decode_validation_state,
                "dimensions_basic_metadata_state": dimensions_basic_metadata_state,
                "metadata_exif_state": "unavailable",
                "face_detection_state": face_embedding_state,
                "face_embedding_state": face_embedding_state,
                "siglip_state": siglip_state,
                "dino_state": dino_state,
                "global_image_embedding_state": global_image_embedding_state,
                "outfit_evidence_state": outfit_evidence_state,
                "setting_evidence_state": setting_evidence_state,
                "body_crop_state": body_crop_state,
                "tag_state": tag_state,
                "identity_link_state": identity_link_state,
                "watermark_state": watermark_state,
                "nsfw_state": "unavailable",
                "blur_state": "unavailable",
                "quality_state": "unavailable",
                "aesthetic_state": "unavailable",
                "other_proven_artifacts": ["perceptual_hash"] if perceptual_hash_state == "valid_present" else [],
                "perceptual_hash_state": perceptual_hash_state,
                "pose_summary_state": "legacy_view_precedence_artifact_ignored",
                "pose_scheduling_state": "historical_quarantined_not_scheduled",
                "legacy_processing_status": str(row["search_processing_status"]),
            }
        )
        artifact_validity = artifact_gap_matrix[-1]
        completion_qualified = {
            key.removesuffix("_state"): value == "valid_present"
            for key, value in artifact_validity.items()
            if key.endswith("_state") and value in {"valid_present", "row_present_unvalidated", "missing", "unavailable"}
        }
        row_payloads.append(
            {
                "file_id": int(row["file_id"]),
                "root_name": str(row["root_name"]),
                "relative_path": str(row["relative_path"]) if row["relative_path"] is not None else None,
                "path": _redact_text(str(row["path"])) if row["path"] is not None else None,
                "size_bytes": int(row["size_bytes"]) if row["size_bytes"] is not None else None,
                "mtime_ns": int(row["mtime_ns"]) if row["mtime_ns"] is not None else None,
                "needs_metadata": needs_metadata,
                "needs_face_embedding": int(row["needs_face_embedding"]) if row["needs_face_embedding"] is not None else None,
                "needs_image_embedding": int(row["needs_image_embedding"]) if row["needs_image_embedding"] is not None else None,
                "needs_tag_normalization": int(row["needs_tag_normalization"]) if row["needs_tag_normalization"] is not None else None,
                "search_processing_status": str(row["search_processing_status"]),
                "artifact_presence": {
                    "exact_hash": exact_hash_state not in {"missing", "unavailable"},
                    "face_embeddings": face_embedding_state not in {"missing", "unavailable"},
                    "siglip_embeddings": siglip_state not in {"missing", "unavailable"},
                    "dino_embeddings": dino_state not in {"missing", "unavailable"},
                    "identity_links": identity_link_state not in {"missing", "unavailable"},
                    "image_tags": tag_state not in {"missing", "unavailable"},
                    "watermark_annotations": watermark_state not in {"missing", "unavailable"},
                    "image_regions": body_crop_state not in {"missing", "unavailable"},
                    "region_embeddings": generic_region_embedding_state not in {"missing", "unavailable"},
                    "perceptual_hashes": perceptual_hash_state not in {"missing", "unavailable"},
                },
                "artifact_validity": artifact_validity,
                "completion_qualified": completion_qualified,
                "artifact_gap": artifact_gap_matrix[-1],
            }
        )
    gap_fields = [
        "exact_hash_state",
        "decode_validation_state",
        "dimensions_basic_metadata_state",
        "metadata_exif_state",
        "face_embedding_state",
        "body_crop_state",
        "global_image_embedding_state",
        "outfit_evidence_state",
        "setting_evidence_state",
        "watermark_state",
        "blur_state",
        "quality_state",
        "nsfw_state",
        "identity_link_state",
        "tag_state",
        "perceptual_hash_state",
    ]
    artifact_gap_summary = [
        {
            "artifact": field.removesuffix("_state"),
            "states": [
                {"state": state, "file_count": count}
                for state, count in sorted(Counter(str(row[field]) for row in artifact_gap_matrix).items())
            ],
        }
        for field in gap_fields
    ]
    return {
        "selection_source": selection_source,
        "selection_limit": selection_limit,
        "requested_file_ids": ids,
        "rows": row_payloads,
        "artifact_gap_matrix": artifact_gap_matrix,
        "artifact_gap_summary": artifact_gap_summary,
        "warnings": [],
    }


def _stage_table() -> list[dict[str, Any]]:
    return [
        {
            "stage": "exact hash",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "accepted",
            "workflow_decision": "include",
            "evidence": "asset_hashes, asset_families, and asset_family_members are populated; exact-hash coverage is measured separately and is not assumed to be complete for every file.",
            "notes": "Use for duplicate detection and relocation identity evidence.",
        },
        {
            "stage": "metadata / filesystem scan",
            "implementation_status": "present",
            "production_population": "partial",
            "current_runnability": "mixed",
            "output_quality": "mixed",
            "workflow_decision": "include",
            "evidence": "scan_library_incremental.py exists; IG_tag_scan.py exports ig_folder_index.json/xlsx; current production source metadata sits in image_tags and the external folder index export.",
            "notes": "Windows Properties/ExifTool evidence exists in the IG index export, not as a production observation table.",
        },
        {
            "stage": "face detection",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "mixed",
            "workflow_decision": "include",
            "evidence": "face_embeddings has 715,249 rows with buffalo_l model and a mix of face_found/no_face/read_error statuses.",
            "notes": "Buffalo-L remains the approved persisted face pipeline.",
        },
        {
            "stage": "face crop SigLIP2",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "accepted",
            "workflow_decision": "include",
            "evidence": "image_embeddings and face-crop region embeddings are populated; build_face_crop_embeddings.py uses google/siglip2-so400m-patch14-384.",
            "notes": "Face crop embeddings are approved person-related evidence.",
        },
        {
            "stage": "full-image SigLIP2",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "accepted",
            "workflow_decision": "include",
            "evidence": "image_embeddings contains 688,673 rows for google/siglip2-so400m-patch14-384 with embedded/read_error states.",
            "notes": "Approved global-image embedding surface.",
        },
        {
            "stage": "DINOv3 embeddings",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "accepted",
            "workflow_decision": "include",
            "evidence": "file_visual_embeddings contains 711,914 rows for facebook/dinov3-vitl16-pretrain-lvd1689m.",
            "notes": "Approved global-image embedding surface.",
        },
        {
            "stage": "perceptual hashes",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "accepted",
            "workflow_decision": "include",
            "evidence": "perceptual_hashes contains 1,430,498 rows with phash64/dhash64 ok and decode_error statuses.",
            "notes": "Useful for duplicate review, not the same as exact hashes.",
        },
        {
            "stage": "identity foundation",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "mixed",
            "workflow_decision": "include",
            "evidence": "identities, identity_aliases, identity_centroids, file_identity_links, face_identity_matches, and candidate_identity_evidence are populated.",
            "notes": "Identity evidence exists, but provenance is still folder/handle heavy and mostly unreviewed.",
        },
        {
            "stage": "RTMW / YOLO pose pipeline",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "historical_or_quarantined",
            "output_quality": "mixed_unreviewed",
            "workflow_decision": "defer",
            "evidence": "person_pose_file_runs, person_pose_results, pose_derived_file_summaries, pose_derived_person_metrics, pose_derived_regions, and pose_derived_labels are populated.",
            "notes": "Historical evidence only. Do not treat pose rows as approved future workflow completion evidence. missing_pose_summary is a legacy precedence artifact and must not schedule a pose job.",
        },
        {
            "stage": "pose label preview / review",
            "implementation_status": "present",
            "production_population": "historical_only",
            "current_runnability": "historical_or_quarantined",
            "output_quality": "mixed_unreviewed",
            "workflow_decision": "defer",
            "evidence": "preview and export scripts exist for pose labels and review sheets.",
            "notes": "Historical tools only; not active pipeline stages.",
        },
        {
            "stage": "label provenance import",
            "implementation_status": "present",
            "production_population": "populated",
            "current_runnability": "verified",
            "output_quality": "mixed",
            "workflow_decision": "include",
            "evidence": "apply_label_provenance_step4.py and import_incremental_labels.py exist as append-only provenance writers.",
            "notes": "This is the current pattern for file/person-level manual assertions.",
        },
        {
            "stage": "VLM visible-only pilot",
            "implementation_status": "present",
            "production_population": "empty",
            "current_runnability": "verified",
            "output_quality": "experimental",
            "workflow_decision": "defer",
            "evidence": "VLM_Visible_Only_Pilot_Step_6 is read-only and explicitly says it does not touch SQLite.",
            "notes": "Provisional only; not imported into production provenance tables.",
        },
        {
            "stage": "legacy full-library scan",
            "implementation_status": "present",
            "production_population": "historical_only",
            "current_runnability": "historical_or_broken",
            "output_quality": "mixed",
            "workflow_decision": "exclude",
            "evidence": "scan_library_incremental.py creates/mutates SQLite tables directly.",
            "notes": "Historical import path; not part of the intended incremental workflow.",
        },
    ]


def _incremental_sequence() -> list[str]:
    return [
        "1. Controlled registration under an approved logical root with no model execution.",
        "2. Cheap filesystem validation: root containment, path normalization, size, mtime, and supported extension checks.",
        "3. Persist or confirm exact hashes only when required for duplicate detection or later exact-match reuse.",
        "4. EXIF / Windows Properties extraction where useful, using the existing IG folder index path rather than a new blind scanner.",
        "5. Approved face detection, face crops, and face embeddings.",
        "6. Approved body crops or body embeddings only if a non-pose producer and storage contract are separately verified; otherwise leave the stage unresolved.",
        "7. SigLIP, DINO, or other validated global embeddings with proven storage contracts.",
        "8. Only scores with verified producers and storage contracts.",
        "9. Metadata / tag normalization, including preserving source-folder observations and provenance splits.",
        "10. Identity/style review and provenance imports, using append-only assertion tables and review sheets.",
        "11. Manual group labels with per-file exceptions and browser-side proposals kept separate from truth.",
    ]


def _unresolved_questions() -> list[str]:
    return [
        "Should image_tags remain the production source-folder tag store, or should it later become a migration source for canonical tags?",
        "Should missing_pose_summary stay in the legacy view at all, or should the search view expose more granular missing-artifact precedence without implying a pose job?",
        "Should needs_image_embedding eventually be retired or recalculated from the actual SigLIP/DINO tables?",
        "Which existing provenance tables should absorb future folder/global annotation proposals without inventing duplicate concepts?",
        "Can the body-position review path rely entirely on manual group labels and per-file corrections without reintroducing a pose pipeline?",
    ]


def _ig_folder_index_summary(ig_folder_index_path: str | Path | None) -> dict[str, Any]:
    if not ig_folder_index_path:
        return {"status": "not_supplied", "path": None, "warnings": ["IG folder index path not supplied."]}
    path = Path(ig_folder_index_path)
    if not path.exists():
        return {
            "status": "missing",
            "path": _redact_path(path),
            "warnings": [f"IG folder index not found: {_redact_path(path)}"],
        }
    payload = json.loads(path.read_text(encoding="utf-8"))
    folders = payload.get("folders", []) or []
    metadata_field_keys = sorted({key for folder in folders for key in (folder.get("metadata_fields") or {}).keys()})
    stats = payload.get("statistics", {}) or {}
    return {
        "status": "present",
        "path": _redact_path(path),
        "schema_version": payload.get("schema_version"),
        "generated_at_utc": payload.get("generated_at_utc"),
        "folder_count": len(folders),
        "supported_image_count": stats.get("supported_image_count"),
        "metadata_rows": stats.get("metadata_rows"),
        "metadata_matched_images": stats.get("metadata_matched_images"),
        "folders_with_direct_tags": stats.get("folders_with_direct_tags"),
        "total_direct_tagged_images": stats.get("total_direct_tagged_images"),
        "total_videos_skipped": stats.get("total_videos_skipped"),
        "metadata_field_keys": metadata_field_keys,
        "exiftool_path": _redact_text(str(stats.get("exiftool_path"))) if stats.get("exiftool_path") else None,
        "sample_folder_fields": folders[0].get("metadata_fields") if folders else {},
    }


def collect_inventory(
    db: ReadOnlySQLite,
    *,
    repo_root: str | Path,
    scripts_root: str | Path | None = None,
    pose_pipeline_root: str | Path | None = None,
    hf_cache_root: str | Path | None = None,
    ig_folder_index_path: str | Path | None = None,
    case_file_ids: Sequence[int] = (),
    latest_file_limit: int = 25,
) -> dict[str, Any]:
    repo_root_path = Path(repo_root)
    schema = schema_summary(db)
    script_inventory = discover_script_inventory(scripts_root)
    model_inventory = discover_model_artifacts(scripts_root, pose_pipeline_root, hf_cache_root)
    provenance = _collect_provenance_summary(db)
    coverage = _production_coverage(db)
    contracts = _database_artifact_contracts(db)
    gap_logic = _processing_gap_logic(db)
    explicit_case_ids = list(dict.fromkeys(int(file_id) for file_id in case_file_ids))
    bounded_latest_limit = max(0, min(int(latest_file_limit), MAX_LATEST_FILE_LIMIT))
    selected_file_ids = explicit_case_ids or _latest_file_ids(db, bounded_latest_limit)
    case_study = _case_study(
        db,
        selected_file_ids,
        selection_source="explicit_file_ids" if explicit_case_ids else "latest_registered_files",
        selection_limit=None if explicit_case_ids else bounded_latest_limit,
    )
    capability_inventory = _capability_inventory(db, script_inventory, model_inventory)
    inventory = {
        "inventory_type": "model_pipeline_inventory",
        "generated_at": _utc_now(),
        "database": {
            "db_path": _redact_path(db.db_path),
            "query_only": db.is_query_only(),
            "schema_counts": schema["counts"],
        },
        "paths": {
            "repo_root": _redact_path(repo_root_path),
            "scripts_root": _redact_path(scripts_root) if scripts_root else None,
            "pose_pipeline_root": _redact_path(pose_pipeline_root) if pose_pipeline_root else None,
            "hf_cache_root": _redact_path(hf_cache_root) if hf_cache_root else None,
        },
        "ig_folder_index": _ig_folder_index_summary(ig_folder_index_path),
        "script_inventory": script_inventory,
        "model_inventory": model_inventory,
        "capability_inventory": capability_inventory,
        "provenance": provenance,
        "database_artifact_contracts": contracts,
        "production_coverage": coverage,
        "case_study": case_study,
        "processing_gap_logic": gap_logic,
        "stage_table": _stage_table(),
        "proposed_incremental_sequence": _incremental_sequence(),
        "unresolved_questions": _unresolved_questions(),
    }
    return inventory


def _markdown_rows(rows: Iterable[dict[str, Any]], columns: Sequence[str]) -> list[str]:
    items = list(rows)
    if not items:
        return ["- none"]
    header = "| " + " | ".join(columns) + " |"
    divider = "| " + " | ".join("---" for _ in columns) + " |"
    lines = [header, divider]
    for row in items:
        values = []
        for column in columns:
            value = row.get(column)
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=True, separators=(",", ":"), default=str)
            values.append(_redact_text(str(value)) if value is not None else "")
        lines.append("| " + " | ".join(values) + " |")
    return lines


def _format_yes_no(value: Any) -> str:
    if value in (True, 1, "1", "yes", "true", "present"):
        return "yes"
    if value in (False, 0, "0", "no", "false"):
        return "no"
    return str(value)


def render_markdown(inventory: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Model Pipeline Inventory",
        "",
        f"- generated_at: `{inventory.get('generated_at')}`",
        f"- database: `{_redact_text(str(inventory.get('database', {}).get('db_path'))) if inventory.get('database', {}).get('db_path') is not None else None}`",
        f"- query_only: `{inventory.get('database', {}).get('query_only')}`",
        f"- scripts_root: `{_redact_text(str(inventory.get('paths', {}).get('scripts_root'))) if inventory.get('paths', {}).get('scripts_root') is not None else None}`",
        f"- pose_pipeline_root: `{_redact_text(str(inventory.get('paths', {}).get('pose_pipeline_root'))) if inventory.get('paths', {}).get('pose_pipeline_root') is not None else None}`",
        f"- hf_cache_root: `{_redact_text(str(inventory.get('paths', {}).get('hf_cache_root'))) if inventory.get('paths', {}).get('hf_cache_root') is not None else None}`",
        "",
        "## Current Evidence Snapshot",
        "",
        f"- tables: `{inventory.get('database', {}).get('schema_counts', {}).get('table', 0)}`",
        f"- views: `{inventory.get('database', {}).get('schema_counts', {}).get('view', 0)}`",
        f"- scripts discovered: `{inventory.get('script_inventory', {}).get('counts', {}).get('total_count', 0)}`",
        f"- executable scripts: `{inventory.get('script_inventory', {}).get('counts', {}).get('executable_script_count', 0)}`",
        f"- classified executables: `{inventory.get('script_inventory', {}).get('counts', {}).get('classified_executable_count', 0)}`",
        f"- unknown executables: `{inventory.get('script_inventory', {}).get('counts', {}).get('unknown_executable_count', 0)}`",
        f"- documentation/reference files: `{inventory.get('script_inventory', {}).get('counts', {}).get('documentation_count', 0)}`",
        f"- excluded reference files: `{inventory.get('script_inventory', {}).get('counts', {}).get('excluded_file_count', 0)}`",
        f"- unreadable files: `{inventory.get('script_inventory', {}).get('counts', {}).get('unreadable_file_count', 0)}`",
        f"- direct SQLite writers: `{inventory.get('script_inventory', {}).get('counts', {}).get('direct_sqlite_writer_count', 0)}`",
        f"- source/EXIF mutators: `{inventory.get('script_inventory', {}).get('counts', {}).get('source_mutator_count', 0)}`",
        f"- unsafe writer or source mutator scripts: `{inventory.get('script_inventory', {}).get('counts', {}).get('unsafe_writer_or_source_mutator_count', 0)}`",
        f"- logical capabilities: `{inventory.get('script_inventory', {}).get('grouping', {}).get('logical_capability_count', 0)}`",
        f"- script variants: `{inventory.get('script_inventory', {}).get('grouping', {}).get('script_variant_count', 0)}`",
        f"- duplicate script groups: `{inventory.get('script_inventory', {}).get('grouping', {}).get('duplicate_script_group_count', 0)}`",
        f"- configuration files: `{inventory.get('script_inventory', {}).get('counts', {}).get('configuration_count', 0)}`",
        f"- unknown relevant files: `{inventory.get('script_inventory', {}).get('counts', {}).get('unknown_relevant_count', 0)}`",
        f"- model artifact files: `{inventory.get('model_inventory', {}).get('summary', {}).get('artifact_file_count', 0)}`",
        f"- unique logical models: `{inventory.get('model_inventory', {}).get('summary', {}).get('unique_logical_model_count', 0)}`",
        f"- case file ids requested: `{len(inventory.get('case_study', {}).get('requested_file_ids', []))}`",
        "",
        "## IG Folder Index",
        "",
    ]
    ig = inventory.get("ig_folder_index", {})
    if ig.get("status") == "present":
        lines.extend(
            [
                f"- path: `{ig.get('path')}`",
                f"- schema_version: `{ig.get('schema_version')}`",
                f"- folder_count: `{ig.get('folder_count')}`",
                f"- supported_image_count: `{ig.get('supported_image_count')}`",
                f"- metadata_rows: `{ig.get('metadata_rows')}`",
                f"- metadata_matched_images: `{ig.get('metadata_matched_images')}`",
                f"- folders_with_direct_tags: `{ig.get('folders_with_direct_tags')}`",
                f"- total_direct_tagged_images: `{ig.get('total_direct_tagged_images')}`",
                f"- metadata_field_keys: `{', '.join(ig.get('metadata_field_keys') or [])}`",
            ]
        )
    else:
        lines.append(f"- status: `{ig.get('status', 'not_supplied')}`")
        for warning in ig.get("warnings", []) or []:
            lines.append(f"- warning: {warning}")

    lines.extend(["", "## Scripts And Workflows", ""])
    script_inventory = inventory.get("script_inventory", {})
    if script_inventory.get("status"):
        lines.append(f"- status: `{script_inventory.get('status')}`")
    lines.append(f"- scope_mode: `{script_inventory.get('scope_mode')}`")
    for warning in script_inventory.get("warnings", []) or []:
        lines.append(f"- warning: {warning}")
    script_rows = inventory.get("script_inventory", {}).get("entries", [])
    lines.extend(
        _markdown_rows(
            [
                {
                    "path": row.get("path"),
                    "kind": row.get("kind"),
                    "category": row.get("category"),
                    "capability_ids": ", ".join(row.get("capability_ids") or []),
                    "stage": row.get("approximate_stage"),
                    "recommended_status": row.get("recommended_status"),
                    "provider": row.get("provider"),
                    "model": row.get("model"),
                    "args": ", ".join(row.get("command_line_arguments") or []),
                    "db_reads": ", ".join(row.get("sqlite_tables_read") or []),
                    "db_writes": ", ".join(row.get("db_writes") or []),
                    "source_risk": row.get("source_image_mutation_risk"),
                    "confidence": row.get("classification_confidence"),
                }
                for row in script_rows
            ],
            ["path", "kind", "category", "capability_ids", "stage", "recommended_status", "provider", "model", "args", "db_reads", "db_writes", "source_risk", "confidence"],
        )
    )

    lines.extend(["", "## Models And Providers", ""])
    model_inventory = inventory.get("model_inventory", {})
    if model_inventory.get("status"):
        lines.append(f"- status: `{model_inventory.get('status')}`")
    lines.append(f"- discovery_mode: `{model_inventory.get('discovery_mode')}`")
    for warning in model_inventory.get("warnings", []) or []:
        lines.append(f"- warning: {warning}")
    summary = model_inventory.get("summary", {})
    lines.extend(
        [
            f"- unique_logical_models: `{summary.get('unique_logical_model_count')}`",
            f"- artifact_files: `{summary.get('artifact_file_count')}`",
            f"- weight_files: `{summary.get('weight_file_count')}`",
            f"- config_files: `{summary.get('config_file_count')}`",
            f"- preprocessor_files: `{summary.get('preprocessor_file_count')}`",
            f"- duplicate_copy_groups: `{summary.get('duplicate_copy_group_count')}`",
        ]
    )
    if summary.get("duplicate_copy_groups"):
        lines.extend(["", "#### Duplicate Copy Groups", ""])
        lines.extend(_markdown_rows(summary.get("duplicate_copy_groups", []), ["logical_model", "artifact_role", "artifact_count", "paths"]))
    lines.extend(
        _markdown_rows(
            inventory.get("model_inventory", {}).get("entries", []),
            ["path", "kind", "provider", "model", "bytes", "content_sha256", "modified_at", "notes"],
        )
    )

    lines.extend(["", "## Capability Inventory", ""])
    lines.extend(_markdown_rows(inventory.get("capability_inventory", []), ["capability_id", "display_name", "approximate_stage", "producer_exists", "producer_scripts", "storage_schema_exists", "production_rows_exist", "coverage_measurable", "search_usable", "safe_adapter_exists", "unsafe_direct_writers", "recommended_status"]))

    lines.extend(["", "## Database Artifact Contracts", ""])
    lines.extend(
        _markdown_rows(
            inventory.get("database_artifact_contracts", []),
            ["name", "type", "status", "row_count", "purpose", "producer"],
        )
    )

    lines.extend(["", "## Production Coverage", ""])
    coverage = inventory.get("production_coverage", {})
    lines.extend(
        [
            f"- files_total: `{coverage.get('files_total')}`",
            "",
            "### Exact Hashes",
            "",
        ]
    )
    exact = coverage.get("exact_hashes", {})
    lines.extend(
        [
            f"- status: `{exact.get('status')}`",
            f"- distinct_files_with_exact_hashes: `{exact.get('distinct_files_with_exact_hashes')}`",
            f"- coverage_percent: `{exact.get('coverage_percent')}`",
            f"- missing_or_blank_hash_rows: `{exact.get('missing_or_blank_hash_rows')}`",
            f"- invalid_hash_rows: `{exact.get('invalid_hash_rows')}`",
            f"- orphan_hash_rows: `{exact.get('orphan_hash_rows')}`",
            f"- failed_hash_rows: `{exact.get('failed_hash_rows')}`",
            f"- duplicate_hash_groups: `{exact.get('duplicate_hash_groups')}`",
            f"- files_in_duplicate_hash_groups: `{exact.get('files_in_duplicate_hash_groups')}`",
        ]
    )
    lines.extend(["", "### Hash Algorithms", ""])
    lines.extend(_markdown_rows(exact.get("algorithm_counts", []), ["hash_algorithm", "row_count"]))

    def _append_coverage_section(title: str, payload: dict[str, Any], columns: Sequence[str]) -> None:
        lines.extend(["", f"### {title}", ""])
        lines.extend([f"- total_rows: `{payload.get('total_rows')}`", f"- coverage_percent: `{payload.get('coverage_percent')}`"])
        if payload.get("status_counts") is not None:
            lines.extend(["", "#### Status Counts", ""])
            lines.extend(_markdown_rows(payload.get("status_counts", []), columns))
        if payload.get("model_counts") is not None:
            lines.extend(["", "#### Model Counts", ""])
            model_counts = payload.get("model_counts", [])
            if model_counts:
                sample_columns = list(model_counts[0].keys())
                lines.extend(_markdown_rows(model_counts, sample_columns))
            else:
                lines.append("- none")

    _append_coverage_section("Face Embeddings", coverage.get("face_embeddings", {}), ["status", "row_count", "with_embedding"])
    _append_coverage_section("SigLIP Embeddings", coverage.get("siglip_embeddings", {}), ["status", "row_count", "with_embedding"])
    _append_coverage_section("DINO Embeddings", coverage.get("dino_embeddings", {}), ["target_type", "status", "row_count", "with_embedding"])
    _append_coverage_section("Perceptual Hashes", coverage.get("perceptual_hashes", {}), ["algorithm", "model_version", "status", "row_count", "with_hash"])
    _append_coverage_section("Person Pose File Runs", coverage.get("person_pose_file_runs", {}), ["status", "row_count"])
    _append_coverage_section("Person Pose Results", coverage.get("person_pose_results", {}), ["status", "row_count"])
    _append_coverage_section("Pose Derived File Summaries", coverage.get("pose_derived_file_summaries", {}), ["status", "row_count"])
    _append_coverage_section("Pose Derived Regions", coverage.get("pose_derived_regions", {}), ["region_type", "region_usable", "usable_for_embedding", "row_count"])
    lines.extend(["", "### Pose Derived Person Metrics", ""])
    lines.append(f"- total_rows: `{coverage.get('pose_derived_person_metrics', {}).get('total_rows')}`")
    lines.append(f"- coverage_percent: `{coverage.get('pose_derived_person_metrics', {}).get('coverage_percent')}`")
    lines.extend(["", "### Pose Derived Labels", ""])
    lines.append(f"- total_rows: `{coverage.get('pose_derived_labels', {}).get('total_rows')}`")
    lines.append(f"- coverage_percent: `{coverage.get('pose_derived_labels', {}).get('coverage_percent')}`")
    lines.extend(["", "### Watermark Annotations", ""])
    lines.append(f"- total_rows: `{coverage.get('watermark_annotations', {}).get('total_rows')}`")
    lines.append(f"- coverage_percent: `{coverage.get('watermark_annotations', {}).get('coverage_percent')}`")
    lines.extend(["", "## Source Metadata And Provenance", ""])
    provenance = inventory.get("provenance", {})
    for key in ["image_tags", "file_identity_links", "identity_aliases", "candidate_identity_evidence", "face_identity_matches", "watermark_annotations"]:
        lines.append(f"### {key.replace('_', ' ').title()}")
        rows = provenance.get(key, [])
        if rows:
            if key == "image_tags":
                lines.extend(_markdown_rows(rows, ["source", "tag_type", "is_manual", "row_count"]))
            elif key == "file_identity_links":
                lines.extend(_markdown_rows(rows, ["source", "link_type", "row_count"]))
            elif key == "identity_aliases":
                lines.extend(_markdown_rows(rows, ["source_root", "alias_type", "row_count"]))
            elif key == "candidate_identity_evidence":
                lines.extend(_markdown_rows(rows, ["evidence_status", "row_count"]))
            elif key == "face_identity_matches":
                lines.extend(_markdown_rows(rows, ["review_status", "match_tier", "row_count"]))
            elif key == "watermark_annotations":
                lines.extend(_markdown_rows(rows, ["tag", "source", "status", "row_count"]))
        else:
            lines.append("- none")
        lines.append("")

    lines.extend(["## New-File Gap Case Study", ""])
    case = inventory.get("case_study", {})
    lines.extend(
        [
            f"- selection_source: `{case.get('selection_source')}`",
            f"- selection_limit: `{case.get('selection_limit')}`",
            f"- selected_file_count: `{len(case.get('requested_file_ids', []))}`",
        ]
    )
    matrix = case.get("artifact_gap_matrix", [])
    if matrix:
        lines.extend(_markdown_rows(matrix, [
            "file_id",
            "relative_path",
            "exact_hash_state",
            "decode_validation_state",
            "dimensions_basic_metadata_state",
            "metadata_exif_state",
            "face_detection_state",
            "face_embedding_state",
            "siglip_state",
            "dino_state",
            "global_image_embedding_state",
            "outfit_evidence_state",
            "setting_evidence_state",
            "body_crop_state",
            "tag_state",
            "identity_link_state",
            "watermark_state",
            "nsfw_state",
            "blur_state",
            "quality_state",
            "aesthetic_state",
            "pose_summary_state",
            "pose_scheduling_state",
            "legacy_processing_status",
        ]))
    else:
        lines.append("- none")

    if case.get("artifact_gap_summary"):
        lines.extend(["", "### Independent Artifact Gap Summary", ""])
        lines.extend(_markdown_rows(case.get("artifact_gap_summary", []), ["artifact", "states"]))

    lines.extend(["", "## Processing-Gap Logic", ""])
    gap = inventory.get("processing_gap_logic", {})
    lines.append(f"- status: `{gap.get('status')}`")
    for line in gap.get("precedence", []):
        lines.append(
            f"- {line.get('search_processing_status')}: {line.get('condition')}"
        )
    if gap.get("explanation"):
        lines.append(f"- explanation: {gap.get('explanation')}")
    if gap.get("v_search_files_sql_preview"):
        lines.append("")
        lines.append("```sql")
        lines.append(str(gap.get("v_search_files_sql_preview")))
        lines.append("```")
    if gap.get("v_search_processing_gaps_sql_preview"):
        lines.append("")
        lines.append("```sql")
        lines.append(str(gap.get("v_search_processing_gaps_sql_preview")))
        lines.append("```")
    if gap.get("search_processing_status_counts"):
        lines.extend(["", "### Gap Counts", ""])
        lines.extend(_markdown_rows(gap.get("search_processing_status_counts", []), ["search_processing_status", "row_count"]))

    lines.extend(["", "## Implementation And Workflow Decisions", ""])
    lines.extend(_markdown_rows(
        inventory.get("stage_table", []),
        ["stage", "implementation_status", "production_population", "current_runnability", "output_quality", "workflow_decision", "notes"],
    ))

    lines.extend(["", "## Proposed Incremental Sequence", ""])
    lines.extend(f"- {step}" for step in inventory.get("proposed_incremental_sequence", []))

    lines.extend(
        [
            "",
            "## Proposed New-Image Workflow Boundary",
            "",
            "- Can do now: controlled registration, exact hashes, decode/basic evidence already recorded by reviewed ingestion paths, and manually reviewed use of proven artifact producers.",
            "- Needs reviewed adapters: direct SQLite embedding, identity, tag, watermark, and scoring producers must be wrapped in bounded transactional contracts before one-click use.",
            "- Missing: a reviewed orchestrator, independent gap scheduler, safe model adapters, durable run provenance, and verified storage for producer-only capabilities.",
            "- Deliberately deferred: pose/stick-figure processing, automatic person detection, and any source-image or EXIF mutation.",
            "- Target flow: registered file -> exact hash -> decode/basic metadata -> reviewed artifact producers -> independent processing gaps -> optional/manual stages -> searchable evidence.",
        ]
    )

    lines.extend(["", "## Unresolved Questions", ""])
    lines.extend(f"- {item}" for item in inventory.get("unresolved_questions", []))

    lines.extend(
        [
            "",
            "## Safety Notes",
            "",
            "- This inventory is read-only. It does not run models or write production SQLite.",
            "- All production paths are redacted in the committed report.",
            "- The IG folder index is an external ExifTool export; it is not authoritative SQLite truth.",
            "- `missing_pose_summary` is a legacy view-precedence artifact and must not schedule a pose job.",
            "- RTMW / YOLO pose rows and exports are historical evidence only; they are deferred/quarantined from the future workflow.",
        ]
    )
    return "\n".join(lines) + "\n"


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return repr(value)


def write_inventory_reports(
    inventory: dict[str, Any],
    output_path: str | Path,
    *,
    json_output_path: str | Path | None = None,
) -> InventoryReportPaths:
    markdown_path = Path(output_path)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(render_markdown(inventory), encoding="utf-8")
    json_path: Path | None = None
    if json_output_path:
        json_path = Path(json_output_path)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(_json_safe(inventory), indent=2, ensure_ascii=True, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
    return InventoryReportPaths(markdown_path=markdown_path, json_path=json_path)
