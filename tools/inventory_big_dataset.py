from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from library_manager.config import load_config


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".jfif"}
CAPTION_EXTENSIONS = {".txt", ".caption", ".json", ".jsonl"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only bounded inventory for big_dataset_good_Copy.")
    parser.add_argument("--max-files", type=int, default=50_000)
    parser.add_argument("--max-overlap-checks", type=int, default=250)
    parser.add_argument("--root-id", default="big_dataset_good_copy")
    parser.add_argument("--root-path", default=None, help="Explicit read-only path override for this run.")
    args = parser.parse_args()

    config = load_config()
    root = Path(args.root_path) if args.root_path else next(
        (
            item.path
            for item in config.library_roots
            if item.root_id == args.root_id or item.root_name == args.root_id
        ),
        None,
    )
    if root is None:
        raise SystemExit(
            f"Root {args.root_id!r} is not configured. Add it to the local config or pass --root-path for this read-only run."
        )
    output_dir = config.paths.reports_dir / "big_dataset_inventory"
    output_dir.mkdir(parents=True, exist_ok=True)
    report = inventory_tree(
        root,
        config.database.production_path,
        max_files=args.max_files,
        max_overlap_checks=args.max_overlap_checks,
    )
    json_path = output_dir / "big_dataset_inventory.json"
    md_path = output_dir / "big_dataset_inventory.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    md_path.write_text(markdown_report(report), encoding="utf-8")
    print(json.dumps({"json": str(json_path), "markdown": str(md_path), "summary": report["summary"]}, indent=2))


def inventory_tree(
    root: Path,
    production_db: Path,
    *,
    max_files: int = 50_000,
    max_overlap_checks: int = 250,
) -> dict[str, Any]:
    files: list[Path] = []
    extension_counts: Counter[str] = Counter()
    image_paths: list[Path] = []
    caption_paths: list[Path] = []
    missing_caption = 0
    sidecar_formats: Counter[str] = Counter()
    caption_examples: list[dict[str, str]] = []
    old_gpt_examples: list[dict[str, str]] = []
    scan_limit_reached = False

    if root.exists():
        for path in iter_files(root):
            files.append(path)
            ext = path.suffix.lower() or "<none>"
            extension_counts[ext] += 1
            if ext in IMAGE_EXTENSIONS:
                image_paths.append(path)
            if ext in CAPTION_EXTENSIONS:
                caption_paths.append(path)
                sidecar_formats[ext] += 1
                sample = read_caption_sample(path)
                if sample and len(caption_examples) < 10:
                    caption_examples.append({"path": str(path), "sample": sample})
                if looks_old_gpt(sample) and len(old_gpt_examples) < 10:
                    old_gpt_examples.append({"path": str(path), "sample": sample})
            if len(files) >= max_files:
                scan_limit_reached = True
                break

        known_paths = {str(path).lower() for path in files}
        for image_path in image_paths:
            if not has_caption_sidecar(image_path, known_paths):
                missing_caption += 1

    overlap = duplicate_overlap_sample(image_paths, production_db, max_overlap_checks=max_overlap_checks)
    return {
        "root": str(root),
        "root_exists": root.exists(),
        "summary": {
            "total_files": len(files),
            "image_files": len(image_paths),
            "caption_or_sidecar_files": len(caption_paths),
            "images_missing_txt_caption": missing_caption,
            "overlap_checks": overlap["checked"],
            "filename_size_matches_in_production": overlap["matches"],
            "scan_limit_reached": scan_limit_reached,
            "max_files": max_files,
        },
        "extension_counts": dict(extension_counts.most_common()),
        "sidecar_formats": dict(sidecar_formats.most_common()),
        "caption_examples": caption_examples,
        "old_gpt_caption_examples": old_gpt_examples,
        "duplicate_overlap": overlap,
        "notes": [
            "Read-only bounded inventory only; no embeddings, caption rewrites, or production registration were performed.",
            "Duplicate overlap uses filename plus byte-size evidence only and is not authoritative identity.",
        ],
    }


def iter_files(root: Path):
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            yield Path(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue


def has_caption_sidecar(image_path: Path, known_paths: set[str]) -> bool:
    candidates = [image_path.with_suffix(".txt"), Path(str(image_path) + ".txt")]
    return any(str(path).lower() in known_paths for path in candidates)


def read_caption_sample(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return " ".join(text.strip().split())[:500]


def looks_old_gpt(text: str) -> bool:
    lowered = text.lower()
    return lowered.startswith("gpt:") or "chatgpt" in lowered or lowered.startswith("caption:")


def duplicate_overlap_sample(image_paths: list[Path], production_db: Path, *, max_overlap_checks: int) -> dict[str, Any]:
    result = {"checked": 0, "matches": 0, "sample_matches": []}
    if not production_db.exists():
        return result
    conn = sqlite3.connect(production_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        for image_path in image_paths[:max_overlap_checks]:
            try:
                size = image_path.stat().st_size
            except OSError:
                continue
            result["checked"] += 1
            row = conn.execute(
                "SELECT file_id, root_name, relative_path FROM files WHERE filename=? AND size_bytes=? LIMIT 1",
                (image_path.name, size),
            ).fetchone()
            if row:
                result["matches"] += 1
                if len(result["sample_matches"]) < 25:
                    result["sample_matches"].append(
                        {
                            "dataset_path": str(image_path),
                            "file_id": row["file_id"],
                            "root_name": row["root_name"],
                            "relative_path": row["relative_path"],
                        }
                    )
    finally:
        conn.close()
    return result


def markdown_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# big_dataset_good_Copy Inventory",
        "",
        "Read-only bounded inventory. No embeddings, caption rewrites, moves, or production registration were run.",
        "",
        f"- Root exists: `{report['root_exists']}`",
        f"- Total files: `{summary['total_files']}`",
        f"- Image files: `{summary['image_files']}`",
        f"- Caption/sidecar files: `{summary['caption_or_sidecar_files']}`",
        f"- Images missing `.txt` caption: `{summary['images_missing_txt_caption']}`",
        f"- Filename+size overlap checks: `{summary['overlap_checks']}`",
        f"- Filename+size matches in production: `{summary['filename_size_matches_in_production']}`",
        f"- Scan limit reached: `{summary['scan_limit_reached']}`",
        "",
        "## Extensions",
        "",
    ]
    lines.extend(f"- `{ext}`: {count}" for ext, count in report["extension_counts"].items())
    lines.extend(["", "## Sidecar Formats", ""])
    lines.extend(f"- `{ext}`: {count}" for ext, count in report["sidecar_formats"].items())
    lines.extend(["", "## Caption Examples", ""])
    for item in report["caption_examples"][:5]:
        lines.append(f"- `{item['path']}`: {item['sample']}")
    lines.extend(["", "## Old GPT-Style Examples", ""])
    for item in report["old_gpt_caption_examples"][:5]:
        lines.append(f"- `{item['path']}`: {item['sample']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
