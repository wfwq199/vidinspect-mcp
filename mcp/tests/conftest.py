"""Deterministic DNS for fixtures that exercise the real outbound validator."""
import json
import socket

import pytest

from video_mcp import security


@pytest.fixture
def public_media_dns(monkeypatch):
    def resolve(_host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]
    monkeypatch.setattr(security, "_default_dns_resolver", resolve)

async def task_outcome(call_tool, task_id, *, timeout=5):
    """Poll a task through the same MCP transport used to submit it."""
    import asyncio

    async def poll():
        while True:
            reply = await call_tool("get_video_analysis_progress", {"task_id": task_id})
            assert not reply.is_error
            data = json.loads(reply.content[0].text)
            if data["status"] not in ("queued", "running"):
                return data
            await asyncio.sleep(.02)

    return await asyncio.wait_for(poll(), timeout)


async def await_analysis(call_tool, arguments):
    reply = await call_tool("inspect_video", arguments)
    data = json.loads(reply.content[0].text)
    if reply.is_error:
        return True, data
    if data["status"] in ("completed", "failed"):
        assert data.get("error") or data.get("cache_key") or (data.get("analysis_key") and data["windows"])
        return False, data
    assert data["status"] in ("queued", "running")
    return False, await task_outcome(call_tool, data["task_id"])


def fixture_download(url, directory, *, runner=None):
    """Exercise production storage and routing using mock video bytes and an explicit probe."""
    from subprocess import CompletedProcess
    from video_mcp.config import Settings
    from video_mcp.media import default_command_runner
    from video_mcp.url_fetcher import MediaTarget, download_video

    def commands(args):
        if args[0] == "ffprobe":
            stream = dict(codec_type="video", codec_name="h264", width=96, height=64, duration=1)
            return CompletedProcess(args, 0, json.dumps({"streams": [stream]}), "")
        return (runner or default_command_runner)(args)

    settings = Settings("test", directory, 6000, "", "ffmpeg", "ffprobe", "yt-dlp")
    copy = download_video(settings, url, MediaTarget(directory), commands, purpose="frames")
    assert copy.tracks == "unknown" and copy.supports("frames") and not copy.supports("analysis")
    return copy.path
