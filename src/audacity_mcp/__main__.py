#!/usr/bin/env python3
"""CLI entrypoint for `python3 -m audacity_mcp`."""
from __future__ import annotations

import sys

from .server import main

if __name__ == "__main__":
    sys.exit(main() or 0)
