from __future__ import annotations

import argparse
import ipaddress
import os
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from library_manager.api.deps import get_db
from library_manager.api.envelope import envelope
from library_manager.config import REPO_ROOT, load_config
from library_manager.llm_search_preview import (
    DEFAULT_MAX_ACTIVE_PREVIEWS,
    DEFAULT_PREVIEW_TTL_SECONDS,
    SearchPreviewStore,
    validate_loopback_base_url,
)
from library_manager.llm_tool_projection import project_executor_result, project_tool_response
from library_manager.search_capabilities import search_capability_registry, search_request_contract
from library_manager.search_execution import execute_search
from library_manager.search_request import (
    LibrarySearchEstimateBody,
    LibrarySearchExecuteSmallBody,
    SearchRequestCommon,
    clamp_large_search_threshold,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
PROFILE_ENV_VAR = "LIBRARY_MANAGER_LLM_TOOL_PROFILE"
ALLOWED_ORIGINS_ENV_VAR = "LIBRARY_MANAGER_LLM_TOOL_ALLOWED_ORIGINS"
DEFAULT_PREVIEW_ROOT = REPO_ROOT / "reports" / "llm_search_previews"


def create_app(
    *,
    profile: str | None = None,
    allowed_origins: Sequence[str] | None = None,
    preview_root: Path | None = None,
    approved_reports_root: Path | None = None,
    preview_base_url: str | None = None,
    preview_ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS,
    preview_max_active: int = DEFAULT_MAX_ACTIVE_PREVIEWS,
    preview_clock: Callable[[], float] | None = None,
    preview_wall_clock: Callable[[], float] | None = None,
) -> FastAPI:
    selected_profile = _resolve_profile(profile)
    approved_root = Path(approved_reports_root or (REPO_ROOT / "reports"))
    preview_store = SearchPreviewStore(
        Path(preview_root or DEFAULT_PREVIEW_ROOT),
        approved_reports_root=approved_root,
        ttl_seconds=preview_ttl_seconds,
        max_active=preview_max_active,
        clock=preview_clock,
        wall_clock=preview_wall_clock,
    )
    resolved_preview_base_url = validate_loopback_base_url(
        preview_base_url or _loopback_base_url(_resolve_host(), _resolve_port())
    )
    app = FastAPI(
        title="Library Manager LLM Tool Server",
        version="0.1.0",
        description="Provider-neutral read-only OpenAPI tool server for library search clients.",
        docs_url=None,
        redoc_url=None,
    )
    app.state.preview_store = preview_store
    origins = _resolve_allowed_origins(allowed_origins)
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request: Request, exc: RequestValidationError):  # noqa: ARG001
        payload, errors = _validation_error_payload(exc)
        return JSONResponse(status_code=200, content=_tool_envelope("result", payload, errors))

    @app.get(
        "/tools/library-search/context",
        operation_id="get_library_search_context",
        summary="Get bounded library-search context",
        description="Return callable modes, safe criteria, caps, and logical roots without executing a search.",
    )
    def library_search_context():
        return _tool_envelope("context", _build_context(selected_profile))

    @app.post(
        "/tools/library-search/estimate",
        operation_id="estimate_library_search",
        summary="Estimate a bounded library search without scoring",
        description=(
            "Validate and count a proposed search without running scoring. A normal safety response includes "
            "read_only=true and database_written=false; scanned and returned remain zero for estimate-only behavior."
        ),
    )
    def estimate_library_search(body: LibrarySearchEstimateBody):
        result, errors = _estimate_search(selected_profile, body)
        return _tool_envelope("result", result, errors)

    @app.post(
        "/tools/library-search/execute-small",
        operation_id="execute_small_library_search",
        summary="Run estimate-first bounded library search",
        description=(
            "Estimate first, then execute only within the read-only tool caps. read_only=true and "
            "database_written=false are normal invariants and do not mean execution was skipped; inspect status, "
            "scanned, and returned. preview=true requests temporary HTML/JPEG review artifacts, with preview fields "
            "and the loopback data.review_url inside the response envelope's data object."
        ),
    )
    def execute_small_library_search(body: LibrarySearchExecuteSmallBody):
        result, errors = _execute_small_search(
            selected_profile,
            body,
            preview_store=preview_store,
            preview_base_url=resolved_preview_base_url,
        )
        return _tool_envelope("result", result, errors)

    @app.get("/tools/library-search/previews/{preview_id}/", include_in_schema=False)
    def library_search_preview(preview_id: str):
        content = preview_store.read_report(preview_id)
        if content is None:
            raise HTTPException(status_code=404, detail="Preview not found")
        return HTMLResponse(
            content,
            headers=_preview_headers(content_security_policy=True),
        )

    @app.get("/tools/library-search/previews/{preview_id}/thumbnail/{position}", include_in_schema=False)
    def library_search_preview_thumbnail(preview_id: str, position: str):
        if not position.isascii() or not position.isdigit() or str(int(position)) != position:
            raise HTTPException(status_code=404, detail="Preview thumbnail not found")
        row_position = int(position)
        content = preview_store.read_thumbnail(preview_id, row_position)
        if content is None:
            raise HTTPException(status_code=404, detail="Preview thumbnail not found")
        return Response(
            content=content,
            media_type="image/jpeg",
            headers=_preview_headers(content_security_policy=False),
        )

    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local read-only LLM search tool server.")
    parser.add_argument("--host", default=_resolve_host())
    parser.add_argument("--port", type=int, default=_resolve_port())
    parser.add_argument("--profile", default=_resolve_profile(None))
    parser.add_argument("--allow-origin", action="append", default=None, help="Optional browser origin allowed by CORS. May be repeated.")
    parser.add_argument("--log-level", default="info")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    host = _validate_host(args.host)
    port = _validate_port(args.port)
    profile = _resolve_profile(args.profile)
    app = create_app(
        profile=profile,
        allowed_origins=_normalize_origins(args.allow_origin),
        preview_base_url=_loopback_base_url(host, port),
    )
    uvicorn.run(app, host=host, port=port, reload=False, log_level=args.log_level)
    return 0


