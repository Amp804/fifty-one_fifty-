# Guarded Operation Checkpoint v1

`guarded_operation_checkpoint.v1` is an internal SQLite capability for guarded
operations. It makes accepted operation state and prepared recovery material
database-owned. The foundation does not itself access production, create UUID
mappings, invoke a backup, or expose an HTTP/service route. A separate CLI-only
installer composes the foundation with production authorization and the shared
verified-backup engine.

## Guarded schema installation

`tools/install_guarded_operation_checkpoint_schema.py` is preview-first and
requires an explicit `--profile production` (or the exact configured fixture
target for disposable tests), explicit config, database, and backup-directory
arguments. Apply additionally requires the exact preview digest, normalized
operation provenance, and this dedicated acknowledgement:

```text
INSTALL_GUARDED_OPERATION_CHECKPOINT_SCHEMA
```

Preview opens the target read-only, accepts only fully absent or exact-ready
checkpoint state, validates exact `asset_identity.v1` as a prerequisite, and
binds the target, physical/database identity, current row facts, canonical
schema fingerprint, backup policy, provenance, timeout, and profile into a
deterministic descriptor. It creates no backup, UUID, DDL, operation, or
authority artifact. Partial, altered, or incompatible checkpoint objects are
blocked; this capability never repairs them.

The descriptor also binds the source connection's read-only `journal_mode`.
For a descriptor-proven `wal` source only, temporary-destination logical and
reopen verification use SQLite's immutable mode after `sqlite3_backup` has
finished and the destination copy connection has retired. SQLite's backup API
has already materialized committed source WAL frames at that point. Immutable
mode is never used for the live source, copying, or the retained
`data_version` freshness observer; non-WAL sources retain normal verification.

For an authorized absent-state apply, a read-only `PRAGMA data_version`
observer is retained across creation and publication of a new verified backup.
The installer then acquires `BEGIN IMMEDIATE` and, while writer exclusion is
held, revalidates the exact target and descriptor and proves that the observer
has seen no intervening commit. Only after those predicates pass does it
generate the installation UUIDv4 and call the caller-transaction installation
primitive. The three tables, three indexes, nine triggers, singleton, empty
operation/checkpoint tables, and unchanged asset-identity facts are verified
before commit. A fresh query-only connection verifies the durable outcome.

Any pre-commit failure rolls back and retains the verified backup. A commit
exception is never retried: fresh inspection classifies exact durable install,
exact non-application, or an indeterminate outcome. A second invocation of an
exact installed schema is a no-op that preserves its singleton UUID and creates
no additional backup.

## Logical database identity

Installation creates exactly one lowercase UUIDv4 in the immutable singleton
`guarded_operation_checkpoint_installation`. Its logical identity digest is
SHA-256 of compact UTF-8 JSON:

```text
["library-manager.sqlite-instance.v1","<lowercase-uuidv4>"]
```

It deliberately excludes paths, drives, inode/object identity, and byte size.
Thus a verified copy/restore of the same logical database retains the identity;
a separately initialized database does not. The singleton also binds the exact
schema label/version and canonical DDL fingerprint.

## Tables and lifecycle

- `guarded_operation_checkpoint_installation` is the immutable installation
  singleton.
- `guarded_operations` records immutable descriptor, scope, provenance,
  database identity, deterministic genesis hash, expected batch count, and its
  current head. A partial unique index permits only one active operation per
  protected scope.
- `guarded_operation_checkpoints` is append-only and carries a hash-linked
  sequence of checkpoint bodies.

An operation starts `active` with the deterministic sequence-zero
`initialized` head. Legal progression is:

```text
initialized -> prepared(N) -> mapping_applied(N) -> committed(N)
committed(N) -> prepared(N+1)
committed(final) -> complete
```

Batch numbers are not caller-selectable shortcuts: batch 1 must immediately
follow `initialized`, and batch N must immediately follow `committed(N-1)`.
There is exactly one `prepared` checkpoint for each operation/batch pair.
Completion additionally requires the committed-batch set to equal the complete
range `1..expected_batch_count`, so a malformed or skipped history cannot be
declared complete.

`complete` is terminal. A separate administrative authorization, with bounded
normalized provenance and reason retained in the terminal checkpoint, may append
`abandoned` only from `initialized` or a `committed(N)` clean boundary; it is
not allowed from `prepared` or `mapping_applied`. There is no automatic expiry
or abandonment.

## Recovery and authority

A `prepared` checkpoint contains immutable caller-supplied canonical payload
bytes, exact SHA-256, and length (up to 64 MiB), together with pair-count and
file-ID range facts. Once the insert commits, those bytes are authoritative and
can be recovered with `retrieve_prepared_payload`; a later integration must
not substitute regenerated mappings. Filesystem artifacts may mirror evidence,
but their deletion or replacement does not alter the accepted SQLite payload.
Retrieval requires exactly one matching row and revalidates its BLOB type,
length, and digest; zero rows, duplicate malformed rows, or altered material
fail closed.

Checkpoint bodies are compact fixed-order UTF-8 JSON arrays. They bind the
operation/descriptor/database identity, predecessor hash, payload digest and
length, effect/evidence digests, and canonical UTC-millisecond timestamp.
Python constructs and hashes the body; SQLite does not depend on a persistent
SHA extension.

## Mutation boundary

All protected INSERT/UPDATE paths call persistent triggers. A helper registers
a one-use, connection-local Python UDF with the exact expected values, enables
`trusted_schema` only while that trigger runs, verifies it, then restores the
original setting and reinstalls deny callbacks in `finally`.

