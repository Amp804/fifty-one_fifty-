# Verified SQLite Backup Primitive

## Boundary

`library_manager.db.verified_sqlite_backup` is an operation-neutral backup
engine. It contains no asset-identity, UUID-backfill, registration, checkpoint,
or schema-installation semantics and imports none of those modules.

The engine owns only reusable backup mechanics:

- one caller-supplied absolute deadline;
- caller-policy destination classification and generic structural validation;
- exclusive cryptographically nonced temporary-file reservation;
- exact-path handling for the temporary database and its `-wal`, `-shm`, and
  `-journal` companions, without directory scans or globs;
- tracked SQLite connections, cursors, progress handlers, and retirement;
- SQLite's online backup API, including committed WAL-visible state;
- SQLite header, integrity, caller-supplied logical, and reopen verification;
- streaming SHA-256, file and directory fsync evidence;
- atomic, no-overwrite hard-link publication;
- published-name reopen and digest readback for the generic public lifecycle,
  binding both content and the expected published filesystem-object identity;
- fail-closed cleanup based on retained path and filesystem evidence, using an
  identity-bound Windows delete handle where cleanup is supported.

Callers own authorization, schema readiness, operation descriptors, provenance,
application counts, and interpretation of the generic result or exception.
Logical verification is injected as a callback and remains provisional until
the caller accepts it.

## API and composition

`VerifiedSQLiteBackupPolicy` selects the temporary and published namespaces,
cleanup evidence version, and caller-classification fields that must remain
false. `VerifiedSQLiteBackup` accepts that policy, a destination-classifier
callback, clock, page batch size, and hash chunk size.

`validate_destination()` performs no reservation, copy, publication, or SQLite
write. `create_verified_backup()` accepts the source, destination, absolute
deadline, expected source evidence, a source-evidence callback, and a logical
verification callback. Destination classification and reservation are checked
against that same deadline, and one immutable classification is reused within
the already-validated boundary. `VerifiedSQLiteBackupError` reports
classification, lifecycle state, recovery status, cleanup evidence, and
whether a durable published name is absent, present, or ambiguous.

The asset-identity schema installer composes this engine. Its adapter retains
the established artifact names, descriptor, result fields, failure
classifications, recovery behavior, and test seams while keeping all
asset-specific evidence comparisons in the installer. If publication has
already succeeded when a later publication step fails, the adapter preserves
the generic durable state and published artifact name in its translated result.

## Safety and authorization

Importing or constructing the engine performs no backup and no production
action. It installs no schema and starts no service. A production backup can be
created only through a separately authorized caller workflow that supplies a
permitted destination and invokes the explicit create/apply path.

Exclusive creation proves ownership of the temporary main database only. It
does not prove ownership of a sidecar merely because an exact companion name
appears. Cleanup preserves unobserved, replaced, hard-linked, reparse-like, or
otherwise ambiguous artifacts. If identity-bound deletion is unavailable, the
candidate is retained and cleanup is reported as incomplete rather than using a
pathname-only unlink.

Publication/verification success and temporary-name cleanup are separate facts.
The result can report a valid published backup with `cleanup_complete: false`
and explicit `temporary_cleanup` evidence when the owned temporary hard-link
name remains. Post-publication verification rechecks the pathname-to-object
identity before opening, after the SQLite read, and before/after digest reads;
identical bytes at a different filesystem object do not qualify as success.
If reservation revalidation fails after a temporary object was created, its
cleanup evidence is carried into the final error; later post-publication
verification failures likewise retain any already-known incomplete cleanup
evidence instead of reporting an empty candidate set.

The absolute deadline prevents the primitive from beginning a later validation,
reservation, or backup stage after the budget expires. It cannot forcibly
preempt a non-interruptible classifier callback or operating-system call that
is already running; expiration is detected immediately after that operation
returns.
