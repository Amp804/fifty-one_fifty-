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
from library_manager.search_capabilities import search_capability_registry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect read-only search capability inventory.")
    parser.add_argument("--profile", choices=("fixture", "production"), default="fixture", help="Configured database profile to inspect.")
    parser.add_argument("--db-path", help="Explicit SQLite database path. Overrides --profile and is still opened read-only.")
    parser.add_argument("--summary", action="store_true", help="Print only summary counts and capability IDs by status.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    db_path = Path(args.db_path) if args.db_path else (
        config.database.production_path if args.profile == "production" else config.database.fixture_path
    )
    registry = search_capability_registry(ReadOnlySQLite(db_path, query_timeout_ms=120_000))
    payload = _summary_payload(registry) if args.summary else registry
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _summary_payload(registry: dict) -> dict:
    by_status: dict[str, list[str]] = {}
    for item in registry["capabilities"]:
        by_status.setdefault(item["status"], []).append(item["id"])
    return {
        "db_path": registry["db_path"],
        "query_only": registry["query_only"],
        "summary": registry["summary"],
        "capabilities_by_status": {status: sorted(ids) for status, ids in sorted(by_status.items())},
    }


if __name__ == "__main__":
    raise SystemExit(main())
