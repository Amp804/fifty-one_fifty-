# Fixture-only person attributes API

This backend adds manual person-level attributes to the existing People identity
records. It does not run inference or enable production writes. The existing
marked-fixture guard, separate People enable switch, loopback restriction and
fixture run-area boundary apply. The People editor supports these attributes;
attribute search controls are available in the fixture People and Gallery Filters.

The persistent People fixture launcher runs the attribute migration on startup
without resetting fixture edits. For other disposable fixtures, after the People
migration, call `POST /studio/person-attributes/migrate?profile=fixture`. This
additive migration is transactional and repeatable, and is not a production
migration. The API offers:

- `GET /studio/person-attributes/definitions` (paginated).
- `PUT /studio/person-attributes/definitions/{key}` to create or edit a custom
  definition. Keys are stable lowercase identifiers. Types are `text`,
  `number`, `boolean`, `single`, `multi`, `range` and `measurement`. Optional
  `choices` apply to selection types; optional `units` apply to numeric types.
  Built-in definitions cannot be edited. A custom definition with any history
  may be relabeled but its type, choices and units cannot be changed.
- `GET /studio/person-attributes/people/{person_uuid}` (paginated) and `PUT` to
  that path with `{"changes":[...]}`. Each change contains a definition `key`,
  `state` (`known`, `unknown` or `missing`), and, for known values, `value` and
  any required `unit`. `missing` removes the current assertion; `unknown`
  persists an explicit unknown. All changes in a request succeed or fail as one
  transaction, with at most 32 attributes per request.
- `GET /studio/person-attributes/people/{person_uuid}/history` (paginated).
  Events include the previous and resulting value, operation ID, source,
  evidence and timestamp. All routes require `profile=fixture`.

The built-ins are sex, race, ethnicity, country of origin, height, build,
complexion, natural hair color and texture, head shape, eye shape, nose shape
and lip shape. Except height, built-ins accept a list of manually entered text
values; the API preserves the original input and indexes trimmed, case-folded
values. Height accepts a positive numeric value in `cm`, `m`, `in` or `ft`,
preserves the entered value and unit, and indexes its normalized value in cm.
Unknown and missing attributes have no indexed value terms.

`source` is `manual` or `reviewed`; reviewed entries require nonempty `evidence`.
No existing metadata is automatically promoted to a reviewed person attribute.
In particular, the existing `identities.country_of_origin_code` is a separate
legacy observation: migration neither imports nor changes it. Reconciling that
observation with manually reviewed country attributes remains future work.
Numeric indexes for custom attributes retain their input
unit; future filters must compare matching units or define a conversion policy.
Range terms use ordinal zero for the minimum and one for the maximum.

## Structured search

`POST /studio/search/attributes?profile=fixture` executes a read-only,
versioned contract against the same guarded disposable catalog. Production
targets are rejected before constructing the search repository. No additional
migration is needed beyond the existing People, associations, attributes and classification
migrations. Gallery results use the existing Studio browse/enrichment path.

```json
{
  "version": "studio.attributes.v1",
  "target": "gallery",
  "person_match": "same_person",
  "person": {
    "type": "group", "op": "and", "children": [
      {"type": "attribute", "field": "race", "op": "any",
       "values": ["Synthetic example A", "Synthetic example B"]},
      {"type": "attribute", "field": "height", "op": "range",
       "values": [65, 75], "unit": "in"}
    ]
  },
  "classifications": ["sfw", "unclassified"],
  "offset": 0, "limit": 48
}
```

Use `target: "people"` for profiles; returned items contain integer
`identity_id`, stable `person_uuid` and `canonical_label`. Gallery items retain
the existing Studio file contract, including file-record UUIDs. Filters apply
before stable pagination. Responses include `items`, `has_more`, `offset`,
`limit`, read-only flags and `search`, the fully serialized request. Reposting
`search` restores criteria, not a frozen snapshot of membership. There is no
saved-search persistence API yet.

`person` may be null (no person requirement). Otherwise the entire expression
must match one confirmed associated person. Group photos cannot combine one
person's race with another person's height. Group operators are `and`, `or` and
unary `not`; at most 64 nodes and six levels are allowed. A future contract can
add multiple named person scopes and distinct-person quantifiers; v1 rejects
unsupported matching modes instead of silently ignoring them. No duplicate
images are emitted when several people match.

Attribute fields are allowlisted by existing database definitions. Operators:

| Operator | Meaning |
| --- | --- |
| `exact` | One normalized value equals the supplied scalar |
| `contains` | Literal, normalized substring of a text term; `%` and `_` are literal |
| `any` | At least one selected value matches |
| `all` | Every selected value occurs on this person (additional values permitted) |
| `exclude` | None of the selected values occurs; includes missing/unknown |
| `min`, `max` | Inclusive numeric lower/upper bound |
| `range` | Inclusive numeric bounds, two values ordered minimum then maximum |
| `missing` | No current assertion, not an explicitly unknown assertion |
| `unknown` | Explicit current unknown assertion |

Text uses the existing trimmed, case-folded terms. Booleans require JSON
booleans; numeric fields require finite JSON numbers, not numeric strings.
Selection operators take 1–32 values; exact/contains/min/max take one; state
operators accept no values or units. Height accepts `cm`, `m`, `in`, `ft` and
converts query bounds to the same centimeter index as saved values. Custom
numeric fields require matching stored units; no implicit unit conversion is
claimed. Stored range fields support numeric bounds and state operators; the
whole stored interval must satisfy the requested bound (containment, not overlap).

