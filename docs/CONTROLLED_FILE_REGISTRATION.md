# Controlled File Registration

Registration resolves the requested durable logical `root_id` through the shared read-only resolver before preview or apply. Filesystem evidence comes from the configured current location; inserted and rechecked `files.root_name` values use the separately proven `database_root_name`. A display name or drive letter is never treated as identity. Unknown, ambiguous, disabled, or unproven mappings block before the controlled writer is reached.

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

An apply request with an empty scope is blocked even if the preflight layer would have allowed a whole-root inspection. Apply results distinguish true preview requests from apply no-ops: `dry_run=true` only when `apply=false`, `dry_run=false` when apply was requested, and `applied_noop=true` when the apply path committed nothing. The response also reports whether a write transaction was actually executed.

Scopes are literal root-relative paths. `_`, `%`, and the SQL escape character are ordinary filename characters, not wildcard controls. Recursive inspection includes the exact scope and separator-qualified descendants only, so `120901_` cannot expand to `120901A` or `1209011`. Registration preview uses the shared preflight boundary, while transaction-time checks continue to use exact normalized path evidence.

## Data Contract

The service only inserts rows that are classified as `new` by the preflight layer. It preserves canonical logical-root naming, normalized root-relative paths, and source filesystem evidence already available from the inspected scope. It does not invent identity, NSFW, race/ethnicity, age, or watermark metadata.

If hashes are requested later, they remain optional and bounded. Registration does not require exact hashes to be available.

Exact SHA-256 persistence is a separate controlled operation (`POST /ingestion/hashes/persist` and `tools/persist_ingestion_hashes.py`). It applies only to already-registered files and is intentionally distinct from registration so file creation and hash backfill can be reviewed independently.

## API Boundary

`POST /ingestion/register` is not mounted by the normal read-only application. It is available through the separately enabled writer application:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The writer application is unauthenticated and must not be exposed to a LAN or the internet. Its acknowledgement is enforced at startup and before every HTTP request, but remains a safety guard rather than authentication. `tools/register_ingestion.py` remains the supported CLI workflow and uses the same registration service and operation safeguards.

The registration response keeps request provenance fields (`operation_id`, `requested_by`, `reason`, `source_type`, `source_reference`) and may report a preliminary read-only schema status before writing. Exact identity readiness is revalidated inside the active write transaction before any identity mutation. If the `files` table is missing required columns or the `file_id` generation contract is not supported, the request is blocked explicitly rather than failing inside SQLite.

Registration now also requires the explicit additive `asset_identity.v1` schema
and complete legacy identity coverage. Version 1 is the complete exact contract
for the active mapping, immutable validated assignment provenance, the
append-only retirement ledger, UUID reservation, parent-integrity guards, and
owned lifecycle triggers—not merely the presence of an `asset_identities`
table. The writer inserts one canonical UUIDv4 mapping in the same transaction
as each new `files` row and returns both `file_id` and `asset_id`. A repeated
unchanged registration returns the original pair. Missing, partial, damaged, or
incompatible schema and incomplete legacy mappings produce a clear
migration-required block; registration never installs or backfills the schema
automatically.

This version-1 integration remains part of the uncommitted asset-identity
foundation. It does not authorize production schema installation, backfill,
custom-collation registration, or parent-index modification. Those remediation
steps remain separately authorized correction-pass-2 work.

The parent contract requires `files.file_id` to be the sole declared
`INTEGER PRIMARY KEY` and a true rowid alias; `WITHOUT ROWID` and indexed
primary-key variants are incompatible. Transaction-time path identity uses
explicit BINARY comparisons. A custom `files.path` default or default collation
does not by itself make the parent incompatible. The UNIQUE conflict contract
remains exact: every non-primary-key UNIQUE key is a non-partial, ascending,
single-column BINARY `files.path` key. Separately, every effective key-term
collation across all maintained `main.files` indexes must be built-in BINARY,
NOCASE, or RTRIM, and index expression or partial-predicate maintenance must
not require a custom collation. Built-in-collated non-unique composite,
expression, partial, and descending indexes are not rejected by this separate
collation check when both their effective key collations and compiled
maintenance dependencies remain built-in-only. A maintained index whose fresh
maintenance program cannot compile is separately incompatible and reports
`files_index_write_program_ready=false` with bounded error samples and an exact
error count. Parent discovery is typed and deterministic, so a case-variant
name, view, or wrong object type cannot be mistaken for a usable table.

Every persistent trigger targeting `main.files` must also be one of the exact
owned canonical triggers. Any non-owned trigger is incompatible because its
side effects can escape the parent/identity transaction contract. A data-free
schema clone prepares, but never executes, the controlled writer's actual
INSERT column list, an all-writable-column UPDATE, and DELETE under
`PRAGMA query_only=ON`. This detects unavailable functions or collations in
trigger `WHEN` clauses/bodies, CHECK constraints, virtual or stored generated
columns, and equivalent stored write expressions. It also rejects a
writer-owned column that has become generated before numeric-ID planning or
UUID allocation. Malformed definitions are distinguished from unavailable
dependencies and other compile failures. Public results expose exact totals and
bounded deterministic samples through `files_write_dependencies_ready`,
`unexpected_files_triggers`, and `files_write_dependency_errors`; the
registration result carries the same bounded `asset_identity_plan` used by its
preliminary guard.

