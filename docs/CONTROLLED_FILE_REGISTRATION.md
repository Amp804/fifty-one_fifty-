# Controlled File Registration

This document describes the first controlled write path for newly arrived files.

## Purpose

The registration service takes the output of a successful ingestion preflight and inserts only genuinely new file rows for an approved logical root and root-relative scope. It is intentionally narrower than the preflight step:

- preflight discovers and classifies filesystem evidence;
- registration applies only new file rows;
- existing rows are not updated in this PR;
- source files are never copied, moved, renamed, or rewritten;
- embeddings, scores, tags, captions, EXIF/XMP, and other model stages remain out of scope.

Dry run is the default. Applying changes requires:

1. `apply=true` or `--apply`
2. the exact confirmation value `REGISTER_NEW_OK`
3. a configured and approved logical root
4. a root-relative scope
5. a complete preflight that was not capped or threshold-blocked

## Data Contract

The service only inserts rows that are classified as `new` by the preflight layer. It preserves canonical logical-root naming, normalized root-relative paths, and source filesystem evidence already available from the inspected scope. It does not invent identity, NSFW, race/ethnicity, age, or watermark metadata.

If hashes are requested later, they remain optional and bounded. Registration does not require exact hashes to be available.

## Safety And Idempotency

The writer is separate from the normal read-only SQLite adapter. It uses a single bounded transaction, rechecks proposed paths inside the transaction, and skips rows that already appeared since preview. Re-running the same unchanged request should insert zero duplicates.

The service reports a request or batch identifier, preview counts, insert counts, skipped-existing counts, and query/timing diagnostics. If no durable audit table is available, the response clearly reports that limitation instead of inventing a broad lifecycle schema.

## Processing Gaps

Registration makes new files visible to later gap analysis, but it does not decide the final processing pipeline. Later work should derive pending model stages from the absence of existing artifacts and their status/version fields, preserving completed work and avoiding unnecessary recomputation.

## Smoke Testing

Production smoke tests should remain dry-run only until a reviewed apply workflow is explicitly exercised under controlled conditions. A known small scope such as `ig/120901_` should produce zero inserts in dry-run mode when the files are already registered.
