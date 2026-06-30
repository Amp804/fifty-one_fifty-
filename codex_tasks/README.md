# Codex Task Queue

`NEXT_CODEX_TASK.md` at the repository root is the permanent entry point.

## Fast workflow

1. Ask ChatGPT to write or replace the next Codex task in the repository.
2. In Codex, say:

   `Read NEXT_CODEX_TASK.md and do the queued task.`

3. Codex reads the permanent project rules and only the task-specific context named by that prompt.
4. After completion, archive the finished prompt under `codex_tasks/archive/` and reset `NEXT_CODEX_TASK.md` to no queued task.

## Rules

- Keep only one active task in `NEXT_CODEX_TASK.md`.
- Do not place permanent architecture or safety rules in an individual task; those belong in `AGENTS.md`.
- Every task should define scope, allowed files, forbidden operations, required reading, tests, acceptance criteria, stop point, and completion report.
- Broad repository or production-data inspection must be explicitly authorized by the queued task.
- Production writes, source-image changes, migrations, EXIF writeback, and file moves require their established dry-run and confirmation protections.

The archive is project history, not mandatory reading for future tasks.
