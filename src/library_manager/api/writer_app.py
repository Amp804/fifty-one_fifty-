from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import ipaddress
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

from library_manager.api import ingestion
from library_manager.api.envelope import envelope


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8002
HOST_ENV_VAR = "LIBRARY_MANAGER_WRITER_HOST"
PORT_ENV_VAR = "LIBRARY_MANAGER_WRITER_PORT"
ACKNOWLEDGEMENT_ENV_VAR = "LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT"
ACKNOWLEDGEMENT_VALUE = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"


@asynccontextmanager
async def _writer_lifespan(app: FastAPI):  # noqa: ARG001
    _require_writer_acknowledgement()
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="Image Library Manager Controlled Writer Service",
        version="0.1.0",
        description=(
            "Explicitly enabled, unauthenticated, localhost-only API for controlled ingestion "
            "preflight, file registration, and exact-hash persistence."
        ),
        lifespan=_writer_lifespan,
    )

    @app.middleware("http")
    async def require_writer_acknowledgement(request: Request, call_next):  # noqa: ARG001
        try:
            _require_writer_acknowledgement()
        except RuntimeError:
            return JSONResponse(
                status_code=503,
                content=envelope(
                    {
                        "status": "disabled",
                        "writer_api_enabled": False,
                        "database_written": False,
                        "required_environment_variable": ACKNOWLEDGEMENT_ENV_VAR,
                    },
                    errors=[
                        {
                            "code": "writer_api_disabled",
                            "message": (
                                "The writer API is disabled. Set the documented acknowledgement in "
                                f"{ACKNOWLEDGEMENT_ENV_VAR} before using this application."
                            ),
                        }
                    ],
                ),
            )
        return await call_next(request)

    app.include_router(ingestion.preflight_router)
    app.include_router(ingestion.writer_router)
    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the explicitly enabled localhost-only controlled writer API.")
    parser.add_argument("--host", default=_resolve_host())
    parser.add_argument("--port", type=int, default=_resolve_port())
    parser.add_argument("--log-level", default="info")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _require_writer_acknowledgement()
    host = _validate_host(args.host)
    port = _validate_port(args.port)
    uvicorn.run(app, host=host, port=port, reload=False, log_level=args.log_level)
    return 0


def _require_writer_acknowledgement(value: str | None = None) -> None:
    acknowledgement = value if value is not None else os.environ.get(ACKNOWLEDGEMENT_ENV_VAR)
    if acknowledgement != ACKNOWLEDGEMENT_VALUE:
        raise RuntimeError(
            f"Set {ACKNOWLEDGEMENT_ENV_VAR} to the exact documented acknowledgement value before starting the writer API."
        )


def _resolve_host() -> str:
    raw = (os.environ.get(HOST_ENV_VAR) or DEFAULT_HOST).strip() or DEFAULT_HOST
    return _validate_host(raw)


def _resolve_port() -> int:
    raw = (os.environ.get(PORT_ENV_VAR) or str(DEFAULT_PORT)).strip()
    return _validate_port(raw)


def _validate_host(value: str) -> str:
    candidate = (value or "").strip()
    if candidate.lower() == "localhost":
        return "localhost"
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise ValueError("host must be localhost, 127.0.0.1, or ::1") from exc
    if str(address) not in {"127.0.0.1", "::1"}:
        raise ValueError("host must be localhost, 127.0.0.1, or ::1")
    return str(address)


def _validate_port(value: int | str) -> int:
    try:
        port = int(value)
    except Exception as exc:
        raise ValueError("port must be an integer between 1 and 65535") from exc
    if port < 1 or port > 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    return port


app = create_app()


if __name__ == "__main__":
    raise SystemExit(main())
