from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .capabilities import ProviderCapabilities


@dataclass(frozen=True)
class ProviderInfo:
    provider_id: str
    provider_type: str
    enabled: bool
    configured: bool
    local: bool
    base_url: str | None
    api_key_env: str | None
    api_key_present: bool
    models: list[str] = field(default_factory=list)
    capabilities: ProviderCapabilities = field(default_factory=ProviderCapabilities)
    notes: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["capabilities"] = self.capabilities.to_dict()
        payload["api_key_value"] = None
        return payload


class ProviderAdapter:
    def __init__(self, info: ProviderInfo):
        self.info = info

    def describe(self) -> ProviderInfo:
        return self.info

    def capabilities(self) -> ProviderCapabilities:
        return self.info.capabilities

    def preview_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "provider_id": self.info.provider_id,
            "enabled": self.info.enabled,
            "local": self.info.local,
            "payload": payload,
            "provisional_result_status": "preview_only",
        }
