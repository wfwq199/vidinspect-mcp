"""Regression tests for shared downloads across Windows launch contexts."""

import asyncio
import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from conftest import fixture_download
from video_mcp import media_storage, url_fetcher
from video_mcp.tool_diagnostics import tool_error

URL = "https://example.test/video?token=private-value"


def download(argv):
    Path(argv[argv.index("-o") + 1]).write_bytes(b"video")
    return CompletedProcess(argv, 0, "", "")


def test_unreadable_cache_stops_before_network_or_decoder(tmp_path, monkeypatch):
    video = tmp_path / "video_low.mp4"
    video.write_bytes(b"keep")

    def denied(path):
        assert path == video
        raise PermissionError("sensitive-file-name")

    with monkeypatch.context() as patch:
        patch.setattr(url_fetcher, "readable_media", denied)
        with pytest.raises(PermissionError) as caught:
            fixture_download(URL, tmp_path, runner=lambda *_: pytest.fail("redownload"))
    payload = tool_error(caught.value, URL)
    data = json.loads(payload)
    assert data["error_code"] == "MEDIA_CACHE_ACCESS_DENIED"
    assert data["stage"] == "media_cache" and not data["retryable"]
    assert "sensitive-file-name" not in payload and "private-value" not in payload
    assert video.read_bytes() == b"keep"


def test_download_failure_does_not_publish_on_permission_error(tmp_path, monkeypatch, public_media_dns):
    def fail(path, target):
        assert path.parent.parent == tmp_path and target.parent == tmp_path
        raise PermissionError("sensitive-file-name")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(PermissionError) as caught:
        fixture_download(URL, tmp_path, runner=download)
    assert json.loads(tool_error(caught.value))["error_code"] == "MEDIA_CACHE_ACCESS_DENIED"
    assert not (tmp_path / "video_low.mp4").exists()


@pytest.mark.parametrize("start,end", [("00:12", "01:15"), ("00:50", "00:50")])
def test_zoom_unreadable_cache_is_not_a_sampling_failure(tmp_path, monkeypatch, start, end):
    from video_mcp.config import Settings
    from video_mcp.server import build_mcp_server
    from video_mcp.service import VideoMCPService

    monkeypatch.setenv("VIDEO_MCP_CACHE_DIR", str(tmp_path))
    service = VideoMCPService(Settings.from_env(env_files=[]))
    directory = url_fetcher.shared_media_dir(tmp_path, URL)
    directory.mkdir(parents=True)
    media = directory / "video_low.mp4"
    media.write_bytes(b"original")

    def denied(path):
        assert path == media
        raise PermissionError("personal-file")

    monkeypatch.setattr(url_fetcher, "readable_media", denied)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda *_: pytest.fail("network"))
    monkeypatch.setattr("video_mcp.service.probe_video", lambda *_a, **_k: pytest.fail("decoder"))
    response = asyncio.run(build_mcp_server(service).call_tool("zoom_in_frames", {
        "source": URL, "start_time": start, "end_time": end, "pad_sec": 0, "count": 4,
    }))
    assert response.is_error
    assert response.structured_content["error_code"] == "MEDIA_CACHE_ACCESS_DENIED"
    assert response.structured_content["stage"] == "media_cache"
    assert "personal-file" not in response.content[0].text and "private-value" not in response.content[0].text


def test_sampler_failure_is_distinct_from_invalid_input():
    from video_mcp.adaptive import SamplingError
    from video_mcp.tool_diagnostics import stage

    with pytest.raises(SamplingError) as caught, stage("frame_sampling"):
        raise SamplingError("sensitive-path")
    payload = tool_error(caught.value)
    assert "sensitive-path" not in payload
    assert json.loads(payload)["error_code"] == "FRAME_SAMPLING_FAILED"


@pytest.mark.skipif(os.name != "nt", reason="Windows access control")
def test_download_grants_same_account_without_inheriting_other_users(tmp_path, public_media_dns):
    import win32api
    import win32con
    import win32file
    import win32security as sec

    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = sec.GetTokenInformation(token, sec.TokenUser)[0]
    finally:
        token.Close()
    info = sec.DACL_SECURITY_INFORMATION

    def acl(path):
        return sec.GetFileSecurity(str(path), info).GetSecurityDescriptorDacl()

    def rules(path):
        dacl = acl(path)
        return [dacl.GetAce(i) for i in range(dacl.GetAceCount())]

    parent_before = rules(tmp_path)
    video = fixture_download(URL, tmp_path, runner=download)
    entries = rules(video)
    assert any(sid == user and mask & win32file.FILE_GENERIC_READ == win32file.FILE_GENERIC_READ
               for _, mask, sid in entries)
    allowed = [user, sec.CreateWellKnownSid(sec.WinLocalSystemSid),
               sec.CreateWellKnownSid(sec.WinBuiltinAdministratorsSid)]
    assert all(kind == sec.ACCESS_ALLOWED_ACE_TYPE and not flags and sid in allowed
               for (kind, flags), mask, sid in entries)
    assert rules(tmp_path) == parent_before
    assert fixture_download(URL, tmp_path, runner=lambda *_: pytest.fail("download")) == video
    assert video.read_bytes() == b"video"


