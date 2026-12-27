# Development history and technical debt

Maintained handoff, reviewed 2026-12-26. Findings below describe source and
synthetic tests, not a new production audit. Older reports describe their dated
environment and must not be treated as current measurements.

## Branches and milestones

Repository: private `Amp804/fifty-one_fifty-`. At review, remote `main` was
`64da4a0`; local `main` was older (`475f44e`). Do not use local main as the
comparison baseline without fetching. No main merge is part of this handoff.

`integration/studio-main` ends at `8b08193` and is an ancestor of
`feature/studio-people-phase1`. The latter ended at `3bb2db0` before this
documentation update. Before publication, integration had nine commits absent
from origin; People had those nine plus twelve more. Publish these maintained
branches, not every historical `codex/*` branch. Many remote topic branches are
historical work already integrated into main.

| Commit | Development milestone |
| --- | --- |
| `47265f5` | Read-only UUID lookup tolerates verified additional mutation guards |
| `21bc09d`, `d151a4d` | Versioned browser Studio, fixture tools, search tests and keyboard inspector action |
| `ea2eb81` | Batch page metadata and bound query growth |
| `0484e4b` | Manual library scan and read-only reconciliation review |
| `a8d2902` | Reuse verified-backup sidecar cleanup correction |
| `5aa10e6` | Guarded v2 fixture file-operation integration |
| `9b14102`, `8b08193` | Batch move-preview identities/hashes, then history/destination lookups |
| `1c5435b`, `ab97e6b` | Unnamed People support and future architecture roadmap |
| `0921b6d`, `62ca1a2` | Fixture identity editing, UUIDs and reviewed image associations |
| `ce982ce`, `45db943`, `df2fbb0` | People presentation, profile editor and assignment panels |
| `d20bbc8` | Persistent fixture launcher/search repair |
| `da6b994` | Gallery display preferences and People filter foundation |
| `7f89980` | Independent manual image classifications |
| `82547b5`, `3bb2db0` | Manual person attribute backend and editor |

Use `git log --reverse origin/main..feature/studio-people-phase1` for the full
development sequence. Milestones indicate implementation, not production approval.

## Architecture and active entry points

SQLite is authoritative. `api/app.py` creates the FastAPI service and mounts
Studio at `/studio`; `tools/service.py` supplies the command-line entry point.
The browser uses packaged HTML/CSS/plain JavaScript in `studio_web/`, with
separate search, moves, scans, profile, assignment and attribute modules.
`studio.py` supplies read models; `studio_search.py` compiles Studio filters
and compatible vector searches. API routers delegate to service modules.

The read-only Track A search/export/tool APIs and the older FiftyOne plugin are
parallel clients, not a second authoritative catalog. The plugin is a read-only
scaffold; browser Studio is the active desktop development surface. Optional
inference uses `studio_inference.py` and a separate `studio_worker.py`; it is
unnecessary for the synthetic People demonstration. Manual catalog search must
remain usable without models. The API title still says read-only even though
guarded fixture routes are mounted: review this documentation mismatch.

## Database, identity and write boundaries

Internal `files.file_id` and `identities.identity_id` remain integer keys.
`asset_id`/file-record UUID identifies a registered file, not automatically a
cross-copy logical asset; see [identity semantics](IDENTITY_SEMANTICS.md).
Person UUIDs identify profiles independently of display names. Existing
`file_identity_links` connect file and person keys; paths and aliases are not
relationship identifiers. Suggested, rejected and confirmed associations remain
distinct; optional face links do not imply ownership of every detected face.

People edits reuse `identities`/`identity_aliases` with additive UUID and history
fields. Attribute definitions, current assertions, terms and history retain raw
input, normalization and provenance. Missing differs from explicit unknown;
height normalizes to centimeters. Classification belongs to the image, not its
people. Reviewed values are not inferred from photos or names.

People, association, classification and attribute writers require explicit
fixture profile, enable switch, marked disposable config/catalog and containment
inside the designated People run area. They reject production targets. The
launcher disables fixture physical file operations. Profile/alias calls and
attribute calls are separate transactions; only the attributes within one update
are atomic together. A partial profile save is therefore possible and reported.

The repository also contains separately controlled production workflows for
registration, hashes, identity/checkpoint installation, backups and managed
moves. Their presence does not authorize using them through this demonstration.
Older state reports describe bounded production pilots; this publication did not
open production databases or media. Production People migration remains pending.

## Performance: verified changes and remaining questions

Verified in source/tests: `ea2eb81` replaces per-card metadata enrichment with
page batches. `test_studio_enrichment.py` compares legacy and current output and
checks query growth across 1, 48 and 60 results. `9b14102` and `8b08193` batch
identity/hash and move-history/destination reads in `studio_file_operations.py`.
Association preview loads selected images, people, links and revisions in
batches, within bounded requests, rather than opening one connection per image.

Historical face-search timings in `PHASE_2_IMPLEMENTATION_REPORT.md` predate
subsequent batching; they are not current benchmarks. Stable ranking, candidate
caps and shared Track A validation are covered in the existing search docs.

