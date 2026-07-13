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
from library_manager.ingestion_registration import (
    REGISTRATION_CONFIRMATION_TOKEN,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
    infer_registration_report_format,
    write_registration_report,
)
from library_manager.ingestion_preflight import (
    DEFAULT_LARGE_SCAN_THRESHOLD,
    DEFAULT_MAX_FILES,
    DEFAULT_SAMPLE_LIMIT,
    MAX_FILES,
    MAX_SAMPLE_LIMIT,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a controlled file-registration preview or apply operation.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and opens read-only for inspection.")
    parser.add_argument("--root-id", required=True, help="Configured logical root identifier.")
    parser.add_argument("--relative-path", help="Root-relative scope to inspect.")
    parser.add_argument("--folder", help="Alias for --relative-path.")
    parser.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument(
        "--source-type",
        choices=("instagram", "erome", "manual", "decided", "other"),
        help="Optional source metadata for the proposed registration batch.",
    )
    parser.add_argument("--source-reference", help="Optional source reference metadata only.")
    parser.add_argument("--compute-hashes", action="store_true", help="Compute exact hashes for discovered candidates after threshold checks.")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES, help="Hard cap on discovered filesystem entries.")
    parser.add_argument(
        "--large-scan-threshold",
        type=int,
        default=DEFAULT_LARGE_SCAN_THRESHOLD,
        help="Block registration when the discovered scope exceeds this threshold. Effective default: 50000.",
    )
    parser.add_argument("--allow-large-scan", action="store_true", help="Allow a scan to proceed after threshold checks.")
    parser.add_argument("--sample-limit", type=int, default=DEFAULT_SAMPLE_LIMIT, help="Maximum sample rows to include in the report.")
    parser.add_argument("--apply", action="store_true", help=f"Apply registration changes after a successful preview using {REGISTRATION_CONFIRMATION_TOKEN}.")
    parser.add_argument("--confirmation-token", help="Exact confirmation token required when --apply is set.")
    parser.add_argument("--operation-id", help="Optional stable operation or idempotency identifier.")
    parser.add_argument("--requested-by", help="Optional actor identifier for the audit trail.")
    parser.add_argument("--reason", help="Optional reason for the registration request.")
    parser.add_argument("--output", help="Write a registration report to this explicit path.")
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
    if args.apply and not args.confirmation_token:
        parser.error("--apply requires --confirmation-token")

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    confirmation = args.confirmation_token
    service = ControlledFileRegistrationService(ReadOnlySQLite(db_path, query_timeout_ms=120_000), config=config)
    request = IngestionRegistrationRequest(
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
        apply=args.apply,
        confirmation_token=confirmation,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
    )
    try:
        result = service.register(request)
    except ValueError as exc:
        parser.error(str(exc))

    if args.output:
        output_format = infer_registration_report_format(args.output, args.output_format)
        write_registration_report(result, args.output, output_format)

    payload = _summary(result) if args.summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


def _summary(result: dict) -> dict:
    return {
        "search_id": result.get("search_id"),
        "status": result.get("status"),
        "registration_batch_id": result.get("registration_batch_id"),
        "request_id": result.get("request_id"),
        "apply_requested": result.get("apply_requested"),
        "dry_run": result.get("dry_run"),
        "applied_noop": result.get("applied_noop"),
        "write_transaction_executed": result.get("write_transaction_executed"),
        "confirmation_valid": result.get("confirmation_valid"),
        "database_written": result.get("database_written"),
        "requested_root_id": result.get("requested_root_id"),
        "root_id": result.get("root_id"),
        "resolved_root_name": result.get("resolved_root_name"),
        "normalized_relative_scope": result.get("normalized_relative_scope"),
        "requested_by": result.get("requested_by"),
        "reason": result.get("reason"),
        "source_type": result.get("source_type"),
        "source_reference": result.get("source_reference"),
        "schema_compatible": result.get("schema_compatible"),
        "missing_required_columns": result.get("missing_required_columns", []),
        "incompatible_columns": result.get("incompatible_columns", []),
        "file_id_generation_supported": result.get("file_id_generation_supported"),
        "discovered_count": result.get("discovered_count"),
        "proposed_insert_count": result.get("proposed_insert_count"),
        "inserted_count": result.get("inserted_count"),
        "skipped_existing_count": result.get("skipped_existing_count"),
        "filesystem_skipped_changed_count": result.get("filesystem_skipped_changed_count"),
        "filesystem_skipped_missing_count": result.get("filesystem_skipped_missing_count"),
        "filesystem_conflict_count": result.get("filesystem_conflict_count"),
        "registration_conflict_count": result.get("registration_conflict_count"),
        "conflict_count": result.get("conflict_count"),
        "unsupported_count": result.get("unsupported_count"),
        "unreadable_count": result.get("unreadable_count"),
        "processing_capped": result.get("processing_capped"),
        "discovery_complete": result.get("discovery_complete"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "warnings": result.get("warnings", []),
        "proposed_rows": result.get("proposed_rows", [])[:5],
        "inserted_rows": result.get("inserted_rows", [])[:5],
        "skipped_rows": result.get("skipped_rows", [])[:5],
        "processing_gap_rows": result.get("processing_gap_rows", [])[:5],
    }


if __name__ == "__main__":
    raise SystemExit(main())
