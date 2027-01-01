"""Loopback read-only preview and explicitly confirmed synthetic preparation."""
from typing import Literal
from threading import Lock

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from library_manager.config import load_config
from library_manager.path_identity import canonicalize_relative_path
from library_manager.studio_person_preview import MAX_SOURCES, PROTECTED, PersonPreview, Plan, Scope
from library_manager.studio_scan_jobs import ScanInterrupted, ScanJobRegistry
from library_manager import studio_consolidation as consolidation
from . import studio_file_operations
from .envelope import envelope
from .studio_scans import Profile, run

router = APIRouter(prefix="/person-previews")
prepare_router = APIRouter(prefix="/person-previews")
jobs = ScanJobRegistry()
preparation_lock = Lock()
Outcome = Literal["registered", "eligible", "deferred", "blocked", "duplicate"]


class Folder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    root_id: str = Field(min_length=1, max_length=200)
    folder: str = Field(min_length=1, max_length=1000)

    @field_validator("folder")
    @classmethod
    def bounded(cls, value):
        path = canonicalize_relative_path(value)
        if (path.filesystem_path != path.canonical_path or value != value.strip()
                or PROTECTED.intersection(path.identity_key.split("\\"))):
            raise ValueError("Choose a safe, nonempty folder with canonical spelling.")
        return path.canonical_path

    def scope(self):
        return Scope(self.root_id, self.folder)


class PreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(min_length=1, max_length=150)
    sources: list[Folder] = Field(min_length=1, max_length=MAX_SOURCES)
    in_place: bool
    destination: Folder | None = None
    recursive: bool = True

    @model_validator(mode="after")
    def validate_selection(self):
        if not self.label.strip() or any(ord(c) < 32 for c in self.label):
            raise ValueError("Enter a person label.")
        if self.in_place != (self.destination is None) or (self.in_place and len(self.sources) != 1):
            raise ValueError("Choose one folder in place or supply a separate destination.")
        return self

    def plan(self):
        return Plan(self.label.strip(), tuple(s.scope() for s in self.sources),
                    self.destination.scope() if self.destination else None, self.recursive)


class PrepareBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    selection: PreviewBody
    preview_digest: str = Field(pattern="^[0-9a-f]{64}$")
    acknowledgement: str = Field(max_length=100)


@router.post("")
def start(body: PreviewBody, profile: Profile):
    config = load_config()
    enabled = {root.root_id for root in config.library_roots if root.enabled}
    plan = body.plan()
    if any(s.root_id not in enabled for s in (*plan.sources, plan.destination) if s):
        raise HTTPException(422, "Choose enabled configured roots.")
    db = config.database.fixture_path if profile == "fixture" else config.database.production_path
    preview = PersonPreview(plan, config, profile)
    return run(lambda: jobs.start(profile, config, db, None, "", plan.recursive,
                                  worker=consolidation.preview_worker(preview)))


@prepare_router.post("/{scan_id}/prepare")
def prepare(scan_id: str, body: PrepareBody, profile: Profile):
    def action(context):
        job, _ = jobs.selected(scan_id, profile, [])
        with preparation_lock:
            review = (job.summary or {}).get("consolidation")
            if (not review or review["digest"] != body.preview_digest
                    or body.acknowledgement != consolidation.ACKNOWLEDGEMENT):
                raise ValueError("Review and explicitly approve the exact consolidation preview.")
            if not job.validate_page:
                raise RuntimeError("Preview validation unavailable.")
            job.summary = {k: v for k, v in job.summary.items() if k != "consolidation"}
        job.validate_page()
        try:
            return consolidation.prepare(context, studio_file_operations.operations, body.selection.plan(), review)
        except ScanInterrupted as exc:
            raise RuntimeError("Selection changed. Refresh the source preview.") from exc

    return studio_file_operations.run(profile, action)


@router.get("/{scan_id}")
def status(scan_id: str, profile: Profile):
    return run(lambda: jobs.status(scan_id, profile))


@router.post("/{scan_id}/cancel")
def cancel(scan_id: str, profile: Profile):
    return run(lambda: jobs.cancel(scan_id, profile))


@router.get("/{scan_id}/results")
def results(scan_id: str, profile: Profile, classification: Outcome | None = None,
            offset: int = Query(0, ge=0), limit: int = Query(24, ge=1, le=100)):
    return run(lambda: jobs.page(scan_id, profile, classification, offset, limit))
