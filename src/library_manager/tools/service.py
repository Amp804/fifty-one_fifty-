from __future__ import annotations

import argparse
import os
import threading

import uvicorn

from library_manager.api.app import app, create_app


def _watch_fixture_launcher() -> None:
    """Stop this fixture service if its launcher exits, including window closure."""
    raw = os.environ.get("STUDIO_FIXTURE_PARENT_PID")
    if not raw:
        return
    if os.name != "nt" or not raw.isdecimal() or int(raw) < 1:
        raise RuntimeError("Invalid fixture launcher parent.")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, int(raw))
    if not handle:
        raise RuntimeError("Fixture launcher is no longer available.")
    def watch() -> None:
        result = kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
        kernel.CloseHandle(handle)
        os._exit(0 if result == 0 else 1)
    threading.Thread(target=watch, name="fixture-launcher-watch", daemon=True).start()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local Fifty One Fifty FastAPI service.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--studio-fixture", action="store_true", help="Mount guarded Studio fixture routes.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.studio_fixture and args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("The Studio fixture service requires a loopback host.")
    _watch_fixture_launcher()
    service = create_app(studio_fixture=True) if args.studio_fixture else app
    uvicorn.run(service, host=args.host, port=args.port, reload=False, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
