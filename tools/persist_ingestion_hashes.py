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
from library_manager.ingestion_hash_persistence import (
    HASH_PERSISTENCE_CONFIRMATION_TOKEN,
    HASH_PERSISTENCE_MAX_FILES,
    HASH_PERSISTENCE_SAMPLE_LIMIT,
    ExactHashPersistenceService,
    IngestionHashPersistenceRequest,
    infer_hash_persistence_report_format,
    write_hash_persistence_report,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Persist exact SHA-256 evidence for already-registered files.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and opens read-only for inspection.")
    parser.add_argument("--root-id", required=True, help="Configured logical root identifier.")
    parser.add_argument("--relative-path", help="Root-relative scope to inspect.")
    parser.add_argument("--folder", help="Alias for --relative-path.")
    parser.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--file-id", action="append", type=int, dest="file_ids", help="Explicit registered file ID to persist.")
    parser.add_argument("--file-ids", dest="file_ids_csv", help="Comma-separated explicit registered file IDs to persist.")
    parser.add_argument("--max-files", type=int, default=HASH_PERSISTENCE_MAX_FILES, help="Hard cap on requested file IDs per operation.")
    parser.add_argument("--apply", action="store_true", help="Apply hash persistence after a successful preview using the exact confirmation token.")
    parser.add_argument("--confirmation-token", help="Exact confirmation token required when --apply is set.")
    parser.add_argument("--operation-id", help="Stable operation or idempotency identifier.")
    parser.add_argument("--requested-by", help="Optional actor identifier for the audit trail.")
    parser.add_argument("--reason", help="Optional reason for the hash persistence request.")
    parser.add_argument("--source-type", help="Optional source metadata only.")
    parser.add_argument("--source-reference", help="Optional source reference metadata only.")
    parser.add_argument("--sample-limit", type=int, default=HASH_PERSISTENCE_SAMPLE_LIMIT, help="Maximum sample rows to include in the report.")
    parser.add_argument("--output", help="Write a persistence report to this explicit path.")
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
    ct = args.confirmation_token

    file_ids = list(args.file_ids or [])
    file_ids.extend(_parse_csv_file_ids(args.file_ids_csv))

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    service = ExactHashPersistenceService(ReadOnlySQLite(db_path, query_timeout_ms=120_000), config=config)
    request = IngestionHashPersistenceRequest(
        profile=args.profile,
        root_id=args.root_id,
        relative_path=args.relative_path,
        folder=args.folder,
        recursive=args.recursive,
        file_ids=file_ids,
        max_files=args.max_files,
        apply=args.apply,
        confirmation_token=ct,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
        source_type=args.source_type,
        source_reference=args.source_reference,
        sample_limit=args.sample_limit,
    )
    try:
        result = service.persist(request)
    except ValueError as exc:
        parser.error(str(exc))

    if args.output:
        output_format = infer_hash_persistence_report_format(args.output, args.output_format)
        write_hash_persistence_report(result, args.output, output_format)

    payload = _summary(result) if args.summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0


def _parse_csv_file_ids(values: str | None) -> list[int]:
    if not values:
        return []
    result: list[int] = []
    for value in values.split(","):
        value = value.strip()
        if value:
            result.append(int(value))
    return result


def _summary(result: dict) -> dict:
    return {
        "search_id": result.get("search_id"),
        "status": result.get("status"),
        "operation_id": result.get("operation_id"),
        "request_id": result.get("request_id"),
        "apply_requested": result.get("apply_requested"),
        "dry_run": result.get("dry_run"),
        "applied_noop": result.get("applied_noop"),
        "write_transaction_executed": result.get("write_transaction_executed"),
        "confirmation_valid": result.get("confirmation_valid"),
        "read_only": result.get("read_only"),
        "database_written": result.get("database_written"),
        "requested_root_id": result.get("requested_root_id"),
        "resolved_root_name": result.get("resolved_root_name"),
        "relative_path": result.get("relative_path"),
        "requested_file_ids": result.get("requested_file_ids"),
        "eligible_file_ids": result.get("eligible_file_ids"),
        "candidate_count": result.get("candidate_count"),
        "hashed_count": result.get("hashed_count"),
        "proposed_insert_count": result.get("proposed_insert_count"),
        "inserted_count": result.get("inserted_count"),
        "already_present_count": result.get("already_present_count"),
        "conflict_count": result.get("conflict_count"),
        "duplicate_content_match_count": result.get("duplicate_content_match_count"),
        "missing_count": result.get("missing_count"),
        "unreadable_count": result.get("unreadable_count"),
        "unstable_count": result.get("unstable_count"),
        "processing_capped": result.get("processing_capped"),
        "discovery_complete": result.get("discovery_complete"),
        "schema_compatible": result.get("schema_compatible"),
        "file_id_generation_supported": result.get("file_id_generation_supported"),
        "hash_algorithm": result.get("hash_algorithm"),
        "bytes_hashed": result.get("bytes_hashed"),
        "query_only": result.get("query_only"),
        "query_counts": result.get("query_counts"),
        "timing_ms": result.get("timing_ms"),
        "blocked_reasons": result.get("blocked_reasons", []),
        "warnings": result.get("warnings", []),
        "sample_rows": result.get("sample_rows", [])[:5],
        "inserted_rows": result.get("inserted_rows", [])[:5],
        "already_present_rows": result.get("already_present_rows", [])[:5],
        "conflict_rows": result.get("conflict_rows", [])[:5],
        "duplicate_content_matches": result.get("duplicate_content_matches", [])[:5],
        "requested_by": result.get("requested_by"),
        "reason": result.get("reason"),
        "source_type": result.get("source_type"),
        "source_reference": result.get("source_reference"),
        "audit_status": result.get("audit_status"),
        "audit_record_id": result.get("audit_record_id"),
    }


if __name__ == "__main__":
    raise SystemExit(main())
