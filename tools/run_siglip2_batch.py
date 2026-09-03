"""Operator CLI for the bounded whole-image SigLIP2 executor.

Preview is the default and never loads a model.  Apply requires both the
exact acknowledgement and the exact manifest digest; a concrete model runner
is intentionally supplied by the production operator rather than discovered
from an unpinned path.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from library_manager.config import load_config
from library_manager.siglip2_batch import (
    BATCH_ACKNOWLEDGEMENT,
    DEFAULT_MAX_BATCH_ROWS,
    SigLIP2BatchError,
    SigLIP2BatchExecutor,
    load_batch_manifest,
    TransformersSigLIP2Runner,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate or execute a bounded whole-image SigLIP2 manifest.")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--db", type=Path, default=None, help="SQLite target; defaults to configured production path")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--max-rows", type=int, default=DEFAULT_MAX_BATCH_ROWS)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--expected-digest", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--acknowledgement", default=None)
    parser.add_argument("--progress-dir", type=Path, default=None)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype", default="float16")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
        db_path = args.db or config.database.production_path
        manifest = load_batch_manifest(args.manifest, expected_digest=args.expected_digest, max_rows=args.max_rows)
        executor = SigLIP2BatchExecutor(db_path, config, max_rows=args.max_rows)
        if not args.apply:
            if args.limit is None or type(args.limit) is not int or args.limit <= 0 or len(manifest.entries) > args.limit:
                raise SigLIP2BatchError("batch_limit_required", "Preview requires an explicit bounded --limit.")
            print(json.dumps(executor.preview(manifest).to_dict(), indent=2, sort_keys=True))
            return 0
        if args.acknowledgement != BATCH_ACKNOWLEDGEMENT:
            raise SigLIP2BatchError("acknowledgement_required", f"--acknowledgement must equal {BATCH_ACKNOWLEDGEMENT!r}.")
        if args.progress_dir is None:
            raise SigLIP2BatchError("progress_dir_required", "--progress-dir is required for apply.")
        if args.limit is None:
            raise SigLIP2BatchError("batch_limit_required", "--limit is required for apply.")
        # Keep construction lazy: schema/target/receipt preflight must complete
        # before model loading, and an all-complete resume must not load a model.
        runner_factory = lambda policy: TransformersSigLIP2Runner(policy, device=args.device, dtype=args.dtype)
        result = executor.apply(manifest, acknowledgement=args.acknowledgement,
                                manifest_digest_value=args.expected_digest,
                                progress_dir=args.progress_dir, runner_factory=runner_factory, limit=args.limit)
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0 if result.status == "complete" else 2
    except SigLIP2BatchError as exc:
        print(json.dumps({"status": "blocked", "code": exc.code, "message": str(exc), **exc.details}, sort_keys=True), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({"status": "blocked", "code": "batch_cli_error", "message": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
