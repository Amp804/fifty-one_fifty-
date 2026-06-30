from __future__ import annotations

from typing import Any
import uuid


def envelope(data: Any, warnings: list[str] | None = None, errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "ok": not errors,
        "data": data,
        "warnings": warnings or [],
        "errors": errors or [],
        "request_id": "req_" + uuid.uuid4().hex,
        "schema_version": "phase1.readonly.v1",
    }

