"""Local SDK regression of the B, N, R and A cases. No model or external network."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from video_mcp.server import build_mcp_server
from video_mcp.url_fetcher import parse_source

BV = "BV1aB3cD5eF7"
URL = "https://www.bilibili.com/video/" + BV


def invoke(server, name="inspect_video", **options):
    async def call():
        result = await server.call_tool(name, options)
        return json.loads(result.content[0].text)
    return asyncio.run(call())


def route(mode):
    def report(**args):
        return (), lambda: {"engine": args["engine"] or "default", "source": args["source"]}

    submit = Mock(side_effect=lambda key, fn, **opts: fn())
    service = SimpleNamespace(prepare_analysis=Mock(side_effect=report),
                              analysis_tasks=SimpleNamespace(submit=submit, try_cache_first=lambda key, **_: False),
                              probe_video=lambda source, **_: {"url": source},
                              zoom_in_frames=lambda source, **_: {"url": source})
    sign = Mock(side_effect=lambda parsed, a, b: {"status": "media_ready", "source_range_sec": [a, b]})
    app = build_mcp_server(service, delivery=SimpleNamespace(mode=mode, prepare=sign) if mode != "off" else None)
    return app, service, sign


@pytest.mark.parametrize("mode", ["off", "explicit", "default"])
def test_mode_matrix(mode):
    app, service, sign = route(mode)
    tools = {t.name: t.description for t in asyncio.run(app.list_tools())}
    assert len(tools) == (8 if mode == "off" else 5)
    assert ("media_ready" in tools["inspect_video"]) == (mode != "off")
    assert ("create_video_upload" in tools["inspect_video"]) == (mode == "off")
    for engine in (None, "default", "chatgpt", "auto", "local", "gemini", None):
        sign.reset_mock()
        service.prepare_analysis.reset_mock()
        result = invoke(app, source=" " + BV + " ", **({"engine": engine} if engine else {}))
        if engine == "chatgpt" and mode == "off":
            assert result["error_code"] == "INVALID_ARGUMENT"
            assert not service.prepare_analysis.called
        elif engine == "chatgpt" or (mode == "default" and engine in (None, "default")):
            assert result["status"] == "media_ready"
            assert not service.prepare_analysis.called
            sign.assert_called_once_with(parse_source(URL), 0, None)
        else:
            assert result == {"engine": engine or "default", "source": URL}
            assert not sign.called
    assert invoke(app, "probe_video", source=BV, history_only=True)["url"] == URL
    assert invoke(app, "zoom_in_frames", source=BV, start_time="3", end_time="3")["url"] == URL
    for url in ["https://b23.tv/example", "https://youtu.be/example", URL.replace(".com", ".com.invalid")]:
        assert invoke(app, source=url)["source"] == url
        assert invoke(app, source=url, engine="chatgpt")["error_code"] == "INVALID_ARGUMENT"


def test_reject_before_side_effects_and_ranges():
    app, service, sign = route("default")
    for source in ["upload:abcdefgh", "local.mp4", "please " + BV, URL + "?p=0", URL + "?p=1&p=2",
                   URL + "?p=-1", URL + "?token=hidden", URL + "?extra=unknown",
                   URL.replace("www.", "user:hidden@www."), URL.replace(".com", ".com:8044")]:
        result = invoke(app, source=source)
        assert result["error_code"] == "INVALID_ARGUMENT" and "hidden" not in str(result)
    for key, value in dict(engine="other", api_profile="paid", force_refresh=True, detail="high", video_fps=0,
                           media_resolution="low", adaptive_sampling=True, segment_duration_sec=0,
                           thinking_level="high", gemini_video_model="other", model_override_authorized=True,
                           paid_authorized=True, free_override_authorized=True).items():
        assert invoke(app, source=BV, **{key: value})["error_code"] == "INVALID_ARGUMENT"
    for start, end in [("-1", ""), ("NaN", ""), ("", "inf"), ("2", "2"), ("5", "2"), ("", "0")]:
        assert invoke(app, source=BV, start_time=start, end_time=end)["stage"] == "timestamp_validation"
    assert not service.prepare_analysis.called and not sign.called
    assert invoke(app, source=BV, start_time="00:02.5", end_time="00:05", focus="listen",
                  adaptive_sampling=False, force_refresh=False)["source_range_sec"] == [2.5, 5]