def _build_context(profile: str) -> dict[str, Any]:
    db = get_db(profile)
    registry = search_capability_registry(db)
    capabilities_by_id = {item["id"]: item for item in registry["capabilities"]}
    modes = [_tool_mode_info(capabilities_by_id[search_id]) for search_id in registry["execution_modes"]]
    deferred_modes = [
        _tool_deferred_mode(capability)
        for capability in registry["capabilities"]
        if capability.get("execution_state") == "deferred"
    ]
    config = load_config()
    roots = [
        {
            "root_id": root.root_id,
            "root_name": root.root_name,
            "display_name": root.root_name,
            "enabled": root.enabled,
            "role": root.role,
        }
        for root in sorted(config.library_roots, key=lambda item: item.order)
    ]
    contract = search_request_contract()
    return {
        "profile": profile,
        "read_only": True,
        "database_written": False,
        "execution_mode_count": len(modes),
        "execution_modes": modes,
        "deferred_modes": deferred_modes,
        "configured_roots": roots,
        "tag_storage": _tag_storage_summary(db),
        "hard_caps": contract["hard_caps"],
        "criteria_policy": contract["criteria_notes"],
        "read_only_rules": [
            "Use the tool server only for read-only search requests.",
            "Do not submit allow_large_search through this tool surface.",
            "Do not infer race, ethnicity, age, identity, NSFW, watermark, or style from pixels.",
            "Use existing metadata, tags, paths, folders, anchors, and stored evidence only.",
        ],
    }


