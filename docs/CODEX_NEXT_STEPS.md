# Codex handoff for Fifty One Fifty

Prepared December 13, 2026. Copy **one** block per task. Start with the
gallery prompt in the Windows workspace used to launch the affected gallery.
The database investigation is independent. Do it before planning any
production reconciliation. The character exercise can run in a separate
session without gallery work. These prompts do not authorize production changes.

## Gallery dropdown

```text
Work on the existing Fifty One Fifty gallery used on Windows. Restore or
verify the stationary search bar and collapsible filter dropdown. Complete
this narrow fix, test it and leave the diff for review.

Use the existing G:\Programs\fifty_one_fifty project home for new local
outputs. Keep this task's screenshots, reports and test evidence together
under logs\runs\<run-id>\ and report the full path. Follow the local
workspace layout and configured runs root. Keep source edits in the active
checkout. Do not create a second Studio or move existing project files.

1. Check the repo, branch, HEAD, worktrees, status and local changes. Preserve
   unpublished edits. Read AGENTS.md, PROJECT_STATE.md, docs/CONTEXT_INDEX.md
   and docs/DESKTOP_PRODUCT_PLAN.md. Fetch origin/main without switching,
   merging, resetting, stashing or overwriting work. If the desktop rules
   are missing locally, read the versions from origin/main with git show.
   The baseline containing the desktop rules is 26769fd4. If offline, use
   available local evidence and report the gap.
2. Trace the user's launcher to the gallery entry point and match the
   reported behavior. Desktop describes the Windows experience. It does
   not require a particular framework. If the browser-based Studio is the
   affected gallery, fix it there. Target PySide6/Qt only when that is the
   affected interface. If both exist, use the launcher and reproduction
   evidence to disambiguate. Ask only if the target remains unclear.
   Inspect the relevant controls, state, handlers, tests and local diffs.
   Identify any separate checkout before editing. Stay within the authorized
   workspace. Do not port the UI, change both clients or build a new gallery.
3. Reproduce the regression on synthetic data. Add or update a focused UI
   test. Make the smallest compatible correction. Keep the search bar fixed
   while the photo grid scrolls. Keep the dropdown trigger visible at narrow
   widths. Advanced filters open below it in a sliding, collapsible panel.
   Do not add a permanent row of controls. Keep newer options and working
   search paths. If behavior is already correct, retain it and close test gaps.
4. Verify click and keyboard access, Escape and outside dismissal, focus
   return, retained filter values, explicit reset, grid scroll, resizing,
   display scaling where available and search with AI providers disabled.
   Verify existing selection, sorting, filters and reference entry points
   still work. Keep validation and coverage limits. Record any reproducible
   sort exceeding five seconds or missing UUID display separately. Do not
   expand this fix to unrelated backend changes.
5. Use isolated fixtures and disable production probes. No production DB
   or images, file moves, UUID changes, new dependencies, model jobs,
   character features, commits or pushes. Run the relevant tests and inspect
   the final diff. Supply synthetic before/after screenshots if feasible.
   Report root cause with evidence, changed files, commands, pass/fail,
   untested Windows behaviors and the smallest next task.
```

## Windows test investigation

[Windows CI on 26769fd4](https://github.com/Amp804/fifty-one_fifty-/actions/runs/49175234504/job/151275090564)
and [the run on parent fb330ed0](https://github.com/Amp804/fifty-one_fifty-/actions/runs/42966536687)
both failed the same assertion. Neither failure by itself
proves data corruption or a timing-only problem.

```text
Investigate one Windows CI failure on the exact failing revision 26769fd4
or a verified equivalent. Report differences if the current checkout differs.
Follow repository startup instructions and preserve local work. Use only
synthetic fixtures with LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1. No production
connections, apply operations on real data, metadata edits, commits or pushes.

In tests/test_asset_identity_schema_reconciliation.py, reproduce
test_concurrent_writer_cannot_commit_inside_protected_boundary. Both 26769fd4
and fb330ed0 returned recovery_required where the test expected reconciled.
Trace the failing phase, result reason, writer lock lifetime, commit ordering,
post-commit verification and recovery decision. Capture deterministic evidence
with events or barriers in isolated tests if needed. Compare isolated repeated
runs with the full module. Determine whether the test, implementation or
environment explains the failure. Do not weaken assertions, skip the test,
extend sleeps, suppress recovery or relax transaction guarantees to turn CI green.

Make this a diagnosis-only task. Return reproduction commands, observed counts,
the smallest justified correction, regression tests, uncertainty, and whether
the issue affects any planned operation. Keep it separate from gallery changes.
```

## Character preparation

This new example is a sketch for an in-memory test. It is independent of
production identifiers and does not define a database schema. A missing
measurement stays unknown. Camera angles describe the camera around a
stationary subject.

```json
{
  "character_uuid": "8a64c736-47bc-4e91-b99d-26fffab02061",
  "revision": 1,
  "origin": "synthetic_fixture",
  "reference_ids": ["front-a", "three-quarter-b"],
  "traits": {
    "face_elongation": {"value": 0.72, "scale": "demo-v1"},
    "eye_spacing": {"value": null, "reason": "unmeasured"}
  },
  "shots": [
    {"reference_id": "front-a", "camera_yaw_deg": 0, "pose": "neutral"},
    {"reference_id": "three-quarter-b", "camera_yaw_deg": 45, "pose": "neutral"}
  ]
}
```

```text
Read the repository startup files, docs/CHARACTER_GENERATION_ROADMAP.md and
the synthetic example under Character preparation in docs/CODEX_NEXT_STEPS.md.
If missing locally, read them from fetched origin/main without changing branches.
Preserve local work. Build an isolated, fixture-only proof of concept using
Python 3.11 standard library and existing test conventions. Keep the prototype
under tests. No application integration, database, real photos, model calls,
dependencies, GPU, schema changes, commits or pushes.

Start with one invented character and two camera views. Keep character UUID,
revision, reference IDs, underlying geometry and shot settings distinct.
Demonstrate a third view without changing identity. Add a revised profile
without mutating the old version. Round-trip through JSON. Model dummy feature
references with model, revision, crop, pooling, dimensions and preprocessing.
Verify missing measurements stay unknown, mismatched embeddings cannot be
compared, rejected views cannot silently become approved and synthetic outputs
keep their parent reference and revision. Do not claim generated images or
real feature accuracy. Run focused tests. Report the example, results, gaps
and what a later authorized read-only coverage audit would need to check.
```
