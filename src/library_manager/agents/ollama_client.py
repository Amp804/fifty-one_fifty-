from __future__ import annotations

import json
from typing import Any
from urllib import request


class OllamaClient:
    """Minimal local Ollama client.

    This client only sends prompts to a configured local Ollama endpoint. It does not
    grant shell, Python, arbitrary SQL, filesystem, or database write access.
    """

    def __init__(self, base_url: str = "http://127.0.0.1:11434"):
        self.base_url = base_url.rstrip("/")

    def generate(self, model: str, prompt: str, *, timeout: float = 60.0) -> dict[str, Any]:
        payload = json.dumps({"model": model, "prompt": prompt, "stream": False}).encode("utf-8")
        req = request.Request(
            self.base_url + "/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(req, timeout=timeout) as response:  # nosec - local configurable endpoint
            return json.loads(response.read().decode("utf-8"))

