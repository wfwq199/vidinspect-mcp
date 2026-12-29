"""STDIO launcher for clients that cannot set their server working directory."""
import os
from pathlib import Path

if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    from video_mcp.config import use_project_settings
    from video_mcp.server import main

    use_project_settings()

    raise SystemExit(main(["--transport", "stdio"]))
