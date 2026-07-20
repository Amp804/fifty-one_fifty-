# Local LLM Search Tool Operator Workflow

This is the durable operator workflow for the provider-neutral, read-only LLM search tool. Use these committed commands instead of reconstructing startup or troubleshooting steps from chat history.

`library_manager` owns search validation, estimate-first execution, response redaction, preview generation, and safety. Open WebUI, Ollama, KoboldCpp, and future local clients are replaceable. The normal API, controlled writer API, and LLM tool API are separate applications; never connect a model client to the writer API.

## Runtime selection

Python 3.11 is preferred. From a repository checkout, select the interpreter in this order:

1. an explicit `LIBRARY_MANAGER_PYTHON` for the optional PowerShell launcher;
2. repository `.venv\Scripts\python.exe` when present;
3. `py -3.11` on Windows;
4. a compatible `python` already containing the project dependencies.

The current documented project interpreter may be used when `py -3.11` is unavailable. Do not patch or install into the read-only FiftyOne environment as part of this workflow. The launcher checks imports and fails without installing or downloading anything.

## Canonical portable startup

The Python module is the canonical server entry point. From the repository root, make the `src` package importable and pass all service choices explicitly:

```powershell
cd G:\Programs\library_manager
$env:PYTHONPATH = (Resolve-Path .\src).Path
python -m library_manager.llm_tool_app --profile production --host 127.0.0.1 --port 8001 --allow-origin http://localhost:8080
```

If the package is already installed in the selected interpreter, the `PYTHONPATH` assignment is unnecessary. The supported CLI accepts only `production` or `fixture`, only `127.0.0.1`, `localhost`, or `::1`, valid ports, and explicit localhost HTTP(S) CORS origins. Wildcards, LAN addresses, arbitrary hosts, origin paths, credentials, queries, and fragments fail closed.

The server URL is `http://127.0.0.1:8001`. Stop it with `Ctrl+C` in its terminal. After updating the checkout, stop the old process and run the same command again; an already-running process does not load new source automatically.

## Optional Windows launcher

The launcher resolves the repository from its own location, binds only to `127.0.0.1`, and starts only the LLM tool server:

```powershell
tools\start_llm_search_tool.ps1
```

Select a particular interpreter without editing the script:

```powershell
$env:LIBRARY_MANAGER_PYTHON = "C:\path\to\python.exe"
tools\start_llm_search_tool.ps1 -Profile production -Port 8001 -AllowOrigin http://localhost:8080
```

Use `-PrintCommand` to verify selection and arguments without starting a service. The launcher performs no installation, download, elevation, database write, or source-file operation. If local PowerShell policy blocks scripts, use a process-scoped invocation permitted by the workstation policy, such as `powershell -ExecutionPolicy Bypass -File tools\start_llm_search_tool.ps1`; this does not change the machine policy.

## Operator utility

`tools\operate_llm_search_tool.py` bootstraps the checkout's `src` directory, contacts only an explicit loopback HTTP origin, emits summaries to stdout by default, and creates no file unless `--output` is supplied.

Print canonical commands without contacting a server:

```powershell
python tools\operate_llm_search_tool.py print-config --profile production --host 127.0.0.1 --port 8001 --allow-origin http://localhost:8080
```

### Doctor

Doctor reads only `/openapi.json`. It does not call context, estimate, execute a search, or create a preview:

```powershell
python tools\operate_llm_search_tool.py doctor --base-url http://127.0.0.1:8001
```

Expected public operations are exactly:

```text
GET  /tools/library-search/context
POST /tools/library-search/estimate
POST /tools/library-search/execute-small
```

Doctor reports the OpenAPI title/version, exact method/path/operation-ID inventory, whether it matches, and whether execute-small advertises `preview`. An unavailable server produces startup remediation. Missing preview, an unexpected title, or added/missing routes produces stale/unexpected-contract remediation. Hidden HTML/JPEG preview routes never appear in this inventory.

### Context-only smoke

The default smoke calls context only. It does not estimate, execute, or generate a preview:

```powershell
python tools\operate_llm_search_tool.py smoke --base-url http://127.0.0.1:8001
```

### Estimate smoke

Estimate validates and counts candidates without scoring. `scanned=0` and `returned=0` distinguish this from execution:

```powershell
python tools\operate_llm_search_tool.py smoke --estimate --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
```

### Execute-small smoke

Execute-small performs its own estimate first, then runs only when the bounded preflight succeeds:

```powershell
python tools\operate_llm_search_tool.py smoke --execute-small --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
```

`read_only=true` and `database_written=false` are normal safety invariants. They do not mean execution was skipped. Read `status`, `scanned`, and `returned` in the execute-small summary to understand the outcome.

### Preview smoke

Preview is valid only with execute-small:

```powershell
python tools\operate_llm_search_tool.py smoke --execute-small --preview --search-id body_crop_candidate_search --root-id ig --path-filter 120901_ --limit 5 --candidate-limit 250
```

The API envelope is shaped like this:

```text
ok
data
  preview_requested
  preview_status
  preview_result_count
  preview_thumbnail_count
  review_url
errors
```

The review page is `data.review_url`, not an outer `review_url`. The utility labels it explicitly. Copy that loopback URL into a local browser, or add `--open-review` to request browser opening deliberately. There is no browser opening by default. Preview artifacts are temporary, capped, ignored under `reports/llm_search_previews/`, and normally expire after 15 minutes.

Use `--folder-filter` instead of or alongside `--path-filter` when appropriate. Safe utility defaults are `--limit 5` and `--candidate-limit 250`; the utility refuses limits above the tool caps of 25 and 1000. It has no `allow_large_search` option and never sends that field.

Add `--json` for structured stdout. Add `--output path` only when a durable diagnostic file is explicitly wanted.

## Open WebUI

Configure the connection as:

- Type: `OpenAPI`
- URL: `http://localhost:8001`
- Authentication: none

Connect Open WebUI only to this bounded tool server, not port 8000's normal API and never port 8002's controlled writer API. If Open WebUI shows old parameter descriptions, does not advertise `preview`, or retains removed operations:

1. stop and restart the local tool server from the current checkout;
2. run doctor and require `Contract status: expected`;
3. disconnect and reconnect the OpenAPI tool;
4. if the schema remains cached, delete and recreate the OpenAPI connection;
5. begin a new model chat if that client cached tool definitions in the conversation.

Open WebUI may render `data.review_url` as a link. If it leaves the URL in tool JSON, copy the full loopback URL into a browser on the same workstation.

## Other clients and future UI

Ollama is a replaceable model backend, not part of the library contract. KoboldCpp may likewise be used as a model backend when a client supplies generic OpenAPI tool calling. KoboldAI Lite direct tool integration currently requires an MCP adapter unless it gains direct generic OpenAPI-tool support; no MCP adapter is included here, and MCP remains deferred.

A future application UI should call the same three-operation LLM tool API when it needs this bounded model-facing workflow, display `data.review_url`, or use a separately reviewed same-origin arrangement to embed the protected preview page. It must not bypass the API to read SQLite or filesystem paths. Current `frame-ancestors 'self'` protection intentionally blocks arbitrary cross-origin framing.

Authentication, LAN/internet exposure, full-resolution media, original-image downloads, provider-specific rendering, provider SDKs, model execution, MCP, and the final application UI remain outside this workflow.