Initialization, ordinary checkpoint append/head advance, and administrative
abandonment use distinct authorization functions. A wrong value, stage, order,
or replay consumes the grant and fails closed. Checkpoint insertion and its
matching operation-head update execute in one helper-owned transaction; before
commit the helper verifies the exact row, head, and sequence. Any exception
rolls back the transaction. Caller-local TEMP triggers targeting a protected
table are rejected before the transaction begins.

`initialize_guarded_operation` accepts an optional `precondition`. The helper
first obtains its `BEGIN IMMEDIATE` writer transaction, revalidates the exact
checkpoint schema while writer exclusion is held, and then invokes the
precondition immediately before the authorized operation insert. A result of
exactly `True` permits initialization. False, another value, a callback
exception, or a callback contract violation rolls back without an operation
row. The callback may close over an already-open external read-only observer;
the foundation deliberately does not interpret that observer's facts.

`complete_guarded_operation` similarly accepts an optional
`terminal_predicate`. The helper obtains writer exclusion, proves the operation
is legally eligible for complete coverage, invokes the predicate, and only
then inserts the complete checkpoint and advances the terminal head in the
same transaction. No second SQLite writer can commit between a successful
predicate and the complete transition. Predicate failure or any later
checkpoint/head/postcondition failure rolls the entire transition back to the
prior committed head.

Both callbacks receive `GuardedReadConnection`, a narrower facade than the
mapping-effect connection. It exposes only single `SELECT` execution and the
transaction-state observation. Mutation and transaction-control statements,
including whitespace/comment-prefixed `BEGIN`, `COMMIT`, `END`, `ROLLBACK`,
`SAVEPOINT`, and `RELEASE`, are rejected. This remains a contract for
repository-controlled callbacks rather than a hostile-code sandbox.

`mapping_applied` additionally requires an effect callback and an effect
postcondition. The helper invokes the effect through a deliberately restricted
connection facade inside that same transaction, appends the checkpoint and
advances the head, then requires the postcondition to return exactly `True`
before commit. The facade exposes only the small SQL surface needed by future
integration and rejects transaction-control statements; the helper also checks
that the transaction remains active after both callbacks. A callback,
checkpoint, head, or postcondition failure therefore rolls back the mapping
effect and checkpoint together. This facade is an application contract, not a
sandbox for hostile Python code.

The transaction-control check skips only leading whitespace, empty statements,
and SQLite `--` or `/* ... */` comments before reading the first actual SQL
token. Thus comment-prefixed `BEGIN`, `COMMIT`, `END`, `ROLLBACK`, `SAVEPOINT`,
and `RELEASE` are rejected before SQLite executes them; comment-like text
inside an ordinary statement's quoted string is not treated as a comment.

For file-backed disposable databases, a successful commit is then checked by a
fresh `mode=ro`/`query_only` connection. If SQLite raises during commit, the
helper reports `commit_confirmed_after_error`, `commit_not_applied`, or
`commit_outcome_indeterminate` from an independent observation rather than
claiming rollback. An unnamed/in-memory connection cannot provide that reopen
and is intentionally reported as indeterminate on a commit exception.
The independent observation accepts a durable result only when the full chain
and exact proposed head agree; it proves non-application only when the exact
previous head still agrees. Contradictory state and inspection failure remain
indeterminate. A nominally successful commit whose durable state cannot be
verified is reported as `postcommit_verification_indeterminate`.
Database-path discovery (`PRAGMA database_list`) is part of that protected
inspection path, so its failure is likewise an inspection failure rather than
an unclassified SQLite exception.

## Absolute deadlines

Controlled initialization, prepared, mapping-applied, committed, complete, and
abandonment transitions accept an optional absolute `time.monotonic()`
`deadline`. Operation inspection, chain verification, and prepared-payload
retrieval accept the same representation so a caller can carry one budget
through recovery. Each controlled mutation checks the deadline before writer
transaction acquisition and between callback, checkpoint, head, postcondition,
and commit stages.

For a deadline-bound call, the helper reads the caller connection's current
`PRAGMA busy_timeout`, caps it to the smaller of that value and the remaining
absolute budget, and restores and verifies the original value in `finally`.
The cap is reduced again from the then-current remaining budget before writer
acquisition and commit, and uses SQLite's millisecond granularity. The helper
does not claim to preempt an OS, SQLite, or repository callback already
executing; when such a call returns after the deadline, no later transition
stage begins.

The deadline is checked immediately before commit. Once commit has started,
durable-state recovery and independent head inspection retain precedence over
timeout reporting: the helper continues to classify applied, proven-not-
applied, contradictory, and indeterminate outcomes instead of guessing that an
expired budget means rollback.

Schema inspection is strict: all three tables, three indexes, nine triggers,
singleton facts, and canonical definitions must match exactly. Missing,
altered, or unexpected protected-table triggers are not silently accepted.
DDL comparison ignores whitespace only. It preserves case and other literal
content, so changing an authorization token such as `'abandoned'` or a partial
index predicate such as `'prepared'` is detected rather than normalized away.

`verify_guarded_operation_chain` reconstructs the complete state machine from
the immutable operation row and every checkpoint. It recomputes genesis and
checkpoint hashes and validates sequence continuity, predecessors, operation
descriptor and database-identity binding, schema version, timestamps,
confirmation/effect fields, prepared and recovery bytes, exact batch
predecessors, terminal placement, committed coverage, and the stored head and
lifecycle. It returns false for gaps, extra terminal successors, incoherent
metadata, malformed values, or any other mismatch.

## Future integration

The UUID backfill integration combines this foundation with the separately
guarded `asset_identities` insert mechanism to apply exact UUID mapping effects.
Schema installation remains a separate, explicitly authorized operation; it
does not generate mappings or run the backfill. Neither capability weakens or
bypasses the other's prerequisites.
