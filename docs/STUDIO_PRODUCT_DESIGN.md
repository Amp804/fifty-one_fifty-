# FiftyOneFifty Studio product design

**Status** — Agreed product direction, December 2026. This is a living design for the
existing Studio application. See the [implementation plan](STUDIO_IMPLEMENTATION_PLAN.md)
for the verified baseline, delivery sequence and acceptance tests. The first increment
is a read-only preview. This document grants no permission to run production jobs.

**User goal** — Select one or more folders, review what will change once, then let
Studio organize files and fill analysis gaps. Weeks later, a user looking at a
photograph of someone facing away should still be able to open the original group,
see what came from the same download and understand why Studio suggested a name.

The [desktop plan](DESKTOP_PRODUCT_PLAN.md) governs the gallery, sliding panels,
stationary search and keyboard controls. The [current acceptance criteria](STUDIO_ACCEPTANCE_CRITERIA.md)
describe the existing release. Sections 1–11 describe intended behavior. Examples
and settings marked *proposed* can change after measurement or usability testing.

| User question | Studio surface |
| --- | --- |
| What will happen to these folders? | [Process Person](#1-process-person) |
| Who is in this image, and why was a match suggested? | [People](#2-people-and-profiles) and [Identity Review](#3-identity-discovery-and-review) |
| Which images arrived together? | [Origin and History](#4-source-history-and-provenance) |
| What is pictured, and how do I find it again? | [Concepts](#5-concepts-and-visual-similarity) and [Collections](#6-manual-and-smart-collections) |
| Which results can Studio reuse? | [Analysis](#7-analysis-and-model-management) and [body crops](#8-body-crops-and-representative-sampling) |
| What can run while I am away? | [Queue and hardware](#9-processing-queue-and-hardware-controls) |
| Where does data live, and how do I recover? | [Storage](#10-storage-and-backups) and [recovery](#11-recovery-and-data-integrity) |

## 1. Process Person

Open **Library Management → Process Person**, or start from a People profile.
A person can have many independent jobs. Each keeps its own selections, approvals,
model settings, progress and outcome. Closing the panel preserves the gallery and
leaves an authorized background job visible in the queue.

1. **Select.** Enter a display name or choose a profile. Suggest existing people
   from known aliases and handles before offering to create a profile. Select one
   or more folders under configured roots and choose whether to include subfolders.
   Suggest a destination using the primary name under the chosen parent. Offer
   Browse and Reset to suggested. Preview folder creation before creating anything.
   **Already in place** uses the selected folder and omits the move entirely.
2. **Preview.** Show physical file totals, existing registrations, eligible new
   records, deferred items and conflicts. Report moves and duplicate group membership
   separately because they overlap those counts. Each count opens a paginated gallery
   with the reason, original and proposed locations, and verified UUID links when
   available. Show incomplete coverage prominently. Never treat a sample as a full plan.
3. **Choose work.** Default to **Missing only**. Offer Registration only, Complete
   processing and Custom. Show per-service eligibility, prerequisites, reuse, unknowns,
   estimated work and device choices. Complete processing covers applicable services
   while retaining valid results. A forced recomputation needs an explicit choice.
4. **Approve.** Show the exact scope, file effects, holds, required backups and
   requested resources. One approval covers only the reviewed work supported by the
   underlying operations. Preserve any required separate confirmations. If a move
   changes registration inputs, rebuild the destination preview and verify the
   approved membership before proceeding. Pause for any unapproved difference.
5. **Monitor and verify.** Separate backup and verification time from movement,
   registration and per-model time. Finish with reconciled counts, deferred reasons,
   remaining work, private receipts and a safe next action.

| Mode | Interaction |
| --- | --- |
| **Automatic** (default) | Process eligible files after approval, without a per-photo review. Preserve known holds and pause for unexpected conflicts. |
| Guided | Ask before each major phase. |
| Unattended queue | Run several individually approved plans. Isolate blocked jobs and continue only independent work. |

Develop Automatic first. **Before pushing the Process Person feature PR**, expose
and test all three choices. The read-only preview milestone cannot start a job.
No mode permits silent deletion, overwrites, renames, UUID embedding, identity
confirmation or an expansion of scope.

## 2. People and profiles

A stable person UUID survives renaming, aliases and changing folders. An asset UUID
identifies a file record. A detected person in a particular image is a third,
independently reviewable subject. A profile may have many files and an image may
contain several people.

- **People views** include All People, Favorites, Unidentified, Identity Review,
  Possible Duplicate Identities, Ignored People and Recently Added.
- **Profile** shows an editable cover face, name, aliases, handles by platform,
  URLs, notes, attributes, favorites and source folders. Offer Photos, Faces,
  Suggestions, Sources, Analysis and History alongside Process Person and Add Photos.
- **References** can include different angles, appearances and periods. Suggest
  representative faces from confirmed examples. Let the user pin or replace them.
- **Unidentified** includes people seen once or twice. Show a provisional label
  such as **Unknown 017 (suggested handle)**. Selecting the parenthesized text
  reveals its evidence. Naming, splitting or merging retains review history.
  Offer filters for single appearances, recurring faces, possible names and
  concept-only images. Ignoring is reversible and leaves the image intact.
- **Add photos** by dropping files or folders from Explorer onto a profile, dragging
  gallery selections, or using keyboard-accessible Assign to person. External
  intake previews membership, registration and conflicts. If the browser cannot
  prove the original location, offer a supported local folder picker. A drop opens
  review. Physical consolidation always has its own explicit preview.

## 3. Identity discovery and review

Group questions by established person. Show their chosen face and candidate count.
Opening the face displays a confirmed reference beside the proposed match, highlights
the relevant person in a group photograph and offers **View original group**,
**Downloaded together** and **Explore folder**. Show the reasons for each suggestion.

| Gesture or key | Effect |
| --- | --- |
| Right / swipe right | Confirm the indicated person or face association. |
| Left / swipe left | Exclude this identity for the indicated subject. Keep the photograph. |
| Down | Defer without a negative vote. |
| Up / Space | Show related images / enlarge the current photograph. |
| Ctrl+Z | Undo the last decision and restore its previous review state. |

Provide visible buttons for each action. Also offer New person, Concept only,
Add to concept and Ignore face. Group confirmation shows all members and allows
exceptions. A rejection of one subject never rejects everyone else in the frame.

Keep confirmed face, manually identified person, contextual association, suggestion,
exclusion and unknown distinct. A faceless photograph may be identified manually.
It cannot supply a confirmed face. Face similarity is a similarity score, never a
probability of identity. Cluster suggestions remain provisional until reviewed.

**Learning from corrections.** Record confirms, rejects, reassignments and undo
immediately. Use accepted and rejected examples to refine rankings for both people
and concepts. Never resurface an explicit exclusion because a new model, filename
or folder suggests it. Undo or an explicit revision can change that decision.
A separate future classifier project may consider training. Routine corrections
require no training.

## 4. Source history and provenance

Capture available origin evidence **before the first physical change**. Use a
temporary job item key for unregistered files and reconcile it to the assigned
asset UUID after registration. A preview creates no catalog records.

| Evidence | Interpretation |
| --- | --- |
| Logical source, original directory, literal filename and sequence | Preserve original membership, even after all files leave a folder. A broad archive or social platform is weak context. |
| Download event, account, post, timestamps and neighboring files | Reconstruct related groups when known. Distinguish observed download times from filesystem timestamps and inferred sessions. |
| Filename aliases, sidecars and EXIF/XMP/IPTC | Keep raw observations and source separate from normalized candidates. A credit may describe the uploader or photographer. |
| Change and review history | Keep previous paths, evidence, operator or model, policy version, time, status and overrides. |

**Origin & History** reconstructs the original folder, related downloads and moves
using current verified locations. Keep offline entries visible with their status.
Support loose files, mixed archives, misplaced files and accounts that post guests.
Neither a directory label nor a timestamp alone establishes who appears in an image.
Show missing historical evidence as unknown. Avoid inventing a download group.

## 5. Concepts and visual similarity

Concepts describe visual subjects such as braids, lighting or accessories.
Allow categories, nested groups, multiple references, drag and drop, opt-in discovery,
and positive and negative examples. **Concept only** keeps an image searchable while
deprioritizing identity review. The user can return to identification later.

A user can label the entire image, a detected person or a manually drawn region.
Offer face, body, pose and region overlays. Selecting a subject opens its details,
assignments and corrections. A region can be linked to a person explicitly.
Preserve its coordinates, orientation and source version so a changed image cannot
silently inherit a misplaced annotation.

**Example.** In a photograph, subject A has braids and subject B has a ponytail.
A search for B with braids defaults to **Same person** and excludes this photo.
**Same photograph** includes it because B and braids occur in the same frame.
An unassigned crop cannot satisfy Same person. A hairstyle crop can serve as a
visual reference without making the person's identity part of the concept.

## 6. Manual and Smart Collections

Membership is virtual. People, Concepts and Collections may all reference the same
asset without creating copies.

- **Manual** stores explicit selections. A frozen Smart Collection captures the
  reviewed membership at that point in time.
- **Smart** stores editable criteria and re-evaluates as the catalog changes.
  Preserve the subject scope, manual inclusions and exclusions, cover and last
  viewed state. Highlight new matches. Explain conflicts and let the user resolve
  overrides explicitly.
- Offer **Save as Collection** from search. Reuse the existing filter builder and
  limits. Explain any temporary reference or selection that cannot be saved and
  offer a manual snapshot. Keep ordinary indexed searches usable with models offline.

## 7. Analysis and model management

The coordinator requests coverage for the selected assets and chosen services.
A global gap count cannot answer a folder-specific question. Recheck eligible
files after registration. Show unknown coverage separately from zero work.

| Service | Evidence and dependencies to verify |
| --- | --- |
| SHA-256 | Current bytes and verified file binding. Hashing for preview and persisting a hash are separate operations. |
| pHash / dHash | Decodable image, algorithm and input policy. Similarity suggests review, never removal. |
| EXIF / XMP / IPTC | Read-only extraction, supported formats, sidecars and extraction version. Preserve original observations. |
| InsightFace | Detection, face selection, alignment and recognition model. A valid no-face result completes detection. |
| SigLIP2 | Whole-image recipe, image-only extraction, precision and normalization. Keep raw and L2 results distinguishable. |
| DINOv3 | Distinguish full image, face crop and body region inputs. Include region definition and preprocessing. |
| YOLO / RTMW | Applicable detector, person instance, pose model and usable keypoints. A missing pose cannot validate a body crop. |

Each processor declares prerequisites, supported devices, availability, model
revision, input and preprocessing rules, output validation and persistence. Reuse
requires matching asset, relevant content, target and processing recipe, plus
valid output evidence. Include weights, orientation, precision, normalization
and dependency versions where relevant. A path change alone preserves validity.

| State | Action in Missing only |
| --- | --- |
| Current | Skip. An exact completed receipt should require no model load. |
| Missing | Schedule if applicable, available and approved. |
| Stale | Explain what changed and offer a new result. Preserve history. |
| Legacy / unknown | Preserve and review when evidence is insufficient. |
| Failed | Show the cause and offer a bounded retry. |
| Inapplicable | Skip with a reason. |
| Blocked | Show the missing prerequisite or unavailable service. |

## 8. Body crops and representative sampling

Default to a small **Representative** set for People. Start from confirmed references
and available pose, face direction and DINOv3 evidence. Prefer visible subjects,
distinct positions and varied examples. Avoid near-duplicates. Keep uncertain
and back-facing candidates traceable to their original context. Body similarity
can lead to a folder for investigation without confirming identity.

A *proposed trial* samples up to five examples each for front, left, right, back,
three-quarter and other positions, capped at 30 per person. Do not fill a quota
with poor examples. Measure time, storage and usefulness before fixing defaults.

Offer **Explore folder**, **Analyze this folder** and **Analyze all photos of
this person** on demand. Show estimated scope and cost first. Store reproducible
coordinates and derived results by default. Render crops from the source when
available. Keep region results distinct from whole-image search results.

## 9. Processing queue and hardware controls

Display queued, running, paused, blocked, failed and completed jobs. Support
priority, scheduling, safe stop, resume, throughput, estimated finish, separate
backup timing and a review list. Keep browsing responsive. Serialize conflicting
writers and overlapping file scopes. A queue does not grant shared backup approval.

**Default to Balanced and one designated GPU.** Background favors desktop use.
Maximum favors throughput within the same restrictions. Never enable another GPU
or switch devices automatically. If the primary disappears, pause affected work.

| Operator choice | Required behavior |
| --- | --- |
| Enable another GPU | Require an explicit, temporary grant for the selected job, devices and model assignments. Schedules and other jobs inherit no grant. |
| Run until | Choose queue completion, a duration or a clock time. Show the actual deadline before starting. A grant ends at the earliest of its deadline, job completion, session end or Studio restart. |
| At expiry | Default to Pause all. Continue on the designated primary only when explicitly chosen. Stop dispatch at the deadline and release secondary workers at the next safe boundary. |
| Pause or stop safely | Finish only the current safe unit, save verified progress and display any work still draining. Resume rechecks scope, resources and authorization. |

Show supported temperature, power, utilization and memory readings. Provide CPU,
memory and thermal limits where enforceable. Clearly mark unsupported controls.
A scheduled start, automatic recovery or performance preset cannot override limits.

## 10. Storage and backups

On first setup, ask where to keep the catalog, indexes, detailed analysis, cache,
logs and backups. Suggest writable locations under the application home. Let users
override each location. If a default is unwritable or conflicts with a backup
guard, explain why and request a valid location. Keep existing installations and
paths unchanged until a verified migration is explicitly approved.

| Proposed default relative to application home | Purpose |
| --- | --- |
| `data/catalog` | Central catalog and its stable identity and location records |
| `data/indexes` | Search indexes and representative analysis for cross-folder discovery |
| `data/analysis` | Detailed results when local folder storage is unsuitable |
| `data/cache` and `logs` | Rebuildable previews and private operational evidence, kept separately |
| `backups` | Suggested backup destination, subject to existing isolation checks |

**Settings → Storage & Backups** should show usage by store and processor,
space warnings, retention, schedules, optional secondary destinations, verification,
restore testing and relocation. Warn when a backup shares the source device.
A same-device copy cannot protect against losing that device.

**Storage direction under evaluation.** Keep one authoritative catalog for file
identity and resolution. Preserve the existing organizational workspace and manual
history. Evaluate optional per-directory analysis databases for heavy results,
with a configurable split threshold, stable store IDs and a central lookup.
A proposed layout is `.5150/analysis_001.sqlite` beside a folder's images.
Exclude managed storage from ingestion. A mixed folder may contain many people.
Moving a folder or taking a disk offline must never reassign identity or erase
decisions. Keep results discoverable as unavailable until the store is reconciled.

The parallel storage review must measure table and index sizes, growth, backup
and restore costs, and test relocation and interruption before choosing thresholds
or changing protection. Verify independently recoverable backups for irreplaceable
data, including organization and origin history. Preserve all current catalog
backup requirements while evaluating alternatives.

## 11. Recovery and data integrity

SQLite is authoritative for committed state. The local FastAPI service coordinates
writes through maintained operations. Keep durable job history and private receipts
under configured locations. Receipts describe work and help recovery. They cannot
override conflicting catalog or filesystem evidence.

| Interruption or discrepancy | Required recovery |
| --- | --- |
| Scan cancelled, capped or changed | Mark incomplete. Reinspect affected scope and show differences before approval. |
| Backup failed or stale | Block the protected write. Verify destination, integrity and freshness again. |
| Move interrupted | Inspect the operation ID, original authorization, backup, checkpoint chain, generation and both paths. Resume only a proven active operation. Preserve both paths on ambiguity. |
| Registration failed or receipt missing | Reconcile expected files, IDs and UUIDs. Repair reporting for a proven commit. Re-preview uncommitted work. Stop on mixed or contradictory evidence. |
| Model interrupted | Validate each completed output. Resume outstanding approved work only. Respect device expiry and explicit exclusions. |
| Store offline or identity changed | Preserve references and show the unresolved state. Require reconciliation before rebinding or resuming. |

Record who authorized each change, why, which files and policy it affected and how
to undo or compensate where supported. A preview digest binds review evidence.
It cannot authorize retries by itself. A catalog-only restore cannot reverse
filesystem moves. Separate stores require reconciliation across commit boundaries.

## 12. Implementation phases and acceptance criteria

Start with one read-only preview in Library Management. Prove repeatability before
adding guarded operations, then connect analysis, review and queue controls.
The [implementation plan](STUDIO_IMPLEMENTATION_PLAN.md) defines the delivery
gates, synthetic test cases and open decisions. Update both documents when a
decision changes. Record shipped behavior in the release documentation after verification.
