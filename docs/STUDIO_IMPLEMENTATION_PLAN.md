# Studio implementation plan

**First deliverable** — A user can preview one person's selected folders in the
existing Studio and see exactly which files need attention. The preview cannot
apply changes. See the [product design](STUDIO_PRODUCT_DESIGN.md) for the intended
experience and the [desktop plan](DESKTOP_PRODUCT_PLAN.md) for protected interactions.

The stages below are proposed work packages. They track this feature independently
of the repository's historical phase numbers. Advance after the relevant checks
pass. Keep the storage study parallel to preview work.

## Verified starting points

Source inspection at `28a8240` (PR #73). This review identified integration points without running Studio. Verify the active checkout and runtime profile before coding.

| Area | Existing contract | Gap |
| --- | --- | --- |
| Select and monitor | [Scan API](../src/library_manager/api/studio_scans.py) `start`, [LibraryScanner](../src/library_manager/studio_library_scan.py) `scan`, [ScanJobRegistry](../src/library_manager/studio_scan_jobs.py) | Combine multiple bounded scopes, check cross-folder conflicts and persist execution history. Scan jobs currently live in memory. |
| Intake | [IngestionPreflightService](../src/library_manager/ingestion_preflight.py) `preflight` and [ControlledFileRegistrationService](../src/library_manager/ingestion_registration.py) `register` with `apply=False` | Distinguish discovery from final eligibility. Bind approvals to exact reviewed membership and check backup freshness. |
| Moves | [ManagedFileMoveExecutor](../src/library_manager/managed_file_move.py) `preview`, `apply`, `resume` and [Studio file operations](../src/library_manager/api/studio_file_operations.py) | The Studio operations route is fixture-only. Registered-file movement does not cover loose unregistered files. Keep cross-volume execution blocked. |
| Backup | [VerifiedSQLiteBackup](../src/library_manager/db/verified_sqlite_backup.py) `create_verified_backup` and [backup contract](VERIFIED_SQLITE_BACKUP.md) | Expose verification, elapsed time and failure states per operation. Studio organization snapshots have a different scope. |
| People and collections | [People fixture](STUDIO_PEOPLE_FIXTURE_API.md), [organization pilot](STUDIO_ORGANIZATION_PILOT.md), [saved searches](STUDIO_SAVED_SEARCHES.md) and [saved definition evaluation](../src/library_manager/studio_saved_searches.py) | Respect profile-specific edit boundaries. Extend associations to regions and person instances. Keep organization and live catalog authority separate. |
| Analysis | [Processing gaps](../src/library_manager/api/processing.py), [model input](CURRENT_LOCATION_MODEL_INPUT.md), [exact hash persistence](../src/library_manager/ingestion_hash_persistence.py) and [SigLIP2 batch](SIGLIP2_BATCH_EXECUTOR.md) | Add selected-asset coverage and validated per-service adapters. Interactive inference alone cannot establish batch persistence. |
| Regions | [Body candidate query](../src/library_manager/search_execution.py) `_body_crop` and [Studio search spaces](../src/library_manager/studio_search.py) | Pose regions and whole-image or face vectors do not establish full body embedding support. |

**Integration checks.** The following reviews were separate from this baseline.
Recheck their current merge state and test the combined checkout before depending
on any change. Avoid copying private run scripts into maintained code.

- [#74](https://github.com/Amp804/fifty-one_fifty-/pull/74) covers the same-volume production v2 mover, verified backup and recovery.
- [#75](https://github.com/Amp804/fifty-one_fifty-/pull/75) records the broader roadmap.
- [#76](https://github.com/Amp804/fifty-one_fifty-/pull/76) covers bounded metadata discovery and sidecars.
- [#77](https://github.com/Amp804/fifty-one_fifty-/pull/77) covers checkpoint v2 model input and registration, literal Unicode paths, duplicate and signature holds.
- [#78](https://github.com/Amp804/fifty-one_fifty-/pull/78) builds on #77 for image-only SigLIP2 and versioned L2 recipes.

## A. Single-person preview

Start in the existing [Library Management panel](../src/library_manager/studio_web/index.html)
and [scan controls](../src/library_manager/studio_web/studio_scans.js). Reuse their
progress, cancellation, pagination and keyboard patterns. Keep search stationary,
preserve filters and provide a screen-readable result without relying on color or hover.

1. Accept a label or profile, explicit root-relative sources, recursion, destination
   and already-in-place mode. Reject blank or unbounded scopes. Resolve configured
   roots and identify aliases, nested overlaps, destination recursion, inaccessible
   entries, ambiguous UUID claims and physical collisions before combining results.
2. Use a read-only local API with server-owned limits and no apply switch. Combine
   [preflight](INGESTION_PREFLIGHT.md) with the [registration dry run](CONTROLLED_FILE_REGISTRATION.md).
   Preserve literal filenames and canonical collision keys. Compare across selected
   scopes as well as within them. Include existing destination conflicts without
   silently pulling unrelated destination files into the job.
3. Return an itemized, paginated plan. Each observed file gets one primary outcome
   (registered, eligible, deferred or blocked), supporting reasons and separate
   move and duplicate flags. Report missing catalog paths and unreadable directories
   separately. Include completeness, limits, policy version, profile and evidence
   needed to detect a stale preview. Never derive eligible rows from a sample.
4. Use `proposed_insert_count` for registration where the service fully supports
   the requested review. `proposed_new_count` can include files later held. If
   support is missing or the final destination has not been observed, mark
   registration provisional or unavailable. Never manufacture an approved subset
   by subtracting counts from a whole-folder preview.
5. Show known analysis coverage for registered files only when scoped evidence
   supports it. Label the rest unknown or pending registration. No new dependencies,
   persistent edits, catalog migrations, file moves, backups or inference in A.

**Exit check** — Pass P1–P4 below on synthetic fixtures. Extend
[scan API tests](../tests/test_studio_scan_api.py), [preflight tests](../tests/test_ingestion_preflight.py),
[registration tests](../tests/test_ingestion_registration.py) and
[gallery regressions](../tests/test_studio_gallery_ui.py) as applicable.
If the baseline lacks the reviewed content checks, integrate or verify their
dependency first. Do not weaken the expected classifications.

## B. Preserve origin and register in place

Introduce durable job and item records, original group membership, evidence and
approval history. Prove the [UUID policy](UUID_INGESTION_AND_PORTABILITY_POLICY.md)
on disposable copies. Rebuild the exact candidate set after backup and under
writer guards. Verify catalog identity, backup freshness, workflow policy and file
bytes. Preserve existing ID pairs and related rows. Allocate new file rows and
UUIDs atomically through the controlled writer. Skip no-work write phases.

**Exit check** — P2, P5 and P6. Prove a committed batch with missing reports can be
recognized without inserting again. Keep existing writer limits and backup rules.

## C. Consolidate selected folders

Bind proposed source and destination paths to the reviewed manifest. Preserve
subfolders by default where practical. Use the maintained [move protocol](MANAGED_FILE_MOVE.md)
for supported registered files. For unregistered files, evaluate registration
first versus a separately guarded move. Until one path is proven, show that set
as blocked for movement and keep in-place processing available. Never substitute
an ordinary copy or rename. Reconcile and re-preview at the actual destination.

**Exit check** — P3, P5–P7. Test the combined move and registration contracts
against the same catalog version. No inferred permission from a profile or drop.

## D. Fill analysis gaps and manage execution

Implement scoped coverage, processor dependencies, durable per-item results,
resource reservations and safe pause/resume. Start with a processor that has
verified input and receipt checks. Add each further service only after validating
availability, results, reuse and recovery. Add per-model device selection, a
bounded scheduler and independent queues. Measure backup, inference and verification
time separately.

**Exit check** — P8–P10. Automatic is the first execution mode. Before publishing
the Process Person feature PR, test Guided and Unattended queue as working choices
alongside Automatic. Never imply a disabled control can perform work.

## E. Review people, concepts and search results

Build on existing People and saved definitions. Add source-group browsing,
provisional profiles and aliased suggestions, reference selection, review gestures
and keyboard equivalents. Store decisions at the reviewed subject scope. Apply
them to future rankings. Add region labels, concept references, manual membership,
live criteria and frozen snapshots. Preview external and internal drops.

**Exit check** — P11–P13, including missed detections, multi-person photographs,
manual regions, profile merge/split and history after moving photos.

## F. Evaluate storage and representative body search

Begin sizing before bulk processing. Use synthetic copies for benchmarks and
separately authorized, verified snapshots for scoped measurement. Inventory table
and index sizes, unused space, growth by processor, backup duration, restore time
and query latency. Compare a central store with optional directory-level results.
Test stable store IDs, partition rollover, per-folder relocation, offline behavior,
search across stores and coordinated recovery before deciding layout or split sizes.

Compare representative and comprehensive analysis on the same authorized fixture.
Report coverage by pose, search usefulness, compute time and bytes per result.
Keep the representative set searchable centrally. Only expand to full folders
or people on request.

**Exit check** — P14–P15. Storage review owns migration and backup policy changes.
No production rollout follows automatically from these tests.

## Acceptance matrix

Use synthetic assets and temporary catalogs. Keep personal names, real paths, media,
hashes, receipts, configuration and databases out of version control. The tests below specify
expected outcomes. Record results separately after each implementation.

| ID | Scenario | Required observation |
| --- | --- | --- |
| P1 | Mixed in-place folder of 793 files | 291 existing + 461 eligible + 41 deferred. Of 502 unregistered files, 2 unsupported videos leave 500 initial candidates. Hold 25 duplicate files in 12 groups and 14 signature mismatches. Preserve every copy. |
| P2 | Same inputs after fixture registration | 752 existing, 0 eligible, 41 still deferred, 0 moves. No registration write or registration backup. Coverage may remain incomplete. Counts come from the fixture, never a target. |
| P3 | Multiple sources and ambiguous paths | Exercise composed and decomposed Unicode, case aliases, overlapping roots, repeated paths, target collisions, inaccessible entries, conflicting embedded claims and cross-volume proposals. Show each blocker without overwrite or double counting. |
| P4 | Cancel, cap or revise preview | Show partial results with limits. Reject stale scope or changing files. Compare source and catalog before and after and assert no writer, backup, model or whole-library scan ran. Keyboard navigation and gallery state survive. |
| P5 | Reorganize a mixed archive | Preserve original groups, sequences and provenance for loose and registered files. Resolve moved members by UUID. Show missing context explicitly. A guest in someone else's folder is never auto-confirmed. |
| P6 | Backup failure, rollback or post-commit report loss | A stale, failed or unverified backup prevents apply. Distinguish rollback from committed rows. Recover paired IDs and verify existing relationships without duplicate allocation. |
| P7 | Interrupt after rename before catalog update | Reconcile authorized checkpoints and paths, then resume exactly once. Both paths present or a changed backup stops recovery for review. |
| P8 | Partial model run | Reuse verified outputs. Distinguish missing, legacy, failed, inapplicable and changed recipes. A valid no-face result stays complete. Test a metadata-only byte change and preserve manual decisions. |
| P9 | Queue with overlapping and independent plans | Guided prompts by phase. Automatic honors its exact approval. Unattended isolates blocked jobs, serializes conflicting work and never borrows another job's backup or approval. |
| P10 | Secondary GPU grant expires | Test time and duration cutoffs, job end, restart, scheduled runs, unavailable primary and Maximum preset. No secondary dispatch without fresh permission. Pause by default or continue on primary only by explicit choice. |
| P11 | Review one-off and recurring subjects | Confirm, reject, defer, undo, ignore and split. Parenthesized names remain suggestions. Rejections survive new evidence. A contextual match never becomes face confirmation. |
| P12 | Two people, one hairstyle | Verify Same person and Same photograph differ. A concept-only crop stays searchable. Negative feedback changes ranking without training. A drop alone cannot move a file. |
| P13 | Collections after another intake | Smart membership refreshes with overrides intact. Frozen membership stays fixed. Unsavable criteria receive an explanation. No extra file copies. |
| P14 | Sample a large folder | Avoid redundant poses. Report unavailable views. Only an explicit request expands the job. Verify crop coordinates after orientation changes. |
| P15 | Relocate and restore | Test invalid default destinations, same-drive warning, store rollover, unavailable media, changed installation, interrupted migration and restore on disposable copies. Preserve identity, history and exclusions. |

## Decisions still open

- Which guarded route handles unregistered movement, and how can multi-scope
  membership be authorized without widening a reviewed batch?
- Which historical results have sufficient provenance for reuse? What evidence
  supports a suggested cluster or download session? Measure before setting thresholds.
- What storage split size, sampling budget and queue concurrency meet measured
  performance and restore goals? Keep conservative defaults until verified.
