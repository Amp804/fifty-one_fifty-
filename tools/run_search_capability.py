from __future__ import annotations

import argparse
import json
import webbrowser
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.search_export import (
    DEFAULT_THUMBNAIL_SIZE,
    SearchThumbnailOptions,
    infer_search_export_format,
    write_search_export,
)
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
    parser.add_argument("--include-tags", action="append", default=[], help="Comma-separated tag tokens that must all be present. May be repeated.")
    parser.add_argument("--include-all-tags", action="append", default=[], help="Comma-separated tag tokens that must all be present. May be repeated.")
    parser.add_argument("--include-any-tags", action="append", default=[], help="Comma-separated tag tokens where any match is allowed. May be repeated.")
    parser.add_argument("--exclude-tags", action="append", default=[], help="Comma-separated tag tokens that must not be present. May be repeated.")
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
    parser.add_argument("--distinct-files", action="store_true")
    parser.add_argument("--region-type", action="append", default=[])
    parser.add_argument("--region-types", help="Comma-separated body crop region_type filters.")
    parser.add_argument("--exclude-truncated", action="store_true")
    parser.add_argument("--usable-for-embedding-only", action="store_true")
    parser.add_argument("--min-crop-width", type=int)
    parser.add_argument("--min-crop-height", type=int)
    parser.add_argument("--estimate-only", action="store_true", help="Return candidate count estimates without running expensive scans.")
    parser.add_argument("--large-search-threshold", type=int, help="Block searches whose estimated candidate count exceeds this threshold unless explicitly allowed. Effective default: 50000.")
    parser.add_argument("--allow-large-search", action="store_true", help="Permit searches whose estimated candidate count exceeds the threshold.")
    parser.add_argument("--output", help="Write a read-only search export manifest/report to this explicit path.")
    parser.add_argument("--output-format", choices=("json", "csv", "html"), help="Export format. Defaults from --output extension, then json.")
    parser.add_argument("--open-report", action="store_true", help="Open the generated HTML report after writing. Defaults to false.")
    parser.add_argument("--include-thumbnails", action="store_true", help="Generate local derivative thumbnails for HTML reports. Defaults to false.")
    parser.add_argument("--thumbnail-dir", help="Directory for generated thumbnails. Defaults to reports\\thumbnails.")
    parser.add_argument("--thumbnail-size", type=int, default=DEFAULT_THUMBNAIL_SIZE, help="Maximum thumbnail width/height in pixels.")
    parser.add_argument("--include-review-controls", action="store_true", help="Add local browser-side review decision controls to HTML reports. Defaults to false.")
    parser.add_argument("--include-annotation-controls", action="store_true", help="Add local browser-side annotation proposal controls to HTML review reports. Requires --include-review-controls.")
    parser.add_argument("--review-export-name", help="Base filename for browser-downloaded review JSON/CSV. Defaults from the report filename.")
    parser.add_argument("--summary", action="store_true", help="Print summary instead of full result rows.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.open_report and not args.output:
        parser.error("--open-report requires --output")
    output_format = infer_search_export_format(args.output, args.output_format) if args.output else None
    if args.open_report and output_format != "html":
        parser.error("--open-report requires --output-format html or an .html output path")
    if args.include_thumbnails and not args.output:
        parser.error("--include-thumbnails requires --output")
    if args.include_thumbnails and output_format != "html":
        parser.error("--include-thumbnails requires --output-format html or an .html output path")
    if args.include_review_controls and not args.output:
        parser.error("--include-review-controls requires --output")
    if args.include_review_controls and output_format != "html":
        parser.error("--include-review-controls requires --output-format html or an .html output path")
    if args.include_annotation_controls and not args.include_review_controls:
        parser.error("--include-annotation-controls requires --include-review-controls")
    if args.include_annotation_controls and not args.output:
        parser.error("--include-annotation-controls requires --output")
    if args.include_annotation_controls and output_format != "html":
        parser.error("--include-annotation-controls requires --output-format html or an .html output path")
    if int(args.thumbnail_size or 0) < 1:
        parser.error("--thumbnail-size must be greater than zero")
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
        include_tags=tuple(args.include_tags or ()),
        include_all_tags=tuple(args.include_all_tags or ()),
        include_any_tags=tuple(args.include_any_tags or ()),
        exclude_tags=tuple(args.exclude_tags or ()),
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
        distinct_files=args.distinct_files,
        region_types=tuple([*(args.region_type or []), *([args.region_types] if args.region_types else [])]),
        exclude_truncated=args.exclude_truncated,
        usable_for_embedding_only=args.usable_for_embedding_only,
        min_crop_width=args.min_crop_width,
        min_crop_height=args.min_crop_height,
        estimate_only=args.estimate_only,
        large_search_threshold=args.large_search_threshold,
        allow_large_search=args.allow_large_search,
    )
    db = ReadOnlySQLite(db_path, query_timeout_ms=120_000)
    result = execute_search(db, options)
    if args.output and not result.get("validation_errors"):
        thumbnail_options = None
        if args.include_thumbnails:
            thumbnail_options = SearchThumbnailOptions(
                thumbnail_dir=Path(args.thumbnail_dir) if args.thumbnail_dir else REPO_ROOT / "reports" / "thumbnails",
                size=args.thumbnail_size,
            )
        output_path = write_search_export(
            result,
            args.output,
            output_format or "json",
            thumbnail_options=thumbnail_options,
            include_review_controls=args.include_review_controls,
            include_annotation_controls=args.include_annotation_controls,
            review_export_name=args.review_export_name,
            location_resolver=(
                CurrentFileLocationResolver(db, config)
                if args.include_thumbnails
                else None
            ),
        )
        if args.open_report:
            webbrowser.open(output_path.resolve().as_uri())
    print(json.dumps(_summary(result) if args.summary else result, indent=2, sort_keys=True))
    return _result_exit_code(result)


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
        "candidate_count": result.get("candidate_count"),
        "candidate_count_estimate": result.get("candidate_count_estimate"),
        "limit": result.get("limit"),
        "offset": result.get("offset"),
        "candidate_limit": result.get("candidate_limit"),
        "requested_window": result.get("requested_window"),
        "effective_candidate_cap": result.get("effective_candidate_cap"),
        "result_window_within_cap": result.get("result_window_within_cap"),
        "would_run": result.get("would_run"),
        "would_exceed_threshold": result.get("would_exceed_threshold"),
        "criteria": result.get("criteria"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "validation_errors": result.get("validation_errors", []),
        "top_results": [
            _summary_item(result, item)
            for item in result.get("results", [])[:5]
        ],
    }


def _summary_item(result: dict, item: dict) -> dict:
    payload = {
        "file_id": item.get("file_id"),
        "display_path": item.get("display_path"),
        "score": item.get("score"),
        "reason": item.get("reason"),
    }
    if result.get("search_id") == "body_crop_candidate_search":
        metadata = item.get("metadata") or {}
        payload.update(
            {
                "region_id": metadata.get("region_id"),
                "region_type": metadata.get("region_type"),
                "crop_width": metadata.get("crop_width"),
                "crop_height": metadata.get("crop_height"),
                "region_truncated": metadata.get("region_truncated"),
                "usable_for_embedding": metadata.get("usable_for_embedding"),
            }
        )
    return payload


def _result_exit_code(result: dict) -> int:
    if result.get("validation_errors"):
        return 2
    if result.get("status") == "error":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