def test_reject_linked_staging_file_before_changing_permissions(tmp_path, public_media_dns):
    original = tmp_path / "other"
    original.write_bytes(b"original")

    def link(argv):
        os.link(original, argv[argv.index("-o") + 1])
        return CompletedProcess(argv, 0, "", "")

    with pytest.raises(PermissionError):
        fixture_download(URL, tmp_path, runner=link)
    assert original.read_bytes() == b"original"
    assert not (tmp_path / "video_low.mp4").exists()


windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and ACLs")


@windows_only
@pytest.mark.parametrize("body", [b"", b"keep"])
def test_real_read_denial_keeps_original_and_never_downloads(tmp_path, body, capsys):
    import win32api
    import win32con as c
    import win32file as f
    import win32security as sec
    from ntsecuritycon import FILE_READ_DATA

    path = tmp_path / "video_low.mp4"
    path.write_bytes(body)
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), c.TOKEN_QUERY)
    try:
        user = sec.GetTokenInformation(token, sec.TokenUser)[0]
    finally:
        token.Close()
    handle = f.CreateFile(str(path), c.WRITE_DAC | c.READ_CONTROL, 7, None, c.OPEN_EXISTING, 0, None)
    flags = sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION
    orig = sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION).GetSecurityDescriptorDacl()
    try:
        acl = sec.ACL()
        acl.AddAccessDeniedAce(sec.ACL_REVISION, FILE_READ_DATA, user)
        acl.AddAccessAllowedAce(sec.ACL_REVISION, f.FILE_ALL_ACCESS, user)
        sec.SetSecurityInfo(handle, sec.SE_FILE_OBJECT, flags, None, None, acl, None)
        with pytest.raises(PermissionError):
            path.read_bytes()
        with pytest.raises(media_storage.MediaCacheAccessDenied) as err:
            fixture_download(URL, tmp_path, runner=lambda *_: pytest.fail("download"))
        data = json.loads(tool_error(err.value))
        log = capsys.readouterr().err
        assert data["error_code"] == "MEDIA_CACHE_ACCESS_DENIED" and not err.value.busy
        assert data["diagnostic_id"] in log and '"winerror": 5' in log
        assert "private-value" not in log and path.name not in log
    finally:
        try:
            sec.SetSecurityInfo(handle, sec.SE_FILE_OBJECT, flags, None, None, orig, None)
        finally:
            handle.Close()
    assert path.read_bytes() == body


@windows_only
@pytest.mark.parametrize("share", [0, 1, 7])
def test_real_reader_during_publish(tmp_path, public_media_dns, monkeypatch, share):
    import win32con as c
    import win32file as f

    handles, waits, calls = [], [], []

    def reader(argv):
        calls.append(1)
        result = download(argv)
        path = argv[argv.index("-o") + 1]
        handles.append(f.CreateFile(path, f.FILE_GENERIC_READ, share, None, c.OPEN_EXISTING, 0, None))
        return result

    def release(delay):
        waits.append(delay)
        handles.pop().Close()

    monkeypatch.setattr(media_storage, "sleep", release)
    try:
        video = fixture_download(URL, tmp_path, runner=reader)
        assert video.read_bytes() == b"video" and len(calls) == 1
        assert len(waits) == (0 if share == 7 else 1)
    finally:
        for handle in handles:
            handle.Close()


@windows_only
def test_persistent_lock_keeps_primary_error(tmp_path, public_media_dns, monkeypatch, capsys):
    import win32con as c
    import win32file as f

    handles, waits = [], []

    def reader(argv):
        result = download(argv)
        handles.append(f.CreateFile(argv[argv.index("-o") + 1], f.FILE_GENERIC_READ,
                                    c.FILE_SHARE_READ, None, c.OPEN_EXISTING, 0, None))
        return result

    monkeypatch.setattr(media_storage, "sleep", waits.append)
    try:
        with pytest.raises(media_storage.MediaCacheAccessDenied) as err:
            fixture_download(URL, tmp_path, runner=reader)
        data = json.loads(tool_error(err.value))
        assert err.value.busy and "in use" in data["message"] and not data["retryable"]
        assert data["stage"] == "media_cache" and len(handles) == 1 and 0 < len(waits) <= 6
        assert not (tmp_path / "video_low.mp4").exists()
        log = capsys.readouterr().err
        assert data["diagnostic_id"] in log and '"winerror": 32' in log and "rename" in log
        assert "private-value" not in log and "video_low" not in log
    finally:
        for handle in handles:
            handle.Close()