Remaining costs: guarded moves still resolve/validate files, inspect namespaces,
hash content and prepare verified backups. Batching SQL does not remove these
costs. Quantifying the dominant current bottleneck requires phase timings on a
separately authorized workload; no production benchmark was run here. Repeated
schema/fixture checks and read connections are visible in service composition;
their aggregate cost is suspected, not measured. Do not remove integrity checks
merely because they look repetitive.

## Incomplete work, overlap and simplification opportunities

- Universal attribute search, same-person group-photo predicates, custom
  definition management UI, profile merge/split, representative references,
  automated recognition and recovery exports remain future work. API custom
  definitions exist; that does not imply a complete management interface.
- Legacy country observations are separate from manually reviewed attributes;
  migration deliberately does not promote them. Custom numeric units require a
  consistent future filter policy. See the attribute API documentation.
- v1 and v2 checkpoint code and Studio managed-move adapters coexist. They have
  schema-specific compatibility roles; consolidate only after mapping callers,
  recovery formats and production dependencies. They are not proven redundant.
- Track A and Studio have overlapping filter/search models. A shared predicate
  layer may reduce divergence; review ordering, pagination and schema coverage
  before attempting replacement. The clients currently have different contracts.
- Several JavaScript/service modules use dense one-line code; improve structure
  opportunistically around actual fixes. Avoid a broad rewrite during feature work.
- Windows paths, fixed fixture containment and browser dependencies are the main
  reproducibility debt. Introduce a reviewed configurable disposable-root policy
  rather than weakening production rejection to make another machine work.

## Development efficiency and review priorities

Commit history shows successive increments in the same People editor and tests,
not evidence of multiple competing People catalogs. Separate identity,
association, classification and attribute transactions reflect distinct contracts.
Their shared request/fixture plumbing is a candidate for consolidation with
explicit compatibility tests. Repeated investigations, duplicate implementations
or wasteful safeguard cost cannot be quantified from commit titles alone.

Prefer a short task handoff naming baseline commit, active modules, completed
checks and one focused acceptance command. Reuse the persistent fixture and
existing test harness. Run the relevant browser/API tests once after the final
change; repeat only for failures or changed behavior. Avoid full production
inventories and full-suite reruns for narrow UI/documentation work. No token,
credit or monetary cost data is available or estimated here.

Review priority: (1) fixture/production isolation and additive migration safety;
(2) stale-preview/reversal semantics and partial profile saves; (3) identity
meaning and existing read compatibility; (4) query counts and expensive file
validation phases; (5) portability and shared search contracts. Preserve verified
backup and recovery semantics throughout simplification.

## Reproduce without production data

With authorized GitHub access, clone and select People:

```powershell
git clone https://github.com/Amp804/fifty-one_fifty-.git
Set-Location fifty-one_fifty-
git switch feature/studio-people-phase1
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[test]'
```

Python dependencies are declared in `pyproject.toml`: FastAPI, Uvicorn, NumPy,
Pillow and test extra `httpx2`. Versions are not locked; reproducing the exact
owner environment is not guaranteed. Tests also need Node.js, `playwright-core`
resolvable through Node (for example an external install plus `NODE_PATH`) and
an installed Chromium/Edge executable. Optional model environments are separate.

On the owner's existing Windows layout, double-click
`tools\launch_people_fixture.bat`. It starts the core Python service, waits for
readiness and opens `/studio?profile=fixture`; keep its window open. It preserves
`logs\runs\studio_people_phase1\people_editor_demo` under the project home,
initializes all four additive People migrations and safely identifies reusable
instances. Close the window to stop its server. Do not delete the fixture to
upgrade it. Right-click a People portrait (or use its accessible menu) to edit;
use selected photos' assignment action for reviewed associations.

For an alternate Python executable use:

```powershell
.\tools\launch_people_fixture.bat -Python "$PWD\.venv\Scripts\python.exe"
```

**Portability limitation:** this option changes Python, not the fixed run-area
policy. Another Windows machine must provide the designated
`G:\Programs\fifty_one_fifty\logs\runs\studio_people_phase1` directory with
write permission. The default Python is also machine-specific. There is no
supported arbitrary-directory People fixture mode yet. Never point the launcher
at production config. See [People API](STUDIO_PEOPLE_FIXTURE_API.md) and
[attributes API](STUDIO_PERSON_ATTRIBUTES_FIXTURE_API.md).

Focused validation from repository root, using the prepared environment:

```powershell
$env:PYTHONPATH = 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:TEMP = 'G:\Programs\fifty_one_fifty\logs\runs\studio_people_phase1'
$env:TMP = $env:TEMP
$env:STUDIO_TEST_SCREENSHOTS = $env:TEMP
# Set NODE_PATH to the external node_modules containing playwright-core.
$env:STUDIO_TEST_CHROMIUM = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
python -m unittest tests.test_studio_person_attributes_ui tests.test_studio_people_editor_ui tests.test_studio_people_assignment_ui tests.test_studio_person_attributes tests.test_studio_enrichment tests.test_studio_v2_lookup
```

Browser tests skip without the browser variable; a skipped run is not browser
verification. All fixture outputs/screenshots stay outside Git. Publication
review inspected all 167 outgoing blob versions plus the People tip: no new
binary/media/database artifacts or detected secrets. The pre-existing tracked
synthetic SQLite fixture is unchanged from remote history. Automated scans do
not guarantee absence of every possible secret; no raw conversation or private
evidence is included in this handoff.
