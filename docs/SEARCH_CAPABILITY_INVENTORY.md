# Search Capability Inventory

## Purpose

The Search Capability Inventory is a read-only registry of search modes that the app can support from the current SQLite schema and data. It does not implement new search algorithms, generate embeddings, run classifiers, or write decisions. It answers a narrower question:

```text
Given the live SQLite schema, what searches are available now, partially available, or blocked by missing tables, columns, scores, embeddings, flags, or audit tables?
```

The inventory uses the project docs as the design map, then verifies each capability against live SQLite metadata through the read-only adapter. The adapter opens SQLite with URI `mode=ro` and sets `PRAGMA query_only=ON`.

## API

```text
GET /search/capabilities?profile=fixture
GET /search/capabilities/{search_id}?profile=fixture
```

`profile` follows the existing API pattern:

- `fixture`: synthetic SQLite fixture used by tests;
- `production`: configured production SQLite path, opened read-only.

Responses use the standard API envelope. Each capability includes:

- `id`;
- `name`;
- `category`;
- `description`;
- `status`: `available`, `partially_available`, `blocked`, or future `planned` entries;
- `required_tables`;
- `required_columns`;
- `required_indexes`;
- `optional_fields`;
- `available_fields`;
- `missing_requirements`;
- `row_counts`;
- `read_only`;
- `writes_to`;
- `safety_notes`;
- `example_api_usage` or `example_query` when useful;
- `recommended_next_data_run` when blocked or partial.

## CLI

The CLI defaults to the fixture for safety:

```powershell
python tools\inspect_search_capabilities.py --profile fixture --summary
```

Production inspection is also read-only:

```powershell
python tools\inspect_search_capabilities.py --profile production --summary
```

An explicit database can be inspected with:

```powershell
python tools\inspect_search_capabilities.py --db-path path\to\library.sqlite
```

## Track A Execution

The inventory is still the source for capability status. A separate read-only execution layer now exists for the focused Track A modes:

```text
GET /search/execute/{search_id}
GET /search/review/{search_id}.html
python tools\run_search_capability.py SEARCH_ID --profile fixture --summary
```

Execution remains conservative. It uses existing embeddings, scores, flags, and annotations only; requires explicit `candidate_limit` for exact similarity scans; and returns blocked responses when a profile lacks a suitable source. For example, pose labels alone do not create pose similarity scores, and face-region embeddings are not used as outfit evidence.

## How To Read Status

`available` means required tables and columns exist. It does not mean a polished UI or optimized endpoint exists for that search. Some available modes are currently data capabilities rather than finished workflows.

`partially_available` means a weaker fallback exists, but important optional fields or richer derived outputs are missing. For example, a pose run table may prove some pose processing exists while body-region crop tables are still absent.

`blocked` means a required object, column, score, embedding, flag, or audit table is missing. The registry includes a recommended next data run when the next step is known.

`planned` is reserved for future registry entries that do not yet have a concrete schema expectation. Current future-looking modes such as blur, watermark, nudity, body crop, pose, and region similarity are reported as `blocked` when their required persisted fields are missing.

## Important Boundaries

This inventory is not SQL FTS/tag-search implementation. It does not add ANN/vector caches. It does not run blur, watermark, nudity, body, pose, OCR, beauty/filter, or compression scoring jobs.

Searches such as blur filters, nudity filters, watermark filters, body crop search, pose similarity, and global/region similarity are only marked available when the corresponding persisted SQLite tables and columns already exist. Otherwise they are blocked and point to a future explicit data run.

Compatible face search remains a visual similarity ranking only. It makes no biometric or identity claim and reuses existing face embeddings with exact cosine search.

## Why This Helps

The inventory gives a planning map for the next safe work item:

- if a capability is available, build a read-only endpoint or UI using existing data;
- if it is partially available, decide whether the fallback is useful enough;
- if it is blocked, run a reviewed, explicit data-generation task first;
- if a capability would require writes, keep it out of this registry until a dry-run and approval contract exists.
