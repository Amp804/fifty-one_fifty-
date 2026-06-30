from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PureWindowsPath
import re
from typing import Any

from .registry import ProviderRegistry


WINDOWS_ABS_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+")


@dataclass(frozen=True)
class RoutingPolicy:
    policy_id: str
    description: str
    prefer_local: bool = True
    allow_cloud: bool = False
    max_text_chars: int = 8_000
    max_images: int = 0
    redact_paths: bool = True
    fallback_provider_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "description": self.description,
            "prefer_local": self.prefer_local,
            "allow_cloud": self.allow_cloud,
            "max_text_chars": self.max_text_chars,
            "max_images": self.max_images,
            "redact_paths": self.redact_paths,
            "fallback_provider_ids": self.fallback_provider_ids,
        }


DEFAULT_POLICIES = [
    RoutingPolicy(
        policy_id="local_read_only_default",
        description="Prefer local providers and read-only tool contracts.",
        allow_cloud=False,
        max_images=0,
        fallback_provider_ids=["local_ollama", "local_openai_compatible"],
    ),
    RoutingPolicy(
        policy_id="cloud_preview_only",
        description="Preview what a bounded cloud request would send; cloud remains disabled unless configured.",
        prefer_local=False,
        allow_cloud=True,
        max_text_chars=4_000,
        max_images=4,
        fallback_provider_ids=["cloud_openai_compatible", "local_ollama"],
    ),
]


def list_routing_policies() -> list[dict[str, Any]]:
    return [policy.to_dict() for policy in DEFAULT_POLICIES]


def routing_preview(request: dict[str, Any], registry: ProviderRegistry | None = None) -> dict[str, Any]:
    registry = registry or ProviderRegistry()
    policy = _policy_by_id(str(request.get("policy_id") or "local_read_only_default"))
    provider_id = str(request.get("provider_id") or (policy.fallback_provider_ids[0] if policy.fallback_provider_ids else ""))
    provider = registry.get(provider_id)
    text = str(request.get("text") or "")
    images = list(request.get("images") or [])
    redacted_text = redact_paths(text)[: policy.max_text_chars]
    bounded_images = [_redacted_image(item) for item in images[: policy.max_images]]
    warnings = []
    if len(text) > policy.max_text_chars:
        warnings.append("Text payload was truncated by routing policy.")
    if len(images) > policy.max_images:
        warnings.append("Image payload list was truncated by routing policy.")
    if provider is None:
        warnings.append(f"Provider not found: {provider_id}")
    elif not provider.describe().enabled:
        warnings.append(f"Provider is disabled or not fully configured: {provider_id}")
    if provider and not provider.describe().local and not policy.allow_cloud:
        warnings.append("Selected policy does not allow cloud routing.")

    return {
        "policy": policy.to_dict(),
        "provider_id": provider_id,
        "provider_enabled": bool(provider and provider.describe().enabled),
        "would_send": {
            "text": redacted_text,
            "images": bounded_images,
            "tool_access": "controlled_service_contracts_only",
        },
        "provisional_result_status": "preview_only",
        "warnings": warnings,
    }


def provider_job_preview(request: dict[str, Any], registry: ProviderRegistry | None = None) -> dict[str, Any]:
    preview = routing_preview(request, registry=registry)
    preview["job"] = {
        "would_create_job": False,
        "reason": "Phase 2 provider jobs are preview-only and do not persist work.",
        "writes_allowed": False,
    }
    return preview


def redact_paths(value: str) -> str:
    return WINDOWS_ABS_RE.sub(lambda match: _redact_windows_path(match.group(0)), value)


def _redact_windows_path(path_text: str) -> str:
    try:
        path = PureWindowsPath(path_text)
        if len(path.parts) >= 2:
            return f"<redacted_path>\\{path.name}"
    except Exception:
        pass
    return "<redacted_path>"


def _redacted_image(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        path = str(item.get("path") or item.get("absolute_path") or "")
        return {
            "image_id": item.get("image_id") or item.get("file_id"),
            "path": _redact_windows_path(path) if path else None,
            "root_name": item.get("root_name"),
            "relative_path": item.get("relative_path"),
        }
    return {"path": _redact_windows_path(str(item))}


def _policy_by_id(policy_id: str) -> RoutingPolicy:
    for policy in DEFAULT_POLICIES:
        if policy.policy_id == policy_id:
            return policy
    return DEFAULT_POLICIES[0]
