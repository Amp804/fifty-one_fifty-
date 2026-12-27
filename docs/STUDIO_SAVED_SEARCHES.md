# Fixture saved searches and smart collections

Saved definitions are stored in `studio_saved_searches` in the existing marked
disposable catalog, not a second catalog or a browser-only collection cache.
The same People fixture write boundary applies to reads, migrations and writes:
explicit `profile=fixture`, enabled People edits, marked config/catalog and the
designated disposable run-area containment. Production is rejected. No source
image, metadata or physical location is changed.

The persistent People launcher explicitly runs the additive, repeatable saved
search migration after the existing migrations. The fixture UI also checks it
on startup for synthetic fixtures launched by the test harness. Existing profile,
association, classification and attribute rows are retained. Restart an older
running server after upgrading; the launcher checks the new script before reuse.

## Interface

Inside Filters use **Save Search** / **Save As** to name the current conditions,
with an optional description. The saved-search button next to the stationary
search opens a sliding manager for both targets. It supports rename, favorite,
pin, duplicate, edit conditions and confirmed deletion. Older browser-local live
searches remain available as **Open browser search** entries; open one and use
Save Search to copy it to persistent storage. Browser storage is not deleted or
silently overwritten.

Running a saved item restores conditions into the existing visual builder and
displays its name. Further filter edits are temporary and are labeled in the
title. **Save Changes** explicitly replaces that item's definition using its
revision. **Save As** creates an independent record. Metadata editing preserves
the stored definition. Concurrent revisions reject stale updates/deletes.
Unsaved detail changes prompt before panel dismissal. Applied saved conditions
are restored on reload; uncommitted temporary edits are not a saved definition.

Use **Make smart collection** or choose Smart collection when saving. Collections
appear in navigation and evaluate current eligible records when opened or
refreshed. They store criteria, never a materialized member list. A cover is
optional: select one registered photo in the gallery before opening details and
choose **Use selected photograph**. Covers reference its stable file-record UUID.
Deleting a saved item or collection deletes only its definition; audit snapshots
remain and people/photographs are kept.

## Contract and API

All routes below are under `/studio/saved-searches` and require `profile=fixture`.
Responses use the existing `ok`/`data` envelope.

- `POST /migrate`: explicit additive fixture preparation.
- `GET ?kind=saved|smart&offset=0&limit=48`: metadata-only list, ordered by pin,
  favorite, name and UUID. Limit is 1–60, offset at most 100,000. Covers are joined
  in the same query; definitions are fetched only when needed.
- `POST /`: create a record with `name`, optional `description`, `kind`,
  `favorite`, `pinned`, `cover_uuid` and `definition`.
- `GET /{search_uuid}`: metadata and complete serialized definition.
- `PUT /{search_uuid}`: complete replacement plus required current `revision`.
- `DELETE /{search_uuid}?revision=N&confirm=true`: confirmed, revision-checked
  deletion. HTTP 409 means reload before retrying; automatic retries are unsafe.
- `GET /{search_uuid}/run?offset=0&limit=48`: validate the stored version and
  evaluate through existing Studio queries, filtering before pagination. No
  mandatory total count or complete member materialization is performed.

Minimal example:

```json
{
  "name": "Synthetic tall profiles",
  "description": "Manually entered fixture attributes",
  "kind": "smart",
  "definition": {
    "version": "studio.saved.v1",
    "target": "people",
    "attributes": {
      "version": "studio.attributes.v1",
      "target": "people",
      "person": {"type":"attribute","field":"height","op":"min",
                 "values":[180],"unit":"cm"}
    }
  }
}
```

Definitions (maximum 256 KB) contain the existing gallery search model,
allowlisted base filters, People filter options, structured attribute scopes and
sort direction. They retain nested AND/OR/exclusion logic, units, image
classifications, inherited result scopes, stored references/packets and supported
gallery sorting. People retain the existing alphabetical order. Unsupported
versions/types fail with HTTP 422. Attribute keys are checked on save and run;
catalog-specific legacy field validation also runs through the existing search
executor. Outdated records are retained for repair/deletion rather than silently
converted. The browser never needs to edit JSON or SQL.

People card aliases, summaries and optional portraits now use bounded page
batches through the existing metadata helper, removing per-profile connections.
Both saved targets reuse existing gallery/People rendering and a five-second
query deadline. Full counts, manual/hybrid/nested collections, membership
overrides, exports and query interpretation are not implemented. These require
explicit versioned extensions rather than unvalidated fields in v1.

Focused checks: `python -m unittest tests.test_studio_saved_searches
tests.test_studio_saved_searches_ui`. Browser setup uses the existing handoff's
Node/Playwright and Edge variables. Synthetic screenshots remain under
`logs/runs/studio_people_phase1` outside Git. Tests cover a fresh Python process,
UI reload, complex definitions, live membership, cover identity, sorting,
revision conflicts and deletion safety.
