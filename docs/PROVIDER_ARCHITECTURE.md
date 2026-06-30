# Provider Architecture

Phase 2 introduces provider-neutral adapter contracts under `src/library_manager/providers`.

## Rules

- The local FastAPI service is the control and policy boundary.
- Providers are disabled unless configured.
- API keys come from environment variables only.
- Cloud access is outbound only.
- Cloud payloads must be explicitly selected, bounded, and path-redacted where possible.
- No provider receives unrestricted SQLite, filesystem, shell, Python, or write access.
- Provider results are provisional.
- Providers cannot write directly to SQLite or the filesystem.

## Implemented Providers

- `local_ollama`: local Ollama adapter preserving existing read-only tool contracts.
- `local_openai_compatible`: local OpenAI-compatible adapter shape.
- `cloud_openai_compatible`: cloud OpenAI-compatible adapter shape, disabled without base URL and API key env var.

## Endpoints

- `GET /providers`
- `GET /providers/{provider_id}`
- `GET /providers/{provider_id}/capabilities`
- `GET /routing/policies`
- `POST /routing/preview`
- `POST /provider-jobs/preview`

`POST /provider-jobs/preview` does not create a job. It shows the bounded/redacted payload and returns `preview_only`.
