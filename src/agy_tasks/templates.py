"""Dynamic Markdown templates for AGENTS.md and ~/.gemini/tasks/README.md."""

from __future__ import annotations

import os
from pathlib import Path


def _display_path(path: Path) -> str:
    """Render a path cleanly for the current platform."""
    return str(path.expanduser().resolve())


def render_dispatcher_agents_md(home_dir: Path, tasks_root: Path) -> str:
    """Render a concise, OS-accurate AGENTS.md dispatcher guide."""
    resolved_home = _display_path(home_dir)
    resolved_tasks = _display_path(tasks_root)
    completed_dir = _display_path(tasks_root / "completed")
    failed_dir = _display_path(tasks_root / "failed")
    logs_dir = _display_path(tasks_root / "logs")
    example_repo = (
        str((home_dir / "projects" / "my-repo").resolve())
        if os.name == "nt"
        else str((home_dir / "projects" / "my-repo"))
    )

    return f"""# Background Task Queue Dispatcher (`agy-tasks`)

This workspace is configured to delegate autonomous background tasks to the local `agy-tasks` watcher.

## Anti-Recursion Guardrail

**CRITICAL:** If `GEMINI_TASK_WORKER=1` is set in your environment, you are **already** running as an autonomous background worker.
- Execute your assigned task directly to completion.
- Do **NOT** write new task files into `{resolved_tasks}` or recursively dispatch sub-tasks.

## Checking & Starting the Watcher

Before dispatching tasks, verify the watcher daemon is running:

```bash
agy-tasks status
```

If it reports `STOPPED`, start it in the background:

```bash
agy-tasks start
```

## Dispatching a Task

Write a Markdown file (`<slug>.md`) into `{resolved_tasks}`. If assembling a spec incrementally via shell scripts, write to `_<slug>.md` (or `<slug>.tmp.md`) first and atomically rename to `<slug>.md` when complete (`README.md`, `.*`, `_*`, `*.tmp.md`, and `*.partial.md` are ignored by the watcher).

### Task Specification Template

```markdown
---
title: Short descriptive title
id: unique-task-slug
runner: agy
repo: {example_repo}
base_ref: HEAD
timeout: 1800
sandbox: false
skip_permissions: false
# pass_env:
#   - ANTHROPIC_API_KEY
---

# Objective

Describe the exact goal, constraints, and verification steps.
```

### Frontmatter Reference

| Key | Default | Description |
| --- | --- | --- |
| `title` | First `# Heading` or filename | Human-readable task title |
| `id` / `slug` | Filename stem | Slug used for run directory & git branch `task/<run_id>` |
| `runner` / `agent` | `agy` | Registered runner backend (`agy`, `claude`, `codex`, `gemini`) |
| `repo` / `repository` | *(none)* | Git repository path; creates an isolated `git worktree` when set |
| `base_ref` / `branch` | `HEAD` | Base ref for the isolated git worktree |
| `add_dirs` | `[]` | Extra directories to grant access to (`--add-dir`) |
| `pass_env` | `[]` | Explicit host environment variables to forward to the worker |
| `model` | *(runner default)* | Optional model override |
| `effort` | *(runner default)* | Optional reasoning effort override |
| `timeout` | `1800` | Max runtime in seconds |
| `sandbox` | `false` | Enable runner sandbox mode |
| `skip_permissions` | `false` | Opt in (`true`) to bypass interactive runner permission checks |

## Inspecting Results

- Completed summaries: `{completed_dir}`
- Failed summaries: `{failed_dir}`
- Execution logs: `{logs_dir}`
- Home directory: `{resolved_home}`
"""


def render_tasks_readme_md(tasks_root: Path) -> str:
    """Render the queue directory README.md."""
    resolved_tasks = _display_path(tasks_root)
    return f"""# `agy-tasks` Queue Directory

Queue root: `{resolved_tasks}`

## Directory Layout

- `{resolved_tasks}/<task>.md` — Drop pending Markdown task specs here (`README.md`, `.*`, `_*`, `*.tmp.md`, and `*.partial.md` are ignored).
- `processing/` — Tasks currently claimed and executing (tracked with `.worker.json` PID leases).
- `completed/` — Archived `<run_id>.md` specs and `<run_id>.result.md` reports for succeeded tasks.
- `failed/` — Archived `<run_id>.md` specs and `<run_id>.result.md` reports for failed or timed-out tasks.
- `runs/` — Isolated per-task working directories (`git worktree` or standalone `git init` sandbox).
- `logs/` — Daemon log (`watcher.log`) and per-task execution logs (`<run_id>.log`).

## Common Commands

```bash
agy-tasks init                  # Initialize queue directories and README
agy-tasks start                 # Start detached background watcher
agy-tasks status                # Show daemon status and queue counts
agy-tasks status --json         # Machine-readable status output
agy-tasks logs -n 100           # Tail watcher.log
agy-tasks run-once              # Drain current queue in foreground and exit
agy-tasks restart               # Gracefully stop active workers & watcher, then start fresh
agy-tasks stop                  # Gracefully stop active workers & background watcher
```

## Example Task File

Create `{resolved_tasks}/example-task.md`:

```markdown
---
title: Example autonomous task
id: example-task
runner: agy
timeout: 1800
skip_permissions: false
---

# Objective

Summarize the repository structure and run the unit test suite.
```
"""
