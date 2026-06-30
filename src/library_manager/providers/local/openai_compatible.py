from __future__ import annotations

from library_manager.config import ProviderConfig
from library_manager.providers.cloud.openai_compatible import OpenAICompatibleProvider


class LocalOpenAICompatibleProvider(OpenAICompatibleProvider):
    @classmethod
    def from_config(cls, config: ProviderConfig) -> "LocalOpenAICompatibleProvider":
        return cls(cls.info_from_config(config, local=True))
