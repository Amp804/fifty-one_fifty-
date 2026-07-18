# LLM Search Tool API

This document describes the separate localhost-only OpenAPI surface for tool-capable LLM clients.

The design is provider-neutral:

- Open WebUI can talk to the tool server through a local OpenAPI connection.
- Ollama-backed or other local models can be attached through a separate client.
- OpenAI-compatible clients can use the same OpenAPI surface if they support tool calling.

The library manager itself does not embed an LLM client, a model provider SDK, or any provider-specific request code.

## Boundary

The tool server is intentionally smaller than the main API.

It exposes only:

- library-search context
- estimate-only search
- bounded execute-small search

It does not expose:

- ingestion preflight
- controlled registration
- exact-hash persistence
- relocation planning
- mutation or administrative routes
- the full main API OpenAPI schema

## Default runtime

- host: `127.0.0.1`
- port: `8001`
- profile: `production`

The server can also be configured with environment variables or CLI options:

- `LIBRARY_MANAGER_LLM_TOOL_HOST`
- `LIBRARY_MANAGER_LLM_TOOL_PORT`
- `LIBRARY_MANAGER_LLM_TOOL_PROFILE`
- `LIBRARY_MANAGER_LLM_TOOL_ALLOWED_ORIGINS`

## Startup

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
G:\Programs\stable-diffusion-webui-forge\venv\Scripts\python.exe -m library_manager.llm_tool_app
```

## OpenAPI routes

| method | path | operation_id | purpose |
| --- | --- | --- | --- |
| GET | `/tools/library-search/context` | `get_library_search_context` | Return callable execution modes, request contracts, caps, deferred modes, logical root summaries, and read-only rules. |
| POST | `/tools/library-search/estimate` | `estimate_library_search` | Validate a search request and return estimate-only results without expensive scoring. |
| POST | `/tools/library-search/execute-small` | `execute_small_library_search` | Run a bounded read-only search after an internal estimate/preflight. |

## Search contract

The tool server reuses the same validated Track A search contract used by the main API.

Only the nine callable execution modes are exposed as tool-callable modes:

- `global_image_similarity_search`
- `outfit_similarity_search`
- `setting_similarity_search`
- `body_framing_search`
- `person_bbox_search`
- `full_body_candidate_search`
- `body_crop_candidate_search`
- `watermark_filter`
- `label_propagation_queue`

Historical or deferred registry entries, including pose-related records, are shown only as non-callable context.

## Safety rules

- Read only.
- No SQLite writes.
- No source-file writes, moves, copies, deletes, or renames.
- No model execution.
- No allow-large-search bypass in the tool surface.
- Large candidate pools are blocked unless the request is narrow enough for the bounded tool contract.
- The execute-small schema still enforces `limit <= 25` and `candidate_limit <= 1000`; for body-crop searches, `offset + limit` must also fit within the supplied candidate limit, or within the core 10000 hard cap when no candidate limit is supplied.
- Body-crop estimates remain count-only and report `would_run=false` for an impossible result window, so execute-small stops after preflight without fetching candidate rows.
- Race, ethnicity, age, identity, NSFW, watermark, country, and style criteria may only use existing user-provided metadata, tags, paths, folders, or stored evidence.

## Browser and deployment notes

A browser-side Open WebUI user tool can connect directly to a localhost tool server.

A server-side or global Open WebUI tool connection must point at an address reachable from the Open WebUI backend.

Exposing the tool server beyond localhost requires a separate review of authentication, network exposure, and trust boundaries. This repository does not implement internet exposure in this PR.

## Future connection placeholders

These are not implemented here and are intentionally provider-neutral:

- Open WebUI + Ollama model
- another OpenAI-compatible provider
- another OpenAPI-capable local client

The tool server is the compatibility layer. The client/provider choice stays outside `library_manager`.

## Architecture Decision And Reversibility

`library_manager` owns the authoritative SQLite data, validation, preflight, and read-only search execution.

The main operator API continues to work without any LLM in the loop. This separate tool API is just one bounded transport for the same underlying search services.

OpenAPI is the first transport used here, not a provider dependency. Open WebUI is an optional replaceable client. Ollama is an optional replaceable model provider. Neither belongs in the core search service.

Future clients can replace the current OpenAPI tool wrapper with another adapter, a custom UI, or an MCP bridge without rewriting the search executor itself.

Replacing clients or providers must not require changes to the core search validation or search execution logic. Internet/LAN exposure, authentication, MCP transport, provider adapters, and a custom UI are intentionally separate decisions and remain outside this PR.

## Unresolved And Deferred Decisions

- Whether Open WebUI will remain the long-term client after testing.
- Whether MCP support should be added later.
- Whether non-loopback access will ever be allowed, and if so, what authentication/network controls are required.
- Whether a future custom UI will call the same tool server or the main API directly.
- Whether an in-app natural-language planner is ever needed, or if external clients remain the right boundary.
