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
from library_manager.relocation_compare import (
    DEFAULT_HASH_BATCH_SIZE,
    HashVerificationOptions,
    RelocationComparisonError,
    RelocationComparisonRequest,
    compare_relocation_trees,
    derive_logical_root_mappings,
    write_comparison_reports,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare two relocation trees without modifying either tree, configuration, or SQLite."
        )
    )
    parser.add_argument("--source", required=True, help="Absolute source comparison root.")
    parser.add_argument("--destination", required=True, help="Absolute destination comparison root.")
    inventory = parser.add_mutually_exclusive_group(required=True)
    inventory.add_argument(
        "--inventory-limit",
        type=int,
        help="Inspect at most this many filesystem entries per tree and report partial results.",
    )
    inventory.add_argument(
        "--complete-inventory",
        action="store_true",
        help="Explicitly inventory both complete trees without enabling content hashing.",
    )
    parser.add_argument(
        "--profile",
        choices=("none", "fixture", "production"),
        default="none",
        help="Optional query-only SQLite profile used for registered/unregistered counts.",
    )
    parser.add_argument("--db-path", help="Explicit SQLite path opened through the read-only adapter.")
    parser.add_argument(
        "--root-id",
        action="append",
        default=[],
        help="Configured logical root to correlate with SQLite. Repeat as needed; defaults to proven roots beneath source.",
    )
    parser.add_argument(
        "--hash-mode",
        choices=("none", "stored-destination", "source-destination"),
        default="none",
        help="Optional SHA-256 comparison; disabled by default.",
    )
    hash_scope = parser.add_mutually_exclusive_group()
    hash_scope.add_argument("--hash-limit", type=int, help="Select a bounded number of hash candidates.")
    hash_scope.add_argument(
        "--hash-all",
        action="store_true",
        help="Explicitly select every eligible candidate; requires complete inventory.",
    )
    parser.add_argument(
        "--hash-sampling",
        choices=("deterministic", "random"),
        default="deterministic",
    )
    parser.add_argument("--hash-seed", type=int, default=0)
    parser.add_argument("--hash-batch-size", type=int, default=DEFAULT_HASH_BATCH_SIZE)
    parser.add_argument("--checkpoint", help="Explicit checkpoint file for resumable hashing.")
    parser.add_argument("--resume", action="store_true", help="Resume a compatible existing checkpoint.")
    parser.add_argument(
        "--overwrite-checkpoint",
        action="store_true",
        help="Explicitly replace an existing checkpoint instead of resuming it.",
    )
    parser.add_argument(
        "--output-dir",
        help="Explicit directory for atomic JSON and Markdown reports. No report is written when omitted.",
    )
    parser.add_argument(
        "--overwrite-output",
        action="store_true",
        help="Explicitly replace existing report files in --output-dir.",
    )
    parser.add_argument("--summary", action="store_true", help="Print a compact JSON summary.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.db_path and args.profile != "none":
        parser.error("--db-path and --profile are mutually exclusive")
    if args.root_id and not args.db_path and args.profile == "none":
        parser.error("--root-id requires --profile or --db-path")
    if args.hash_mode == "none" and (
        args.hash_limit
        or args.hash_all
        or args.checkpoint
        or args.resume
        or args.overwrite_checkpoint
    ):
        parser.error("Hash controls require a non-none --hash-mode")
    if args.hash_mode != "none" and not args.hash_limit and not args.hash_all:
        parser.error("Hash verification requires --hash-limit or explicit --hash-all")
    if args.hash_all and not args.complete_inventory:
        parser.error("--hash-all requires --complete-inventory")
    if args.hash_sampling == "random" and not args.complete_inventory:
        parser.error("Random hash sampling requires --complete-inventory")
    if args.resume and not args.checkpoint:
        parser.error("--resume requires --checkpoint")
    if args.overwrite_checkpoint and not args.checkpoint:
        parser.error("--overwrite-checkpoint requires --checkpoint")
    if args.overwrite_output and not args.output_dir:
        parser.error("--overwrite-output requires --output-dir")

    config = load_config()
    db = None
    mappings = ()
    if args.db_path or args.profile != "none":
        db_path = Path(args.db_path) if args.db_path else (
            config.database.production_path
            if args.profile == "production"
            else config.database.fixture_path
        )
        db = ReadOnlySQLite(db_path, query_timeout_ms=120_000)
        mappings = derive_logical_root_mappings(
            config,
            db,
            Path(args.source),
            root_ids=args.root_id or None,
        )

    request = RelocationComparisonRequest(
        source_root=Path(args.source),
        destination_root=Path(args.destination),
        inventory_limit=None if args.complete_inventory else args.inventory_limit,
        logical_root_mappings=mappings,
        hash_options=HashVerificationOptions(
            mode=args.hash_mode,
            limit=args.hash_limit,
            hash_all=args.hash_all,
            sampling=args.hash_sampling,
            random_seed=args.hash_seed,
            batch_size=args.hash_batch_size,
            checkpoint_path=Path(args.checkpoint) if args.checkpoint else None,
            resume=args.resume,
            overwrite_checkpoint=args.overwrite_checkpoint,
        ),
    )
    try:
        result = compare_relocation_trees(
            request,
            db=db,
            repository_root=REPO_ROOT,
        )
        if args.output_dir:
            write_comparison_reports(
                result,
                Path(args.output_dir),
                overwrite=args.overwrite_output,
            )
    except (RelocationComparisonError, FileExistsError) as exc:
        parser.error(str(exc))

    payload = _summary(result) if args.summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return 0 if result.get("status") != "blocked" else 2


def _summary(result: dict[str, object]) -> dict[str, object]:
    source = result.get("source_inventory") or {}
    destination = result.get("destination_inventory") or {}
    comparison = result.get("comparison") or {}
    registration = result.get("registration") or {}
    hashes = result.get("hash_verification") or {}
    containment = result.get("containment") or {}
    return {
        "status": result.get("status"),
        "completion_status": result.get("completion_status"),
        "comparison_complete": result.get("comparison_complete"),
        "read_only": result.get("read_only"),
        "apply_enabled": result.get("apply_enabled"),
        "database_written": result.get("database_written"),
        "files_written": result.get("files_written"),
        "source_file_count": source.get("file_count"),
        "destination_file_count": destination.get("file_count"),
        "source_directory_count": source.get("directory_count"),
        "destination_directory_count": destination.get("directory_count"),
        "source_file_bytes": source.get("total_file_bytes"),
        "destination_file_bytes": destination.get("total_file_bytes"),
        "source_only_file_count": comparison.get("source_only_file_count"),
        "destination_only_file_count": comparison.get("destination_only_file_count"),
        "file_directory_type_mismatch_count": comparison.get("file_directory_type_mismatch_count"),
        "size_mismatch_count": comparison.get("size_mismatch_count"),
        "registered_file_count": registration.get("registered_file_count"),
        "source_registered_present": registration.get("source_present_count"),
        "destination_registered_present": registration.get("destination_present_count"),
        "source_physical_unregistered": registration.get("source_physical_unregistered_count"),
        "destination_physical_unregistered": registration.get("destination_physical_unregistered_count"),
        "hash_verification": {
            key: hashes.get(key)
            for key in (
                "mode",
                "complete",
                "processed",
                "matched",
                "mismatched",
                "failed",
                "skipped",
                "remaining",
                "total",
                "checkpoint_path",
            )
        },
        "containment": {
            key: containment.get(key)
            for key in (
                "lexical_containment_proven",
                "resolved_containment_proven",
                "reparse_free_traversal_proven",
            )
        },
        "artifacts": result.get("artifacts"),
        "warnings": result.get("warnings", []),
    }


if __name__ == "__main__":
    raise SystemExit(main())
