---
title: Compare Python packaging tools for zero-dependency CLIs
id: python-packaging-research
runner: agy
effort: medium
timeout: 900
sandbox: false
skip_permissions: true
---

# Objective

Produce a concise technical comparison of modern Python packaging and distribution options (`pipx`, `uv tool`, `pip`, and PyInstaller/zipapp) for distributing a zero-dependency standard-library Python CLI across Windows, macOS, and Linux.

## Deliverables

Write a Markdown report named `report.md` in your isolated working directory containing:

1. **Comparison Matrix**: Installation speed, end-user prerequisites, upgrade ergonomics, and cross-OS reliability.
2. **Recommended Defaults**: Best primary and fallback install commands to feature in a project `README.md`.
3. **Edge Cases**: Notes on Windows `PATH` behavior, `pythonw.exe` detached processes, and PEP 668 externally-managed environments on Linux.

## Verification

- Confirm `report.md` exists and is non-empty.
- Summarize your top recommendation in your final response.
