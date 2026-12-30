"""Preview or execute a guarded same-volume move of registered files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from library_manager.managed_file_move import (
    MOVE_ACKNOWLEDGEMENT,
    ManagedFileMoveExecutor,
    ManagedFileMoveRequest,
)
from library_manager.production_move_v2 import ProductionV2MoveExecutor


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--profile", default="fixture")
    parser.add_argument("--v2-backup-directory", type=Path,
                        help="Use the production v2 mover and store a verified backup in this existing directory.")
    parser.add_argument("--requested-by", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=3_600)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--preview-digest")
    parser.add_argument("--acknowledgement")
    parser.add_argument("--operation-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    request = ManagedFileMoveRequest(
        database_path=args.db_path,
        manifest_path=args.manifest,
        config_path=args.config,
        apply=args.apply,
        resume=args.resume,
        preview_digest=args.preview_digest,
        acknowledgement=args.acknowledgement,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
        timeout_seconds=args.timeout_seconds,
        profile=args.profile,
    )
    executor = (ProductionV2MoveExecutor(args.v2_backup_directory)
                if args.v2_backup_directory is not None else ManagedFileMoveExecutor())
    result = executor.resume(request) if args.resume else executor.apply(request) if args.apply else executor.preview(request)
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    return 0 if result["status"] in {"preview", "complete", "already_complete"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
