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
    validate_comparison_paths,
    write_comparison_reports,
)

EXIT_CLEAN = 0
EXIT_USAGE = 2
EXIT_DIFFERENCES = 3
EXIT_PARTIAL = 4
EXIT_BLOCKED = 5
EXIT_OPERATIONAL_FAILURE = 6


def _blocked_request(reason: str) -> dict[str, object]:
    return {
        "status": "blocked",
        "completion_status": "blocked",
        "comparison_complete": False,
        "read_only": True,
        "apply_enabled": False,
        "database_written": False,
        "files_written": False,
        "source_files_written": False,
        "destination_files_written": False,
        "artifacts": {
            "manifest_path": None,
            "markdown_path": None,
            "checkpoint_path": None,
            "checkpoint_written": False,
            "artifact_files_written": 0,
            "ordinary_files_written": False,
        },
        "blocked_reasons": [reason],
        "warnings": [],
    }


def _emit_blocked_request(reason: str, *, summary: bool) -> int:
    result = _blocked_request(reason)
    payload = _summary(result) if summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True))
    return EXIT_BLOCKED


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
    if args.output_dir is not None and args.output_dir == "":
        return _emit_blocked_request(
            "Explicit output directory path must not be empty.",
            summary=args.summary,
        )
    if args.checkpoint is not None and args.checkpoint == "":
        return _emit_blocked_request(
            "Explicit checkpoint path must not be empty.",
            summary=args.summary,
        )
    if args.db_path is not None and args.profile != "none":
        parser.error("--db-path and --profile are mutually exclusive")
    if args.inventory_limit is not None and args.inventory_limit <= 0:
        parser.error("--inventory-limit must be greater than zero")
    if args.hash_limit is not None and args.hash_limit <= 0:
        parser.error("--hash-limit must be greater than zero")
    if args.hash_batch_size <= 0:
        parser.error("--hash-batch-size must be greater than zero")
    if args.root_id and args.db_path is None and args.profile == "none":
        parser.error("--root-id requires --profile or --db-path")
    if args.hash_mode == "none" and (
        args.hash_limit
        or args.hash_all
        or args.checkpoint is not None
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
    if args.resume and args.checkpoint is None:
        parser.error("--resume requires --checkpoint")
    if args.overwrite_checkpoint and args.checkpoint is None:
        parser.error("--overwrite-checkpoint requires --checkpoint")
    if args.overwrite_output and args.output_dir is None:
        parser.error("--overwrite-output requires --output-dir")

    output_directory = args.output_dir if args.output_dir is not None else None
    hash_options = HashVerificationOptions(
        mode=args.hash_mode,
        limit=args.hash_limit,
        hash_all=args.hash_all,
        sampling=args.hash_sampling,
        random_seed=args.hash_seed,
        batch_size=args.hash_batch_size,
        checkpoint_path=args.checkpoint if args.checkpoint is not None else None,
        resume=args.resume,
        overwrite_checkpoint=args.overwrite_checkpoint,
    )
    artifact_paths: list[Path | str] = []
    artifact_file_paths: list[Path | str] = []
    artifact_directory_paths: list[Path | str] = []
    if output_directory is not None:
        artifact_paths.append(output_directory)
        artifact_directory_paths.append(output_directory)
    if hash_options.checkpoint_path is not None:
        artifact_file_paths.append(hash_options.checkpoint_path)
    request = RelocationComparisonRequest(
        source_root=args.source,
        destination_root=args.destination,
        inventory_limit=None if args.complete_inventory else args.inventory_limit,
        database_path=args.db_path,
        hash_options=hash_options,
        artifact_paths=tuple(artifact_paths),
        artifact_file_paths=tuple(artifact_file_paths),
        artifact_directory_paths=tuple(artifact_directory_paths),
    )
    try:
        try:
            normalized_request = request.normalized()
        except RelocationComparisonError as exc:
            return _emit_blocked_request(str(exc), summary=args.summary)
        normalized_output_directory = (
            normalized_request.artifact_directory_paths[0]
            if output_directory is not None
            else None
        )
        if normalized_output_directory is not None:
            manifest_path = normalized_output_directory / "relocation_comparison.json"
            markdown_path = normalized_output_directory / "relocation_comparison.md"
            normalized_request = RelocationComparisonRequest(
                source_root=normalized_request.source_root,
                destination_root=normalized_request.destination_root,
                inventory_limit=normalized_request.inventory_limit,
                database_path=normalized_request.database_path,
                logical_root_mappings=normalized_request.logical_root_mappings,
                hash_options=normalized_request.hash_options,
                artifact_paths=(
                    *normalized_request.artifact_paths,
                    manifest_path,
                    markdown_path,
                ),
                artifact_file_paths=(
                    *normalized_request.artifact_file_paths,
                    manifest_path,
                    markdown_path,
                ),
                artifact_directory_paths=normalized_request.artifact_directory_paths,
            ).normalized()
        preflight_artifacts = list(normalized_request.artifact_paths)
        if normalized_request.hash_options.checkpoint_path is not None:
            preflight_artifacts.append(normalized_request.hash_options.checkpoint_path)
        path_validation = validate_comparison_paths(
            normalized_request.source_root,
            normalized_request.destination_root,
            artifact_paths=preflight_artifacts,
            artifact_file_paths=normalized_request.artifact_file_paths,
            artifact_directory_paths=normalized_request.artifact_directory_paths,
        )
        if not path_validation["safe"]:
            result = compare_relocation_trees(normalized_request, repository_root=REPO_ROOT)
            payload = _summary(result) if args.summary else result
            print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
            return EXIT_BLOCKED

        db = None
        mappings = ()
        if normalized_request.database_path is not None or args.profile != "none":
            config = load_config()
            db_path = (
                normalized_request.database_path
                if normalized_request.database_path is not None
                else (
                    config.database.production_path
                    if args.profile == "production"
                    else config.database.fixture_path
                )
            )
            db = ReadOnlySQLite(db_path, query_timeout_ms=120_000)
            mappings = derive_logical_root_mappings(
                config,
                db,
                normalized_request.source_root,
                root_ids=args.root_id or None,
            )
        request = RelocationComparisonRequest(
            source_root=normalized_request.source_root,
            destination_root=normalized_request.destination_root,
            inventory_limit=normalized_request.inventory_limit,
            database_path=normalized_request.database_path,
            logical_root_mappings=mappings,
            hash_options=normalized_request.hash_options,
            artifact_paths=normalized_request.artifact_paths,
            artifact_file_paths=normalized_request.artifact_file_paths,
            artifact_directory_paths=normalized_request.artifact_directory_paths,
        )
        result = compare_relocation_trees(
            request,
            db=db,
            repository_root=REPO_ROOT,
        )
        if output_directory is not None and result.get("status") != "blocked":
            write_comparison_reports(
                result,
                normalized_request.artifact_directory_paths[0],
                overwrite=args.overwrite_output,
            )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "operational_failure",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "read_only": True,
                    "apply_enabled": False,
                    "database_written": False,
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return EXIT_OPERATIONAL_FAILURE

    payload = _summary(result) if args.summary else result
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, default=str))
    return _exit_code(result)


def _exit_code(result: dict[str, object]) -> int:
    status_value = str(result.get("status") or "")
    completion = str(result.get("completion_status") or "")
    if status_value == "blocked":
        return EXIT_BLOCKED
    if completion != "complete" or status_value == "partial":
        return EXIT_PARTIAL
    if status_value == "differences_found":
        return EXIT_DIFFERENCES
    if status_value == "ok":
        return EXIT_CLEAN
    return EXIT_OPERATIONAL_FAILURE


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
        "source_files_written": result.get("source_files_written"),
        "destination_files_written": result.get("destination_files_written"),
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
                "hash_all_requested",
                "candidate_scope_complete",
                "eligible_total",
                "selection_complete",
                "complete",
                "processing_complete",
                "verification_successful",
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
        "blocked_reasons": result.get("blocked_reasons", []),
        "warnings": result.get("warnings", []),
    }


if __name__ == "__main__":
    raise SystemExit(main())
