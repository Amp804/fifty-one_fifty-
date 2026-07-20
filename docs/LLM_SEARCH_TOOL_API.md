# LLM Search Tool API

This document describes the separate localhost-only OpenAPI surface for tool-capable LLM clients.

The design is provider-neutral:

- Open WebUI can talk to the tool server through a local OpenAPI connection.
- Ollama-backed or other local models can be attached through a separate client.
- OpenAI-compatible clients can use the same OpenAPI surface if they support tool calling.

The library manager itself does not embed an LLM client, a model provider SDK, or any provider-specific request code.

## Boundary

The tool server is intentionally smaller than the main API.

The separate legacy `/face-search/*` and `/faces/*` operator routes are not exposed through this LLM tool server. Face-search tool exposure remains deferred pending a separately reviewed request and redacted response contract.

It exposes only:

- library-search context
- estimate-only search
- bounded execute-small search

The OpenAPI inventory remains exactly those three callable tools. Two hidden, read-only runtime routes serve request-scoped review artifacts when `execute-small` explicitly requests a preview; they are not advertised as LLM tools.

It does not expose:

- ingestion preflight
- controlled registration
- exact-hash persistence
- relocation planning
- mutation or administrative routes
- the full main API OpenAPI schema

The main operator API and this tool API intentionally return different response detail. The operator API retains local execution diagnostics. Every tool response passes through one provider-neutral projection boundary before the OpenAPI envelope is returned.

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

