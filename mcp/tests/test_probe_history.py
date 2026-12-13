"""Cross-session history discovery and report reuse without new generation."""
import asyncio
from dataclasses import replace
import json
import os
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from test_batch1_uploads import raw_fixture, VIDEO
from test_p0_p1 import fixture, report_caller
from video_mcp.models import VideoAnalysisReport, VideoMetadata
from video_mcp.server import build_mcp_server
from video_mcp.service import VideoMCPService
from video_mcp.gemini_profiles import PaidAuthorizationRequired


def save(svc, key, source):
    svc.cache.save(VideoAnalysisReport(
        key, source, "gemini:example", None, "saved text", "", VideoMetadata(source, "url"),
        video_fps=1, analysis_capture={"requests": [{"profile": "paid", "tokens": {"private": 3}}]},
    ))


def link_directory(link, target):
    if os.name == "nt":
        # Junctions do not require the Windows symlink privilege.
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_history_accepts_linked_root_and_skips_redirected_entry(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    url = "https://example.test/media"
    root, other, linked = (tmp_path / name for name in ("cache", "other", "linked"))
    real = VideoMCPService(replace(svc.settings, cache_dir=root))
    external = VideoMCPService(replace(svc.settings, cache_dir=other))
    save(real, "included1", url)
    save(external, "outside01", url)
    link_directory(linked, root)
    link_directory(root / "outside01", other / "outside01")
    # Both paths must work even when callers bypass Settings.from_env().
    for directory in (root, linked, root / ".." / "cache"):
        reader = VideoMCPService(replace(svc.settings, cache_dir=directory))
        found = reader.probe_video(url, history_only=True)
        assert [item["cache_key"] for item in found["cached_reports"]] == ["included1"]


def test_history_rejects_linked_report_file(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    url = "https://example.test/media"
    save(svc, "goodfile1", url)
    save(svc, "linkfile1", url)
    report = svc.cache.report_json_path("linkfile1")
    target = report.rename(tmp_path / "elsewhere.json")
    try:
        report.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows without the file symlink privilege. Exercise the guard on a
        # valid report, so the test would fail if it were silently accepted.
        target.rename(report)
        original = type(report).is_symlink
        monkeypatch.setattr(type(report), "is_symlink", lambda p: p == report or original(p))
    results = svc.probe_video(url, history_only=True)
    assert [item["cache_key"] for item in results["cached_reports"]] == ["goodfile1"]


def test_tool_activity_labels(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    server = build_mcp_server(svc)
    tools = {tool.name: tool.model_dump(by_alias=True) for tool in asyncio.run(server.list_tools())}
    expected = {
        "probe_video": "检查视频信息",
        "inspect_video": "分析视频",
        "get_video_analysis_progress": "查询视频分析进度",
        "read_timeline_chunk": "读取视频分析报告",
        "zoom_in_frames": "提取视频关键帧",
    }
    for name, title in expected.items():
        assert tools[name]["title"] == title
        meta = tools[name]["_meta"]
        assert meta["openai/toolInvocation/invoking"] == "正在" + title
        done = meta["openai/toolInvocation/invoked"]
        assert done == ("已请求视频分析" if name == "inspect_video" else "已" + title)
        assert max(map(len, meta.values())) <= 64


def test_progress_guidance_defaults_to_manual_checks(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    tools = {t.name: t.description for t in asyncio.run(build_mcp_server(svc).list_tools())}
    submit = tools["inspect_video"]
    progress = tools["get_video_analysis_progress"]
    for description in (submit, progress):
        assert "默认手动查询" in description and "结束本轮" in description
        assert "仅当用户明确要求" in description and "等到完成" in description
        assert "不重复提交" in description
    assert "不主动查进度" in submit and "查询分析进度及完整报告" in submit
    assert "只查一次" in progress and "15 秒" in progress
    assert "read_timeline_chunk" in progress and "不循环查询计划" in progress


def test_new_session_paid_discovery_and_read(tmp_path, monkeypatch):
    calls = []
    svc, _, _ = fixture(tmp_path, report_caller(calls), monkeypatch, paid_enabled=True, daily_usd=0, monthly_usd=0)
    url = "https://www.youtube.com/watch?v=fixture"
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda url: url)
    key = svc.inspect_video(url, api_profile="paid", paid_authorized=True, focus="private question")["cache_key"]
    denied = Mock(side_effect=AssertionError("no upstream requests"))
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", denied)
    fresh = VideoMCPService(replace(svc.settings, expose_host_paths=False), runner=denied, gemini_caller=denied)
    server = build_mcp_server(fresh)

    async def exercise():
        tools = {t.name: t for t in await server.list_tools()}
        assert len(tools) == 8 and "probe_video" in tools["inspect_video"].description
        assert tools["probe_video"].input_schema["required"] == ["source"]
        async def call(name, **args):
            reply = await server.call_tool(name, args)
            assert not reply.is_error
            return json.loads(reply.content[0].text)
        found = await call("probe_video", source=url + "&utm_source=test", history_only=True)
        item, = found["cached_reports"]
        assert item["cache_key"] == key and item["api_profile"] == "paid"
        assert not any(s in str(found) for s in ("private question", "A red video", "tokens", "test-key", url))
        assert (await call("read_timeline_chunk", cache_key=key))["summary"] == "A red video"
    asyncio.run(exercise())
    with pytest.raises(PaidAuthorizationRequired):
        fresh.inspect_video(url, api_profile="paid", focus="another request")
    assert len(calls) == 1 and not denied.called


def test_history_sources_pagination_and_corrupt_reports(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    for i in range(12):
        key = f"{i:020d}"
        save(svc, key, url + "/")
        os.utime(svc.cache.report_json_path(key), (1700000000+i,)*2)
    damaged = svc.cache.report_json_path("broken123")
    damaged.parent.mkdir()
    damaged.write_text("{")
    def find(src, offset=0):
        return svc.probe_video(src, history_only=True, history_offset=offset)
    page = find(url + "?spm_id_from=share")
    assert page["cached_report_count"] == 12
    tail = find(url, page["next_history_offset"])
    assert tail["next_history_offset"] is None
    assert [int(i["cache_key"]) for i in page["cached_reports"] + tail["cached_reports"]] == list(reversed(range(12)))
    for other in (url+"?p=2", url+"?sig=private", url+"a", url.replace(".com", ".com.invalid")):
        assert not find(other)["cached_reports"]
    with pytest.raises(ValueError):
        find(url,-1)
    with pytest.raises(PermissionError):
        find("http://127.0.0.1/video")
    assert not (tmp_path/"gemini_usage.sqlite3").exists()


def test_probe_metadata_and_redirect(tmp_path, monkeypatch, public_media_dns):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    dest = "https://example.test/video?id=1"
    save(svc, "first1234", dest)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda url: dest)
    runner = Mock(return_value=CompletedProcess([], 0, '{"duration":123}', ''))
    result = VideoMCPService(svc.settings, runner=runner).probe_video("https://b23.tv/demo")
    assert result["duration_sec"] == 123 and result["cached_reports"][0]["cache_key"] == "first1234"
    assert "--skip-download" in runner.call_args.args[0]


def test_local_identity_and_sidecar(tmp_path, monkeypatch):
    svc, media, _ = fixture(tmp_path, report_caller([]), monkeypatch)
    key = svc.inspect_video(str(media))["cache_key"]
    def history():
        return svc.probe_video(str(media), history_only=True)["cached_reports"]
    assert history()[0]["cache_key"] == key
    with pytest.raises(PermissionError):
        VideoMCPService(replace(svc.settings,allow_local_files=False)).probe_video(str(media), history_only=True)
    media.with_suffix(".srt").write_text("new subtitles")
    assert not history()
    media.with_suffix(".srt").unlink()
    media.write_bytes(b"replacement video")
    assert not history()


def test_upload_history_is_session_bound(tmp_path, monkeypatch):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    def upload():
        ticket = svc.uploads.create_upload()
        raw_fixture(svc.uploads, ticket, "test.mp4", VIDEO)
        return ticket["source_ref"]
    first, other = upload(), upload()
    save(svc, "upload123", first)
    assert svc.probe_video(first, history_only=True)["cached_report_count"] == 1
    assert svc.probe_video(other, history_only=True)["cached_report_count"] == 0

