"""Loopback Studio managed-file endpoints. All writes require a marked fixture."""
from __future__ import annotations

import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from library_manager.studio_file_operations import (
    FixtureOperationsUnavailable, FixtureOperationRegistry, file_history, fixture_context,
)
from .envelope import envelope

router = APIRouter(prefix="/file-operations")
Profile = Literal["production", "fixture"]
operations = FixtureOperationRegistry()


class PreviewBody(BaseModel):
    file_ids: list[int] = Field(min_length=1, max_length=1000)
    action: Literal["move", "rename"]
    destination_root_id: str | None = Field(default=None, max_length=200)
    folder: str | None = Field(default=None, max_length=1000)
    create_folders: bool = False
    rename_mode: Literal["keep", "name", "uuid", "batch"] = "keep"
    new_name: str | None = Field(default=None, max_length=255)
    pattern: str | None = Field(default=None, max_length=255)


class ConfirmBody(BaseModel):
    preview_digest: str = Field(min_length=64, max_length=64)
    acknowledgement: str = Field(max_length=100)


def run(profile, action, *, read_context: bool = False):
    try:
        return envelope(action(operations.read_context(profile) if read_context else fixture_context(profile)))
    except FixtureOperationsUnavailable as exc:
        raise HTTPException(403, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, "Fixture operation or file was not found.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Fixture catalog or control data is temporarily unavailable.") from exc


@router.get("/capabilities")
def capabilities(profile: Profile = "production"):
    try:
        context = operations.read_context(profile)
    except FixtureOperationsUnavailable as exc:
        return envelope({"enabled": False, "roots": [], "reason": str(exc)})
    return envelope({"enabled": True, "fixture_only": True, "roots": [
        {"root_id": root.root_id, "name": root.root_name, "available": True}
        for root in context.config.library_roots
    ]})


@router.post("/preview")
def preview(body: PreviewBody, profile: Profile = "production"):
    return run(profile, lambda context: operations.preview(context, body.model_dump()))


@router.get("")
def list_operations(profile: Profile = "production"):
    return run(profile, operations.list, read_context=True)


@router.get("/history")
def history(file_id: int = Query(ge=1), profile: Profile = "production"):
    return run(profile, lambda context: file_history(context, file_id))


@router.get("/{operation_id}")
def status(operation_id: str, profile: Profile = "production"):
    return run(profile, lambda context: operations.status(context, operation_id), read_context=True)


@router.post("/{operation_id}/apply")
def apply(operation_id: str, body: ConfirmBody, profile: Profile = "production"):
    return run(profile, lambda context: operations.start(context, operation_id, body.preview_digest,
                                                          body.acknowledgement, resume=False))


@router.post("/{operation_id}/resume")
def resume(operation_id: str, body: ConfirmBody, profile: Profile = "production"):
    return run(profile, lambda context: operations.start(context, operation_id, body.preview_digest,
                                                          body.acknowledgement, resume=True))


@router.post("/{operation_id}/cancel")
def cancel(operation_id: str, profile: Profile = "production"):
    return run(profile, lambda context: operations.cancel(context, operation_id), read_context=True)
