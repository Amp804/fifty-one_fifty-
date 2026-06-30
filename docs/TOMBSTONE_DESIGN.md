# Tombstone Design

Production already has a `tombstones` table, but Phase 1 did not create or apply tombstones.

## Purpose

IG folders can be refreshed, and previously pruned files may reappear. A future tombstone/do-not-reingest workflow should remember intentional removals without deleting historical evidence.

## Future Evidence Fields

Useful tombstone evidence:

- logical root;
- root-relative path;
- exact hash when available;
- perceptual hash when available;
- source account;
- source post/media ID;
- filename signature;
- download URL when available;
- removal reason;
- removal timestamp;
- requested by;
- confidence/status;
- superseded/undo metadata.

## Matching Policy

Tombstones should match in layers:

1. exact source media ID or URL;
2. exact hash;
3. filename signature plus source account;
4. perceptual hash/manual review candidate.

Only the strongest matches should block reingest automatically. Weak matches should be proposed for review.

## Safety

No tombstone should imply physical deletion. Deletion/quarantine must remain a separate confirmed filesystem operation with dry run, manifest, audit, and undo/compensation plan.
