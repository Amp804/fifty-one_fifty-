# Fixture-only People identity API

This is an experimental, localhost-only backend. It updates the existing
`identities` and `identity_aliases` tables; integer `identity_id` values and
file associations remain unchanged. `person_uuid` is the public identifier.
It does not enable any production mutation or migrate production.

Start the loopback service with `--studio-fixture` to register these routes.
The writer requires all of the following on every request: `profile=fixture`,
`STUDIO_ENABLE_FIXTURE_PEOPLE=1`, and a marked Studio file-operation fixture
whose root is a child of `G:\Programs\fifty_one_fifty\logs\runs\studio_people_phase1`.
The existing fixture guard verifies the marked config and catalog, the absent
production-disabled target, file identity, containment and other fixture
invariants. The People switch does not enable fixture file-operation endpoints.
The fixed run-area restriction is deliberate for this phase and needs a reviewed,
portable fixture-root policy before broader use.

From the checkout, using the existing core environment, create a new fixture
(the output directory must not exist), then start the local API:

```powershell
$env:PYTHONPATH = 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
$run = 'G:\Programs\fifty_one_fifty\logs\runs\studio_people_phase1\people_api_demo'
& 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe' -m tools.create_studio_move_fixture --output $run --count 6
$env:LIBRARY_MANAGER_CONFIG = Join-Path $run 'demo_config.json'
$env:STUDIO_FIXTURE_OPERATIONS_ROOT = $run
$env:STUDIO_ENABLE_FIXTURE_PEOPLE = '1'
& 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe' -m library_manager.tools.service --studio-fixture --host 127.0.0.1 --port 8000
```

First `POST /studio/people-edit/migrate?profile=fixture`. Migration is explicit,
transactional and repeatable; it adds nullable person UUIDs, missing identity
fields, a unique UUID index and an edit-history table, assigning UUIDs only to
existing person records without one. The other endpoints under
`/studio/people-edit` are: `GET` and `POST` at the root (search and create),
`GET` and `PATCH /{person_uuid}`, `POST /{person_uuid}/aliases`,
`PATCH` and `DELETE /{person_uuid}/aliases/{alias_id}`, and
`GET /{person_uuid}/history`. Search accepts `q`, `offset` and `limit`.
The OpenAPI page at `/docs` describes request bodies.

History records before and after snapshots. `POST
/{person_uuid}/history/{event_id}/reverse` reverses only the latest edit, and
rejects it if the current state no longer matches its recorded after-state.
The reversal itself is recorded. Person creation is retained as history and is
not reversible through this API; no person deletion is provided. Existing alias
metadata is retained in snapshots and restored on reversal. The normal read-only
People endpoints remain available and continue using their existing contract.

A production migration would need separate schema compatibility review,
identity reconciliation, verified backup, a reviewed migration and rollback
plan, and explicit authorization. This fixture migration is not that plan.

## Reviewed image associations

After the person migration, `POST /studio/people-associations/migrate?profile=fixture`
adds fixture-only association metadata, indexes and operation history. Existing
`file_identity_links` remain in place. Confirmed links use the existing
`source=manual, link_type=manual_confirmed` contract used by Studio; suggested
and rejected links use distinct `manual_suggested` and `manual_rejected` types.
Unrelated evidence links are not edited. Historical links may lack creation
timestamps or association UUIDs because those facts cannot be reconstructed.

Send `POST /studio/people-associations/preview?profile=fixture` a JSON selection:

```json
{"image_uuids":["<image-uuid>"],"person_uuids":["<person-uuid>"],
 "action":"assign","status":"confirmed","replace":false,"faces":[]}
```

`action` may be `assign` or `remove`; `status` is `confirmed`, `suggested` or
`rejected` for assignment and null for removal. The preview reports selected
images and people, new and existing pairs, conflicts, malformed UUIDs and missing records.
Changing an existing status or selected face needs `replace: true`; suggestions
are never silently confirmed. To apply, POST `/studio/people-associations/apply`
with `{"selection": <the same selection>, "preview_digest": "<digest>"}` and
`profile=fixture`. The service recomputes the preview under its writer lock;
changed names, links or pair history invalidate it. Missing records and
conflicts block the entire transaction. The digest binds the review to current
state; it is not an authentication credential.

