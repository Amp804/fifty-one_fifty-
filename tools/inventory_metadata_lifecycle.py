from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.metadata_lifecycle_inventory import (
    DEFAULT_REPORT_BASENAME,
    collect_inventory,
    render_markdown,
    resolve_ig_folder_index_path,
    write_inventory_reports,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect read-only metadata, tag, relocation, and lifecycle inventory.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture", help="Configured database profile to inspect.")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and is still opened read-only.")
    parser.add_argument(
        "--output-root",
        default=str(REPO_ROOT / "reports" / "metadata_lifecycle_inventory"),
        help="Directory for generated JSON/Markdown inventory reports.",
    )
    parser.add_argument(
        "--report-basename",
        default=DEFAULT_REPORT_BASENAME,
        help="Base filename for the generated inventory reports.",
    )
    parser.add_argument(
        "--ig-folder-index",
        help="Optional IG folder index JSON path to summarize alongside the production SQLite inventory.",
    )
    parser.add_argument("--summary", action="store_true", help="Print summary only instead of the full JSON payload.")
    parser.add_argument("--render-markdown", action="store_true", help="Print the Markdown summary to stdout after generation.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    db = ReadOnlySQLite(db_path, query_timeout_ms=120_000)
    ig_folder_index_path = resolve_ig_folder_index_path(args.ig_folder_index, config=config, environ=os.environ)
    inventory = collect_inventory(
        db,
        repo_root=REPO_ROOT,
        ig_folder_index_path=ig_folder_index_path,
    )
    paths = write_inventory_reports(inventory, args.output_root, report_basename=args.report_basename)
    if args.render_markdown:
        print(render_markdown(inventory))
    payload = _summary_payload(inventory, paths) if args.summary else inventory
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


def _summary_payload(inventory: dict, paths) -> dict:
    return {
        "inventory_type": inventory.get("inventory_type"),
        "generated_at": inventory.get("generated_at"),
        "database": inventory.get("database"),
        "report_paths": paths.to_dict(),
        "metadata_source_count": len(inventory.get("metadata_source_map", [])),
        "tag_storage_count": len(inventory.get("tag_storage_map", [])),
        "source_identifier_count": len(inventory.get("source_identifier_map", [])),
        "image_tag_provenance_count": len(inventory.get("image_tag_provenance", [])),
        "identity_link_provenance_count": len(inventory.get("identity_link_provenance", [])),
        "hash_algorithm_count": len(inventory.get("hash_coverage", {}).get("algorithm_counts", [])),
        "gap_count": len(inventory.get("lifecycle_gap_report", [])),
    }


if __name__ == "__main__":
    raise SystemExit(main())
