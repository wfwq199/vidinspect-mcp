"""Packaged CLI entrypoint for `vidinspect-check` environment self-check."""

from __future__ import annotations

import argparse
import json
from .config import Settings
from .diagnostics import collect_environment_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check vidinspect-mcp runtime dependencies.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.add_argument("--strict", action="store_true",
                        help="Return 1 if Python, MCP SDK, FFmpeg, ffprobe, Pillow or google-genai is missing. "
                             "Credentials, yt-dlp and Deno are optional for this check.")
    args = parser.parse_args(argv)

    report = collect_environment_report(configured_profiles=Settings.from_env().gemini_keys())

    required = {"python", "mcp", "ffmpeg", "ffprobe", "PIL", "google.genai"}
    available = {item["name"] for item in report["dependencies"] if item["available"]}
    code = int(args.strict and not required.issubset(available))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code

    print(f"=== vidinspect-mcp Environment Check ({report['os']} | Python {report['python_version']}) ===\n")
    for dep in report["dependencies"]:
        mark = "[OK]" if dep["available"] else "[MISSING]"
        print(f"  {mark:9s} {dep['name']:15s} ({dep['kind']:6s}) - {dep['detail']}")
        if not dep["available"] and dep["install_hint"]:
            print(f"            -> {dep['install_hint']}")

    print("\nEngine Readiness:")
    for key, ok in report["engines_ready"].items():
        print(f"  - {key:16s}: {'READY' if ok else 'NOT READY'}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
