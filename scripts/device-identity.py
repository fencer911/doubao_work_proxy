#!/usr/bin/env python3
"""Command wrapper for per-account Doubao device identities."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from doubao_device_identity import cli  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(cli())
