from __future__ import annotations

import os

from library_manager.config import ProviderConfig
from library_manager.providers.base import ProviderAdapter, ProviderInfo
from library_manager.providers.capabilities import OPENAI_COMPATIBLE_DEFAULT


class OpenAICompatibleProvider(ProviderAdapter):
    @classmethod
    def info_from_config(cls, config: ProviderConfig, *, local: bool | None = None) -> ProviderInfo:
        is_local = config.local if local is None else local
        key_present = bool(config.api_key_env and os.environ.get(config.api_key_env))
        configured = bool(config.base_url and (is_local or key_present))
        enabled = bool(config.enabled and configured)
        notes = [
            "Outbound-only provider adapter.",
            "Cloud payloads must be bounded, explicitly selected, and path-redacted.",
            "Provider results remain provisional and cannot write to SQLite or the filesystem.",
        ]
        if config.enabled and not configured:
            notes.append("Provider is disabled at runtime because required configuration or API key is missing.")
        return ProviderInfo(
            provider_id=config.provider_id,
            provider_type="openai_compatible",
            enabled=enabled,
            configured=configured,
            local=is_local,
            base_url=config.base_url,
            api_key_env=config.api_key_env,
            api_key_present=key_present,
            models=config.models,
            capabilities=OPENAI_COMPATIBLE_DEFAULT,
            notes=notes,
        )

    @classmethod
    def from_config(cls, config: ProviderConfig) -> "OpenAICompatibleProvider":
        return cls(cls.info_from_config(config))
