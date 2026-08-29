"""Preview or apply the one-trigger asset-identity v1 reconciliation."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from library_manager.asset_identity_schema_reconciliation import (
    DEFAULT_TIMEOUT_SECONDS,
    RECONCILIATION_ACKNOWLEDGEMENT,
    AssetIdentityInsertAuthorizationReconciler,
    AssetIdentitySchemaReconciliationRequest,
)
from library_manager.config import load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--backup-directory", required=True, type=Path)
    parser.add_argument(
        "--config",
        help="Configuration path used to prove the requested database target.",
    )
    parser.add_argument("--requested-by", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument(
        "--profile",
        required=True,
        choices=("production", "fixture"),
    )
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preview-digest")
    parser.add_argument("--acknowledgement")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    request = AssetIdentitySchemaReconciliationRequest(
        database_path=args.db_path,
        backup_directory=args.backup_directory,
        requested_by=args.requested_by,
        reason=args.reason,
        profile=args.profile,
        timeout_seconds=args.timeout_seconds,
        apply=args.apply,
        preview_digest=args.preview_digest,
        acknowledgement=args.acknowledgement,
    )
    reconciler = AssetIdentityInsertAuthorizationReconciler(load_config(args.config))
    result = reconciler.apply(request) if args.apply else reconciler.preview(request)
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    if result["status"] in {"eligible", "already_ready", "reconciled"}:
        return 0
    if result["status"] == "recovery_required":
        return 3
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
