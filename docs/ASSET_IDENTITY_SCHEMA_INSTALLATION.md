# Asset Identity Schema Installation

## Purpose and boundary

`tools/install_asset_identity_schema.py` is a guarded, CLI-only operation that
installs the canonical `asset_identity.v1` schema into the configured
production database target. It installs schema only: it does not generate UUIDs,
backfill rows, register files, alter media, or expose an HTTP endpoint.

The persisted compatibility field `asset_id` remains a one-to-one
`file_record_uuid` for `files.file_id`. It is not a logical asset, image-content,
duplicate-family, person, or dataset identity.

## Operator workflow

Start with a dry run; `--apply` is never implied:

```powershell
py -3.11 tools/install_asset_identity_schema.py `
  --db-path <configured-production-database.sqlite> `
  --backup-dir <separate-approved-backup-directory> `
  --operation-id <operation-id> `
  --requested-by <operator> `
  --reason <reason>
```

Review the path-redacted result and retain its `preview_digest`. Applying needs
both that exact fresh digest and the independent human acknowledgement:

```powershell
py -3.11 tools/install_asset_identity_schema.py `
  --db-path <configured-production-database.sqlite> `
  --backup-dir <separate-approved-backup-directory> `
  --apply `
  --preview-digest <64-lowercase-hex-digest> `
  --acknowledgement INSTALL_ASSET_IDENTITY_SCHEMA `
  --operation-id <operation-id> `
  --requested-by <operator> `
  --reason <reason>
