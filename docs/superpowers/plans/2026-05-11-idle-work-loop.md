# Idle Work Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `hermes idle run` so Hermes starts autonomous project/self-improvement work after the computer is idle for 5 minutes and interrupts the agent when the user returns.

**Architecture:** Put the behavior in a focused `hermes_cli.idle` module with injectable idle sensor, sleep function, and agent factory so tests do not touch the OS or LLM APIs. The top-level CLI only wires argparse to `idle_command`.

**Tech Stack:** Python 3.11, pytest, Windows `GetLastInputInfo` via `ctypes`, existing `AIAgent.interrupt()` and runtime-provider resolution.

---

### Task 1: Idle Loop Core

**Files:**
- Create: `hermes_cli/idle.py`
- Test: `tests/hermes_cli/test_idle.py`

- [ ] **Step 1: Write failing tests**

Add tests for:
- `parse_duration_seconds("5m") == 300`
- a fake idle sensor triggers exactly one agent run when idle reaches the threshold
- a fake active-user signal calls `agent.interrupt("User returned...")`

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/hermes_cli/test_idle.py -q`
Expected: FAIL because `hermes_cli.idle` does not exist.

- [ ] **Step 3: Implement minimal idle module**

Create:
- `parse_duration_seconds`
- `get_system_idle_seconds`
- `IdleWorkLoop`
- `build_idle_work_prompt`
- `idle_command`

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/hermes_cli/test_idle.py -q`
Expected: PASS.

### Task 2: CLI Wiring

**Files:**
- Modify: `hermes_cli/main.py`
- Test: `tests/hermes_cli/test_startup_plugin_gating.py`

- [ ] **Step 1: Write failing CLI registration test**

Extend the startup plugin gating test expectation by adding the top-level `idle` command to `_BUILTIN_SUBCOMMANDS` parity through actual parser registration.

- [ ] **Step 2: Run targeted parser test**

Run: `python -m pytest tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_covers_every_registered_subcommand tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_has_no_phantom_entries -q`
Expected: FAIL until `idle` is wired consistently.

- [ ] **Step 3: Wire argparse**

Add `idle` to `_BUILTIN_SUBCOMMANDS` and register:
- `hermes idle run`
- `--after` default `5m`
- `--poll` default `5s`
- `--once`
- `--prompt`
- `--workdir`

- [ ] **Step 4: Run parser test**

Run the same parser test. Expected: PASS.

### Task 3: Verification

**Files:**
- All files above

- [ ] **Step 1: Run targeted tests**

Run: `python -m pytest tests/hermes_cli/test_idle.py tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_covers_every_registered_subcommand tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_has_no_phantom_entries -q`
Expected: PASS.

- [ ] **Step 2: Inspect diff**

Run: `git diff -- hermes_cli/idle.py hermes_cli/main.py tests/hermes_cli/test_idle.py docs/superpowers/plans/2026-05-11-idle-work-loop.md`
Expected: only scoped idle-loop changes.

### Task 4: Windows Autostart

**Files:**
- Modify: `hermes_cli/idle.py`
- Modify: `hermes_cli/main.py`
- Test: `tests/hermes_cli/test_idle.py`

- [ ] **Step 1: Write failing autostart tests**

Add tests that prove:
- the generated `.cmd` wrapper runs `python -m hermes_cli.main idle run`
- install creates a Windows `ONLOGON` Scheduled Task and starts it
- if `schtasks` is denied, install writes a Startup-folder fallback launcher
- uninstall ends/deletes the task and removes generated scripts

- [ ] **Step 2: Run tests to verify red state**

Run: `uv run --frozen --extra dev pytest tests/hermes_cli/test_idle.py -q`
Expected: FAIL until autostart helpers exist.

- [ ] **Step 3: Implement autostart helpers**

Implement `build_idle_task_script`, `install_idle_autostart`, `uninstall_idle_autostart`, `print_idle_autostart_status`, and the Startup-folder fallback in `hermes_cli/idle.py`.

- [ ] **Step 4: Wire CLI commands**

Register:
- `hermes idle install --after 5m --workdir <path> [--prompt ...] [--no-start]`
- `hermes idle uninstall`
- `hermes idle status`

- [ ] **Step 5: Verify**

Run: `uv run --frozen --extra dev pytest tests/hermes_cli/test_idle.py tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_covers_every_registered_subcommand tests/hermes_cli/test_startup_plugin_gating.py::test_builtin_set_has_no_phantom_entries -q`
Expected: PASS.
