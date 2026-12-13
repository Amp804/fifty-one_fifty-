# Fifty One Fifty desktop product plan

Product decisions recorded December 13, 2026. Applies to the Windows desktop
gallery, including the PySide6/Qt work. This is a design and acceptance plan.
Verify implementation in the active checkout. No item authorizes a production
scan, write, migration, model run, file move or new dependency.

**A first-time user should be able to find a photo without knowing what an
embedding is. An experienced user should be able to fine-tune the same search
without writing code.** Keep advanced tools one deliberate action away.

## When the request is brief

1. Read the startup files in [AGENTS.md](../AGENTS.md). Check the current
   branch, worktree, local edits, applicable instructions and tests. Identify
   the real gallery entry point. Preserve unpublished work.
2. Describe the existing interaction and the smallest change that meets the
   request. If a control disappeared, compare local history and tests before
   repairing it. Preserve useful features added since the regression.
3. A request to add a filter means adding it to the existing dropdown. A
   request to simplify means hiding complexity until needed, preserving
   access. Neither implies a new toolbar, a redesign or removal of controls.
4. Follow explicit changes of direction from the owner. Update the relevant
   rule and test in the same change when a protected interaction changes.
   Otherwise preserve it. Keep visual polish separate from functional fixes.
5. Use only the relevant milestone and tests below. If the desktop work
   exists only in another checkout, identify that gap and avoid rebuilding it
   from old plugin documentation. Never discard local changes to match GitHub.

## Protected interactions

The default Photos view contains the photo grid, stationary search bar,
compact navigation entry and settings access. Let the grid take the available
space. Keep expert controls, diagnostics and model status out of the resting view.

| Entry | Opens | Expected behavior |
| --- | --- | --- |
| Left | Navigation | Photos, People, Folders, Collections, Workbench and Settings. Keep specialized tools inside Workbench. |
| Top | Search dropdown anchored below the fixed bar | Open on demand. Group filters in collapsible sections. Scroll inside the panel. Keep a visible dropdown affordance at compact widths. |
| Right | Details | Show the selected image or person first. Expand metadata, aliases, UUID, scores, technical evidence and history on demand. |
| Bottom | Selection actions | Appear on selection, adapt to the selection and disappear when it clears. |

- Keep one transient panel open at a time by default. Escape dismisses the
  topmost layer and restores focus. Clicking outside closes a transient panel.
  Neither action clears applied filters, selection or grid position by itself.
  Dismissal cannot submit a move or silently discard pending edits.
- Show active filters as removable chips with a compact overflow count.
  Make Clear all explicit. Optional pinning must leave the grid usable.
- Make controls readable at Windows display scaling. Use plain language,
  text labels or accessible names, obvious focus, generous targets, keyboard
  navigation and alternatives to dragging, hovering and right-clicking.
  Optional hover details and short slide animations must respect reduced motion.
- Keep scrolling responsive with paged results, lazy thumbnails and cancellable
  background work. Ignore stale responses when the query changes. Preserve
  existing overlay choices and sort behavior. Avoid loading all originals.

## One search, multiple ways to start

Start with text or a reference. Reveal groups next, then individual controls,
then optional raw values, thresholds and weights. Keep the simple route usable
with AI disabled and all model providers offline.

1. Allow a library image to be dropped on search or chosen via **Use as
   reference**, a keyboard-accessible picker, filename, file ID or asset UUID.
   Resolve through existing identities and current locations. Offer a chooser
   for duplicate names, multiple faces or ambiguous subjects. Never guess.
   Missing data should explain what is unavailable.
2. Ask what to compare after a drop. Offer supported choices such as same
   person, similar face, whole image, pose, clothing, region or near duplicates.
   Show the reference and let the user select which values to use. A search
   drop never imports, registers, moves or modifies the image.
3. Organize criteria into location and subfolders, metadata and aliases,
   People, face, body, pose, appearance, photography, quality and technical
   details. Support inclusion, exclusion, ranges, sorting and grouping as
   capabilities allow. Keep unsupported choices disabled with a reason.
