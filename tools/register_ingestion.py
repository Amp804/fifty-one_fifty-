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
    REGISTRATION_REPORT_FAILURE_EXIT_CODE,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
    RegistrationReportPublicationError,
    discard_registration_report_reservation,
    infer_registration_report_format,
    preflight_registration_report,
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
    parser.add_argument("--source-history-job-id", help="Reconcile against this pre-move source inventory. Requires exact hashes.")
    parser.add_argument("--compute-hashes", action="store_true", help="Compute exact hashes only after candidate/byte limits pass; required for every apply targeting the canonically configured production database.")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES, help="Hard cap on discovered filesystem entries.")
    parser.add_argument(
        "--large-scan-threshold",
        type=int,
        default=DEFAULT_LARGE_SCAN_THRESHOLD,
        help="Block registration when the discovered scope exceeds this threshold. Effective default: 50000.",
    )
    parser.add_argument("--allow-large-scan", action="store_true", help="Allow a scan to proceed after threshold checks.")
    parser.add_argument("--sample-limit", type=int, default=DEFAULT_SAMPLE_LIMIT, help="Maximum sample rows to include in the report.")
    parser.add_argument("--apply", action="store_true", help="Apply only when profile and canonical database target agree, a fresh complete descriptor matches --preview-digest, and fixed 1,000-candidate, 10-GiB, and operation-wide 15-minute limits pass; the human acknowledgement is a separate safety guard.")
    parser.add_argument("--confirmation-token", help=f"Human safety acknowledgement ({REGISTRATION_CONFIRMATION_TOKEN}); it is not preview authorization or authentication.")
    parser.add_argument("--preview-digest", help="SHA-256 registration_preview_digest returned by the separately reviewed preview; required for apply.")
    parser.add_argument("--operation-id", help="Operation provenance identifier. Required for apply; it is not idempotency or replay protection.")
    parser.add_argument("--requested-by", help="Operator provenance. Required for apply.")
    parser.add_argument("--reason", help="Reviewed reason provenance. Required for apply.")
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
    if args.apply and not args.preview_digest:
        parser.error("--apply requires --preview-digest")
    if args.apply and not args.operation_id:
        parser.error("--apply requires --operation-id")
    if args.apply and not args.requested_by:
        parser.error("--apply requires --requested-by")
    if args.apply and not args.reason:
        parser.error("--apply requires --reason")

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    confirmation = args.confirmation_token
    service = ControlledFileRegistrationService(ReadOnlySQLite(db_path, query_timeout_ms=120_000), config=config)
    report_reservation = None
    output_format = None
    if args.output:
        output_format = infer_registration_report_format(args.output, args.output_format)
        try:
            report_reservation = preflight_registration_report(
                args.output,
                output_format,
                config=config,
            )
        except (
            FileExistsError,
            OSError,
            ValueError,
            RegistrationReportPublicationError,
        ) as exc:
            parser.error(str(exc))
    request = IngestionRegistrationRequest(
        profile=args.profile,
        root_id=args.root_id,
        relative_path=args.relative_path,
        folder=args.folder,
        recursive=args.recursive,
        source_type=args.source_type,
        source_reference=args.source_reference,
        source_history_job_id=args.source_history_job_id,
        compute_hashes=args.compute_hashes,
        max_files=args.max_files,
        large_scan_threshold=args.large_scan_threshold,
        allow_large_scan=args.allow_large_scan,
        sample_limit=args.sample_limit,
        apply=args.apply,
        confirmation_token=confirmation,
        preview_digest=args.preview_digest,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
    )
    try:
        result = service.register(request)
    except ValueError as exc:
        if report_reservation is not None:
            discard_registration_report_reservation(report_reservation)
        parser.error(str(exc))
    except BaseException:
        if report_reservation is not None:
            discard_registration_report_reservation(report_reservation)
        raise

    if args.output:
        assert output_format is not None and report_reservation is not None
        try:
            write_registration_report(
                result,
                args.output,
                output_format,
                reservation=report_reservation,
                config=config,
            )
            result["report_status"] = "published"
            result["report_path"] = str(Path(args.output).resolve())
        except BaseException as exc:
            classification = (
                exc.classification
                if isinstance(exc, RegistrationReportPublicationError)
                else "unexpected_report_publication_failure"
            )
            result["report_status"] = "failed"
            result["report_failure"] = {
                "classification": classification,
                "message": (
                    str(exc)
                    if isinstance(exc, RegistrationReportPublicationError)
                    else f"Unexpected report publication failure: {type(exc).__name__}."
                ),
            }
            payload = _summary(result) if args.summary else result
            print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
            return (
                REGISTRATION_REPORT_FAILURE_EXIT_CODE
                if result.get("database_written")
                else 1
            )
    else:
        result["report_status"] = "not_requested"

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
        "preview_digest_valid": result.get("preview_digest_valid"),
        "registration_preview_descriptor_version": result.get("registration_preview_descriptor_version"),
        "registration_preview_digest": result.get("registration_preview_digest"),
        "database_written": result.get("database_written"),
        "report_status": result.get("report_status"),
        "report_failure": result.get("report_failure"),
        "requested_root_id": result.get("requested_root_id"),
        "root_id": result.get("root_id"),
        "resolved_root_name": result.get("resolved_root_name"),
        "normalized_relative_scope": result.get("normalized_relative_scope"),
        "requested_by": result.get("requested_by"),
        "reason": result.get("reason"),
        "source_type": result.get("source_type"),
        "source_reference": result.get("source_reference"),
        "source_history": result.get("source_history"),
        "schema_compatible": result.get("schema_compatible"),
        "missing_required_columns": result.get("missing_required_columns", []),
        "incompatible_columns": result.get("incompatible_columns", []),
        "file_id_generation_supported": result.get("file_id_generation_supported"),
        "discovered_count": result.get("discovered_count"),
        "proposed_insert_count": result.get("proposed_insert_count"),
        "inserted_count": result.get("inserted_count"),
        "inserted_file_ids": result.get("inserted_file_ids", []),
        "inserted_asset_ids": result.get("inserted_asset_ids", []),
        "inserted_id_pairs": result.get("inserted_id_pairs", []),
        "commit_status": result.get("commit_status"),
        "enrichment_status": result.get("enrichment_status"),
        "enrichment_failure": result.get("enrichment_failure"),
        "recovery_status": result.get("recovery_status"),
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
