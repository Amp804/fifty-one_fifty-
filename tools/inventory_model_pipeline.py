from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.model_pipeline_inventory import (
    DEFAULT_REPORT_BASENAME,
    collect_inventory,
    render_markdown,
    write_inventory_reports,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect read-only model pipeline, script, and processing-gap inventory.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture", help="Configured database profile to inspect.")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and is still opened read-only.")
    parser.add_argument(
        "--scripts-root",
        default=r"G:\Programs\scripts",
        help="Root directory containing the local scripts and workflow tree to inventory.",
    )
    parser.add_argument("--pose-pipeline-root", help="Optional pose-pipeline checkout or model root to inventory.")
    parser.add_argument("--hf-cache-root", help="Optional Hugging Face cache root to inventory.")
    parser.add_argument("--ig-folder-index", help="Optional IG folder index JSON path to summarize alongside the production SQLite inventory.")
    parser.add_argument(
        "--case-file-id",
        action="append",
        type=int,
        default=[],
        help="File ID to include in the bounded case-study table. Repeat for multiple IDs.",
    )
    parser.add_argument(
        "--case-file-range",
        nargs=2,
        type=int,
        metavar=("START", "END"),
        help="Inclusive file-id range to include in the bounded case-study table.",
    )
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "reports" / "model_pipeline_inventory" / f"{DEFAULT_REPORT_BASENAME}.md"),
        help="Explicit output path for the generated report.",
    )
    parser.add_argument(
        "--output-format",
        choices=("md", "json"),
        default="md",
        help="Report format for the explicit output path.",
    )
    parser.add_argument("--summary", action="store_true", help="Print a compact JSON summary to stdout after generation.")
    parser.add_argument("--render-markdown", action="store_true", help="Print the Markdown summary to stdout after generation.")
    return parser


def _expand_case_file_ids(args: argparse.Namespace) -> list[int]:
    ids = list(dict.fromkeys(int(value) for value in args.case_file_id or []))
    if args.case_file_range:
        start, end = args.case_file_range
        step = 1 if end >= start else -1
        ids.extend(range(start, end + step, step))
    return list(dict.fromkeys(ids))


def _summary_payload(inventory: dict[str, object], report_path: Path) -> dict[str, object]:
    return {
        "inventory_type": inventory.get("inventory_type"),
        "generated_at": inventory.get("generated_at"),
        "database": inventory.get("database"),
        "paths": inventory.get("paths"),
        "report_path": str(report_path),
        "script_count": len((inventory.get("script_inventory") or {}).get("entries", [])) if isinstance(inventory.get("script_inventory"), dict) else None,
        "model_artifact_count": len((inventory.get("model_inventory") or {}).get("entries", [])) if isinstance(inventory.get("model_inventory"), dict) else None,
        "case_file_count": len((inventory.get("case_study") or {}).get("requested_file_ids", [])) if isinstance(inventory.get("case_study"), dict) else None,
        "hash_status": ((inventory.get("production_coverage") or {}).get("exact_hashes") or {}).get("status") if isinstance(inventory.get("production_coverage"), dict) else None,
        "gap_status": (inventory.get("processing_gap_logic") or {}).get("status") if isinstance(inventory.get("processing_gap_logic"), dict) else None,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    db = ReadOnlySQLite(db_path, query_timeout_ms=120_000)
    inventory = collect_inventory(
        db,
        repo_root=REPO_ROOT,
        scripts_root=args.scripts_root,
        pose_pipeline_root=args.pose_pipeline_root,
        hf_cache_root=args.hf_cache_root,
        ig_folder_index_path=args.ig_folder_index,
        case_file_ids=_expand_case_file_ids(args),
    )
    output_path = Path(args.output)
    if args.output_format == "md":
        write_inventory_reports(inventory, output_path)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(inventory, indent=2, ensure_ascii=True, sort_keys=True, default=str) + "\n", encoding="utf-8")
    if args.render_markdown:
        print(render_markdown(inventory))
    if args.summary:
        print(json.dumps(_summary_payload(inventory, output_path), indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
