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
