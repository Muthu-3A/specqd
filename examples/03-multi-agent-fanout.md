---
title: Parallel security & edge-case review (Claude runner)
id: fanout-review-claude
runner: claude # Swap to `codex`, `agy`, or `gemini` for parallel fan-out copies
repo: /path/to/your/repository
base_ref: main
model: sonnet
effort: high
timeout: 1200
sandbox: false
skip_permissions: true
---

# Objective

Perform an independent security, concurrency, and cross-platform edge-case review of the codebase.

> **Multi-Agent Fan-Out Tip**
> Copy this spec three times into `~/.gemini/tasks/` with different `id:` and `runner:` values:
> - `03a-review-claude.md` (`runner: claude`)
> - `03b-review-codex.md` (`runner: codex`)
> - `03c-review-agy.md` (`runner: agy`)
>
> With `agy-tasks start --concurrency 3`, all three agents run simultaneously in separate `git worktree` checkouts and write independent findings to `~/.gemini/tasks/completed/`.

## Review Checklist

1. **Concurrency & Locking**: Check for race conditions, lock leaks, or partial-write reads.
2. **Cross-Platform Safety**: Flag POSIX-only assumptions (`fcntl`, `/tmp`, `SIGTERM`, shell quoting) that break on Windows, or Windows-only assumptions that break on macOS/Linux.
3. **Subprocess Hygiene**: Verify environment isolation, timeout handling, and argument escaping.

## Deliverables

- Write your findings to `REVIEW_REPORT.md` with severity labels (`HIGH`, `MEDIUM`, `LOW`), file paths, line numbers, and concrete remediation steps.
- Do not modify application source files; this is a read-only audit task.
