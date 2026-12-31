from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from library_manager.config import load_config
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
)
from library_manager.ingestion_hash_persistence import (
    HASH_PERSISTENCE_MAX_FILES,
    HASH_PERSISTENCE_SAMPLE_LIMIT,
    ExactHashPersistenceService,
    IngestionHashPersistenceRequest,
)
from library_manager.ingestion_preflight import (
    DEFAULT_LARGE_SCAN_THRESHOLD,
    DEFAULT_MAX_FILES,
    DEFAULT_SAMPLE_LIMIT,
    MAX_FILES,
    MAX_SAMPLE_LIMIT,
    IngestionPreflightRequest,
    IngestionPreflightService,
)

from .deps import get_db
from .envelope import envelope


preflight_router = APIRouter(prefix="/ingestion", tags=["ingestion-preflight"])
writer_router = APIRouter(prefix="/ingestion", tags=["controlled-ingestion-writes"])


class IngestionPreflightBody(BaseModel):
    root_id: str
    relative_path: str | None = None
    folder: str | None = None
    recursive: bool = True
    source_type: str | None = None
    source_reference: str | None = None
    compute_hashes: bool = False
    max_files: int = Field(default=DEFAULT_MAX_FILES, ge=1, le=MAX_FILES)
    large_scan_threshold: int = Field(default=DEFAULT_LARGE_SCAN_THRESHOLD, ge=0)
    allow_large_scan: bool = False
    sample_limit: int = Field(default=DEFAULT_SAMPLE_LIMIT, ge=1, le=MAX_SAMPLE_LIMIT)

    def to_domain(self, profile: str) -> IngestionPreflightRequest:
        return IngestionPreflightRequest(
            profile=profile,
            root_id=self.root_id,
            relative_path=self.relative_path,
            folder=self.folder,
            recursive=self.recursive,
            source_type=self.source_type,
            source_reference=self.source_reference,
            compute_hashes=self.compute_hashes,
            max_files=self.max_files,
            large_scan_threshold=self.large_scan_threshold,
            allow_large_scan=self.allow_large_scan,
            sample_limit=self.sample_limit,
        )


class IngestionRegistrationBody(BaseModel):
    root_id: str
    source_history_job_id: str | None = None
    relative_path: str | None = None
    folder: str | None = None
    recursive: bool = True
    source_type: str | None = None
    source_reference: str | None = None
    compute_hashes: bool = False
    max_files: int = Field(default=DEFAULT_MAX_FILES, ge=1, le=MAX_FILES)
    large_scan_threshold: int = Field(default=DEFAULT_LARGE_SCAN_THRESHOLD, ge=0)
    allow_large_scan: bool = False
    sample_limit: int = Field(default=DEFAULT_SAMPLE_LIMIT, ge=1, le=MAX_SAMPLE_LIMIT)
    apply: bool = False
    confirmation_token: str | None = None
    preview_digest: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None

    def to_domain(self, profile: str) -> IngestionRegistrationRequest:
        confirmation = self.confirmation_token
        return IngestionRegistrationRequest(
            profile=profile,
            source_history_job_id=self.source_history_job_id,
            root_id=self.root_id,
            relative_path=self.relative_path,
            folder=self.folder,
            recursive=self.recursive,
            source_type=self.source_type,
            source_reference=self.source_reference,
            compute_hashes=self.compute_hashes,
            max_files=self.max_files,
            large_scan_threshold=self.large_scan_threshold,
            allow_large_scan=self.allow_large_scan,
            sample_limit=self.sample_limit,
            apply=self.apply,
            confirmation_token=confirmation,
            preview_digest=self.preview_digest,
            operation_id=self.operation_id,
            requested_by=self.requested_by,
            reason=self.reason,
        )


class IngestionHashPersistenceBody(BaseModel):
    root_id: str
    relative_path: str | None = None
    folder: str | None = None
    recursive: bool = True
    file_ids: list[int] = Field(default_factory=list)
    max_files: int = Field(default=HASH_PERSISTENCE_MAX_FILES, ge=1, le=HASH_PERSISTENCE_MAX_FILES)
    apply: bool = False
    confirmation_token: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    source_type: str | None = None
    source_reference: str | None = None
    sample_limit: int = Field(default=HASH_PERSISTENCE_SAMPLE_LIMIT, ge=1, le=HASH_PERSISTENCE_SAMPLE_LIMIT)

    def to_domain(self, profile: str) -> IngestionHashPersistenceRequest:
        confirmation = self.confirmation_token
        return IngestionHashPersistenceRequest(
            profile=profile,
            root_id=self.root_id,
            relative_path=self.relative_path,
            folder=self.folder,
            recursive=self.recursive,
            file_ids=self.file_ids,
            max_files=self.max_files,
            apply=self.apply,
            confirmation_token=confirmation,
            operation_id=self.operation_id,
            requested_by=self.requested_by,
            reason=self.reason,
            source_type=self.source_type,
            source_reference=self.source_reference,
            sample_limit=self.sample_limit,
        )


@preflight_router.post("/preflight")
def ingestion_preflight(
    body: IngestionPreflightBody,
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    service = IngestionPreflightService(get_db(profile), config=load_config())
    try:
        result = service.preflight(body.to_domain(profile))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return envelope(result)


@writer_router.post("/register")
def ingestion_register(
    body: IngestionRegistrationBody,
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    service = ControlledFileRegistrationService(get_db(profile), config=load_config())
    try:
        result = service.register(body.to_domain(profile))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return envelope(result)


@writer_router.post("/hashes/persist")
def ingestion_hash_persist(
    body: IngestionHashPersistenceBody,
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    service = ExactHashPersistenceService(get_db(profile), config=load_config())
    try:
        result = service.persist(body.to_domain(profile))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return envelope(result)
