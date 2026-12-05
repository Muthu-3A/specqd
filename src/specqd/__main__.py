"""Entrypoint for `python -m specqd`."""

from __future__ import annotations

import sys

from specqd.cli import main

if __name__ == "__main__":
    sys.exit(main())
