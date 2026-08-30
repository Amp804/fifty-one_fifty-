"""Preview or apply the guarded checkpoint schema v1 installation."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from library_manager.config import load_config
from library_manager.guarded_operation_checkpoint_schema_installation import (
    CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT,
    CheckpointSchemaInstallationRequest,
    GuardedOperationCheckpointSchemaInstaller,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Preview or install only guarded_operation_checkpoint.v1. "
            "Production is never selected implicitly."
        )
    )
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--backup-directory", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--profile", required=True, choices=("production", "fixture"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preview-digest")
    parser.add_argument(
        "--acknowledgement",
        help=f"Required with --apply: {CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT}",
    )
    parser.add_argument("--operation-id")
    parser.add_argument("--requested-by")
    parser.add_argument("--reason")
    parser.add_argument("--timeout-seconds", type=int, default=900)
    args = parser.parse_args(argv)
    request = CheckpointSchemaInstallationRequest(
        database_path=Path(args.db_path),
        backup_directory=Path(args.backup_directory),
        profile=args.profile,
        apply=args.apply,
        preview_digest=args.preview_digest,
        acknowledgement=args.acknowledgement,
        operation_id=args.operation_id,
        requested_by=args.requested_by,
        reason=args.reason,
        timeout_seconds=args.timeout_seconds,
    )
    try:
        installer = GuardedOperationCheckpointSchemaInstaller(
            load_config(args.config)
        )
        result = installer.apply(request) if args.apply else installer.preview(request)
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "database_written": False,
                    "failure_classification": type(exc).__name__,
                },
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    if result.get("status") in {"installable", "already_installed", "installed"}:
        return 0
    if result.get("status") == "recovery_required":
        return 3
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