@windows_only
@pytest.mark.parametrize("multipart", [True, False])
def test_uploaded_files_have_explicit_user_acl(tmp_path, multipart):
    import win32api
    import win32con
    import win32file
    import win32security as sec
    from video_mcp.uploads import UploadManager

    manager = UploadManager(tmp_path)
    ticket = manager.create_upload()
    uid = ticket["upload_id"]
    claims = manager.verify_ticket(uid, ticket["upload_ticket"])
    body = (b'--x\r\nContent-Disposition: form-data; name="video"; filename="clip.mp4"\r\n\r\nmedia\r\n'
            b'--x\r\nContent-Disposition: form-data; name="subtitle"; filename="text.srt"\r\n\r\ntext\r\n--x--\r\n')

    async def receive():
        return {"type": "http.request", "body": body if multipart else b"media"}

    if multipart:
        asyncio.run(manager.save_uploaded_asgi_multipart(claims, "multipart/form-data; boundary=x", receive))
    else:
        asyncio.run(manager.save_uploaded_asgi_raw(claims, "clip.mp4", receive))
    video = manager.resolve_upload_source("upload:" + uid)
    assert video.read_bytes() == b"media"
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = sec.GetTokenInformation(token, sec.TokenUser)[0]
    finally:
        token.Close()
    expected = [user, sec.CreateWellKnownSid(sec.WinLocalSystemSid),
                sec.CreateWellKnownSid(sec.WinBuiltinAdministratorsSid)]
    paths = [video, video.parent / "meta.json"]
    if multipart:
        paths.append(video.with_suffix(".srt"))
        assert paths[-1].read_bytes() == b"text"
    for path in paths:
        sd = sec.GetFileSecurity(str(path), sec.DACL_SECURITY_INFORMATION)
        assert sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
        acl = sd.GetSecurityDescriptorDacl()
        seen = []
        for i in range(acl.GetAceCount()):
            (kind, flags), mask, sid = acl.GetAce(i)
            assert kind == sec.ACCESS_ALLOWED_ACE_TYPE and not flags and mask == win32file.FILE_ALL_ACCESS
            assert sid in expected and sid not in seen
            seen.append(sid)
        assert all(sid in seen for sid in expected)


def test_encoding_failure_distinct_from_bad_parameters(tmp_path):
    import shutil
    from video_mcp.adaptive import encode_clip, SamplingError, Segment
    from video_mcp.tool_diagnostics import stage

    source = tmp_path / "broken.mp4"
    source.write_bytes(b"invalid media")
    with pytest.raises(SamplingError) as caught, stage("media_processing"):
        encode_clip(shutil.which("ffmpeg") or "ffmpeg", source, tmp_path, 0, Segment(0, 1, 1))
    result = json.loads(tool_error(caught.value))
    assert result["error_code"] == "MEDIA_PROCESSING_FAILED" and source.name not in str(result)
    with pytest.raises(ValueError) as invalid, stage("media_processing"):
        raise ValueError("invalid input")
    assert json.loads(tool_error(invalid.value))["error_code"] == "INVALID_ARGUMENT"


@windows_only
@pytest.mark.parametrize("code", [5, 32, 33])
def test_transient_rename_never_repeats_download(tmp_path, public_media_dns, monkeypatch, code):
    from ctypes import WinError
    from unittest.mock import Mock

    attempts = []
    runner = Mock(side_effect=download)
    original = Path.replace

    def replace(path, target):
        if target.name != "video_low.mp4":
            return original(path, target)
        attempts.append(path)
        if len(attempts) == 1:
            raise WinError(code)
        return original(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(media_storage, "sleep", lambda _: None)
    video = fixture_download(URL, tmp_path, runner=runner)
    assert video.read_bytes() == b"video" and runner.call_count == 1
    assert len(attempts) == 2 and attempts[0] == attempts[1]


def test_ffmpeg_decodes_published_media(tmp_path, public_media_dns):
    from video_mcp.adaptive import run_ffmpeg
    from video_mcp.config import Settings
    from video_mcp.media import default_command_runner, extract_frames

    def synthesize(argv):
        if argv[0] == "ffprobe":
            return default_command_runner(argv)
        dest = argv[argv.index("-o") + 1]
        run_ffmpeg("ffmpeg", ["-loglevel", "error", "-f", "lavfi", "-i",
                              "color=blue:size=96x64:rate=5", "-t", "1", "-c:v", "mpeg4", dest])
        return CompletedProcess(argv, 0, "", "")

    settings = Settings("test", tmp_path, 6000, "", "ffmpeg", "ffprobe", "yt-dlp")
    copy = url_fetcher.download_video(settings, URL, url_fetcher.MediaTarget(tmp_path), synthesize, purpose="frames")
    assert copy.metadata.video_codec == "mpeg4" and copy.tracks == "unknown"
    frames = extract_frames(copy.path, [0, 0.4], tmp_path / "frames")
    assert [frame["timestamp_sec"] for frame in frames] == [0, 0.4]
