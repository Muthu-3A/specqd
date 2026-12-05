# specqd

[![CI](https://github.com/your-org/specqd/actions/workflows/ci.yml/badge.svg)](https://github.com/your-org/specqd/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen.svg)](#)
[![Cross-Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#)

**Turn any folder into an asynchronous, multi-agent task queue.** Drop a Markdown spec into `~/.specqd/tasks/`, and `specqd` atomically claims it, spins up an isolated workspace or `git worktree`, runs a headless AI coding agent (`agy`, `claude`, `codex`, or `gemini`), and writes a structured result report with full transcripts—using zero external Python dependencies across Windows, macOS, and Linux.

---

## Architecture

```mermaid
flowchart LR
    A["Dispatcher / Editor / IDE"] -->|"Drop .md task spec"| B["~/.specqd/tasks/*.md"]
    B -->|"Atomic claim -> processing/"| C["specqd Watcher"]
    C -->|"No repo: git init -q"| D1["runs/&lt;run-id&gt;/ (Standalone)"]
    C -->|"repo: set -> git worktree"| D2["runs/&lt;run-id&gt;/ (task/&lt;run-id&gt;)"]
    D1 --> E["Headless Agent CLI\n(agy | claude | codex | gemini)"]
    D2 --> E
    E -->|"stdout/stderr"| F["logs/&lt;run-id&gt;.log"]
    E -->|"Exit 0"| G["completed/&lt;run-id&gt;.result.md"]
    E -->|"Non-zero / timeout"| H["failed/&lt;run-id&gt;.result.md"]
```

---

## 60-Second Quickstart

### 1. Install

Requires **Python 3.10+** and `git` on `PATH`. No third-party packages required.

```bash
# Using pipx (recommended for global CLI install)
pipx install .

# Or using uv
uv tool install .

# Or editable install in a local virtual environment
pip install -e .
```

### 2. Initialize the Queue

```bash
specqd init --write-agents-md ~/AGENTS.md
```

This creates `~/.specqd/tasks/` (or `$SPECQD_DIR` if set) along with its lifecycle subdirectories and optionally writes dispatcher instructions to `AGENTS.md` (defaults to `~/.gemini/AGENTS.md` when `--write-agents-md` is passed without a path).

### 3. Start the Background Watcher

```bash
specqd start --concurrency 2
```

Single-instance locking is enforced natively per OS (`msvcrt` on Windows, `fcntl.flock` on macOS/Linux), and any orphaned specs left in `processing/` after a crash are automatically recovered on startup.

### 4. Drop a Task & Check Status

```bash
# Write directly, or stage to _draft.md and rename atomically:
cp examples/01-standalone-research.md ~/.specqd/tasks/
specqd status
specqd logs -n 50
```

> **Staging tip:** `README.md`, dotfiles (`.*`), underscore-prefixed drafts (`_draft.md`), `*.tmp.md`, and `*.partial.md` are ignored by the watcher so half-written specs are never picked up early. UTF-8, UTF-16 (Windows PowerShell 5.1 default), UTF-32, and CP1252 encodings are all decoded automatically.

When finished, inspect `~/.specqd/tasks/completed/<run-id>.result.md` and `~/.specqd/tasks/logs/<run-id>.log`.

---

## Workspace & Security Isolation

Every task runs in its own directory under `runs/<run-id>/` with `GEMINI_TASK_WORKER=1` set:

- **Permission Checks Enforced by Default (`skip_permissions: false`)**: Workers honor your CLI's configured permission grants and sandboxes unless you explicitly opt in via `skip_permissions: true` in frontmatter (or `--skip-permissions` on `specqd start`).
- **Secret-Scrubbed Environment (`SAFE_ENV_VARS`)**: Workers only inherit essential OS system paths (`PATH`, `HOME`, `SystemRoot`, TLS cert bundles, etc.)—API keys, tokens, and cloud secrets in your shell are **not** leaked to workers unless explicitly listed in `pass_env: [VAR_NAME]`. Parent Antigravity IDE session tokens are always stripped.
- **Process-Tree Lifecycle**: `specqd stop` and `restart` cleanly terminate in-flight worker process trees (POSIX process groups + Windows `KILL_ON_JOB_CLOSE` Job Objects & `.worker.json` leases) and return interrupted specs to the queue only after old worker processes have exited, preventing duplicate concurrent runs.

1. **Standalone Isolated Directory** *(default when `repo:` is omitted)*
   Creates `runs/<run-id>/`, runs `git init -q` inside it, and copies the spec to `TASK_SPEC.md`. The local `.git` boundary stops upward `AGENTS.md` / `CLAUDE.md` rule discovery so the worker stays focused on its own sandbox.
2. **Git Worktree Mode** *(when `repo:` is set in frontmatter)*
   Automatically runs `git worktree add -b task/<run-id> <run-dir> <base_ref>` against your target repository. Multiple parallel workers can implement, test, and commit features on the same repository concurrently with zero index or checkout collisions.

---

## Markdown Task Spec Format

A task spec is a plain `.md` file with optional YAML frontmatter (`--- ... ---`). Plain Markdown without frontmatter works out of the box too—the first `# Heading` (or filename) becomes the task title.

```markdown
---
title: Add JSON output flag to status command
id: status-json-flag
runner: agy
repo: /path/to/my-repo
base_ref: main
model: gemini-2.5-pro
effort: high
timeout: 1800
sandbox: false
skip_permissions: true
---

# Objective

Add a `--json` flag to `my-cli status` and cover it with unit tests.
Commit your changes to the current worktree branch when tests pass.
```

### YAML Frontmatter Reference

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `title` | `string` | First `# Heading` or filename | Human-readable task title shown in logs and result reports. |
| `id` *(alias: `slug`)* | `string` | Filename stem | Slug component of `<YYYYMMDD-HHMMSS>_<slug>` run ID and git branch name. |
| `runner` *(alias: `agent`)* | `string` | `agy` (or `--default-runner`) | Agent CLI adapter: `agy`, `claude`, `codex`, or `gemini`. |
| `repo` *(alias: `repository`)* | `path` | `null` | Path to an existing git repository. Enables **Git Worktree** isolation mode. |
| `base_ref` *(alias: `branch`)* | `string` | `HEAD` | Git ref/branch to branch `task/<run-id>` from in worktree mode. |
| `add_dirs` | `list[path]` | `[]` | Extra directories granted to the worker CLI alongside the isolated run directory. |
| `pass_env` | `list[string]` | `[]` | Explicit host environment variable names forwarded into the scrubbed worker environment. |
| `model` | `string` | Runner default | Model identifier passed to the underlying agent CLI. |
| `effort` | `string` | Runner default | Reasoning/effort level forwarded to runners that support it. |
| `timeout` | `int` (seconds) | `1800` | Maximum wall-clock runtime before the worker is terminated (exit code `124`). |
| `sandbox` | `bool` | `false` | Enable runner sandbox mode when supported by the agent CLI. |
| `skip_permissions` | `bool` | `false` | Opt in (`true`) to skip interactive permission prompts (`"false"` / `false` keeps checks enabled). |

See ready-to-run specs in [`examples/`](examples/):
- [`examples/01-standalone-research.md`](examples/01-standalone-research.md) — Standalone isolated research & report generation.
- [`examples/02-git-worktree-feature.md`](examples/02-git-worktree-feature.md) — Isolated `git worktree` feature implementation & test commit.
- [`examples/03-multi-agent-fanout.md`](examples/03-multi-agent-fanout.md) — Multi-runner parallel review/implementation pattern.

---

## Multi-Agent Runners

Select a runner per task via `runner:` in frontmatter, or set a queue-wide default with `specqd start --default-runner <name>`. Binaries are resolved from the environment override first, then `~/.gemini/bin`, then `PATH`.

| Runner | Agent CLI | Binary Override Env Var |
| --- | --- | --- |
| `agy` | Google Antigravity CLI | `AGY_BIN` |
| `claude` | Claude Code CLI | `CLAUDE_BIN` |
| `codex` | OpenAI Codex CLI | `CODEX_BIN` |
| `gemini` | Gemini CLI | `GEMINI_BIN` |

Set `SPECQD_DIR` to point all `specqd` commands at a custom queue directory instead of `~/.specqd/tasks` (`AGY_TASKS_DIR` is also honored as a legacy fallback if `SPECQD_DIR` is unset).

---

## CLI Reference

| Command | Description |
| --- | --- |
| `specqd init [--tasks-dir DIR] [--write-agents-md [PATH]] [--force]` | Create queue directories, queue `README.md`, and optional dispatcher `AGENTS.md`. |
| `specqd start [--concurrency 2] [--poll-interval 1.5] [--default-runner agy] [--foreground]` | Start the background watcher daemon (or run in foreground). |
| `specqd status [--json]` | Show watcher running state, PID, and pending/processing/completed/failed counts. |
| `specqd logs [-n 50]` | Print the last `N` lines of `logs/watcher.log`. |
| `specqd restart` | Stop the active watcher and start a fresh instance. |
| `specqd stop` | Gracefully stop the running background watcher. |
| `specqd run-once [--concurrency 2] [--default-runner agy]` | Drain all currently pending tasks in the foreground and exit. |
| `specqd service <install\|status\|uninstall>` | Manage auto-start on login via native OS service managers. |

---

## Run on Boot / Login

Keep your task queue running automatically after reboot or login using the built-in cross-platform service manager:

```bash
# Install and enable the background service
specqd service install --concurrency 2 --poll-interval 1.5

# Check service status
specqd service status

# Remove the background service
specqd service uninstall
```

| Operating System | Native Backend | Service Identifier |
| --- | --- | --- |
| **Linux** | `systemd --user` user service unit | `specqd.service` |
| **macOS** | `launchd` LaunchAgent (`~/Library/LaunchAgents/`) | `com.specqd.watcher` |
| **Windows** | Windows Task Scheduler (`schtasks`) logon task | `SpecqdWatcher` |

---

## Directory Lifecycle

```text
~/.specqd/tasks/                # Queue root (or $SPECQD_DIR)
├── README.md                   # Ignored by watcher; quick queue reference
├── .watcher.lock               # Cross-platform single-instance lockfile
├── .watcher.pid                # Active watcher PID & metadata (JSON)
├── my-task.md                  # 1. Drop pending Markdown task specs here
├── processing/
│   └── my-task.md              # 2. Atomically claimed while worker runs
├── runs/
│   └── 20261204-233900_my-task/# 3. Isolated workspace (standalone or git worktree)
├── logs/
│   ├── watcher.log             # Watcher daemon lifecycle log
│   └── 20261204-233900_my-task.log  # Full stdout/stderr worker transcript
├── completed/
│   └── 20261204-233900_my-task.result.md  # 4a. Structured report on exit 0
└── failed/
    └── 20261204-233900_my-task.result.md  # 4b. Structured report on error/timeout
```

---

## Built With `specqd`

`specqd` was dogfooded from day one: its multi-runner adapters, OS service installer, documentation, examples, and CI workflow were built by dispatching parallel Markdown task specs into a live `specqd` watcher executing concurrently across isolated `git worktree` branches.

---

## License

Released under the [MIT License](LICENSE).