```

All three provenance values are required for apply and are normalized under the
controlled-registration printable-Unicode policy. The configured-production
target classifier must agree with the requested `production` profile; fixture,
alternate, path-alias, or replacement targets fail closed.

## Preview, backup, and transaction behavior

The private preview descriptor binds the canonical schema definition,
configured-target classification, database identity and WAL-visible logical
state, existing schema/count state, backup-parent classification, provenance,
and timeout. The public result contains only a bounded target summary and
digest, never database, configuration, backup, or repository paths.

Before DDL, the installer creates a pre-install backup through this lifecycle:

`not_started` -> `temporary_created` -> `copied` -> `logically_verified` ->
`hashed` -> `published_verified`.

The installer composes the operation-neutral
`library_manager.db.verified_sqlite_backup` engine for these mechanics. The
installer retains ownership of asset-identity descriptors, schema/count
comparisons, authorization, and public result interpretation. Importing or
constructing the generic engine creates no backup and installs no schema.

The source is opened only with SQLite URI `mode=ro`; SQLite's backup API copies
one committed snapshot, including WAL-visible rows, without checkpointing or
changing the source journal mode. The destination is an exclusively reserved,
same-directory temporary regular file. Publication uses atomic no-overwrite
hard-link publication after integrity, logical-state, streaming SHA-256, and
fsync checks. Failure cleanup considers exactly four possible paths derived
without scanning or globbing: the reserved temporary database and its exact
`-wal`, `-shm`, and `-journal` companions. Pathname reservation proves
ownership of the exclusively created temporary database only; it never proves
ownership of a later sidecar. Stable filesystem identity binds device/file
identity, file type, Windows attributes, and link count; it is not called
complete identity. Complete stat evidence additionally binds canonical path,
safe-parent identity, full mode, size, highest-resolution atime/mtime/ctime,
and creation/birth time where available. The installer seals a sidecar's complete
evidence after its final controlled SQLite operation while the connection is
still open. Repeated observations require stable identity. Close-time absence
is accepted, but a retained sidecar must exactly match the seal after close and
again immediately before unlink. Any same-inode content or metadata change is
therefore preserved as `failed_cleanup_unproven`.

The primary temporary database is mutable during copy and verification. Only
after every controlled SQLite connection and callback retires does streaming
SHA-256 plus fsync bind a complete publication seal. The installer revalidates,
rehashes, and reseals immediately before the atomic no-overwrite hard link, then
revalidates complete post-link evidence before unlinking the temporary name.
Same-inode replacement blocks both publication and unlink. After hard-link
publication, post-publication verification binds the published pathname to the
expected filesystem object before and after SQLite reopening and digest reads;
identical bytes at a different object are not accepted.

One authoritative retirement outcome covers every backup connection, every
cursor it creates (including database-identity capture cursors), and every
progress/trace callback. Every cursor close is attempted independently before
final sidecar observation, callback retirement, and connection close. Proven
retirement gates hashing, fsync/final sealing, publication, every cleanup or
temporary-name unlink, production-writer construction, `BEGIN IMMEDIATE`, and
schema DDL. Observation, cursor close, progress/trace removal, or
connection-close failure permanently makes retirement unproven for that
attempt. All temporary artifacts are preserved, no successful backup state is
reported, and the original verification/retirement failure remains primary. An
unobserved exact-path file, changed identity, or ambiguous artifact is also
preserved. A verified published backup and all of its sidecars are retained if
later schema DDL rolls back; restoration is a separate authorization.

Cleanup uses an identity-bound Windows delete handle after the complete
candidate evidence check. A pathname replacement therefore cannot turn the
cleanup operation into deletion of a different object. If that handle-bound
operation is unavailable, the candidate is retained and cleanup is reported as
`failed_cleanup_unproven`; the installer never falls back to pathname-only
unlinking. A verified published backup and cleanup completeness are separate
facts: a successful result can retain a temporary hard-link name while
reporting `cleanup_complete: false` and explicit temporary-cleanup evidence.
The public installer result mirrors that fact as `backup_cleanup_complete`
and `backup_cleanup_state` whenever a backup result is present.
When publication has completed but published-name verification raises, the
adapter reports `backup_postpublication_verification_failed` with the
published name and retained-backup recovery state; it does not relabel that
failure as publication failure.

The service owns `BEGIN IMMEDIATE`, deadline enforcement, validation, commit,
and rollback. Destination classification and reservation consume the same
absolute deadline used by backup execution, and later stages do not begin
after that budget expires. The deadline cannot forcibly preempt a classifier
callback or operating-system call already in progress; expiration is detected
immediately after it returns. The target is reclassified before backup, writer
connection, DDL, and commit. If the source changes during backup, no writer is
opened.

If a driver raises during commit, the installer never assumes that rollback or
no write occurred.  It closes the writer and independently inspects the
durable state through a guarded read-only connection.  The resulting bounded
recovery classifications are `commit_confirmed_after_error` (the exact schema
is present), `commit_not_applied` (the original state is present), or
`commit_outcome_indeterminate` (neither can be proven).  Confirmed and
indeterminate outcomes retain the verified backup and use the CLI's distinct
nonzero recovery-required exit code.  Public results expose only
`provenance_bound: true`; complete normalized provenance remains private
authorization evidence bound into the preview digest.

The default preview and apply timeout remains 120 seconds. The blocked
2026-08-23 production attempt established that backup copying plus logical
verification exceeded that bound before schema DDL began. Any future operation
using a longer timeout requires a fresh preview that explicitly binds the
reviewed value and a separately authorized apply using that exact digest and
timeout; apply never widens the previewed deadline implicitly.

## Exact installed schema and expected state

The canonical schema contains these two tables:

- `asset_identities`
- `asset_identity_retirements`

It also contains these twelve triggers:

- `trg_asset_identities_immutable_insert`
- `trg_asset_identities_authorize_insert`
- `trg_asset_identities_immutable_update`
- `trg_asset_identities_immutable_delete`
- `trg_asset_identity_retirements_validate_insert`
- `trg_asset_identity_retirements_apply_insert`
- `trg_asset_identity_retirements_immutable_update`
- `trg_asset_identity_retirements_immutable_delete`
- `trg_files_asset_identity_delete_guard`
- `trg_files_asset_identity_insert_guard`
- `trg_files_retired_file_id_insert_guard`
- `trg_files_asset_identity_file_id_update_guard`

Installation creates zero UUIDs and zero identity mappings. The expected
post-install condition is therefore schema-ready but coverage-incomplete.
Controlled registration remains blocked until the later, separately authorized
identity backfill establishes complete coverage.

The authorization trigger requires a connection-local, one-use capability for
the exact five persisted mapping values: `file_id`, `asset_id`, `assigned_at`,
`assignment_source`, and `schema_version`. The supported helper binds those
values, enables `trusted_schema` only while its trigger invokes the private
SQLite function when necessary, verifies that setting, and restores its prior
value in cleanup. Raw SQLite INSERT, UPSERT, and replacement syntax therefore
cannot create a canonical mapping on an ordinary connection. This remains an
application-integrity control, not a sandbox against privileged code that
deliberately registers the private function or alters owned schema.

The production readiness audit recorded 715,259 legacy `files` rows requiring
that later backfill. This schema installer neither performs nor authorizes it.

## Current authorization boundary

Production schema installation remains unauthorized until this branch has been
reviewed and merged, a new verified backup is created, and a separate execution
authorization is given. This tool starts no service and exposes no HTTP route,
port 8001, Open WebUI, or FiftyOne surface.
