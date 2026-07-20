from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import webbrowser

from library_manager.llm_search_preview import validate_loopback_base_url
from library_manager.llm_tool_app import _normalize_origins, _validate_host, _validate_port


DEFAULT_BASE_URL = "http://127.0.0.1:8001"
DEFAULT_SEARCH_ID = "body_crop_candidate_search"
DEFAULT_LIMIT = 5
DEFAULT_CANDIDATE_LIMIT = 250
MAX_LIMIT = 25
MAX_CANDIDATE_LIMIT = 1000
MAX_RESPONSE_BYTES = 2_000_000
EXPECTED_TITLE = "Library Manager LLM Tool Server"
EXPECTED_OPERATIONS = (
    ("GET", "/tools/library-search/context", "get_library_search_context"),
    ("POST", "/tools/library-search/estimate", "estimate_library_search"),
    ("POST", "/tools/library-search/execute-small", "execute_small_library_search"),
)


class OperatorRequestError(RuntimeError):
    """A safe, operator-facing local tool request failure."""


JsonRequester = Callable[[str, str, Mapping[str, Any] | None, float], dict[str, Any]]
BrowserOpener = Callable[[str], Any]


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201, ARG002
        return None


_LOCAL_HTTP_OPENER = build_opener(ProxyHandler({}), _NoRedirectHandler())


def request_json(
    method: str,
    url: str,
    payload: Mapping[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    body = None if payload is None else json.dumps(dict(payload)).encode("utf-8")
    request = Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "library-manager-llm-operator/0.1",
        },
    )
    try:
        with _LOCAL_HTTP_OPENER.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise OperatorRequestError("The local LLM search tool did not return a usable response.") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise OperatorRequestError("The local LLM search tool response exceeded the operator safety limit.")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OperatorRequestError("The local LLM search tool returned invalid JSON.") from exc
    if not isinstance(decoded, dict):
        raise OperatorRequestError("The local LLM search tool returned an unexpected JSON shape.")
    return decoded


def doctor_server(
    base_url: str = DEFAULT_BASE_URL,
    *,
    timeout: float = 10.0,
    requester: JsonRequester = request_json,
) -> dict[str, Any]:
    base = validate_loopback_base_url(base_url)
    try:
        document = requester("GET", f"{base}/openapi.json", None, timeout)
    except OperatorRequestError:
        return {
            "command": "doctor",
            "base_url": base,
            "openapi_reachable": False,
            "title": None,
            "version": None,
            "operations": [],
            "operation_inventory_matches": False,
            "preview_advertised": False,
            "contract_status": "unavailable",
            "remediation": [
                "Start or restart the local tool server with the documented loopback-only command.",
                "Confirm the selected Python can import library_manager and that port 8001 is available.",
            ],
        }
    return inspect_openapi_document(document, base_url=base)


def inspect_openapi_document(document: Mapping[str, Any], *, base_url: str) -> dict[str, Any]:
    operations = _public_operations(document)
    inventory_matches = tuple(operations) == EXPECTED_OPERATIONS
    preview_advertised = _execute_small_advertises_preview(document)
    title = _string_or_none((document.get("info") or {}).get("title") if isinstance(document.get("info"), Mapping) else None)
    version = _string_or_none((document.get("info") or {}).get("version") if isinstance(document.get("info"), Mapping) else None)
    expected = inventory_matches and preview_advertised and title == EXPECTED_TITLE
    remediation: list[str] = []
    if not inventory_matches:
        remediation.append("Stop the server, update the repository, and restart it; the public route inventory is stale or unexpected.")
    if not preview_advertised:
        remediation.append("Restart from current main; execute-small does not advertise the preview request field.")
    if title != EXPECTED_TITLE:
        remediation.append("Verify port 8001 is serving library_manager.llm_tool_app rather than another local service.")
    if not expected:
        remediation.append("Reconnect or recreate the client OpenAPI tool after the server contract is current.")
    return {
        "command": "doctor",
        "base_url": base_url,
        "openapi_reachable": True,
        "title": title,
        "version": version,
        "operations": [
            {"method": method, "path": path, "operation_id": operation_id}
            for method, path, operation_id in operations
        ],
        "operation_inventory_matches": inventory_matches,
        "preview_advertised": preview_advertised,
        "contract_status": "expected" if expected else "unexpected",
        "remediation": remediation,
    }


