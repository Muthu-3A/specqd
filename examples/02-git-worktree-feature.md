---
title: Add CSV export support to report generator
id: add-csv-export
runner: agy
repo: /path/to/your/repository
base_ref: main
effort: high
timeout: 1800
sandbox: false
skip_permissions: true
---

# Objective

Implement a `--format csv` option for the report generator on an isolated `task/<run-id>` git worktree branch, add unit tests, and commit the result cleanly.

## Requirements

1. Add a `csv` formatter alongside the existing output formatters using Python's standard-library `csv` module.
2. Expose `--format {text,json,csv}` on the CLI with `text` remaining the default.
3. Add unit tests covering:
   - Empty input sets
   - Values containing commas, quotes, and newlines
   - CLI flag parsing and stdout output

## Git Workflow

- You are running inside an isolated `git worktree` branched from `main`.
- Do not switch branches or force-push.
- Stage and commit your changes with a clear commit message (e.g., `feat: add CSV export format`).

## Verification

- Run the full test suite and include the command output in your final summary.
- Confirm `git status --short` is clean after committing.
