#!/usr/bin/env python3
"""Executable wrapper for the overload retry reverse proxy."""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from overload_retry_proxy.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
