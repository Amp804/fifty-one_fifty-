from __future__ import annotations

from library_manager.config import AppConfig, ProviderConfig, load_config
from library_manager.providers.base import ProviderAdapter
from library_manager.providers.cloud.openai_compatible import OpenAICompatibleProvider
from library_manager.providers.local.ollama import OllamaProvider
from library_manager.providers.local.openai_compatible import LocalOpenAICompatibleProvider


def build_provider(config: ProviderConfig) -> ProviderAdapter:
    if config.provider_type == "ollama":
        return OllamaProvider.from_config(config)
    if config.provider_type == "openai_compatible" and config.local:
        return LocalOpenAICompatibleProvider.from_config(config)
    if config.provider_type == "openai_compatible":
        return OpenAICompatibleProvider.from_config(config)
    return ProviderAdapter(
        OpenAICompatibleProvider.info_from_config(
            ProviderConfig(
                provider_id=config.provider_id,
                provider_type=config.provider_type,
                enabled=False,
                base_url=config.base_url,
                api_key_env=config.api_key_env,
                local=config.local,
                models=config.models,
            )
        )
    )


class ProviderRegistry:
    def __init__(self, config: AppConfig | None = None):
        self.config = config or load_config()
        self.providers = {provider.info.provider_id: provider for provider in map(build_provider, self.config.providers)}

    def list(self) -> list[dict]:
        return [provider.describe().to_public_dict() for provider in self.providers.values()]

    def get(self, provider_id: str) -> ProviderAdapter | None:
        return self.providers.get(provider_id)
