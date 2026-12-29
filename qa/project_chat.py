"""Check independent installation, Chat enable/disable and restart using synthetic data."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from unittest.mock import patch

QA = Path(__file__).resolve().parent
BV = "BV1aB3cD5eF7"
URL = "https://www.bilibili.com/video/" + BV


def step(phase):
    from test_gemini_usage import generate_once
    from test_p0_p1 import report_caller
    from video_mcp import server, security, service, url_fetcher
    from video_mcp.gemini_usage import Usage
    from video_mcp.media import default_command_runner

    root = Path.cwd()
    data = root / "data"
    calls = []
    downloads = []

    def run(args):
        if args[0] != "yt-dlp":
            return default_command_runner(args)
        if "--skip-download" in args:
            return subprocess.CompletedProcess(args, 0, '{"duration":2}', "")
        downloads.append(1)
        shutil.copyfile("fixture.mp4", args[args.index("-o") + 1])
        return subprocess.CompletedProcess(args, 0, BV + '\t[{"acodec":"none"}]', "")

    security._default_dns_resolver = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port))]
    service.validate_outbound_redirects = url_fetcher.validate_outbound_redirects = lambda url: url
    server.run_mcp_server = Mock()
    server.SYNC_WAIT_SECONDS = 15
    server.VideoMCPService = lambda settings: service.VideoMCPService(
        settings, runner=run, gemini_caller=report_caller(calls))
    with patch.object(sys, "argv", ["vidinspect-mcp", "--transport", "streamable-http", "--disable-local-files"]):
        assert server.main() == 0
    args, kwargs = server.run_mcp_server.call_args
    mcp, svc = args
    oauth = kwargs["oauth_provider"]
    assert svc.settings.cache_dir.resolve() == data and svc.settings.gemini_env_files == (root / ".env",)
    assert svc.settings.gemini_keys() == {"free": "fixture-only"}
    assert not svc.settings.ytdlp_cookies_from_browser and not svc.settings.http_auth_token
    enabled = phase == "enabled"
    assert len(asyncio.run(mcp.list_tools())) == (5 if enabled else 8)
    if phase == "first":
        assert not svc.gemini_admin().policy["paid_enabled"]
        assert not Usage(data).summary()["daily"]
        svc.update_runtime_preferences(default_engine="gemini", video_fps=2)
        svc.update_gemini_policy({"paid_enabled": True, "daily_usd": 2, "monthly_usd": 8})
        generate_once(Usage(data, paid_authorized=True), "gemini-4-hydrogen")
        from test_chat_recovery import register
        client, grant = register(oauth)
        Path("grant").write_text(json.dumps([client, grant]))
    client, grant = json.loads(Path("grant").read_text())
    if enabled:
        grant = oauth.exchange_token({"grant_type": "refresh_token", "client_id": client,
                                      "refresh_token": grant["refresh_token"]})
        Path("grant").write_text(json.dumps([client, grant]))
    assert oauth.verify_access_token(grant["access_token"])
    assert svc.gemini_admin().policy["daily_usd"] == 2
    assert svc.gemini_admin().policy["monthly_usd"] == 8
    assert svc.get_runtime_preferences()["default_engine"] == "gemini"
    assert svc.settings.gemini_video_model_free == "gemini-4-hydrogen"
    assert Usage(data).summary()["daily"][0]["total_tokens"] == 1110
    assert len(svc.settings.gemini_keys()) == 1
    prefs = sha256((data / "runtime_prefs.json").read_bytes()).hexdigest()
    if phase == "first":
        Path("prefs").write_text(prefs)
    assert Path("prefs").read_text() == prefs
    source = BV
    response = asyncio.run(mcp.call_tool("inspect_video", {"source": source}))
    assert not response.is_error
    result = json.loads(response.content[0].text)
    if enabled:
        assert result["status"] == "media_ready" and not calls and len(downloads) == 1
        new = svc.inspect_video(URL, engine="gemini", focus="second")
        assert len(calls) == len(downloads) == 1
        Path("additional").write_text(new["cache_key"])
    elif phase == "first":
        assert not result["cache_hit"] and len(calls) == len(downloads) == 1
        Path("original").write_text(result["cache_key"])
        plan = svc.inspect_video(URL, adaptive_sampling=True, staged_segments=True, segment_duration_sec=2)
        Path("plan").write_text(plan["analysis_key"])
    else:
        assert result["cache_hit"] and result["cache_key"] == Path("original").read_text()
        assert not calls and not downloads
    if phase == "enabled":
        plan = Path("plan").read_text()
        assert "media_store" not in svc._load_segment_plan(plan)
        copy = next((data / "public-bv").rglob("video_low.mp4"))
        parked = copy.rename(copy.with_suffix(".hold"))
        try:
            assert svc.inspect_video(analysis_key=plan, segment_index=1)["cache_key"]
        finally:
            parked.rename(copy)
    if phase == "disabled":
        assert svc.read_timeline_chunk(Path("additional").read_text())
        assert list((data / "public-bv").rglob("video_low.mp4"))
    assert svc.read_timeline_chunk(Path("original").read_text())
    assert svc.probe_video(URL, history_only=True)["cached_reports"]
    if os.name == "nt":
        from video_manager.config import Config
        from video_manager.desk_video import desktop_service
        _, desktop = desktop_service(Config.load(root / "manager/manager.json"))
        assert desktop.gemini_admin().policy == svc.gemini_admin().policy
        assert desktop.get_runtime_preferences()["video_fps"] == 2
        assert desktop.settings.cache_dir != data
        assert desktop._runtime_prefs_path == data / "runtime_prefs.json"
    print(json.dumps(dict(phase=phase, pid=os.getpid(), cache=str(data), tools=5 if enabled else 8, downloads=len(downloads),
                          prefs_unchanged=True, ledger_tokens=1110, oauth_valid=True, history=True)))


def rehearse():
    with TemporaryDirectory(prefix="project-") as temp:
        root = Path(temp)
        old = root / "other"
        old.mkdir()
        for name in [".env", "runtime_prefs.json", "oauth_state.json", "gemini_usage.sqlite3"]:
            (old / name).write_bytes(b"foreign")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=10",
                        "-t", "2", "-c:v", "libx264", "fixture.mp4"], cwd=root, check=True)
        env = dict(os.environ, VIDEO_MCP_CACHE_DIR=str(old), VIDEO_MCP_AUTH_TOKEN="foreign",
                   GEMINI_API_KEY_PAID="foreign", YTDLP_COOKIES_FROM_BROWSER="foreign",
                   VIDEO_MCP_OAUTH_PASSCODE="foreign", VIDEO_MCP_CHATGPT_DELIVERY="explicit")
        env["PYTHONPATH"] = os.pathsep.join(map(str, (QA, QA.parent / "mcp", QA.parent / "mcp/tests",
                                                       QA.parent / "manager/src")))
        for phase, mode in [("first", "off"), ("enabled", "default"), ("disabled", "off")]:
            (root / ".env").write_text(
                "VIDEO_MCP_CACHE_DIR=data\nVIDEO_MCP_OAUTH_PASSCODE=fixture-only\n"
                "VIDEO_MCP_PUBLIC_BASE_URL=https://chat.test\nGEMINI_API_KEY_FREE=fixture-only\n"
                f"VIDEO_MCP_CHATGPT_DELIVERY={mode}\n", encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), phase],
                           cwd=root, env=env, check=True, stdout=sys.stdout, stderr=sys.stderr)
        assert len(list(old.iterdir())) == 4 and all(f.read_bytes() == b"foreign" for f in old.iterdir())


if __name__ == "__main__":
    if len(sys.argv) > 1:
        step(sys.argv[1])
    else:
        rehearse()
