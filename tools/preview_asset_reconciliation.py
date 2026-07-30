from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.asset_reconciliation import (
    AssetLocationReconciliationService,
    AssetReconciliationRequest,
    LocationSpec,
)
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Preview one asset move or root remap without changing SQLite, "
            "configuration, or either filesystem location."
        )
    )
    parser.add_argument(
        "--profile",
        choices=("fixture", "production"),
        default="fixture",
    )
    parser.add_argument(
        "--config",
        help="Configuration path override; defaults to the normal application lookup.",
    )
    parser.add_argument(
        "--db-path",
        help="Explicit SQLite path; it is always opened through the read-only adapter.",
    )
    parser.add_argument("--file-id", type=int)
    parser.add_argument("--asset-id")

    parser.add_argument("--source-root-id")
    parser.add_argument("--source-relative-path")
    parser.add_argument("--source-physical-root")
    parser.add_argument("--source-observed-asset-id")
    parser.add_argument("--source-observed-sha256")
    parser.add_argument(
        "--source-identifier",
        action="append",
        default=[],
        metavar="NAMESPACE=VALUE",
    )

    parser.add_argument("--destination-root-id", required=True)
    parser.add_argument("--destination-relative-path", required=True)
    parser.add_argument("--destination-physical-root")
    parser.add_argument("--destination-observed-asset-id")
    parser.add_argument("--destination-observed-sha256")
    parser.add_argument(
        "--destination-identifier",
        action="append",
        default=[],
        metavar="NAMESPACE=VALUE",
    )
    parser.add_argument(
        "--verify-sha256",
        action="store_true",
        help="Explicitly hash at most the source and destination files.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a compact JSON projection rather than the complete evidence.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if bool(args.source_root_id) != bool(args.source_relative_path):
        parser.error(
            "--source-root-id and --source-relative-path must be supplied together"
        )

    config = load_config(args.config)
    database_path = (
        Path(args.db_path)
        if args.db_path
        else config.database.production_path
        if args.profile == "production"
        else config.database.fixture_path
    )
    source = None
    if args.source_root_id:
        source = LocationSpec(
            root_id=args.source_root_id,
            relative_path=args.source_relative_path,
            physical_root_override=args.source_physical_root,
            observed_asset_id=args.source_observed_asset_id,
            observed_sha256=args.source_observed_sha256,
            source_identifiers=_parse_identifiers(
                args.source_identifier,
                parser=parser,
            ),
        )
    destination = LocationSpec(
        root_id=args.destination_root_id,
        relative_path=args.destination_relative_path,
        physical_root_override=args.destination_physical_root,
        observed_asset_id=args.destination_observed_asset_id,
        observed_sha256=args.destination_observed_sha256,
        source_identifiers=_parse_identifiers(
            args.destination_identifier,
            parser=parser,
        ),
    )
    result = AssetLocationReconciliationService(
        ReadOnlySQLite(database_path),
        config=config,
    ).preview(
        AssetReconciliationRequest(
            file_id=args.file_id,
            asset_id=args.asset_id,
            source=source,
            destination=destination,
            verify_sha256=args.verify_sha256,
        )
    )
    payload = _summary(result) if args.summary else result
    print(
        json.dumps(
            payload,
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
            default=str,
        )
    )
    return 2 if result.get("status") == "blocked" else 0


def _parse_identifiers(
    values: list[str],
    *,
    parser: argparse.ArgumentParser,
) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []
    for value in values:
        if "=" not in value:
            parser.error(f"Invalid source identifier: {value!r}")
        namespace, identifier = value.split("=", 1)
        namespace = namespace.strip()
        identifier = identifier.strip()
        if not namespace or not identifier:
            parser.error(f"Invalid source identifier: {value!r}")
        result.append((namespace, identifier))
    return tuple(result)


def _summary(result: dict[str, object]) -> dict[str, object]:
    identity = result.get("identity")
    hashing = result.get("hashing")
    return {
        "status": result.get("status"),
        "primary_classification": result.get("primary_classification"),
        "classifications": result.get("classifications"),
        "read_only": result.get("read_only"),
        "database_written": result.get("database_written"),
        "filesystem_written": result.get("filesystem_written"),
        "configuration_written": result.get("configuration_written"),
        "schema_migrated": result.get("schema_migrated"),
        "identity_allocated": result.get("identity_allocated"),
        "apply_enabled": result.get("apply_enabled"),
        "identity": identity,
        "source": result.get("source"),
        "destination": result.get("destination"),
        "workflow_transition": result.get("workflow_transition"),
        "conflicts": result.get("conflicts"),
        "warnings": result.get("warnings"),
        "hashing": hashing,
    }


if __name__ == "__main__":
    raise SystemExit(main())
