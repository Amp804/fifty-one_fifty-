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
from library_manager.relocation_preflight import (
    DEFAULT_FILESYSTEM_CHECK_LIMIT,
    DEFAULT_HASH_SAMPLE_LIMIT,
    DEFAULT_LARGE_VALIDATION_THRESHOLD,
    DEFAULT_SAMPLE_LIMIT,
    collect_inventory,
    infer_report_format,
    render_markdown,
    write_report,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a read-only relocation preflight over configured logical roots.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and opens read-only.")
    parser.add_argument("--root-id", action="append", default=[], help="Logical root to inventory. Repeat for multiple roots.")
    parser.add_argument(
        "--map-root",
        action="append",
        default=[],
        metavar="ROOT_ID=DEST_PATH",
        help="Hypothetical destination mapping for a root. Repeat for multiple roots.",
    )
    parser.add_argument("--mode", choices=("plan", "validate_destination"), default="plan")
    parser.add_argument("--destination-path", help="Explicit existing destination path to validate.")
    parser.add_argument("--sample-limit", type=int, default=DEFAULT_SAMPLE_LIMIT)
    parser.add_argument("--filesystem-check-limit", type=int, default=DEFAULT_FILESYSTEM_CHECK_LIMIT)
    parser.add_argument("--hash-sample-limit", type=int, default=DEFAULT_HASH_SAMPLE_LIMIT)
    parser.add_argument("--verify-hashes", action="store_true", help="Hash sampled destination files and compare them with stored exact hashes.")
    parser.add_argument("--verify-all-hashes", action="store_true", help="Verify hashes for every validated row when destination validation is allowed.")
    parser.add_argument("--large-validation-threshold", type=int, default=DEFAULT_LARGE_VALIDATION_THRESHOLD)
    parser.add_argument("--allow-large-validation", action="store_true")
    parser.add_argument("--output", help="Write a report to this explicit path.")
    parser.add_argument("--output-format", choices=("md", "json"), help="Report format; defaults from output suffix, then Markdown.")
    parser.add_argument("--summary", action="store_true", help="Print a compact JSON summary to stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.output_format and not args.output:
        raise SystemExit("--output-format requires --output")
    if args.verify_all_hashes and not args.verify_hashes:
        raise SystemExit("--verify-all-hashes requires --verify-hashes")
    if args.mode == "validate_destination" and not args.destination_path:
        raise SystemExit("--mode validate_destination requires --destination-path")

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    mappings = _parse_mappings(args.map_root)
    requested_roots = list(dict.fromkeys([*args.root_id, *mappings.keys()]))
    result = collect_inventory(
        ReadOnlySQLite(db_path, query_timeout_ms=120_000),
        config=config,
        root_ids=requested_roots or None,
        proposed_root_paths=mappings or None,
        sample_limit=args.sample_limit,
        filesystem_check_limit=args.filesystem_check_limit,
        hash_sample_limit=args.hash_sample_limit,
        verify_hashes=args.verify_hashes,
        verify_all_hashes=args.verify_all_hashes,
        large_validation_threshold=args.large_validation_threshold,
        allow_large_validation=args.allow_large_validation,
        destination_path=args.destination_path,
        mode=args.mode,
    )
    if args.output:
        write_report(result, args.output, infer_report_format(args.output, args.output_format))
    if args.summary:
        print(json.dumps(_summary(result), indent=2, sort_keys=True, ensure_ascii=True, default=str))
    else:
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


def _parse_mappings(items: list[str]) -> dict[str, str]:
    mappings: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit(f"Invalid --map-root value: {item!r}")
        root_id, path = item.split("=", 1)
        root_id = root_id.strip()
        path = path.strip()
        if not root_id or not path:
            raise SystemExit(f"Invalid --map-root value: {item!r}")
        mappings[root_id] = path
    return mappings


def _summary(result: dict[str, object]) -> dict[str, object]:
    return {
        "status": result.get("status"),
        "mode": result.get("mode"),
        "read_only": result.get("read_only"),
        "database_written": result.get("database_written"),
        "source_files_written": result.get("source_files_written"),
        "configured_root_count": result.get("configured_root_count"),
        "observed_root_count": result.get("observed_root_count"),
        "registered_file_count": result.get("registered_file_count"),
        "recorded_size_bytes": result.get("recorded_size_bytes"),
        "exact_hash_valid_count": result.get("exact_hash_valid_count"),
        "exact_hash_missing_count": result.get("exact_hash_missing_count"),
        "exact_hash_invalid_count": result.get("exact_hash_invalid_count"),
        "proposed_path_count": result.get("proposed_path_count"),
        "collision_assessment_complete": result.get("collision_assessment_complete"),
        "collision_assessment_is_sampled": result.get("collision_assessment_is_sampled"),
        "proposed_path_collision_count": result.get("proposed_path_collision_count"),
        "sampled_collision_count": result.get("sampled_collision_count"),
        "case_collision_count": result.get("case_collision_count"),
        "sampled_case_collision_count": result.get("sampled_case_collision_count"),
        "containment_failure_count": result.get("containment_failure_count"),
        "source_assessment_complete": result.get("source_assessment_complete"),
        "source_assessment_is_sampled": result.get("source_assessment_is_sampled"),
        "source_checked_count": result.get("source_checked_count"),
        "sampled_source_missing_count": result.get("sampled_source_missing_count"),
        "sampled_source_unreadable_count": result.get("sampled_source_unreadable_count"),
        "destination_validation_requested": result.get("destination_validation_requested"),
        "destination_validation_complete": result.get("destination_validation_complete"),
        "destination_assessment_complete": result.get("destination_assessment_complete"),
        "destination_assessment_is_sampled": result.get("destination_assessment_is_sampled"),
        "destination_checked_count": result.get("destination_checked_count"),
        "destination_missing_count": result.get("destination_missing_count"),
        "destination_size_mismatch_count": result.get("destination_size_mismatch_count"),
        "destination_unreadable_count": result.get("destination_unreadable_count"),
        "destination_containment_failure_count": result.get("destination_containment_failure_count"),
        "destination_hash_checked_count": result.get("destination_hash_checked_count"),
        "destination_hash_match_count": result.get("destination_hash_match_count"),
        "destination_hash_mismatch_count": result.get("destination_hash_mismatch_count"),
        "destination_hash_unavailable_count": result.get("destination_hash_unavailable_count"),
        "processing_capped": result.get("processing_capped"),
        "query_counts": result.get("query_counts"),
        "timing_ms": result.get("timing_ms"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "warnings": result.get("warnings", []),
        "suggestions": result.get("suggestions", []),
    }


if __name__ == "__main__":
    raise SystemExit(main())
