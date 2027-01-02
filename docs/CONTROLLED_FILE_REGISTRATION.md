# Controlled File Registration

## Checkpoint v2 compatibility

The asset identity schema remains v1. Registration's read-only readiness plan
and writer-held check also accept the maintained exact checkpoint v2 and its
location generation foundation. Only the strict validator can grant write
readiness. The default v1 contract remains supported. Unexpected triggers,
damaged schemas and missing identity coverage continue to block. Existing UUID
lookup in a repeated registration uses the same strict supported contracts.

An active guarded v2 operation protects its recovery namespace. Registration
reports the conflict at preview and checks it again after acquiring the SQLite
writer lock, before allocating any file ID or UUID. A completed or properly
terminal historical operation is not rewritten. Registration still uses one
withheld SQLite transaction for both parent rows and UUIDs. Restart after a
failed transaction by re-observing the live database and generating a fresh
preview. After an ambiguous or already committed outcome, reconcile live paths,
IDs and UUIDs first. Registration does not create a durable checkpoint receipt
or a catalog backup for each batch. Existing verified backups and operation
recovery procedures remain separate.

When SHA-256 is requested, the reviewed bytes also support a bounded known
signature/extension check and exact duplicate grouping within the review scope.
New files with a recognized signature and mismatched extension are held.
New members of a same-scope exact-content group are held as a group, including
when another member is already registered. No duplicate is deleted and no
winner is picked by filename order. These checks do not authorize an image
rename, claim all image formats were decoded, or change existing identities.
The preview preserves the original discovery counts and reports content-review
holds separately from eligible proposed rows.

For future folder intake, record the recognized content format separately from
the filename extension in the review evidence. A file named .png can decode as
JPEG, but the supported registration policy still holds the mismatch. A
future content-aware intake policy would need to preserve the suffix and
record the verified format separately for consumers that route by type.

For exact duplicates, keep all physical copies and preserve any existing UUID.
If there is already a verified catalog copy, keep it linked to its current
file record. An explicit review may select one new representative for a
separate supported scope, leaving the other copies on disk. Registering
multiple physical copies as distinct catalog records would require a
separately reviewed duplicate policy. Their individual UUIDs would remain
distinct even when their content digests match.

Prior audit hashes can narrow a review and serve as comparison evidence.
Archived hashes, timestamps and file identity cannot establish that the bytes
still match. The fresh preview, apply and final writer-held hash checks remain
required where hashing is enabled. Verified SHA-256 persistence for already
registered records remains a separate controlled operation.

