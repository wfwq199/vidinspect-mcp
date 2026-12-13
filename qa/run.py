"""Run isolated test suites with the active interpreter. No service setup required."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("all", "mcp", "manager"), default="all")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required.")
    if args.suite == "manager" and os.name != "nt":
        parser.error("Manager requires Windows.")
    suites = ["mcp", "manager"] if os.name == "nt" else ["mcp"]
    if args.suite != "all":
        suites = [args.suite]
    blocked = ("VIDEO_MCP_", "GOOGLE_", "GEMINI_", "VERTEX_", "YTDLP_")
    proxy = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(blocked) and k.upper() not in proxy}
    paths = [ROOT / "qa", ROOT / "mcp", ROOT / "manager" / "src"]
    env.update(PYTHONPATH=os.pathsep.join(map(str, paths)), PYTHONUTF8="1",
               PYTHONDONTWRITEBYTECODE="1", NO_PROXY="*", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    with tempfile.TemporaryDirectory(prefix="video-qa-") as temp:
        env.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        for suite in suites:
            print(f"Testing {suite} on {sys.platform} with Python {sys.version.split()[0]}", flush=True)
            cmd = [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short", "tests"]
            result = subprocess.run(cmd, cwd=ROOT / suite, env=env)
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
