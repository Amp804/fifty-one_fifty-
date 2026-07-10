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
from library_manager.search_execution import SearchExecutionOptions, execute_search


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a read-only Track A search capability.")
    parser.add_argument("search_id", help="Search capability ID to execute.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and opens read-only.")
    parser.add_argument("--anchor-file-id", type=int)
    parser.add_argument("--anchor-path")
    parser.add_argument("--root-id", action="append", default=[])
    parser.add_argument("--path-filter")
    parser.add_argument("--folder-filter")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--candidate-limit", type=int)
    parser.add_argument("--min-similarity", type=float)
    parser.add_argument("--max-similarity", type=float)
    parser.add_argument("--min-score", type=float)
    parser.add_argument("--max-score", type=float)
    parser.add_argument("--require-file-exists", action="store_true")
    parser.add_argument("--include-missing-files", action="store_true")
    parser.add_argument("--diversify-by-folder", action="store_true")
    parser.add_argument("--diversify-by-person", action="store_true")
    parser.add_argument("--unassigned-only", action="store_true")
    parser.add_argument("--seed-tag")
    parser.add_argument("--summary", action="store_true", help="Print summary instead of full result rows.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    options = SearchExecutionOptions(
        search_id=args.search_id,
        anchor_file_id=args.anchor_file_id,
        anchor_path=args.anchor_path,
        root_ids=tuple(args.root_id or ()),
        path_filter=args.path_filter,
        folder_filter=args.folder_filter,
        limit=args.limit,
        offset=args.offset,
        candidate_limit=args.candidate_limit,
        min_similarity=args.min_similarity,
        max_similarity=args.max_similarity,
        min_score=args.min_score,
        max_score=args.max_score,
        require_file_exists=args.require_file_exists,
        include_missing_files=args.include_missing_files,
        diversify_by_folder=args.diversify_by_folder,
        diversify_by_person=args.diversify_by_person,
        unassigned_only=args.unassigned_only,
        seed_tag=args.seed_tag,
    )
    result = execute_search(ReadOnlySQLite(db_path, query_timeout_ms=120_000), options)
    print(json.dumps(_summary(result) if args.summary else result, indent=2, sort_keys=True))
    return 0 if result["status"] != "error" else 1


def _summary(result: dict) -> dict:
    return {
        "search_id": result["search_id"],
        "status": result["status"],
        "capability_status": result.get("capability_status"),
        "method": result.get("method"),
        "read_only": result.get("read_only"),
        "database_written": result.get("database_written"),
        "scanned": result.get("scanned"),
        "returned": result.get("returned"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "top_results": [
            {
                "file_id": item.get("file_id"),
                "display_path": item.get("display_path"),
                "score": item.get("score"),
                "reason": item.get("reason"),
            }
            for item in result.get("results", [])[:5]
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