For an optional detection link, `faces` accepts entries of the form
`{"image_uuid":"...","person_uuid":"...","region_id":123}`. The existing
`image_regions` row must belong to that image and have a face region type.
At most one face region per person-image pair is represented in this phase;
a linked region cannot yet be cleared independently of the association.
An image association does not require any face record and does not imply that
other faces belong to the person.

`GET /studio/people-associations/images/{image_uuid}/people` lists manual
association statuses. `GET /studio/people-associations/people/{person_uuid}/images`
accepts `status`, `offset`, and `limit` and returns a confirmed image count.
Both are paginated. `GET /studio/people-associations/operations/{operation_id}`
returns the reviewed request and before/after history. `POST` to its `/reverse`
subpath compensates the operation only if every affected pair still matches and
has no later operation. Reversal is itself recorded. A no-op review is recorded
and conservatively blocks reversal of older overlapping operations.

Each operation is limited to 200 images, 20 people and 1,000 image-person pairs.
Duplicate existing manual links are reported as conflicts rather than merged.
The identity and file-operation fixture safeguards still apply; no physical
file action, production write or production migration is enabled.

## Studio editor launcher

Double-click `tools\launch_people_fixture.bat` in this checkout. The launcher
opens the fixture in the default browser after verifying it is ready. Keep the
launcher window open; Ctrl+C or closing the window stops its fixture service.
It prints the exact URL and log paths if the browser does not open. Port 8000 is
preferred; when occupied, an available port from 8001 through 8099 is used.
A second launcher reopens a verified running instance. Explicit `-Port` requests
fail clearly if the port is unavailable. `-NoBrowser` is available for tests.

The launcher creates `people_editor_demo` in the designated run directory only
when absent, and reopens that fixture on later runs. It never resets existing
edits or enables fixture file operations. A browser treats different ports as
different origins, so its saved filters from a previous port remain there and
are not automatically copied or cleared. If a saved filter fails, the error
shows its reason and offers an explicit **Clear search and filters** action.
The People gallery shows Create person and Edit profile only when the fixture
editor is enabled.

Profile fields and aliases are saved through separate API requests. If one
request fails, earlier successful changes remain saved; the editor reports this
and allows a retry. Cancel discards changes still held in the editor.

## Studio assignment panel

The fixture launcher prepares the association schema on startup. Select photos
in the gallery and choose **Assign people**, or open a photo inspector and
choose **Manage people**. Search names and aliases, select up to 20 people,
then review the requested status or removal before confirming. A status change
requires the explicit replacement checkbox. Existing states appear alongside
people for a single selected photo; for multiple photos the preview reports
aggregate existing and new counts. The panel keeps the photo selection when
closed or while creating a person.

An operation can be undone from the panel while it remains open. The API
rejects stale previews or unsafe reversals; review again after a conflict.
The panel supports at most 200 photos and 1,000 pairs per operation, and
requires registered image UUIDs. These controls are available only when the
fixture People editor is enabled.

## Gallery display and People filters

The photo gallery offers Justified, Square and Original aspect display modes
and a thumbnail size slider. These preferences are stored in the current
browser. Photo cards show confirmed People names; file and technical details
remain in the inspector. Selection appears on hover or keyboard focus, while
selected or using touch.

The People search bar and Filters dropdown support display name, alias and
confirmed-photo count ranges. Favorite and pinned filters appear only when the
catalog supports those fields. Profile portraits open their confirmed gallery;
right-click, Shift+F10 or the three-dot action menu opens the fixture editor
when fixture editing is enabled. The editor and all association writes remain
subject to the existing fixture-only guard.

## Manual image classification

The fixture launcher prepares a separate, fixture-only classification table.
Use the inspector or selected-photo controls to mark registered images SFW,
NSFW or Unclassified. These are manual image-level decisions and do not label
people or modify image files. An append-only history records prior values,
manual provenance and timestamps. Updates are transactional and limited to
200 registered image UUIDs.

The photo Filters dropdown can restrict results to one classification. People
filters can find profiles with at least one confirmed photo in a classification;
this does not assign that classification to the person. Missing records and
explicitly unclassified records both appear in the Unclassified filter.
The API and writer remain restricted to the existing marked fixture boundary.