def smoke_server(
    base_url: str = DEFAULT_BASE_URL,
    *,
    run_estimate: bool = False,
    run_execute_small: bool = False,
    preview: bool = False,
    open_review: bool = False,
    search_id: str = DEFAULT_SEARCH_ID,
    root_id: str | None = None,
    path_filter: str | None = None,
    folder_filter: str | None = None,
    limit: int = DEFAULT_LIMIT,
    candidate_limit: int = DEFAULT_CANDIDATE_LIMIT,
    timeout: float = 120.0,
    requester: JsonRequester = request_json,
    browser_opener: BrowserOpener = webbrowser.open,
) -> dict[str, Any]:
    base = validate_loopback_base_url(base_url)
    if preview and not run_execute_small:
        raise ValueError("preview requires execute-small")
    if open_review and not preview:
        raise ValueError("opening a review requires preview execution")
    if not 1 <= int(limit) <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if not 1 <= int(candidate_limit) <= MAX_CANDIDATE_LIMIT:
        raise ValueError(f"candidate limit must be between 1 and {MAX_CANDIDATE_LIMIT}")
    identifier = str(search_id or "").strip()
    if not identifier:
        raise ValueError("search ID is required")

    context_envelope = requester("GET", f"{base}/tools/library-search/context", None, timeout)
    context_data = _envelope_data(context_envelope)
    result: dict[str, Any] = {
        "command": "smoke",
        "base_url": base,
        "context": {
            "ok": context_envelope.get("ok") is True,
            "read_only": context_data.get("read_only"),
            "database_written": context_data.get("database_written"),
            "execution_mode_count": context_data.get("execution_mode_count"),
        },
        "request": {
            "search_id": identifier,
            "root_id": root_id,
            "path_filter": path_filter,
            "folder_filter": folder_filter,
            "limit": int(limit),
            "candidate_limit": int(candidate_limit),
            "preview": bool(preview),
        },
        "estimate": None,
        "execute_small": None,
        "review_opened": False,
    }
    payload = _search_payload(
        search_id=identifier,
        root_id=root_id,
        path_filter=path_filter,
        folder_filter=folder_filter,
        limit=int(limit),
        candidate_limit=int(candidate_limit),
    )
    if run_estimate:
        estimate_envelope = requester("POST", f"{base}/tools/library-search/estimate", payload, timeout)
        result["estimate"] = _summarize_result(estimate_envelope, phase="estimate")
    if run_execute_small:
        execute_payload = {**payload, "preview": bool(preview)}
        execute_envelope = requester("POST", f"{base}/tools/library-search/execute-small", execute_payload, timeout)
        execution = _summarize_result(execute_envelope, phase="execute-small")
        result["execute_small"] = execution
        review_url = (execution.get("preview") or {}).get("review_url")
        if open_review and isinstance(review_url, str):
            _validate_review_url(review_url)
            result["review_opened"] = bool(browser_opener(review_url))
    return result


