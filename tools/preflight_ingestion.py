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
from library_manager.ingestion_preflight import (
    DEFAULT_LARGE_SCAN_THRESHOLD,
    DEFAULT_MAX_FILES,
    DEFAULT_SAMPLE_LIMIT,
    IngestionPreflightRequest,
    IngestionPreflightService,
    infer_ingestion_preflight_format,
    render_markdown,
    write_ingestion_preflight_report,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a read-only ingestion preflight over an approved root scope.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and opens read-only.")
    parser.add_argument("--root-id", required=True, help="Configured logical root identifier.")
    parser.add_argument("--relative-path", help="Root-relative scope to inspect.")
    parser.add_argument("--folder", help="Alias for --relative-path.")
    parser.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument(
        "--source-type",
        choices=("instagram", "erome", "manual", "decided", "other"),
        help="Optional source metadata for the proposed batch.",
    )
    parser.add_argument("--source-reference", help="Optional source reference metadata only.")
    parser.add_argument("--compute-hashes", action="store_true", help="Compute exact hashes for discovered candidates after threshold checks.")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES, help="Hard cap on discovered filesystem entries.")
    parser.add_argument(
        "--large-scan-threshold",
        type=int,
        default=DEFAULT_LARGE_SCAN_THRESHOLD,
        help="Block preflight hashing if the discovered scope exceeds this threshold. Effective default: 50000.",
    )
    parser.add_argument("--allow-large-scan", action="store_true", help="Allow a scan to proceed after threshold checks.")
    parser.add_argument("--sample-limit", type=int, default=DEFAULT_SAMPLE_LIMIT, help="Maximum sample rows to include in the report.")
    parser.add_argument("--output", help="Write a preflight report to this explicit path.")
    parser.add_argument("--output-format", choices=("json", "md"), help="Output format; defaults from --output extension, then json.")
    parser.add_argument("--summary", action="store_true", help="Print summary instead of the full JSON payload.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.output_format and not args.output:
        parser.error("--output-format requires --output")
    if args.folder and args.relative_path and args.folder != args.relative_path:
        parser.error("--relative-path and --folder must match when both are provided")

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    service = IngestionPreflightService(ReadOnlySQLite(db_path, query_timeout_ms=120_000), config=config)
    request = IngestionPreflightRequest(
        profile=args.profile,
        root_id=args.root_id,
        relative_path=args.relative_path,
        folder=args.folder,
        recursive=args.recursive,
        source_type=args.source_type,
        source_reference=args.source_reference,
        compute_hashes=args.compute_hashes,
        max_files=args.max_files,
        large_scan_threshold=args.large_scan_threshold,
        allow_large_scan=args.allow_large_scan,
        sample_limit=args.sample_limit,
    )
    try:
        result = service.preflight(request)
    except ValueError as exc:
        parser.error(str(exc))

    if args.output:
        output_format = infer_ingestion_preflight_format(args.output, args.output_format)
        write_ingestion_preflight_report(result, args.output, output_format)

    payload = _summary(result) if args.summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


def _summary(result: dict) -> dict:
    return {
        "search_id": result.get("search_id"),
        "status": result.get("status"),
        "read_only": result.get("read_only"),
        "database_written": result.get("database_written"),
        "source_files_written": result.get("source_files_written"),
        "requested_root_id": result.get("requested_root_id"),
        "root_id": result.get("root_id"),
        "normalized_relative_scope": result.get("normalized_relative_scope"),
        "recursive": result.get("recursive"),
        "resolved_root_name": result.get("resolved_root_name"),
        "source_type": result.get("source_type"),
        "source_reference": result.get("source_reference"),
        "discovered_count": result.get("discovered_count"),
        "retained_count": result.get("retained_count"),
        "hash_eligible_count": result.get("hash_eligible_count"),
        "supported_count": result.get("supported_count"),
        "proposed_new_count": result.get("proposed_new_count"),
        "unchanged_count": result.get("unchanged_count"),
        "changed_count": result.get("changed_count"),
        "exact_duplicate_count": result.get("exact_duplicate_count"),
        "unsupported_count": result.get("unsupported_count"),
        "unreadable_count": result.get("unreadable_count"),
        "conflict_count": result.get("conflict_count"),
        "missing_count": result.get("missing_count"),
        "missing_assessment_complete": result.get("missing_assessment_complete"),
        "requires_hash_count": result.get("requires_hash_count"),
        "threshold": result.get("threshold"),
        "would_exceed_threshold": result.get("would_exceed_threshold"),
        "threshold_assessment_complete": result.get("threshold_assessment_complete"),
        "discovered_count_is_lower_bound": result.get("discovered_count_is_lower_bound"),
        "discovery_complete": result.get("discovery_complete"),
        "filesystem_stability_proven": result.get("filesystem_stability_proven"),
        "filesystem_issue_count": result.get("filesystem_issue_count"),
        "would_run": result.get("would_run"),
        "classification_counts": result.get("classification_counts"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "warnings": result.get("warnings", []),
        "sample_rows": result.get("sample_rows", [])[:5],
    }


if __name__ == "__main__":
    raise SystemExit(main())
