# Repository Guidelines

## Project Overview

`jirawarrior` (`jw`) is a macOS terminal overview of the current user's open Jira Server/Data Center issues. Unread markers are local. It is neither a general Jira editor nor a Taskwarrior integration.

## Architecture & Data Flow

- `__main__.py` reads private configuration and passes a `Jira` client to `app.Overview`. In `core.py`, `Jira.snapshot()` fetches and validates a complete snapshot; `State` tracks markers per instance and user. Keep state writes locked and atomic. Persist IDs and markers, not issue text or credentials; never reset corrupt state silently.
- `session.py` owns asynchronous operations. `ReviewSession` publishes frozen `ReviewView` values via `dataclasses.replace` and a change callback. Render that view rather than duplicating operation flags in widgets. Keep the last good snapshot on refresh failure; cancel and await background work before releasing the profile lock.
- `view_plan.build_plan` groups, sorts and filters rows without widgets or I/O. `presentation.py` owns tables, focus and activation; `app.py` connects actions to the session. Pass the exact displayed `Issue` on activation and acknowledge it only after a successful browser handoff.

## Key Directories

- `src/jira_overview/`: application package. Keep theme and interval preferences in `themes.py` and `settings.py`, separate from review history.
- `tests/`: behavior tests; `tests/support/` holds shared fixtures. `scripts/` contains the verification runner and installed-tool maintenance, not application code.

## Development Commands

```sh
uv sync --frozen --python 3.12
uv run --frozen jirawarrior           # Run this checkout; Taskfile.yml launches the installed tool
uv run --frozen jirawarrior --check   # Live GET check; no UI or baseline writes
uv run --frozen pyright               # Requires Node.js on PATH
uv build                              # Build distribution artifacts
```

## Code Conventions & Common Patterns

- Match the surrounding Python: four-space indentation, `snake_case` functions/modules, `PascalCase` classes. No dedicated formatter or linter is configured. Keep user-facing messages in Russian; translate expected API failures into `OverviewError` without exposing tokens or response bodies.
- Inject the Jira client, state directory and async browser callable rather than reaching for globals. Keep network and browser work off the Textual input path.
- The only Jira write is a user-initiated add of one eligible issue to an active sprint. Recheck eligibility before posting and verify membership by GET afterward. Reconcile an unknown outcome by reading, never by blindly repeating the POST.

## Important Files

Use `README.md` for setup, behavior and release checks, `GLOSSARY.md` for domain terms, and `config.example.toml` for the private TOML schema. `token_env` names an environment variable; it is not the PAT itself.

## Runtime/Tooling Preferences

Keep code compatible with Python 3.11+; development uses 3.12. `pyproject.toml` defines the CLI entry points, pinned Textual/httpx dependencies, Hatchling build and Pyright settings. Use `uv.lock` with frozen commands for reproducible environments.

## Testing & QA

- Run the affected module with `uv run --frozen python -B scripts/verify.py profile session` (replace `session` with the suffix of `tests/test_*.py`). Use `unittest` or `IsolatedAsyncioTestCase`; reuse `support/items.py` for pure plans, `support/jira.py` for loopback HTTP, and `support/overview.py` for Textual Pilot, temporary state and intercepted browser calls. No live Jira or browser in automated tests.
- `uv run --frozen python -B scripts/verify.py fast` runs the pre-commit/CI subset. Before advancing `main`, the integrator runs `uv run --frozen python -B scripts/verify.py full` on the exact clean outgoing commit (macOS, `lsof`, `ps`, Go Task). Neither `fast` nor `--check` substitutes for `full`.
- Follow the sequence in [Разработка и проверки](README.md#разработка-и-проверки). Before the local fast-forward of `main`, run `uv run --frozen python -B scripts/verify.py verify-full "$attempt_id"` with the ID printed by the most recently started `full` attempt. Proceed only if it verifies a PASS for that attempt on the same clean SHA, worktree and environment. This checks the receipt without rerunning tests.
- Keep the same effective Git environment through the fast-forward and push to `main`. If it changes, rerun `full` before proceeding. If pushing from another worktree, run both `full` and `verify-full` there, even for the same SHA. When working remotely, prefer a single SSH session for the entire sequence.

## Updating `jw` on the MacBook

- After publishing application changes to `main`, or when asked to update `jw`, update this project's installed `uv` tool without asking again. Respect explicit user limits. Confirm the full published target SHA and the installed SHA first. If they match, leave the installation and processes alone. Documentation-only changes never justify closing `jw`.
- If shutdown is necessary, close only the user's `jw` or `jirawarrior` processes from this exact installation. Immediately recheck each PID's start time, owner and command path before sending it **one** `SIGINT`. Wait for exit and confirm the installation is idle. On ambiguity, refusal or failure to exit, stop and report; never signal other processes or force shutdown.
- Follow `README.md` (“Обновление установленной команды по точному SHA”) and use `scripts/update_uv_tool.py` for checks and bounded recovery. Report success only when it verifies the target SHA in the final installation. Do not contact live Jira or relaunch the app in the user's terminal.