Carry unresolved historical digest changes forward as explicit review holds.
Matching decoded pixels or a verified metadata-only change does not make the
current file`s SHA-256 interchangeable with its earlier digest. The standard
folder preview has no exclusion list. A separate hold manifest is review
evidence and does not change the folder preview digest or its candidate set.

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
2. the `registration_preview_digest` returned by a separately reviewed preview with the same bound inputs
3. the exact human safety acknowledgement `REGISTER_NEW_FILES` (not authorization or authentication)
4. nonempty operator-supplied `operation_id`, `requested_by`, and `reason`
5. a configured, enabled, and approved logical root with a proven database mapping
6. a canonical Windows root-relative scope
7. complete, uncapped discovery proven below the applicable threshold
8. complete missing-file assessment
9. no unresolved classification, canonical path conflict, or post-preflight filesystem conflict
10. no more than 1,000 proposed candidates and no more than 10 GiB of aggregate candidate bytes
11. completion within the fixed 15-minute operation-wide deadline
12. `compute_hashes=true` whenever the canonically classified target is the configured production database

Before inspection, the service classifies the selected database against the configured production path by normalized/resolved Windows path identity and, when available, existing filesystem identity; aliases to the same existing file are production targets. Unknown profiles and every profile/target mismatch fail closed before writer construction.

The descriptor format is `registration-preview.v1`. Canonical UTF-8 JSON with sorted object keys and compact separators is hashed with SHA-256. The digest is review evidence, not a password, authentication token, durable replay guard, or idempotency key. It binds the canonical database-target classification, resolved database path and supported filesystem identity, SQLite header, schema/readiness and registration/allocation-state facts, proven database-root mapping, configured current-root projection and defaults, normalized scope and options, workload bounds, `compute_hashes`, the complete ordered candidate set, canonical relative and absolute identity keys, accurately named filesystem evidence, per-candidate SHA-256 when hashing is enabled, expected classifications and identity readiness, normalized provenance (`operation_id`, `requested_by`, and `reason`), and `registration-workflow-policy.v1`. Workflow binding includes legacy/configured mode, a canonical order-independent policy fingerprint, and the complete per-candidate resolution plus explicit/automatic allowed-or-blocked state. The full descriptor and authorization evidence remain private; the response exposes only the digest and bounded summaries. Apply performs a fresh complete discovery and rebuilds this descriptor entirely from server evidence. A mismatch blocks before the controlled writer connection is opened.

An apply request with an empty scope is blocked even if the preflight layer would have allowed a whole-root inspection. Apply results distinguish true preview requests from apply no-ops: `dry_run=true` only when `apply=false`, `dry_run=false` when apply was requested, and `applied_noop=true` only when a fully valid apply finds no new rows. A blocked or rolled-back apply is not an applied no-op. The response also reports whether a write transaction was actually executed.

Scopes are literal root-relative paths. `_`, `%`, and the SQL escape character are ordinary filename characters, not wildcard controls. Recursive inspection includes the exact scope and separator-qualified descendants only, so `120901_` cannot expand to `120901A` or `1209011`. The supplied scope itself must use canonical NFC Windows spelling. Choose a canonical containing folder to discover names with decomposed Unicode. Registration does not trim whitespace, collapse dot components or repeated separators, or convert forward slashes in a supplied scope.

Discovered paths retain their validated on-disk Unicode spelling in the file
row and when reopened. New paths whose Unicode spelling differs from NFC
require exact SHA-256 evidence and a verified registration root. The NFC,
separator-insensitive, case-folded key is still used for collision checks
against discovered rows and catalog records. Multiple spellings with the same
comparison identity are conflicts, including when a discovered peer has a
recognized extension mismatch. Unsafe Windows names, traversal, namespace
aliases and reparses remain blocked.

## Source history during guarded registration

Studio preview stays read-only. Only the separate controlled writer saves history. Registration never creates or migrates source tables. Catalogs without the three source tables retain their existing behavior. Requesting a specific source job on such a catalog blocks registration. Partial or altered schemas and unexpected triggers also block the operation. The installer is currently limited to disposable fixtures.

For catalogs with the history schema, enable `compute_hashes` for preview and apply. Limit the inventory to 1,000 entries. The existing confirmation, provenance, workflow, root, digest, recovery, time and workload checks still apply.

| Situation | What to review |
| --- | --- |
| Files already in place | Capturing the complete scoped inventory is automatic when new files will be registered. The job ID is `registration:<operation_id>`. Use a distinct operation ID for each new batch. Existing registered companions keep their IDs. Deferred items retain their source positions without a new file record. |
| Files moved after an earlier capture | Set `source_history_job_id` in the writer API or `--source-history-job-id` in the CLI on both calls. Use the original inventory job ID. A pending destination blocks in-place capture. Each proposed insert must match an unlinked item in the selected job by database root, literal destination path, byte count and SHA-256. |

A deferred or excluded observation in a new `inventory.v2` capture has no reservation. If the file later qualifies, a fresh registration records current bytes and links the new identity in a new inventory. Original observations and links remain intact. Explicit destinations stay reserved until guarded reconciliation.

The inventory format uses the existing SQLite tables and manifest serialization. It requires no migration or backfill. Older `inventory.v1` records and prepared move seals remain readable. A legacy in-place registration can release a same-path hold when its original manifest proves that it recorded observations. Same-path legacy evidence that cannot establish intent keeps the destination blocked. Use the updated software for reconciliation or recovery of `inventory.v2` captures.
| No new files | A fresh preview followed by an approved no-op creates no inventory or links. |

Review `source_history.mode`, `job_id` and `planned_links` in the response. Counts refer to new registrations. The preview digest binds the inventory and the full set of proposed links, including rows beyond the report sample. Changing the source job requires a new review.

After allocation the writer revalidates the source plan under the same SQLite writer lock. It links the assigned file ID and UUID to the exact source item and rechecks newly captured companions. Source records, file rows, UUIDs and location generation commit together. A failed link rolls back the entire batch. An earlier pre-move capture remains available for retry. Check `source_history.committed_links` on success. If rollback is unproven, follow the existing recovery procedure before retrying.

## Data Contract

The service only inserts rows that are classified as `new` by the preflight layer. A complete apply batch is rejected if any retained row remains `path_conflict`, `unreadable`, `requires_hash_for_classification`, `changed_at_existing_path`, or `possible_replacement`. Resolved unchanged, exact-duplicate, unsupported, and missing-row observations remain non-mutating. It preserves canonical logical-root naming, the validated filesystem spelling in root-relative paths, and full private filesystem evidence already available from the inspected scope. It does not invent identity, NSFW, race/ethnicity, age, or watermark metadata.

Fixture-target apply may deliberately exercise the documented no-hash guarantee, but every apply targeting the configured production database requires exact hashes, regardless of the caller label. This is a permanent production-use guard, not an operator-bypassable option. Candidate counts and aggregate bytes are enforced before avoidable content hashing. No-hash previews remain useful for discovery and for explicitly synthetic tests.

Exact SHA-256 persistence is a separate controlled operation (`POST /ingestion/hashes/persist` and `tools/persist_ingestion_hashes.py`). It applies only to already-registered files and is intentionally distinct from registration so file creation and hash backfill can be reviewed independently.

## API Boundary

`POST /ingestion/register` is not mounted by the normal read-only application. It is available through the separately enabled writer application:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
$env:LIBRARY_MANAGER_WRITER_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_THIS_LOCAL_API_CAN_WRITE_PRODUCTION_SQLITE"
python -m library_manager.api.writer_app --host 127.0.0.1 --port 8002
```

