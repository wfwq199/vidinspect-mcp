"""Packaged CLI entrypoint for `vidinspect-check` environment self-check."""

from __future__ import annotations

import argparse
import json
from .config import Settings, use_project_settings
from .diagnostics import collect_environment_report


def _print_chat(dependencies, chat, as_json, code):
    if as_json:
        print(json.dumps({"dependencies": dependencies, "chat": chat}, ensure_ascii=False, indent=2))
    else:
        for item in dependencies:
            print("[OK]" if item["available"] else "[MISSING]", item["name"])
        print("Chat HTTPS readiness", "READY" if chat["ready"] else "FAILED", chat.get("reason", ""))
        for row in chat["checks"]:
            print(" ", json.dumps(row))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check vidinspect-mcp runtime dependencies.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.add_argument("--check-chat", metavar="HTTPS_ORIGIN", nargs="?", const="",
                        help="Check the Chat OAuth discovery, MCP challenge and media route without credentials.")
    parser.add_argument("--mcp-path", default="/mcp", help="Resource path matching the server's --path.")
    parser.add_argument("--strict", action="store_true",
                        help="Return 1 if Python, MCP SDK, FFmpeg, ffprobe, Pillow or google-genai is missing. "
                             "Credentials, yt-dlp and Deno are optional for this check.")
    args = parser.parse_args(argv)

    stage = "configuration"
    try:
        if argv is None:
            use_project_settings()
        settings = Settings.from_env()
        profiles = settings.gemini_keys()
        stage = "dependencies"
        report = collect_environment_report(configured_profiles=profiles)
    except (OSError, ValueError, RuntimeError):
        if args.check_chat is None:
            raise
        # Configuration can fail before a shareable report exists. Never echo the exception.
        if stage == "configuration":
            row = {"stage": stage, "failure": "CONFIGURATION_UNREADABLE",
                   "suggested_action": "Check project .env permissions, paths and UTF-8 encoding, then retry."}
        else:
            row = {"stage": stage, "failure": "DEPENDENCY_CHECK_FAILED",
                   "suggested_action": "Check access to the local dependencies and retry."}
        return _print_chat([], {"ready": False, "checks": [row]}, args.json, 1)

    required = {"python", "mcp", "ffmpeg", "ffprobe", "PIL", "google.genai"}
    available = {item["name"] for item in report["dependencies"] if item["available"]}
    code = int(args.strict and not required.issubset(available))
    if args.check_chat is not None:
        from .chat_check import bounded_check

        try:
            result = bounded_check(args.check_chat or settings.public_base_url, mcp_path=args.mcp_path)
        except ValueError:
            row = {"stage": "configuration", "failure": "INVALID_ENDPOINT",
                   "suggested_action": "Specify an HTTPS origin and the server's plain MCP path."}
            return _print_chat([], {"ready": False, "checks": [row]}, args.json, 1)
        # Select once, before either renderer can see local paths or exception text.
        fields = ("stage", "attempt", "http_status", "rpc_code", "failure", "elapsed_sec")
        chat = {"ready": result["ready"],
                "checks": [{k: row[k] for k in fields if k in row} for row in result["checks"]]}
        if result.get("reason") == "deadline":
            chat["reason"] = "deadline"
        deps = [{"name": d["name"], "available": d["available"]} for d in report["dependencies"]]
        return _print_chat(deps, chat, args.json, code if chat["ready"] else 1)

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