def print_config(
    *,
    profile: str = "production",
    host: str = "127.0.0.1",
    port: int = 8001,
    allowed_origins: Sequence[str] = (),
) -> dict[str, Any]:
    resolved_host = _validate_host(host)
    resolved_port = _validate_port(port)
    if profile not in {"production", "fixture"}:
        raise ValueError("profile must be production or fixture")
    origins = _normalize_origins(allowed_origins)
    parts = [
        "python",
        "-m",
        "library_manager.llm_tool_app",
        "--profile",
        profile,
        "--host",
        resolved_host,
        "--port",
        str(resolved_port),
    ]
    for origin in origins:
        parts.extend(("--allow-origin", origin))
    rendered_host = f"[{resolved_host}]" if ":" in resolved_host else resolved_host
    base = f"http://{rendered_host}:{resolved_port}"
    return {
        "command": "print-config",
        "profile": profile,
        "host": resolved_host,
        "port": resolved_port,
        "base_url": base,
        "allowed_origins": origins,
        "canonical_startup": " ".join(parts),
        "doctor": f"python tools/operate_llm_search_tool.py doctor --base-url {base}",
        "context_smoke": f"python tools/operate_llm_search_tool.py smoke --base-url {base}",
        "stop": "Press Ctrl+C in the server terminal.",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect and smoke-test the loopback-only LLM search tool server.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="Inspect OpenAPI without executing a search.")
    _add_connection_options(doctor, timeout=10.0)
    _add_output_options(doctor)

    smoke = subparsers.add_parser("smoke", help="Call context and optionally run a bounded estimate or execution.")
    _add_connection_options(smoke, timeout=120.0)
    smoke.add_argument("--estimate", action="store_true", help="Run estimate only; this does not execute scoring.")
    smoke.add_argument("--execute-small", action="store_true", help="Run estimate-first bounded execute-small.")
    smoke.add_argument("--preview", action="store_true", help="Request temporary HTML/JPEG previews from execute-small.")
    smoke.add_argument("--open-review", action="store_true", help="Open data.review_url in the browser after a successful preview.")
    smoke.add_argument("--search-id", default=DEFAULT_SEARCH_ID)
    smoke.add_argument("--root-id")
    smoke.add_argument("--path-filter")
    smoke.add_argument("--folder-filter")
    smoke.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    smoke.add_argument("--candidate-limit", type=int, default=DEFAULT_CANDIDATE_LIMIT)
    _add_output_options(smoke)

    config = subparsers.add_parser("print-config", help="Print canonical startup and operator commands without contacting a server.")
    config.add_argument("--profile", choices=("production", "fixture"), default="production")
    config.add_argument("--host", choices=("127.0.0.1", "localhost", "::1"), default="127.0.0.1")
    config.add_argument("--port", type=int, default=8001)
    config.add_argument("--allow-origin", action="append", default=[])
    _add_output_options(config)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            result = doctor_server(args.base_url, timeout=args.timeout)
            exit_code = 0 if result["contract_status"] == "expected" else 1
        elif args.command == "smoke":
            if args.preview and not args.execute_small:
                parser.error("--preview requires --execute-small")
            if args.open_review and not args.preview:
                parser.error("--open-review requires --preview")
            result = smoke_server(
                args.base_url,
                run_estimate=args.estimate,
                run_execute_small=args.execute_small,
                preview=args.preview,
                open_review=args.open_review,
                search_id=args.search_id,
                root_id=args.root_id,
                path_filter=args.path_filter,
                folder_filter=args.folder_filter,
                limit=args.limit,
                candidate_limit=args.candidate_limit,
                timeout=args.timeout,
            )
            exit_code = 0
        else:
            result = print_config(
                profile=args.profile,
                host=args.host,
                port=args.port,
                allowed_origins=args.allow_origin,
            )
            exit_code = 0
    except (OperatorRequestError, ValueError) as exc:
        parser.exit(1, f"operator error: {exc}\n")
    rendered = json.dumps(result, indent=2, sort_keys=True) if args.json else render_human(result)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
        print(f"Wrote operator output to {args.output}")
    else:
        print(rendered)
    return exit_code


def render_human(result: Mapping[str, Any]) -> str:
    command = result.get("command")
    if command == "doctor":
        lines = [
            f"Base URL: {result.get('base_url')}",
            f"OpenAPI reachable: {result.get('openapi_reachable')}",
            f"Server: {result.get('title') or 'unavailable'} {result.get('version') or ''}".rstrip(),
            "Public OpenAPI operations:",
        ]
        operations = result.get("operations") or []
        lines.extend(
            f"  {item.get('method')} {item.get('path')} ({item.get('operation_id')})"
            for item in operations
            if isinstance(item, Mapping)
        )
        if not operations:
            lines.append("  unavailable")
        lines.extend(
            (
                f"Exact operation inventory: {result.get('operation_inventory_matches')}",
                f"execute-small advertises preview: {result.get('preview_advertised')}",
                f"Contract status: {result.get('contract_status')}",
            )
        )
        for item in result.get("remediation") or []:
            lines.append(f"Remediation: {item}")
        return "\n".join(lines)
    if command == "smoke":
        lines = [f"Base URL: {result.get('base_url')}", "Context: " + _phase_line(result.get("context") or {})]
        if result.get("estimate") is not None:
            lines.append("Estimate (no scoring execution): " + _phase_line(result["estimate"]))
        execution = result.get("execute_small")
        if execution is not None:
            lines.append("Execute-small (estimate-first bounded execution): " + _phase_line(execution))
            preview = execution.get("preview") or {}
            lines.append(
                "Preview from envelope data: "
                f"requested={preview.get('preview_requested')} status={preview.get('preview_status')} "
                f"results={preview.get('preview_result_count')} thumbnails={preview.get('preview_thumbnail_count')}"
            )
            lines.append(f"data.review_url: {preview.get('review_url') or 'not returned'}")
        lines.append(f"Browser opened: {result.get('review_opened')}")
        return "\n".join(lines)
    return "\n".join(
        (
            f"Canonical startup: {result.get('canonical_startup')}",
            f"Base URL: {result.get('base_url')}",
            f"Doctor: {result.get('doctor')}",
            f"Context smoke: {result.get('context_smoke')}",
            f"Stop: {result.get('stop')}",
        )
    )


def _add_connection_options(parser: argparse.ArgumentParser, *, timeout: float) -> None:
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Explicit loopback HTTP origin with port.")
    parser.add_argument("--timeout", type=float, default=timeout)


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print structured JSON instead of the operator summary.")
    parser.add_argument("--output", help="Write output to this explicit path instead of stdout.")