The complete client-neutral workflow is `docs/LOCAL_LLM_OPERATOR_WORKFLOW.md`. The canonical module accepts explicit safe startup options; only the source-layout import path needs an environment assignment when the package is not installed:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m library_manager.llm_tool_app --profile production --host 127.0.0.1 --port 8001 --allow-origin http://localhost:8080
```

`tools/operate_llm_search_tool.py doctor` verifies the exact OpenAPI contract without searching. Its default `smoke` reads context only; estimate, execute-small, preview, browser opening, and file output require separate explicit flags. `tools/start_llm_search_tool.ps1` is an optional Windows launcher, not a second server implementation.

## OpenAPI routes

| method | path | operation_id | purpose |
| --- | --- | --- | --- |
| GET | `/tools/library-search/context` | `get_library_search_context` | Return callable execution modes, request contracts, caps, deferred modes, logical root summaries, and read-only rules. |
| POST | `/tools/library-search/estimate` | `estimate_library_search` | Validate a search request and return estimate-only results without expensive scoring. |
| POST | `/tools/library-search/execute-small` | `execute_small_library_search` | Run a bounded read-only search after an internal estimate/preflight. |

Hidden runtime routes:

| method | path | purpose |
| --- | --- | --- |
| GET | `/tools/library-search/previews/{preview_id}/` | Serve one sanitized review page created by a successful bounded execution. |
| GET | `/tools/library-search/previews/{preview_id}/thumbnail/{position}` | Serve one generated derivative thumbnail from that review's allowlisted row position. |

Both routes require an unpredictable 48-character request-scoped identifier. They do not accept a filesystem path, file URI, root path, filename, or arbitrary download target.

## Search contract

The tool server uses the same authoritative capability-backed semantic validator as direct execution, the main API, CLI, and HTML review. Its Pydantic parsing remains intentionally narrower: it does not expose `profile`, `anchor_path`, `allow_large_search`, `estimate_only`, or export controls. Tool estimate and execute-small options are normalized by the adapter, validated by the shared contract, and only then passed to core execution. This preserves provider-neutral tool limits without creating a competing validation framework.

`POST /tools/library-search/execute-small` additionally accepts `preview`, a boolean that defaults to `false`. Omitting it, or sending `false`, preserves the prior response and creates no artifacts. When it is `true`, preview generation runs only after the internal estimate and bounded search succeed. The source lookup is a read-only `files.file_id` lookup over exactly the projected result IDs; executor paths and caller-supplied paths are never used as retrieval authority.

Preview status is reported separately from search status:

- `generated`: the sanitized review and every requested thumbnail were generated;
- `partially_available`: the review was generated but at least one returned source was missing or undecodable;
- `unavailable`: no safe review artifact could be generated;
- `blocked`: search or projection safety did not permit preview generation.

When a review page exists, the response adds `preview_requested`, `preview_status`, `preview_result_count`, `preview_thumbnail_count`, and `review_url`. The URL is validated as explicit loopback HTTP and contains only the unpredictable preview identifier. Preview counts never exceed the execute-small result cap of 25 and do not change `returned`, `scanned`, or the search result rows.

Every registered preview has a fixed 15-minute TTL. The active registry is capped at 32 previews. These values are server policy and are not caller-controlled fields in the OpenAPI request. Expiration is not sliding: opening HTML or a JPEG does not extend the deadline. Expired and unknown tokens both return the same safe `404 Preview not found` response and do not reveal artifact-path state.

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

## Stable response projection

Tool search results expose only these deterministic top-level data fields:

```text
search_id, status, read_only, database_written, returned, scanned, would_run,
would_exceed_threshold, candidate_count, candidate_count_estimate, limit, offset,
candidate_limit, requested_window, effective_candidate_cap,
result_window_within_cap, person_diversification_status,
person_diversification_unknown_count, person_diversification_ambiguous_count,
person_diversification_known_identity_count,
criteria, results, blocked_reasons, warnings,
suggestions, timing_ms, preflight
```

Result rows expose only `file_id`, `logical_root`, a verified `relative_path` when safe, `filename`, dimensions, missing state, score/similarity, a public reason, and explicitly approved metadata. Criteria are limited to logical-root selections, root-relative path/folder filters, and include/exclude tag filters. Absolute paths, profiles, raw parameters, hidden controls, SQL/schema names, embedding-storage details, capability internals, and raw exceptions are never part of the tool contract.

Safe row metadata is an explicit bounded allowlist covering public region/person/candidate IDs, region type/index and bounding boxes, crop/source dimensions, confidence and coverage values, framing labels, visibility/truncation/embedding-usability flags, body-crop area, and bounded watermark or label-queue evidence. Arbitrary nested executor metadata, vectors/blobs, storage table/model details, paths, SQL, and implementation-version fields are discarded.

`relative_path` is checked lexically without accessing the filesystem. Drive-letter, UNC, POSIX-absolute, file-URI, empty-segment, dot-segment, traversal, colon-bearing, and NUL-bearing values are omitted. The response adds a generic warning without repeating the rejected value. `logical_root` comes from the canonical configured logical-root mapping. Internal database root names and physical locations are never exposed; an unproven mapping is omitted or blocks the root-scoped request rather than being mislabeled.

Before projecting any executor result, the tool boundary requires `read_only` to be exactly `true` and `database_written` to be exactly `false`. Missing or contradictory safety evidence fails closed with a generic blocked response, zero returned/scanned counts, `would_run=false`, and no result rows. The unsafe raw payload is not echoed.

Context uses the same projection boundary. It retains the nine callable modes, deferred modes, safe request contracts and caps, configured logical-root IDs/display names, public stored-tag availability, and read-only rules. It omits the selected profile, production database location, physical root paths, SQLite object names, and internal capability requirements.

The preview implementation reuses the existing Track A `attach_search_thumbnails()` and `search_manifest_to_html()` pipeline. Thumbnail generation operates on a transient internal manifest containing database-resolved source paths. The persisted HTML is rendered from a second allowlisted manifest containing only file IDs, logical roots, safe relative paths, approved metadata, and token-relative thumbnail links. Absolute source paths, the thumbnail directory, decoder exception text, and raw executor metadata are not written to the HTML.

Artifacts live under the ignored repo-local path `reports/llm_search_previews/{preview_id}/`: `review.html` plus derivative JPEG files beneath `thumbnails/`. They are not SQLite truth. Maintenance runs at store startup, preview registration, and every HTML/JPEG lookup. It removes expired registrations first; if the 32-preview cap is still full, it evicts the oldest registration deterministically before registering the new preview. Expired or evicted artifact directories are removed automatically. A startup/maintenance sweep also removes unregistered 48-hex preview directories whose filesystem age exceeds the TTL, covering artifacts left by an earlier process.

Registry mutation, maintenance, cleanup, and response-file reads share one re-entrant lock. Artifact generation occurs outside that lock and registration is atomic after generation, so a cleanup cannot remove a registered artifact while another request is reading it. This bounds active memory registrations without serializing image decoding.

Cleanup accepts only internally generated direct children of the configured preview root whose names match the 48-hex token format. It rejects relative paths, dot/traversal segments, parents, siblings, arbitrary absolute targets, unresolved containment, and any symlink or Windows reparse point in the candidate tree. The target is resolved and proven to be a direct child before recursive removal. No HTTP or tool request supplies a cleanup path. Cleanup failures fail closed, increment an internal failure count, and emit a generic warning without a path; they do not change successful search or preview-generation responses. A refused orphan may require operator investigation because containment safety takes precedence over deletion.

## Safety rules

- Read only.
- No SQLite writes.
- No source-file writes, moves, copies, deletes, or renames.
- No model execution.
- No allow-large-search bypass in the tool surface.
- Large candidate pools are blocked unless the request is narrow enough for the bounded tool contract.
- The execute-small schema still enforces `limit <= 25` and `candidate_limit <= 1000`; for global/setting/outfit similarity, label propagation, and body-crop search, `offset + limit` must also fit within the supplied candidate limit, or within the core 10000 hard cap when no candidate limit is supplied.
- Estimates remain count-only and report `would_run=false` for an impossible bounded result window, so execute-small stops after preflight without scoring or fetching result rows.
- `diversify_by_person=true` uses only exact normalized authoritative combinations: `manual/manual_confirmed` and `ig_parent_folder/home_folder_member`, each joined to an existing nonblank canonical identity of type `person`. Substring lookalikes, model/candidate links, arbitrary folder names, filenames, and pixel inference do not qualify. Missing schema, zero recognized rows, or an evidence-read failure returns sanitized `person_diversification_unavailable` before scoring.
- A mixed result may contain at most one unassigned or ambiguous file. Multiple qualifying person links make a file ambiguous; it consumes no known-person slots. The tool reports partial status plus sanitized unknown/ambiguous counts and a warning, but never exposes canonical identity IDs or labels.
- Race, ethnicity, age, identity, NSFW, watermark, country, and style criteria may only use existing user-provided metadata, tags, paths, folders, or stored evidence.
- The preview routes serve only generated derivative thumbnails; they do not serve original images, unrestricted downloads, arbitrary paths, or file URIs.
- Preview HTML and JPEG responses set `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`. Review HTML also sets `Content-Security-Policy: default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'self'`.
- Operator-visible paths, filenames, reasons, and approved metadata are HTML-escaped at rendering time even though they came through the SQLite-backed projection.

## Browser and deployment notes

A browser-side Open WebUI user tool can connect directly to a localhost tool server.

Ask the tool-capable model to send `preview: true` with `execute-small`. If Open WebUI renders `data.review_url` as a link, open it. If it leaves the URL inside tool JSON, copy the complete `http://127.0.0.1:8001/tools/library-search/previews/.../` value into a browser on the same machine. Open WebUI is not expected to render the returned images inside the chat automatically.

