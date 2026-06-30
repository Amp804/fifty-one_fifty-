from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ProviderCapabilities:
    text_generation: bool = False
    vision_input: bool = False
    tool_calling: bool = False
    structured_output: bool = False
    embeddings: bool = False
    batch_support: bool = False
    streaming: bool = False
    context_limit: int | None = None
    image_limit: int | None = None
    content_restrictions: list[str] = field(default_factory=list)
    estimated_cost: str | None = None
    rate_limits: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


LOCAL_TEXT_TOOL_PROVIDER = ProviderCapabilities(
    text_generation=True,
    tool_calling=True,
    structured_output=False,
    streaming=True,
    content_restrictions=["local-only; no filesystem or SQLite access without service tools"],
    estimated_cost="local-runtime",
)


OPENAI_COMPATIBLE_DEFAULT = ProviderCapabilities(
    text_generation=True,
    vision_input=True,
    tool_calling=True,
    structured_output=True,
    embeddings=True,
    batch_support=True,
    streaming=True,
    content_restrictions=["payloads must be explicitly selected, bounded, and path-redacted"],
    estimated_cost="provider-dependent",
)
