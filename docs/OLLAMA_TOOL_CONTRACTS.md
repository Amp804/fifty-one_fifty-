# Ollama Tool Contracts

Phase 1 added narrow read-only tool contracts in `src/library_manager/agents/tool_contracts.py` plus a minimal `OllamaClient`. Phase 2 preserves those contracts inside the provider-neutral `local_ollama` adapter.

Allowed initial tools:

- `list_database_objects`
- `describe_table`
- `describe_view`
- `find_columns`
- `get_model_inventory`
- `get_processing_gaps`
- `get_decode_failure_summary`
- `resolve_file`
- `list_faces_for_file`
- `find_similar_faces`
- `get_identity_evidence`

The Ollama model is an orchestrator/explainer. It does not receive arbitrary SQL, shell, Python execution, filesystem write access, or database write access.

## Required Guardrails For Full Orchestration

- Validate all tool parameters against the documented schemas.
- Enforce row limits on every table-backed tool.
- Log each tool call with timestamp, tool name, parameters, result size, and error status.
- Route every DB read through `ReadOnlySQLite`.
- Do not add write tools until dry-run/confirmation/audit/undo contracts are approved.

Phase 1 stops at contracts and a minimal local client; it does not create an autonomous agent loop.

Phase 2 provider routing remains preview-only unless a provider is explicitly configured. Cloud providers never receive unrestricted SQLite, filesystem, shell, Python, or write access.