4. Reuse the capability registry, request validation and existing face-search
   contracts. Map editable criteria to the appropriate supported executor.
   Never silently drop a filter or invent a mode. Keep required conditions,
   exclusions and ranking preferences distinct. Plan for positive and negative
   examples, separate face/body/pose references, saved searches and presets.
5. Optional AI proposes the same editable search. No generated SQL, shell
   scripts or separate AI-only filters. A missing embedding or new external
   image can require a separate, explicit analysis step. Do not launch model
   work during an ordinary search. Keep temporary references bounded and
   separate from registration.
6. Show eligible, scanned and returned counts when known. Label scope and
   method separately. Exact scoring on a sample is still partial. An
   approximate index is not exhaustive. Preserve estimate-first checks,
   confirmation and execution limits. Never evade caps by silently looping.
   Show raw scores with model and metric. A cosine score is not a probability.

See [capabilities](SEARCH_CAPABILITY_INVENTORY.md), [execution](SEARCH_EXECUTION_TRACK_A.md)
and [face search](FACE_SEARCH_ARCHITECTURE.md). Check the current code before
advertising any option.

## People as virtual folders

Give a person a stable identity distinct from file IDs and asset UUIDs.
An image can appear under several people with no physical duplication. Bind
each face and body region to the correct subject in group photos. Keep
uncertain associations available for review. Folder membership, aliases and
model scores are evidence only. Respect manual exclusions and confirmations.

- Provide naming, aliases, profile photo choice, review of unknowns, removal
  of wrong links, explicit merge/split, separate-person exclusions, history
  and correction of representatives. Removing a link must preserve the file.
- Select diverse, clear examples per view. Cover frontal, angled and profile
  faces plus distinct body poses, clothing coverage, framing and visibility.
  Suppress near duplicates. Track gaps, allow overrides and refresh affected
  summaries after corrections. Use coverage and validation to set sample
  sizes. Avoid processing every image by default.
- Keep identity matching, regional DINO similarity, landmark measurements and
  user-trained trait scores separate. Never name individual embedding
  dimensions as traits. Record source images, crop, model/version, viewpoint,
  uncertainty and units. Pilot normalized measurements such as eye spacing
  and face ratios on appropriate views. Occlusion or poor pose can mean
  unknown. Separate appearance, geometry and subjective aesthetic ranking.
- Resolve reviewed shared tags at query time. Distinguish person, time period,
  image and region. Preserve exceptions, source evidence and original metadata.
  Never stamp a shared tag onto every file or caption a hidden trait as visible.
- Offer People summaries, representative examples, targeted photos and
  exhaustive search only where supported. Automatic mode must disclose its
  scope. Retain a way to include unknown or unassigned files and broaden the
  search. Profile filtering may miss matches. Never call it library-wide proof.

Example: find people by reviewed facial characteristics, then search their
photos for a red dress. Clothing belongs to the particular photo. A photo of
two people requires evidence of who wore it or an explicit uncertainty label.

## Physical folders and managed moves

First inventory existing and proposed roots read-only under an authorized
scope. Keep source subfolders where practical. Reducing top-level clutter
does not require flattening the library. No fixed number of roots is assumed.

| Evidence | Next step |
| --- | --- |
| Registered with authoritative asset UUID | Check current path, content, destination and any embedded identity claim. Missing embedded metadata alone does not imply missing registration. |
| Registered without authoritative identity | Report separately for the approved identity workflow. |
| Unregistered, no embedded claim | Use intake preflight and duplicate checks. Keep registration separate. |
| Unrecognized embedded claim, mismatch or ambiguity | Reconcile against SQLite before assigning identity or moving. Never mint a replacement merely to clear a conflict. |

Report counts, missing files, conflicts, destination collisions, volume
boundaries and incomplete coverage. Preserve the old library copy. Recheck
current evidence instead of trusting old totals or drive letters.

**Move to**, rename and a drop onto a physical folder open a preview. Display
sources, destinations, ready and blocked counts and reasons. Require explicit
confirmation of the exact reviewed manifest. No silent skips or overwrites.
Adding to People, Collections or a dataset selection never moves a source.

