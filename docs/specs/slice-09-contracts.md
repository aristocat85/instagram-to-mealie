# Slice 9 Contract Specification: Reset `FAILED_PERMANENT` Posts

This specification is the binding contract for **Slice 9**.
- **Agent A (Test Writer)** writes failing tests in `tests/` against these exact contracts.
- **Agent B (Implementer)** implements `src/`, `scripts/`, and docs to satisfy all tests, `ruff`, and `mypy --strict`, without modifying `tests/`.
- **Agent C (Refactorer)** improves `src/` and `scripts/` quality while keeping all tests untouched and passing.

---

## 1. Scope & Files

Additions / updates:
- `src/instagram_to_mealie/state/sqlite_store.py` — add `reset_failed_permanent(self) -> int`
- `src/instagram_to_mealie/cli.py` — add `reset-failed` subcommand (`--sqlite-path` optional override)
- `scripts/reset_failed_permanent.py` — executable standalone wrapper script delegating to `reset-failed`
- `README.md`, `homeassistant/DOCS.md` — document the reset command & script

---

## 2. `SqliteStateStore.reset_failed_permanent(self) -> int`

- Checks open connection via `_require_open_conn()`.
- Transitions all rows with `status == PostStatus.FAILED_PERMANENT` back to:
  - `status = PostStatus.PENDING`
  - `retry_count = 0`
  - `last_error = None`
  - `next_retry_at = None`
  - `updated_at = now_utc`
- Leaves all rows in `PENDING`, `PROCESSING`, `PROCESSED`, `SKIPPED_NO_RECIPE`, and `FAILED` completely unchanged.
- Returns the number of reset rows (`0` if none).

---

## 3. CLI Subcommand `reset-failed` (`cli.py`)

Parser:
- Subcommand `reset-failed` with optional `--sqlite-path PATH` (`type=Path`, `default=None`).
- Global flags (`--options-path`, `--env-file`, `--no-env-file`) continue to work as usual.

Behavior:
- If `--sqlite-path` is provided: uses that path directly without requiring `load_settings(...)`.
- Otherwise: loads settings via `_load_settings_or_report(args.options_path, env_file)` (returning `1` on `ConfigError`) and uses `settings.resolved_sqlite_path`.
- If the resolved SQLite path does not exist (or is not a file): prints a clear message to `stderr` and returns `1` without creating an empty database file.
- Opens `SqliteStateStore(sqlite_path)`, calls `count = store.reset_failed_permanent()`, prints `"Reset {count} FAILED_PERMANENT post(s) to PENDING."` to `stdout`, and returns `0`.
- On `StateError`: prints error to `stderr` and returns `1`.

---

## 4. Standalone Script (`scripts/reset_failed_permanent.py`)

- Executable Python script (`#!/usr/bin/env python3`, `chmod +x`).
- Exposes `main(argv: Sequence[str] | None = None) -> int`.
- Supports `--sqlite-path`, `--options-path`, `--env-file`, `--no-env-file`, and `--help` in any order by placing global CLI flags (`--options-path`, `--env-file`, `--no-env-file`) before `"reset-failed"` and delegating to `instagram_to_mealie.cli.main(...)`.
