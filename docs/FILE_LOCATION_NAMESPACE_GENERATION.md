# File-location namespace generation

`file_location_namespace_generation.v1` is a small, database-wide invalidation
foundation for future in-memory proofs about current registered locations. It
does not cache paths, alter model execution, change asset identities, or add a
new model policy.

## Exact v1 contract

The schema adds exactly one singleton table,
`file_location_namespace_state`, and exactly six triggers:

- three guards on the state table: reject a second insert, reject deletion,
  and permit only an exact `generation = OLD.generation + 1` update while all
  metadata is immutable;
- `AFTER INSERT ON files`;
- `AFTER DELETE ON files`;
- `AFTER UPDATE OF file_id, root_name, relative_path ON files`, only when one
  of those values actually changes.

The singleton starts at generation `1`. Every invalidating `files` mutation
advances it within the same SQLite transaction. The state is bound to the
immutable database identity from `guarded_operation_checkpoint.v1`; a missing
or altered checkpoint foundation therefore fails closed.

The trigger does not inspect filesystem paths, hash files, resolve roots, or
decide whether a row is usable. A consumer must still perform its ordinary
authoritative current-location, containment, reparse, descriptor, and content
checks. A consumer may use a previously captured generation only as an
additional invalidation signal, never as a replacement for those checks.

## Compatibility and strict inspection

`asset_identity.v1` retains its existing DDL and definition fingerprint. Its
strict inspector recognizes the three `files` triggers only when the entire
generation foundation—including its singleton, checkpoint binding, state
guards, and exact SQL definitions—is complete. A partial, missing, renamed,
or altered foundation remains incompatible, as do all other foreign `files`
triggers.

## Preview-first installer

Use the canonical CLI only against an explicitly selected configured target:

```powershell
py -3.11 tools\install_file_location_generation_schema.py --db-path <path> --backup-directory <private-backup-directory> --config <config.json> --profile fixture
```

The preview reports `installable`, `already_installed`, or a fail-closed
block. It binds the exact definition fingerprint, guarded checkpoint identity,
asset-identity readiness, current `files` row count, source journal mode,
target classification, backup destination classification, and caller
provenance into a digest.

Apply requires that digest and the literal acknowledgement:

```text
INSTALL_FILE_LOCATION_NAMESPACE_GENERATION
```

Apply creates a verified SQLite-aware backup, watches source `data_version`,
acquires `BEGIN IMMEDIATE`, rebuilds the full descriptor while writer-held,
installs the table/state/triggers atomically, and performs a fresh read-only
postcommit verification. A WAL source uses immutable verification only for the
frozen temporary backup copy; source journal mode is observed, never changed.

There is no production authorization in this document or foundation. Any
production installation needs a separate preview, reviewed digest, explicit
acknowledgement, and explicit authorization.

## Deliberate non-goals

V1 does not add a cache table, cache CLI, cache consumer integration,
model/embedding behavior, model policy, receipts, asset-identity migration,
reconciliation, registration rewrite, mover rewrite, media operation, or
production action. A later reviewed task must define each private consumer and
its final authoritative recheck separately.
