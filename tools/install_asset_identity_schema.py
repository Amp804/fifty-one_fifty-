"""CLI for the separately authorized asset_identity.v1 schema install."""
from __future__ import annotations
import argparse, json, sqlite3, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from library_manager.asset_identity_schema_installation import AssetIdentitySchemaInstaller, SchemaInstallationRequest, SCHEMA_INSTALL_ACKNOWLEDGEMENT

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preview or install only the canonical asset_identity.v1 schema.")
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--backup-dir", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preview-digest")
    parser.add_argument("--acknowledgement", help=f"Required with --apply: {SCHEMA_INSTALL_ACKNOWLEDGEMENT}")
    parser.add_argument("--operation-id")
    parser.add_argument("--requested-by")
    parser.add_argument("--reason")
    parser.add_argument("--timeout-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    request = SchemaInstallationRequest(Path(args.db_path), Path(args.backup_dir), args.apply, args.preview_digest, args.acknowledgement, args.operation_id, args.requested_by, args.reason, args.timeout_seconds)
    try:
        result = AssetIdentitySchemaInstaller().apply(request) if args.apply else AssetIdentitySchemaInstaller().preview(request)
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError) as exc:
        print(json.dumps({"status":"error","database_written":False,"failure_classification":type(exc).__name__}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    if result.get("status") in {"installable", "already_installed", "installed"}:
        return 0
    if result.get("failure_classification") in {
        "commit_confirmed_after_error", "commit_outcome_indeterminate",
    }:
        return 3
    return 2

if __name__ == "__main__":
    raise SystemExit(main())