The [managed mover](MANAGED_FILE_MOVE.md) v1 is a CLI contract for registered
regular files, at most 1,000 entries per manifest, existing destination parents
and same-volume moves. Verify the active version. A desktop writer needs its
own reviewed local API integration. Keep unsupported operations unavailable.
Never bypass limits with direct SQL, raw renames, copy/delete or hidden batches.

After a confirmed move verify the new resolved location, unchanged IDs, hash
and associated records. Refresh caches from confirmed state. Show committed
progress on interruption and use the checkpoint resume contract. Do not assume
automatic rollback. See [identity](IDENTITY_SEMANTICS.md) and
[relocation preflight](RELOCATION_PREFLIGHT.md).

## Delivery sequence

Work in small, independently reviewable changes. The following order guides
planning when no narrower task was specified.

1. **Establish the baseline.** Locate the desktop code and outstanding edits.
   Capture current behavior. Scope the separate read-only inventory for the
   existing folders, the recently UUID-tagged set and the new intake location.
   Resolve physical consolidation decisions before bulk analysis.
2. **Protect the gallery.** Restore or verify the stationary bar and dropdown
   first. Preserve recent functionality. Add regression coverage before
   expanding the controls. No production access is needed.
3. **Manual search.** Connect supported criteria and reference entry points.
   Measure latency, cancellation, sorting and coverage. Add saved presets.
   Treat any managed-move UI as a separate project with its own write review.
4. **People.** Establish virtual profiles, review and correction before
   representative selection, inherited tags and hierarchical search.
5. **Selective analysis.** Pilot face geometry and body crops. Evaluate
   classifiers trained from positive and negative examples on held-out people.
   Validate accuracy and coverage before expanding model work.
6. **Optional Workbench.** Keep dataset preparation, captioning, training,
   generation, 3D and maintenance out of normal browsing. Consider Hindsight
   for project memory and DSPy for evaluated search interpretation after the
   manual path works. See the [AI Workbench plan](../PROJECT_STATE.md).
7. **Character tools.** Keep fictional character profiles separate from real
   People. Link versioned references, geometry, LoRAs, presets, outputs and
   meshes. Use adapters for ComfyUI, Forge, training and Blender. Keep
   conditioning, encoder and autoencoder experiments in the generation tools.
   See the [character roadmap](CHARACTER_GENERATION_ROADMAP.md) for the
   overnight design discussion and the [synthetic exercise](CODEX_NEXT_STEPS.md#character-preparation)
   that can start independently of the gallery.

## Regression checks

These are acceptance scenarios, not claims of automated coverage. Exercise
affected rows with synthetic fixtures. Automate observable behavior in the
desktop test suite. Record any Windows-only checks still outstanding.

| Scenario | Required observation |
| --- | --- |
| Add a filter, scroll the grid, resize, close and reopen search | Bar stays fixed. Dropdown remains reachable and collapsible. New control lives inside it. Values and chips survive. Clear all resets them. |
| Open details, select several photos, then deselect | Side panel and bottom actions appear only when relevant. No permanent toolbar accumulates. |
| Use keyboard only, Escape, outside click, enlarged text and reduced motion | Focus returns predictably, controls stay reachable and no action requires hover or animation. |
| Disable providers and run an indexed search | No inference or external call. Equivalent manual and AI-proposed criteria validate identically. |
| Use the same fixture via drop, context menu, picker, filename, ID and UUID | Same resolved reference, filters and result order. Ambiguous names and faces require selection. No writes. |
| Cap a search, cancel it, then change sort or scope | Partial coverage is visible. Older results cannot replace the new view. |
| Link a group photo to two profiles, correct one and inspect tags | One physical file, correct subject regions, no leaked traits, exclusions preserved. Unknowns remain discoverable. |
| Drop on search, virtual album and physical folder separately | Reference, virtual membership and move preview are distinct. Cancel leaves paths and database unchanged. |
| Simulate missing identity, UUID mismatch, collision, cross-volume move and interruption | Unsafe plans block. Verified resume preserves file ID, asset UUID, hash, embeddings and current path. |

In the handoff, identify the tested checkout, changed behavior, checks run,
remaining gaps and any production impact. Keep real photos, local settings,
database contents and private test evidence out of Git.