def _tool_envelope(
    kind: str,
    payload: dict[str, Any],
    errors: Sequence[dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    projection = project_tool_response(kind, payload, errors)
    return envelope(projection.data, errors=projection.errors)


def _estimate_search(profile: str, body: SearchRequestCommon) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    db = get_db(profile)
    result = _normalize_tool_result(
        execute_search(
            db,
            body,
            option_overrides={
                "allow_large_search": False,
                "estimate_only": True,
                "large_search_threshold": clamp_large_search_threshold(_coerce_threshold(body)),
            },
        )
    )
    return result, _result_errors(result)


def _execute_small_search(
    profile: str,
    body: LibrarySearchExecuteSmallBody,
    *,
    preview_store: SearchPreviewStore,
    preview_base_url: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    db = get_db(profile)
    resolved_threshold = clamp_large_search_threshold(_coerce_threshold(body))
    estimate = project_executor_result(
        _normalize_tool_result(
            execute_search(
                db,
                body,
                option_overrides={
                    "large_search_threshold": resolved_threshold,
                    "allow_large_search": False,
                    "estimate_only": True,
                },
            )
        )
    )
    allowed, reasons, candidate_count = _preflight_allows_execution(estimate, resolved_threshold)
    if not allowed:
        payload, errors = _blocked_tool_payload(body, reasons)
        payload["preflight"] = {
            "status": estimate.get("status"),
            "candidate_count_estimate": candidate_count,
            "would_exceed_threshold": estimate.get("would_exceed_threshold"),
            "would_run": estimate.get("would_run"),
        }
        for field in (
            "offset",
            "limit",
            "candidate_limit",
            "requested_window",
            "effective_candidate_cap",
            "result_window_within_cap",
        ):
            if field in estimate:
                payload[field] = estimate[field]
        if candidate_count is not None:
            payload["candidate_count_estimate"] = candidate_count
        if estimate.get("would_exceed_threshold") is True or (candidate_count is not None and candidate_count > resolved_threshold):
            payload["would_exceed_threshold"] = True
        if body.preview:
            payload.update(
                {
                    "preview_requested": True,
                    "preview_status": "blocked",
                    "preview_result_count": 0,
                    "preview_thumbnail_count": 0,
                }
            )
        return payload, errors

    result = _normalize_tool_result(
        execute_search(
            db,
            body,
            option_overrides={
                "large_search_threshold": resolved_threshold,
                "allow_large_search": False,
                "estimate_only": False,
            },
        )
    )
    result["preflight"] = {
        "status": estimate.get("status"),
        "candidate_count_estimate": candidate_count,
        "would_exceed_threshold": estimate.get("would_exceed_threshold"),
        "would_run": estimate.get("would_run"),
    }
    if body.preview:
        try:
            result.update(
                preview_store.create_preview(
                    db,
                    raw_result=result,
                    projected_result=project_executor_result(result),
                    base_url=preview_base_url,
                )
            )
        except Exception:
            result.update(
                {
                    "preview_requested": True,
                    "preview_status": "unavailable",
                    "preview_result_count": 0,
                    "preview_thumbnail_count": 0,
                }
            )
    return result, _result_errors(result)


def _loopback_base_url(host: str, port: int) -> str:
    rendered_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{rendered_host}:{port}"


def _preview_headers(*, content_security_policy: bool) -> dict[str, str]:
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if content_security_policy:
        headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
            "base-uri 'none'; frame-ancestors 'self'"
        )
    return headers


def _blocked_tool_payload(
    body: SearchRequestCommon,
    reasons: list[str],
    *,
    code: str = "invalid_request",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    search_id = (body.search_id or body.search_mode or "unknown_search").strip() or "unknown_search"
    payload = {
        "search_id": search_id,
        "status": "blocked",
        "read_only": True,
        "database_written": False,
        "returned": 0,
        "scanned": 0,
        "would_run": False,
        "would_exceed_threshold": False,
        "criteria": _normalized_criteria(body),
        "warnings": [],
        "suggestions": _suggestions_from_reasons(reasons),
        "timing_ms": {"total": 0.0},
        "blocked_reasons": reasons,
        "candidate_count_estimate": None,
        "preflight": {},
    }
    errors = [{"code": code, "message": reason} for reason in reasons]
    return payload, errors


def _validation_error_payload(exc: RequestValidationError) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    reasons = _validation_error_messages(exc)
    return _blocked_tool_payload(SearchRequestCommon(), reasons, code="invalid_request")


def _validation_error_messages(exc: RequestValidationError) -> list[str]:
    messages: list[str] = []
    for item in exc.errors():
        if isinstance(item, dict):
            message = item.get("msg")
            if isinstance(message, str) and message.strip():
                messages.append(message.strip())
    return messages or ["Invalid request body."]


def _normalize_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    result.setdefault("warnings", [])
    result.setdefault("suggestions", [])
    result.setdefault("blocked_reasons", [])
    result.setdefault("preflight", {})
    return result


def _result_errors(result: dict[str, Any]) -> list[dict[str, Any]]:
    validation_errors = result.get("validation_errors")
    if isinstance(validation_errors, list) and validation_errors:
        return [dict(error) for error in validation_errors if isinstance(error, dict)]
    status = str(result.get("status") or "").strip().lower()
    if status == "ok":
        return []
    reasons = [str(reason) for reason in result.get("blocked_reasons") or result.get("warnings") or [] if str(reason).strip()]
    if not reasons:
        reasons = [f"Search returned status {status or 'unknown'}."]
    code = "search_blocked" if status == "blocked" else "search_partially_available" if status == "partially_available" else "search_error"
    return [{"code": code, "message": reason} for reason in reasons]


def _tool_mode_info(capability: dict[str, Any]) -> dict[str, Any]:
    request_contract = capability.get("request_contract") or {}
    tool_request_contract = {
        "supported_criteria": request_contract.get("supported_criteria", []),
        "common_request_options": request_contract.get("common_request_options", []),
        "mode_specific_options": request_contract.get("mode_specific_options", []),
        "request_options": request_contract.get("request_options", []),
        "required_request_options": request_contract.get("required_request_options", []),
        "anchor_input": request_contract.get("anchor_input", {"required": False, "one_of": []}),
        "requires_candidate_limit": request_contract.get("requires_candidate_limit", False),
        "supports_offset": request_contract.get("supports_offset", False),
        "hard_caps": request_contract.get("hard_caps", {}),
        "read_only": request_contract.get("read_only", True),
    }
    if request_contract.get("bounded_result_window") is not None:
        tool_request_contract["bounded_result_window"] = request_contract["bounded_result_window"]
    if request_contract.get("body_crop_result_window") is not None:
        tool_request_contract["body_crop_result_window"] = request_contract["body_crop_result_window"]
    if request_contract.get("person_diversification") is not None:
        tool_request_contract["person_diversification"] = request_contract["person_diversification"]
    return {
        "id": capability["id"],
        "name": capability["name"],
        "description": capability["description"],
        "execution_supported": capability["execution_supported"],
        "execution_state": capability["execution_state"],
        "execution_reason": capability["execution_reason"],
        "can_estimate_without_scoring": request_contract.get("can_estimate_without_scoring", False),
        "supports_large_search_preflight": request_contract.get("supports_large_search_preflight", False),
        "request_contract": tool_request_contract,
        "read_only": capability.get("read_only", True),
    }


def _suggestions_from_reasons(reasons: list[str]) -> list[str]:
    combined = " ".join(reasons).lower()
    suggestions: list[str] = []
    if "anchor" in combined:
        suggestions.append("Provide anchor_file_id.")
    if any(token in combined for token in ("root", "path", "folder")):
        suggestions.append("Narrow by root, path, or folder criteria.")
    if any(token in combined for token in ("tag", "large_search_threshold", "candidate")):
        suggestions.append("Narrow by tags or lower the candidate pool.")
    if not suggestions:
        suggestions.append("Choose a callable mode from context and narrow the search criteria.")
    return list(dict.fromkeys(suggestions))


def _tool_deferred_mode(capability: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": capability["id"],
        "name": capability["name"],
        "description": capability["description"],
        "execution_supported": capability["execution_supported"],
        "execution_state": capability["execution_state"],
        "execution_reason": capability["execution_reason"],
    }


def _tag_storage_summary(db: Any) -> dict[str, Any]:
    has_image_tags = db.table_exists("image_tags")
    if has_image_tags:
        return {
            "available": True,
            "status": "available",
            "reason": "Stored tag evidence is available for search criteria.",
        }
    return {
        "available": False,
        "status": "unavailable",
        "reason": "Stored tag evidence is unavailable for search criteria.",
    }


def _resolve_profile(profile: str | None) -> str:
    value = (profile or os.environ.get(PROFILE_ENV_VAR) or "production").strip() or "production"
    if value not in {"production", "fixture"}:
        raise ValueError("profile must be production or fixture")
    return value


def _resolve_host() -> str:
    raw = (os.environ.get("LIBRARY_MANAGER_LLM_TOOL_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST
    return _validate_host(raw)


def _resolve_port() -> int:
    raw = (os.environ.get("LIBRARY_MANAGER_LLM_TOOL_PORT") or str(DEFAULT_PORT)).strip()
    return _validate_port(raw)


def _validate_host(value: str) -> str:
    candidate = (value or "").strip()
    if candidate.lower() == "localhost":
        return "localhost"
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise ValueError("host must be localhost, 127.0.0.1, or ::1") from exc
    if not ip.is_loopback:
        raise ValueError("host must be localhost, 127.0.0.1, or ::1")
    if str(ip) not in {"127.0.0.1", "::1"}:
        raise ValueError("host must be localhost, 127.0.0.1, or ::1")
    return str(ip)


def _validate_port(value: int | str) -> int:
    try:
        port = int(value)
    except Exception as exc:
        raise ValueError("port must be an integer between 1 and 65535") from exc
    if port < 1 or port > 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    return port


def _resolve_allowed_origins(allowed_origins: Sequence[str] | None) -> list[str]:
    origins = list(allowed_origins or ())
    if origins:
        return [_validate_origin(origin.strip()) for origin in origins if origin.strip()]
    raw = (os.environ.get(ALLOWED_ORIGINS_ENV_VAR) or "").strip()
    if not raw:
        return []
    return [_validate_origin(origin.strip()) for origin in raw.split(",") if origin.strip()]


def _normalize_origins(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    return [_validate_origin(origin.strip()) for origin in values if origin and origin.strip()]


def _validate_origin(value: str) -> str:
    candidate = (value or "").strip()
    if not candidate or candidate == "*":
        raise ValueError("CORS origins must be explicit localhost origins")
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("CORS origins must be explicit localhost origins")
    if parsed.username or parsed.password:
        raise ValueError("CORS origins must be explicit localhost origins")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("CORS origins must be explicit localhost origins")
    if parsed.path not in {"", "/"}:
        raise ValueError("CORS origins must be explicit localhost origins")
    hostname = (parsed.hostname or "").lower()
    if hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("CORS origins must be explicit localhost origins")
    return candidate


def _coerce_threshold(body: SearchRequestCommon) -> int | None:
    return getattr(body, "large_search_threshold", None)


def _normalized_criteria(body: SearchRequestCommon) -> dict[str, Any]:
    roots = [*(body.root_ids or [])]
    if body.root_id:
        roots.append(body.root_id)
    return {
        "root_ids": list(dict.fromkeys(roots)),
        "path_filter": body.path_filter,
        "folder_filter": body.folder_filter,
        "include_tags": list(body.include_tags),
        "include_all_tags": list(body.include_all_tags),
        "include_any_tags": list(body.include_any_tags),
        "exclude_tags": list(body.exclude_tags),
    }


def _preflight_allows_execution(estimate: dict[str, Any], threshold: int) -> tuple[bool, list[str], int | None]:
    status = str(estimate.get("status") or "").strip().lower()
    candidate_count = estimate.get("candidate_count_estimate")
    if candidate_count is None:
        candidate_count = estimate.get("candidate_count")
    if not isinstance(candidate_count, int):
        candidate_count = None
    reasons: list[str] = []
    if status != "ok":
        reasons.extend(_result_reasons(estimate, fallback=f"Preflight returned status {status or 'unknown'}."))
    if estimate.get("would_run") is not True:
        reasons.extend(
            _result_reasons(
                estimate,
                fallback="Preflight did not prove the request was runnable within the bounded tool contract.",
            )
        )
    if estimate.get("would_exceed_threshold") is True:
        reasons.append(f"Estimated candidate count exceeds the tool threshold of {threshold}.")
    if candidate_count is None:
        reasons.append("Preflight did not return a valid candidate count.")
    elif candidate_count > threshold:
        reasons.append(f"Estimated candidate count {candidate_count} exceeds the tool threshold {threshold}.")
    if not reasons:
        return True, [], candidate_count
    if "Narrow by" not in " ".join(reasons):
        reasons.append("Narrow by root, path, folder, tags, or anchor.")
    return False, list(dict.fromkeys(reasons)), candidate_count


def _result_reasons(result: dict[str, Any], *, fallback: str) -> list[str]:
    reasons = [str(reason) for reason in result.get("blocked_reasons") or result.get("warnings") or [] if str(reason).strip()]
    if not reasons:
        reasons = [fallback]
    return reasons


app = create_app()


if __name__ == "__main__":
    raise SystemExit(main())
