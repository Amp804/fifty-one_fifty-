from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from library_manager.providers.registry import ProviderRegistry
from library_manager.providers.routing import list_routing_policies, provider_job_preview, routing_preview

from .envelope import envelope


router = APIRouter(tags=["providers"])


class RoutingPreviewRequest(BaseModel):
    policy_id: str = "local_read_only_default"
    provider_id: str | None = None
    text: str | None = Field(default=None, max_length=40_000)
    images: list[dict[str, Any]] = []


@router.get("/providers")
def list_providers():
    return envelope(ProviderRegistry().list())


@router.get("/providers/{provider_id}")
def get_provider(provider_id: str):
    provider = ProviderRegistry().get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    return envelope(provider.describe().to_public_dict())


@router.get("/providers/{provider_id}/capabilities")
def get_provider_capabilities(provider_id: str):
    provider = ProviderRegistry().get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    return envelope(provider.capabilities().to_dict())


@router.get("/routing/policies")
def routing_policies():
    return envelope(list_routing_policies())


@router.post("/routing/preview")
def preview_routing(request: RoutingPreviewRequest):
    return envelope(routing_preview(_model_payload(request)))


@router.post("/provider-jobs/preview")
def preview_provider_job(request: RoutingPreviewRequest):
    return envelope(provider_job_preview(_model_payload(request)))


def _model_payload(model: BaseModel) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()
