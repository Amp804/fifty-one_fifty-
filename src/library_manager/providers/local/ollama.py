from __future__ import annotations

from library_manager.agents.tool_contracts import list_tool_contracts
from library_manager.config import ProviderConfig
from library_manager.providers.base import ProviderAdapter, ProviderInfo
from library_manager.providers.capabilities import LOCAL_TEXT_TOOL_PROVIDER


class OllamaProvider(ProviderAdapter):
    @classmethod
    def from_config(cls, config: ProviderConfig) -> "OllamaProvider":
        configured = bool(config.base_url)
        enabled = bool(config.enabled and configured)
        notes = [
            "Preserves existing read-only Ollama tool contracts.",
            "Ollama does not receive arbitrary SQL, shell, Python, filesystem, or database write access.",
        ]
        info = ProviderInfo(
            provider_id=config.provider_id,
            provider_type="ollama",
            enabled=enabled,
            configured=configured,
            local=True,
            base_url=config.base_url,
            api_key_env=config.api_key_env,
            api_key_present=False,
            models=config.models,
            capabilities=LOCAL_TEXT_TOOL_PROVIDER,
            notes=notes,
        )
        return cls(info)

    def tool_contracts(self) -> dict:
        return list_tool_contracts()