The writer application is unauthenticated and must not be exposed to a LAN or the internet. Its acknowledgement is enforced at startup and before every HTTP request, but remains a safety guard rather than authentication. `tools/register_ingestion.py` remains the supported CLI workflow and uses the same registration service and operation safeguards.

The registration response keeps request provenance fields (`operation_id`, `requested_by`, `reason`, `source_type`, `source_reference`) and may report a preliminary read-only schema status before writing. Apply requires the first three provenance fields to be supplied explicitly; a generated preview identifier never substitutes for them. `operation_id` (128 UTF-8 bytes), `requested_by` (256 bytes), and `reason` (2,048 bytes) must first be strings; NFC normalization then rejects controls, format characters, line/paragraph separators, and all other nonprintable characters before printable edge whitespace is trimmed and the empty/UTF-8 limits are checked. Nothing is silently sanitized or truncated. Exact identity readiness, database identity, allocation state, and retained filesystem evidence are revalidated before the writer connection, immediately after open, after `BEGIN IMMEDIATE`, immediately before allocation, and before commit where the writer's own inserts do not intentionally change the compared facts. If the `files` table is missing required columns or the `file_id` generation contract is not supported, the request is blocked explicitly rather than failing inside SQLite.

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

This version-1 integration comes from the merged asset-identity foundation.
It does not authorize production schema installation, backfill,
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

The writer is separate from the normal read-only SQLite adapter. Preview and apply are separate service calls, and each receives its own absolute monotonic 15-minute execution deadline before that call's initial scope inspection. No in-memory deadline spans the human review interval between preview and apply. Within either call the deadline covers directory discovery and per-entry enumeration/stat work, workload estimation, registration-owned SQLite scans and batches, workflow resolution, bounded hash chunks, descriptor generation, and filesystem revalidation. During apply the same unchanged absolute deadline also bounds writer connection and lock waits, transaction-wide schema/readiness/identity/allocation/collision/complete-file queries, inserts, final filesystem/hash revalidation, and the last enforceable check immediately before commit; it has no environment, API, or CLI bypass. Candidate and aggregate-byte limits are decided before avoidable hashing. The writer uses the remaining deadline as SQLite's busy bound and a transaction-wide progress handler to interrupt real SQL work after expiry. The handler is removed during cleanup. Timeout in the transaction rolls back, and a secondary rollback failure cannot replace the timeout as the primary error. Before allocation, the writer independently rechecks canonical absolute and root-relative identities against both the complete proposed batch and current database rows. The no-schema implementation performs one streaming pass over current `main.files`, rather than materializing case/Unicode query-variant explosions or repeatedly scanning with `lower(...)`. A malformed stored absolute identity anywhere, or malformed root-relative identity in the approved root, fails closed because conflict freedom cannot be proven. When called by the supported registration service, it reconstructs every candidate from the proven resolved root and validated literal relative path, checks every lexical ancestor through the file for reparses, and compares device, inode/file index, type, size, modification time, file attributes, and `creation_time_ns` on Windows (`st_ctime_ns` is not called NTFS content-change time). Stat equality is replacement evidence, not proof of byte equality. With `compute_hashes=true`, every candidate SHA-256 is bound and recomputed during apply and again at the final transaction-time filesystem check. With hashing disabled in fixture mode, a same-object, same-size mutation whose modification time is restored can remain undetected. Every future production-target apply requires `compute_hashes=true`, and production registration execution remains unauthorized. A second check immediately before commit rolls back parent and identity inserts when a detectable filesystem change occurs.

