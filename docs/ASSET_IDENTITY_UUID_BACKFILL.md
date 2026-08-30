# Guarded Asset-Identity UUID Backfill

## Boundary

`library_manager.asset_identity_backfill` is the one-time executor for legacy
registered `files.file_id` rows that lack their immutable, canonical UUIDv4
mapping in `asset_identities`.  It does not install either prerequisite schema,
touch media/EXIF, create new-file ingestion behavior, register files, or access
the production database by itself.

`asset_id` remains the compatibility name for this per-file-record UUID.  It is
not a logical asset, source photo, person, path, hash, or dataset identity.

## Preview and authorization

Preview is the default CLI operation and has no mutation side effects: it opens
the database read-only, allocates no UUIDs, creates no backup, and writes no
operation, checkpoint, registration, media, or identity row.  It returns the
canonical descriptor and its SHA-256 digest.

Apply requires that exact digest, `BACKFILL_ASSET_IDENTITY_UUIDS`, normalized
`requested_by` and `reason`, and exactly the descriptor-bound options.  Apply
re-inspects the database and rejects a changed descriptor before backup or UUID
generation.  `--yes` and a generic write flag are deliberately not an
authorization mechanism.

The descriptor's `state.sqlite.journal_mode` is an observational, lowercase
`PRAGMA journal_mode` fact captured from the source.  It remains part of the
existing `asset-identity-uuid-backfill-descriptor.v1` digest and is therefore
revalidated before backup and during resume.  The descriptor version remains
v1 because this is a compatible strengthening of the pre-first-production
authorization state, not a change to operation semantics or prepared payloads.

For an authorized `wal` source only, the completed temporary backup is opened
with the shared engine's existing immutable verification mode after the
`sqlite3_backup` copy and destination connection retirement.  The source,
backup copy connections, `data_version` watcher, and backfill writer remain
ordinary connections; DELETE and every other non-WAL mode retain normal
verification.  The source journal mode is excluded only from the copied
destination's logical-state equality because SQLite materializes committed WAL
frames into the destination and may report a different destination mode.

## PR 0, PR 0A, and PR 1 composition

Before the first mutation, PR 2 uses PR 0's `VerifiedSQLiteBackup` engine.  It
captures a read-only application-state snapshot and keeps an independent
SQLite connection open to observe `PRAGMA data_version`.  The final freshness
predicate runs inside PR 1's writer-held initialization precondition, so a
commit after backup publication but before the writer boundary is detected
without a race.  Published-backup and cleanup state are preserved verbatim
from PR 0 errors rather than flattened to “no backup.”

Each batch is serialized as the versioned UTF-8, ascending-`file_id` payload
`asset-identity-uuid-prepared-payload.v1`: one unique canonical UUIDv4 per
file ID, with no UUID repeated within the pair set.  The `prepared(N)` payload
is written to PR 1; after that commit it is retrieved from SQLite and parsed
strictly.  No filesystem artifact participates in recovery or can replace
accepted UUIDs.

For `mapping_applied(N)`, PR 1 owns the transaction.  Its restricted effect
connection invokes PR 0A's `insert_asset_identity` once for every exact pair.
PR 0A's one-use trigger capability therefore remains active and is never
bypassed.  The inserts, mapping effect digest, checkpoint/head advance, and
postconditions commit together.  A subsequent `committed(N)` is only appended
after exact durable mapping verification.

If commit or post-commit inspection is indeterminate, the executor reports an
indeterminate recovery state and re-inspects authoritative SQLite state before
resuming; it neither regenerates UUIDs nor guesses whether the effect committed.

The initial connection setup installs PR 1's deny-only authorization UDFs so
the persistent trigger program can compile on a fresh connection.  It supplies
no authorization; each PR 1/PR 0A helper still grants exactly one bound action.

## Recovery, drift, and completion

Resume reconstructs the original descriptor from current state minus exact
durable prepared pairs and compares it to the operation's stored descriptor
digest.  This detects unexpected candidate, mapping, retirement, schema, and
logical-database-identity drift without trusting caller-supplied descriptor
JSON.  At `prepared`, UUID generation is not called.  At `mapping_applied`,
the mapping is verified and not reinserted.  A terminal `complete` additionally
requires zero remaining candidates, full chain validity, ready schemas, and no
active/retired UUID collision.  The authoritative final coverage predicate
executes inside PR 1's writer-held terminal predicate; only a durable
`complete` lifecycle with that current proof may report
`registration_ready=true`.  Active initialized, prepared, mapping-applied,
and committed operations remain resumable, while abandoned operations remain
explicitly blocked.

Terminal mapping proof compares the canonical prepared `(file_id, asset_id)`
sequence with authoritative `asset_identities` rows in ascending `file_id`
order.  It validates globally increasing prepared file IDs and distinct
prepared UUIDs, then uses a two-parameter bounded range query and merge-style
comparison.  Thus terminal recovery verifies every accepted mapping without
one point query per pair or an SQLite `IN` list sized to the full operation.
This verifier implementation detail does not change the descriptor, accepted
prepared payloads, or recovery authority.

One absolute monotonic deadline is created per apply or resume invocation and
is passed through backup, guarded checkpoint transitions, inspection, payload
recovery, mapping verification, and terminal coverage.  Local stages check the
same remaining budget without claiming to preempt an operation already running
inside SQLite or the operating system.

No ledger, anchor, claim file, operation directory, or prepared-pair file is
authoritative.  The rejected filesystem-resume model is not reintroduced.

## CLI

```powershell
$env:PYTHONPATH = 'src'
py -3.11 tools/backfill_asset_identity.py --db-path <disposable.sqlite> --backup-directory <separate-backup-directory> --requested-by <operator> --reason <reason>
```

Use `--apply --preview-digest <digest> --acknowledgement
BACKFILL_ASSET_IDENTITY_UUIDS` only under a separately authorized operational
runbook.  This PR does not authorize production schema installation, backup, or
backfill.
