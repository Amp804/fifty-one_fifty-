"""Studio's local, read-only library scan and reconciliation review endpoints."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from library_manager.config import load_config
from library_manager.path_identity import canonicalize_relative_path
from library_manager.studio_scan_jobs import ScanJobRegistry
from library_manager.studio_reconciliation_preview import preview_reconciliation

from .envelope import envelope

router = APIRouter(prefix="/library-scans")
Profile = Literal["production", "fixture"]
Classification = Literal["unchanged", "new", "missing", "potentially_moved", "potentially_renamed",
                         "modified", "duplicate", "ambiguous", "identity_conflict", "inaccessible",
                         "suspected_metadata_only"]
jobs = ScanJobRegistry()


class ScanBody(BaseModel):
    root_id: str | None = Field(default=None, max_length=200)
    folder: str = Field(default="", max_length=1000)
    recursive: bool = True


class PreviewBody(BaseModel):
    indices: list[int] = Field(min_length=1, max_length=20)


def run(action):
    try:
        return envelope(action())
    except KeyError as exc:
        raise HTTPException(404, "Scan is no longer available for this catalog.") from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("")
def start(body: ScanBody, profile: Profile = "production"):
    def action():
        config = load_config()
        root = body.root_id or None
        if root and not any(item.root_id == root and item.enabled for item in config.library_roots):
            raise ValueError("Choose an enabled, configured logical root.")
        if not root and (body.folder or not body.recursive):
            raise ValueError("Choose a logical root for a selected-folder scan.")
        folder = canonicalize_relative_path(body.folder).canonical_path if body.folder else ""
        path = config.database.fixture_path if profile == "fixture" else config.database.production_path
        return jobs.start(profile, config, path, root, folder, body.recursive)
    return run(action)


@router.get("/{scan_id}")
def status(scan_id: str, profile: Profile = "production"):
    return run(lambda: jobs.status(scan_id, profile))


@router.post("/{scan_id}/cancel")
def cancel(scan_id: str, profile: Profile = "production"):
    return run(lambda: jobs.cancel(scan_id, profile))


@router.get("/{scan_id}/results")
def results(scan_id: str, profile: Profile = "production", classification: Classification | None = None,
            offset: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=100)):
    return run(lambda: jobs.page(scan_id, profile, classification, offset, limit))


@router.post("/{scan_id}/preview")
def preview(scan_id: str, body: PreviewBody, profile: Profile = "production"):
    def action():
        job, rows = jobs.selected(scan_id, profile, body.indices)
        return preview_reconciliation(job, rows, load_config())
    return run(action)
