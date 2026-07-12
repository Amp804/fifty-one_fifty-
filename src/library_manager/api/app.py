from __future__ import annotations

from fastapi import FastAPI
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
    tag_audit,
)


def create_app() -> FastAPI:
    app = FastAPI(
        title="Image Library Manager Read-Only Service",
        version="0.2.0",
        description="Read-only API over the authoritative SQLite image library.",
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
    app.include_router(ingestion.router)
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run("library_manager.api.app:app", host="127.0.0.1", port=8000, reload=False)
