"""Entrypoint for `python -m agy_tasks`."""

from __future__ import annotations

import sys

from agy_tasks.cli import main

if __name__ == "__main__":
    sys.exit(main())
