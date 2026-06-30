from __future__ import annotations

import json
import os
from typing import Any
from urllib import parse, request


DEFAULT_BASE_URL = "http://127.0.0.1:8000"


class LibraryManagerApiClient:
    def __init__(self, base_url: str | None = None, timeout: float = 5.0):
        self.base_url = (base_url or os.environ.get("LIBRARY_MANAGER_API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        query = "?" + parse.urlencode(params or {}) if params else ""
        url = self.base_url + path + query
        req = request.Request(url, method="GET")
        with request.urlopen(req, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(req, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))


def safe_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        return LibraryManagerApiClient().get(path, params)
    except Exception as exc:
        return {"ok": False, "data": None, "warnings": [], "errors": [{"message": str(exc), "code": "api_unavailable"}]}
