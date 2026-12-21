# Fixture-only People identity API

This is an experimental, localhost-only backend. It updates the existing
`identities` and `identity_aliases` tables; integer `identity_id` values and
file associations remain unchanged. `person_uuid` is the public identifier.
It does not enable any production mutation or migrate production.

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
& 'G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe' -m library_manager.tools.service --host 127.0.0.1 --port 8000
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
