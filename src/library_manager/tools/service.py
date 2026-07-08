from __future__ import annotations

import argparse

import uvicorn

from library_manager.api.app import app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local Fifty One Fifty FastAPI service.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    uvicorn.run(app, host=args.host, port=args.port, reload=False, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