def _public_operations(document: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    paths = document.get("paths")
    if not isinstance(paths, Mapping):
        return []
    operations: list[tuple[str, str, str]] = []
    for path, methods in paths.items():
        if not isinstance(path, str) or not isinstance(methods, Mapping):
            continue
        for method, details in methods.items():
            normalized_method = str(method).upper()
            if normalized_method not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not isinstance(details, Mapping):
                continue
            operations.append((normalized_method, path, str(details.get("operationId") or "")))
    return sorted(operations, key=lambda item: (item[1], item[0]))


def _execute_small_advertises_preview(document: Mapping[str, Any]) -> bool:
    paths = document.get("paths")
    if not isinstance(paths, Mapping):
        return False
    execute = paths.get("/tools/library-search/execute-small")
    if not isinstance(execute, Mapping) or not isinstance(execute.get("post"), Mapping):
        return False
    request_body = execute["post"].get("requestBody")
    if not isinstance(request_body, Mapping):
        return False
    content = request_body.get("content")
    schema = content.get("application/json", {}).get("schema") if isinstance(content, Mapping) else None
    resolved = _resolve_schema(document, schema)
    properties = resolved.get("properties") if isinstance(resolved, Mapping) else None
    return isinstance(properties, Mapping) and "preview" in properties


def _resolve_schema(document: Mapping[str, Any], schema: Any) -> Mapping[str, Any]:
    if not isinstance(schema, Mapping):
        return {}
    reference = schema.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/"):
        return schema
    current: Any = document
    for part in reference[2:].split("/"):
        if not isinstance(current, Mapping):
            return {}
        current = current.get(part.replace("~1", "/").replace("~0", "~"))
    return current if isinstance(current, Mapping) else {}


def _search_payload(
    *,
    search_id: str,
    root_id: str | None,
    path_filter: str | None,
    folder_filter: str | None,
    limit: int,
    candidate_limit: int,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "search_id": search_id,
        "search_mode": search_id,
        "limit": limit,
        "candidate_limit": candidate_limit,
    }
    for key, value in (("root_id", root_id), ("path_filter", path_filter), ("folder_filter", folder_filter)):
        if value is not None:
            payload[key] = value
    return payload


def _envelope_data(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    data = envelope.get("data")
    if not isinstance(data, Mapping):
        raise OperatorRequestError("The local tool response did not contain the expected data object.")
    return data


def _summarize_result(envelope: Mapping[str, Any], *, phase: str) -> dict[str, Any]:
    data = _envelope_data(envelope)
    status = _string_or_none(data.get("status"))
    summary: dict[str, Any] = {
        "phase": phase,
        "ok": envelope.get("ok") is True,
        "status": status,
        "read_only": data.get("read_only"),
        "database_written": data.get("database_written"),
        "scanned": data.get("scanned"),
        "returned": data.get("returned"),
        "candidate_count": data.get("candidate_count"),
        "candidate_count_estimate": data.get("candidate_count_estimate"),
        "execution_performed": phase == "execute-small" and status in {"ok", "partially_available"},
        "scoring_execution": phase == "execute-small" and status in {"ok", "partially_available"},
    }
    if phase == "estimate":
        summary["execution_performed"] = False
        summary["scoring_execution"] = False
    if phase == "execute-small":
        summary["preview"] = {
            "preview_requested": data.get("preview_requested"),
            "preview_status": data.get("preview_status"),
            "preview_result_count": data.get("preview_result_count"),
            "preview_thumbnail_count": data.get("preview_thumbnail_count"),
            "review_url": data.get("review_url"),
        }
    return summary


def _phase_line(value: Mapping[str, Any]) -> str:
    fields = ("status", "read_only", "database_written", "scanned", "returned", "candidate_count_estimate")
    return " ".join(f"{field}={value.get(field)}" for field in fields if field in value)


def _origin_from_url(value: str) -> str:
    from urllib.parse import urlsplit

    parsed = urlsplit(value)
    return f"{parsed.scheme}://{parsed.netloc}"


def _validate_review_url(value: str) -> str:
    import re
    from urllib.parse import urlsplit

    parsed = urlsplit(value)
    validate_loopback_base_url(_origin_from_url(value))
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("review URL must be a token-scoped loopback preview URL")
    if re.fullmatch(r"/tools/library-search/previews/[0-9a-f]{48}/", parsed.path) is None:
        raise ValueError("review URL must be a token-scoped loopback preview URL")
    return value


def _string_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


if __name__ == "__main__":
    sys.exit(main())
