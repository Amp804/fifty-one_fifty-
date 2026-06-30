# Completed Codex Task 001: Optimize Exact Face-Search Filters

## Status

COMPLETED AND MERGED

## Original goal

Remove the N+1/per-candidate duplicate-family lookup bottleneck in exact face search while preserving exact cosine ranking, filter behavior, response evidence, and read-only production safety.

## Required constraints

- Keep production SQLite in `mode=ro` with `PRAGMA query_only=ON`.
- Do not modify source images, EXIF, models, the FiftyOne installation, or production data.
- Do not add ANN/FAISS/HNSW.
- Preserve same-file, same-folder, exact-duplicate, confirmed-identity, unassigned-only, root-filter, ordering, score, and evidence behavior.
- Add bounded query-count tests and comparable 5,000-candidate benchmarks.

## Result

- Branch: `codex/optimize-face-search-filters`
- Task commit: `b0528ae815933b37f7ebcb47246422645bc6fb8c`
- Pull request: `#1`
- Squash merge commit: `51f25c446ab6bd7984dcbaef6fe1a3fe18cba47a`
- Tests reported: 38 passed
- Filtered 5,000-candidate benchmark improved from about 16.5-16.7 seconds to about 388-417 milliseconds.
- Exact cosine search remains authoritative; no ANN index was added.

## Review outcome

The implementation batches duplicate-family and identity evidence queries, hydrates final evidence only for top-K results, and removes the per-candidate lookup path. PR #1 was reviewed and squash-merged into `main` on 2026-06-30.
