from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.exception_handlers import request_validation_exception_handler as fastapi_request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import uvicorn

from library_manager.api import (
    datasets,
    duplicates,
    environment,
    ingestion,
    face_search,
    files,
    health,
    models,
    people,
    processing,
    providers,
    relocation,
    roots,
    search,
    schema,
    studio,
    tag_audit,
)
from library_manager.api.envelope import envelope


def create_app(*, studio_fixture: bool = False) -> FastAPI:
    app = FastAPI(
        title="Image Library Manager Studio Fixture Service" if studio_fixture else "Image Library Manager Read-Only Service",
        version="0.2.0",
        description=(
            "Read-only library API with guarded Studio operations for disposable fixtures."
            if studio_fixture else "Read-only API over the authoritative SQLite image library."
        ),
    )

    @app.exception_handler(RequestValidationError)
    async def search_request_validation_exception_handler(request, exc: RequestValidationError):
        if request.url.path != "/search/execute":
            return await fastapi_request_validation_exception_handler(request, exc)
        messages = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", ()) if part != "body")
            message = error.get("msg", "Invalid request")
            if location:
                message = f"{location}: {message}"
            messages.append({"code": "invalid_request", "message": message})
        return JSONResponse(
            status_code=422,
            content=envelope(
                {
                    "status": "blocked",
                    "read_only": True,
                    "database_written": False,
                    "would_run": False,
                    "would_exceed_threshold": False,
                    "returned": 0,
                    "scanned": 0,
                    "warnings": [],
                    "suggestions": [],
                    "timing_ms": {"total": 0.0},
                },
                errors=messages,
            ),
        )

    app.include_router(health.router)
    app.include_router(environment.router)
    app.include_router(schema.router)
    app.include_router(search.router)
    app.include_router(models.router)
    app.include_router(providers.router)
    app.include_router(roots.router)
    app.include_router(relocation.router)
    app.include_router(files.router)
    app.include_router(processing.router)
    app.include_router(people.router)
    app.include_router(duplicates.router)
    app.include_router(face_search.router)
    app.include_router(datasets.router)
    app.include_router(tag_audit.router)
    app.include_router(ingestion.preflight_router)
    app.include_router(studio.router)
    if studio_fixture:
        app.include_router(studio.fixture_router)
        app.include_router(studio.editing_router, dependencies=[Depends(studio.require_fixture_profile)])
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run("library_manager.api.app:app", host="127.0.0.1", port=8000, reload=False)
