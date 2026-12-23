# Fixture-only person attributes API

This backend adds manual person-level attributes to the existing People identity
records. It does not run inference or enable production writes. The existing
marked-fixture guard, separate People enable switch, loopback restriction and
fixture run-area boundary apply. The People editor supports these attributes;
advanced search is not included.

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
observation with manually reviewed country attributes and integrating attribute
search are future work. Numeric indexes for custom attributes retain their input
unit; future filters must compare matching units or define a conversion policy.
Range terms use ordinal zero for the minimum and one for the maximum.
