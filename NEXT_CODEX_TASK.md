# Next Codex Task

## Status

READY

## Standing instruction for Codex

When the user says **"read the next prompt"**, open this file first.

Then:

1. Read `AGENTS.md`.
2. Read `PROJECT_STATE.md`.
3. Read `docs/CONTEXT_INDEX.md`.
4. Read only the task-specific documents named below.
5. Follow this task exactly, including safety limits, tests, acceptance criteria, and stop point.
6. Do not broaden scope without explicit user approval.
7. When finished, report changed files, commands, tests, benchmark results, unresolved issues, and branch/commit status.

## Queued task

# Optimize exact face-search filter evidence retrieval

## Goal

Remove the N+1/per-candidate database lookup bottleneck in exact face search when same-folder and exact-duplicate filters are enabled, while preserving exact-cosine ranking, filter semantics, response structure, and read-only production safety.

The existing benchmark shows approximately 216-224 ms for 5,000 candidates without extra filters and approximately 16.5-16.7 seconds with same-folder plus exact-duplicate filters. The documentation identifies per-candidate duplicate-family lookups as the dominant cost. Exact search must remain the authoritative correctness baseline. Do not add ANN in this task.

## Required reading

Always read:

- `AGENTS.md`
- `PROJECT_STATE.md`
- `docs/CONTEXT_INDEX.md`

Task-specific reading:

- `docs/FACE_SEARCH_ARCHITECTURE.md`
- `docs/FACE_SEARCH_BENCHMARK.md`
- `docs/FACE_SEARCH_REVIEW_UI.md`
- `docs/API_CONTRACT_DRAFT.md`
- the exact-search implementation, SQLite adapter/query helpers, face-search router/service, related tests, and `tools/benchmark_face_search.py`

Do not load unrelated historical documents.

## Scope

Allowed to change:

- exact face-search service/query code under `src/`;
- narrowly related SQLite read helpers;
- face-search API tests and synthetic fixture setup if needed;
- `tools/benchmark_face_search.py`;
- face-search documentation;
- `PROJECT_STATE.md` and `docs/CONTEXT_INDEX.md` only if implementation status or routing must be updated.

Read-only:

- production SQLite at `G:\Programs\scripts\library_index\library_index.sqlite`;
- all source image roots;
- the FiftyOne venv and installed package;
- model files and embedding blobs except read-only access through existing contracts.

Forbidden:

- production database writes or migrations;
- source-image modification, movement, rename, deletion, quarantine, or repair;
- EXIF writeback;
- ANN/FAISS/HNSW creation;
- changing similarity math, normalization, ranking, thresholds, public response fields, or default filter behavior without explicit evidence and tests;
- unrelated refactoring;
- direct edits to installed FiftyOne code.

## Implementation requirements

1. Trace the current filtered exact-search path and identify every per-candidate SQL call.
2. Replace N+1 folder/duplicate evidence retrieval with bounded set-based retrieval or batched prefetching for the candidate window.
3. Prefer one or a small fixed number of SQL queries per search, independent of candidate count.
4. Preserve current behavior for:
   - anchor exclusion;
   - same-file exclusion;
   - same-folder exclusion;
   - exact-duplicate exclusion;
   - confirmed-identity exclusion or inclusion rules;
   - unassigned-only filtering;
   - root filtering;
   - deterministic cosine ordering and tie handling;
   - candidate limits and response evidence.
5. Keep production SQLite opened with URI `mode=ro` and `PRAGMA query_only=ON`.
6. Keep memory bounded. Do not load the entire production catalog when the search is limited to a candidate window.
7. Avoid keying caches or evidence by absolute path. Use existing stable file/face IDs and logical/root-relative evidence.
8. Add instrumentation to the benchmark output that separates candidate embedding scan/cosine time from filter-evidence retrieval when practical.
9. Do not conceal a slow query behind an unsafe persistent cache. Any transient in-process cache must be bounded, optional, and correctness-neutral.
10. Update the benchmark documentation with before/after results and a concise explanation of the optimization.

## Tests and validation

Add or update tests that prove:

- filtered and unfiltered result IDs, order, scores, and evidence are unchanged for the synthetic fixture;
- same-folder filtering works when filenames differ;
- exact-duplicate filtering works across different folders and roots;
- a candidate with neither relationship is retained;
- combined filters behave correctly;
- empty and small candidate sets work;
- production connections remain query-only;
- query count for filtered search is bounded and does not grow linearly with candidate count, using instrumentation or a testable query counter where feasible.

Run:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python -m unittest discover -s tests
python tools\benchmark_face_search.py
```

Use the same two anchors and 5,000-candidate bounded benchmark cases where possible so results remain comparable.

## Acceptance criteria

- Full test suite passes.
- Exact search output is behaviorally identical for equivalent inputs.
- The filtered 5,000-candidate benchmark is at least 5x faster than the documented 16.5-16.7 second baseline, or completes in 3 seconds or less on the same machine and benchmark conditions.
- The unfiltered case does not regress by more than 2x without a documented, justified reason.
- The filtered path no longer performs one duplicate-family lookup per candidate.
- No production data, reports, thumbnails, embeddings, databases, or secrets are committed.
- Documentation records measured before/after timings, candidate count, anchors, environment caveats, and remaining bottlenecks.

If the performance target is not reached, do not fake success. Preserve correctness, document the measured improvement and remaining bottleneck, and stop with a specific recommended follow-up.

## Git workflow and stop point

1. Confirm the local checkout is synchronized with `origin/main` and inspect `git status` before editing.
2. If unrelated local changes exist, do not stage them. Report them and continue only with clearly separable task files.
3. Create or use branch:

   `codex/optimize-face-search-filters`

4. Implement and validate the task.
5. Stage only task-related files.
6. Commit with a concise message such as:

   `Optimize exact face search filters`

7. Push the branch to `origin`.
8. Do not merge into `main` and do not modify production data.
9. Stop after the branch is pushed and provide the completion report.

## Completion report

Report:

1. root cause found;
2. files changed;
3. query strategy before and after;
4. commands executed;
5. all test results;
6. before/after benchmark table;
7. whether acceptance criteria were met;
8. assumptions and unresolved issues;
9. production risks;
10. branch name, commit SHA, and push status.

## Notes for maintainers

After this task is completed and reviewed, archive this prompt under `codex_tasks/archive/` before replacing it with the next queued task.
