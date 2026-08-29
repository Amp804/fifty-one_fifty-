"""CLI for the guarded legacy UUID backfill (preview is the default)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from library_manager.asset_identity_backfill import (
    BACKFILL_ACKNOWLEDGEMENT,
    AssetIdentityBackfillExecutor,
    BackfillRequest,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--backup-directory", required=True, type=Path)
    parser.add_argument("--requested-by", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--batch-size", type=int, default=5_000)
    parser.add_argument("--collision-retry-limit", type=int, default=8)
    parser.add_argument("--timeout-seconds", type=int, default=24 * 60 * 60)
    parser.add_argument("--profile", default="fixture")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--preview-digest")
    parser.add_argument("--acknowledgement")
    parser.add_argument("--operation-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    request = BackfillRequest(
        database_path=args.db_path,
        backup_directory=args.backup_directory,
        apply=args.apply,
        resume=args.resume,
        preview_digest=args.preview_digest,
        acknowledgement=args.acknowledgement,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
        batch_size=args.batch_size,
        collision_retry_limit=args.collision_retry_limit,
        timeout_seconds=args.timeout_seconds,
        profile=args.profile,
    )
    executor = AssetIdentityBackfillExecutor()
    result = executor.resume(request) if args.resume else executor.apply(request) if args.apply else executor.preview(request)
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    return 0 if result["status"] in {"preview", "already_complete", "complete"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
