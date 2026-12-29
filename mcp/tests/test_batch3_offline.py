from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from test_p0_p1 import fixture
from video_mcp.service import VideoMCPService
from conftest import fixture_download


def test_t19_youtube_remote_and_offline(tmp_path, monkeypatch):
    online = Mock(side_effect=lambda url: url)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", online)
    model = Mock(return_value='{"summary":"fixture"}')
    svc, _, _ = fixture(tmp_path, model, monkeypatch)
    url = "https://www.youtube.com/watch?v=fixture"
    key = svc.inspect_video(url)["cache_key"]
    assert model.call_args.args[2:4] == (None, url)
    online.assert_called_once_with(url)
    online.side_effect = OSError("offline")
    assert svc.inspect_video(url)["cache_hit"] and svc.read_timeline_chunk(key)["summary"] == "fixture"
    online.assert_called_once()
    for opts in (dict(force_refresh=True), dict(focus="new request")):
        with pytest.raises(OSError, match="offline"):
            svc.inspect_video(url, **opts)
    assert online.call_count == 3 and model.call_count == 1
    print("T19 YouTube cold validations 1, replay +0, refresh/miss +2, model 1")


def test_t19_local_copy_no_dns(tmp_path, monkeypatch, public_media_dns):
    def download(args):
        Path(args[args.index("-o") + 1]).write_bytes(b"fixture")
        return CompletedProcess(args, 0, "", "")

    path = fixture_download("https://example.test/file", tmp_path, runner=download)
    monkeypatch.setattr("video_mcp.security._default_dns_resolver", Mock(side_effect=AssertionError("DNS")))
    assert fixture_download("https://example.test/file", tmp_path) == path
    with pytest.raises(PermissionError):
        fixture_download("http://127.0.0.1/video", tmp_path)