The preliminary registration schema guard and the in-transaction writer gate
consume the same asset-identity inspector result. An unsupported maintained
index therefore blocks before allocation or INSERT; registration does not
install a collation or function on its connection, execute REINDEX, drop or
rebuild an index, or backfill automatically. Dummy callbacks used to enumerate
dependencies exist only temporarily on isolated data-free compile probes.
Persistent diagnostics ignore TEMP and attached decoys. An active caller-local
TEMP trigger that actually compiles for `main.files` is rejected by installer
and mutation entry points before work begins. The mutation gate also compiles
the exact identity INSERT and retirement INSERT programs on the caller
connection, without executing them, and rejects TEMP triggers activated
directly or by retirement's nested active-identity DELETE. Controlled
registration therefore rejects before numeric-ID planning or UUID allocation.
The registration service reports a structured
`caller_local_temp_trigger_conflict=true` block if its writer connection ever
encounters this condition. Inert identity UPDATE-only triggers and TEMP or
attached lookalike-table triggers remain harmless because they do not appear in
the supported compiled programs.

When workflow stages are configured, every proposed new row is resolved
independently so a higher-precedence excluded subtree cannot hide inside a
broader managed scope. Explicit apply is allowed only for a matched,
non-excluded stage whose registration policy is `explicit_promotion` or
`discovery`. Legacy configuration with no stages retains the existing explicit
registration path but does not authorize any future automatic discovery.

## Safety And Idempotency

The writer is separate from the normal read-only SQLite adapter. It uses a single bounded transaction, rechecks proposed paths inside the transaction, and skips rows that already appeared since preview. Before identity mutation it proves that the transaction is active, `PRAGMA foreign_keys=ON`, the exact versioned schema is ready, complete legacy coverage remains intact, and the newly inserted parent row exists. FK-independent owned triggers also reject ordinary orphan insertion and mapped-parent deletion, replacement, or key update, but the supported writer still refuses every FK-off mutation. File-row creation and asset-ID assignment commit or roll back together. Re-running the same unchanged request inserts zero duplicates, reports the original IDs, and never replaces identity.

Inside its existing `BEGIN IMMEDIATE`, the writer explicitly allocates the next
numeric `file_id` above the maximum current main file row, durable main
retired-file reservation, and main `sqlite_sequence` high-water entry whose
table identifier matches `files` case-insensitively. Missing sequence metadata
is safe and normal; TEMP and attached sequence catalogs are ignored, malformed
main high-water evidence fails closed, and the allocator never updates the
sequence itself. Concurrent supported writers therefore serialize in DELETE
and WAL modes, and neither a retired ID nor an AUTOINCREMENT ID preserved only
by the main high-water mark is reused.
Owned INSERT and UPDATE guards reject explicit, implicit, REPLACE, and
key-update attempts to reuse a retired ID even when foreign-key enforcement is
off. Exhausting SQLite's positive signed-integer domain fails the complete
registration transaction.

The service reports a request or batch identifier, preview counts, insert counts, skipped-existing counts, and query/timing diagnostics. The immutable identity-retirement ledger records only explicit identity lifecycle transitions; it is not a general registration request/batch audit table. If no durable batch audit table is available, the response clearly reports that separate limitation instead of treating retirement history as broad request auditing.

Retirement remains separate from registration. Its destructive trigger requires
an ephemeral connection-local capability installed only around the controlled
helper's ledger INSERT. Cleanup invalidates the one-use private state before
restoring an always-deny connection-local function. Ordinary raw SQL cannot
activate retirement merely by copying valid ledger values. Privileged Python
that deliberately registers the private function, or a caller that replaces
owned schema, is outside the supported application-integrity boundary.

## Processing Gaps

Registration makes new files visible to later gap analysis, but it does not decide the final processing pipeline. Later work should derive pending model stages from the absence of existing artifacts and their status/version fields, preserving completed work and avoiding unnecessary recomputation.

New rows appear in the existing processing-gap view/query because the gap logic is derived from current file flags plus validated artifact presence. For this PR, the registration response returns a bounded `processing_gap_rows` sample so callers can see how the newly inserted rows surface in the current view. The service does not blanket-mark every model stage as pending, and it does not infer pose or person completion from unsuccessful pose artifacts.

## Smoke Testing

Production smoke tests should remain dry-run only until a reviewed apply workflow is explicitly exercised under controlled conditions. A known small scope such as `ig/120901_` should produce zero inserts in dry-run mode when the files are already registered.