For example, explicitly unknown hair:
`{"target":"people","person":{"type":"attribute","field":"natural_hair_color","op":"unknown"}}`.
To exclude a value while also requiring recorded information, combine `exclude`
with `not missing` and `not unknown` in an `and` group.

Image classifications remain independent. Multiple classifications use OR;
omitting the array imposes no classification restriction. Unclassified includes
images without a classification record. On People searches this means a profile
has at least one confirmed associated photo in a selected classification. `q`
reuses alias/name matching for People and filename matching for gallery. `root`
is a configured logical root identifier for gallery only.

Results are capped at 60, offsets at 100,000, and execution uses the existing
five-second read-only query deadline. Unknown versions/fields/operators/types,
incompatible units and extra properties fail with HTTP 422 and diagnostic
`detail`; fixture violations return 403, catalog/time-budget failures 503.
Contains and broad negation may scan eligible terms; they are not advertised as
full-text indexes. Equality/numeric predicates use existing term indexes.

Future manual controls, saved searches, dictionary normalizers and DSPy
interpreters can emit this same validated JSON. They must preserve original
input/provenance externally and resolve to existing definition keys/normalized
terms. Representative embedding constraints will require an explicit versioned
extension into the existing vector-search contracts. No DSPy, dictionary,
embedding, inference or saved-search dependency is introduced here.

Focused verification: `python -m unittest tests.test_structured_attribute_search
tests.test_studio_person_attributes tests.test_studio_search`. Synthetic scaling
uses 2,000 extra profiles and 120 generated photos, checks query-count growth
and records EXPLAIN plans under the existing People evidence directory.

### Fixture filter interface

Open Filters in People or All Photos. Collapsible categories use the current
attribute definitions. Attribute pickers and constrained values have searchable
suggestions; unrestricted text values are manually entered. ANY, ALL and EXCLUDE
allow adding multiple value rows. Height accepts centimeters or feet/inches;
switching units converts the entered bounds. Unknown and Missing are distinct.

Advanced conditions provides nested AND/OR groups and unary exclusion. Empty
groups are omitted; an exclusion group must contain exactly one condition or
subgroup. Category conditions and the advanced group combine using AND, bound
to the same confirmed person. Apply commits the current draft; closing Filters
retains the draft. Applied conditions persist on page reload in the existing
browser session state and have removable chips. Reset attribute filters clears
only these conditions; the existing Clear all / Clear People filters controls
also clear attribute conditions. Counts show the available page window, not an
invented full-catalog total.

Gallery predicates are passed as optional `attributes` on the existing Studio
search request (including inherited result scopes), preserving tags, folders,
sorting, filename queries and display preferences. Guarded fixture validation
runs before constructing the repository, including inherited attribute scopes.
The existing structured endpoint accepts `cards=true` for People card metadata
plus the existing `name`, `alias`, `favorite`, `pinned`, `min_photos`,
`max_photos` and `image_class` query options, applying them before pagination.
The compact default API response and contract version remain unchanged.

No new saved-search manager or interpretation dependency is introduced. Existing
gallery refinement/back navigation carries the serialized attribute scopes.
People card projection reuses the existing per-profile metadata enrichment;
batching that older path remains a performance improvement opportunity.
After updating code, restart any older fixture server before exploring the new
controls. The launcher checks availability of the new script before reusing an
instance; it never resets the persistent fixture to upgrade it.

Browser verification: `python -m unittest tests.test_studio_attribute_filters_ui`
with the browser/Node environment described in the development handoff. Requests
use real fixture endpoints; browser tests block production and inference URLs.

## Organizational custom definitions

With Studio closed, run `tools\launch_studio_workspace.bat --migrate-attributes` from the checkout when ready to upgrade an initialized organizational workspace. This command uses the offline workspace lock and verifies the catalog and workspace binding. Schema v1 is additive and repeatable. Older backups still restore as their original schema version. Run the explicit migration after restoring a pre-v1 backup to use definition management again.

For `profile=organization`, use the following additional routes under `/studio/person-attributes`.

- `POST /definitions` creates a custom definition using `key`, `label`, `kind` and the optional fields below.
- `GET /definitions/{key}` retrieves a definition including its current lifecycle flags.
- `PATCH /definitions/{key}` edits the fields sent in the request. Use `enabled` and `archived` to disable or archive a definition. Set `archived` to false to restore it. Archived or disabled fields retain existing values, history and search behavior. Profile value edits require an enabled, unarchived field.
- `POST /definitions/{key}/preview` accepts the proposed patch and returns blockers, counts of existing known and incompatible values, counts of saved searches and smart collections that reference the field, and a `preview_token`. Include the token with the same patch when changing validation rules, units, or lifecycle. Save checks the impact again inside the write transaction.

Optional metadata fields are `description`, `category`, `subcategory`, `display_order`, `enabled`, `archived`, `minimum`, `maximum`, `precision`, and `default_unit`, alongside the existing `choices` and `units`. Numeric bounds are inclusive and precision is the maximum number of decimal places. For unit fields, bounds apply in the entered unit. The default fills an omitted unit on new value entry. Search predicates keep their explicit units. Type and the existing unit contract are protected because saved filters may depend on them. Existing keys remain permanent, and built-in definitions remain protected.
