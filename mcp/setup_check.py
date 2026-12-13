"""Compatibility wrapper for running environment checks from a source checkout."""

from __future__ import annotations

from video_mcp.check_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