The link is specifically `data.review_url` inside the standard API envelope, not an outer-envelope field. Likewise, `read_only=true` and `database_written=false` are expected invariants and do not mean execute-small was skipped; `status`, `scanned`, and `returned` distinguish estimate-only behavior from bounded execution.

For Open WebUI, select connection type `OpenAPI`, use `http://localhost:8001`, and configure no authentication. If it retains a stale schema, restart the server, require a clean doctor result, reconnect the tool, then delete and recreate the connection if necessary. Open WebUI and Ollama remain replaceable; KoboldCpp may be used behind a compatible OpenAPI-tool client. KoboldAI Lite needs an MCP adapter for direct tool integration unless it gains generic OpenAPI-tool support. MCP is not included here.

A server-side or global Open WebUI tool connection must point at an address reachable from the Open WebUI backend.

Exposing the tool server beyond localhost requires a separate review of authentication, network exposure, and trust boundaries. This repository does not implement internet exposure in this PR.

Full-resolution viewing, original-image downloads, remote/LAN access, authentication, provider-specific inline rendering, and a general file browser remain deferred.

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

Future clients can replace the current OpenAPI tool wrapper with another adapter, a custom UI, or an MCP bridge without rewriting the search executor or its provider-neutral response projection.

Replacing clients or providers must not require changes to the core search validation or search execution logic. Internet/LAN exposure, authentication, MCP transport, provider adapters, and a custom UI are intentionally separate decisions and remain outside this PR.

## Unresolved And Deferred Decisions

- Whether Open WebUI will remain the long-term client after testing.
- Whether MCP support should be added later.
- Whether non-loopback access will ever be allowed, and if so, what authentication/network controls are required.
- Whether a future custom UI will call the same tool server or the main API directly.
- Whether an in-app natural-language planner is ever needed, or if external clients remain the right boundary.