SQLite cannot lock the external Windows filesystem. A file can still change after the final filesystem/hash check and before SQLite commit; the implementation narrows and tests that interval but does not eliminate it. Keep the reviewed scope quiescent.

Any unresolved preflight row or post-preflight changed, missing, unsafe, or conflicting candidate invalidates the entire batch. Valid peers are not partially registered. Before identity mutation the writer also proves that the transaction is active, `PRAGMA foreign_keys=ON`, the exact versioned schema is ready, complete legacy coverage remains intact, and the newly inserted parent row exists. FK-independent owned triggers reject ordinary orphan insertion and mapped-parent deletion, replacement, or key update, but the supported writer still refuses every FK-off mutation. File-row creation and asset-ID assignment commit or roll back together. Re-running the same unchanged scope inserts zero duplicates, reports the original IDs, and never replaces identity. This is path/constraint idempotency, not durable operation-ID replay.

If a primary transaction exception and rollback exception both occur, the original exception remains primary, the rollback failure is attached as secondary evidence, and recovery is reported as unproven. No inserted IDs are returned as successful in that path.

A commit that has already returned successfully cannot be undone by a later deadline, enrichment, or report-publication failure. Those post-commit failures retain the complete ordered committed file/UUID pairs and explicitly report that rollback is no longer applicable.

The versioned database identity includes typed counts/minima/maxima for active
files and identities, retirement-ledger presence/count/high-water evidence, and
every case-insensitive `files` row in `main.sqlite_sequence` in deterministic
order with its original name and typed value. These facts are queried through
SQLite, so committed WAL-visible state held by another live connection cannot
hide behind an unchanged main-database file stat. Malformed or ambiguous
sequence evidence fails closed.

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

The service reports a request or batch identifier, preview counts, insert counts, skipped-existing counts, and query/timing diagnostics. `inserted_file_ids`, `inserted_asset_ids`, and complete ordered `inserted_id_pairs` are authoritative for the committed operation even when detailed identity, processing-gap, filesystem-conflict, and registration-conflict rows are bounded. Immediately after a proven writer return, the service constructs this committed recovery response before any processing-gap lookup, sampling, summary, or presentation enrichment. If enrichment fails, the response returns `database_written=true`, `commit_status=committed`, `enrichment_status=failed`, a bounded `post_commit_enrichment_failed` code, complete pairs, and explicit recovery/no-rollback semantics without exposing the raw exception.

This evidence is not a durable database audit ledger. `operation_id` is provenance rather than a replay key, `audit_record_id` remains `null`, and `audit_status` remains `unavailable`. The immutable identity-retirement ledger records only explicit identity lifecycle transitions and is not treated as broad request auditing.

CLI report output is optional delivery evidence and is not bound into database authorization. Before apply, the CLI validates lexical and resolved containment, rejects existing destinations and reparses throughout the existing ancestor chain, and reserves a randomized temporary file in the same validated directory. It writes the complete UTF-8 report to that owned temporary, flushes and `fsync`s it, revalidates the parent and temporary identities, then publishes with an atomic no-overwrite hard link. Partial final reports are never visible and only the owned temporary is eligible for cleanup. Parent identity replacement detected before publication fails closed. Windows does not provide this Python path-based workflow with a fully handle-relative atomic parent guarantee; a rename can leave the owned temporary under the renamed directory, and publication remains separate from SQLite commit.

SQLite commit and report publication are not one atomic transaction. A post-commit report failure never hides the committed result: stdout retains `database_written=true`, the complete `inserted_file_ids` and `inserted_asset_ids`, `report_status=failed`, and a bounded failure classification, and the CLI exits with code `3`. It never claims rollback after commit. When no final destination was published, a new preflight can retry the original path.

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
