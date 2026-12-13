import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from test_p0_p1 import fixture
from video_mcp.adaptive import zoom_sample_timestamps
from video_mcp.cache import file_lock
from video_mcp.media import extract_frames
from video_mcp.models import parse_timestamp
from video_mcp.uploads import UploadAlreadyConsumedError, UploadManager
from video_mcp.web_login import SingleUserOAuthProvider


@pytest.mark.parametrize("value", ["0:99", "1:60:00", "1:-1", "00:1e1", "nan", float("inf"), -1, False])
def test_request_timestamps_reject_invalid_values(value):
    with pytest.raises(ValueError):
        parse_timestamp(value)
    assert parse_timestamp("1:00:02.25") == 3602.25


def test_native_youtube_fenced_null_rows_spill_and_page(tmp_path, monkeypatch):
    text = ("scene content " * 120).strip()
    original = {"summary": None, "music_overview": None, "segments": [
        {"start_sec": 0, "end_sec": 4, "visual": text, "dialogue": None, "tags": None},
        None, {"start_sec": 4, "end_sec": 8, "visual": "Final chapter after a null row"},
    ]}
    caller = Mock(return_value="response follows\n```JSON\n" + json.dumps(original) + "\n```\n")
    service, _, _ = fixture(tmp_path, caller, monkeypatch)
    from dataclasses import replace
    from video_mcp.service import VideoMCPService

    service = VideoMCPService(replace(service.settings, inline_char_limit=500), gemini_caller=caller)
    url = "https://www.youtube.com/watch?v=synthetic01"
    monkeypatch.setattr(service, "_validate_source", lambda *_a, **_kw: ("url", None, url))
    report = service.inspect_video(url)
    assert caller.call_args.args[3] == url
    assert report["timeline_validation"]["status"] != "valid"
    assert report["spilled_to_disk"] and text not in report["markdown"]
    assert "unverified_chapters" not in report
    key = report["cache_key"]
    assert len(service.cache.load(key).segments) == 2
    parts = []
    offset = 0
    while offset is not None:
        page = service.read_timeline_chunk(key, content_offset=offset)
        assert len(page["content_text"]) <= 500
        parts.append(page["content_text"])
        offset = page["next_content_offset"]
    content = json.loads("".join(parts))
    assert content["segments"] == [] and content["summary"] == ""
    a, b = content["unverified_chapters"][0]["chapters"]
    assert a["visual"] == text and not a["tags"] and a["dialogue"] == ""
    assert b["visual"] == "Final chapter after a null row"
    assert a["time_validation"]["status"] == b["time_validation"]["status"] == "time_unverified"
    assert caller.call_count == 1


def test_os_lock_releases_when_process_is_killed(tmp_path):
    lock_path = tmp_path / ".lock"
    lock_path.write_text("historic marker")
    # A Windows venv launcher can exit before the process holding the lock.
    command = [getattr(sys, "_base_executable", None) or sys.executable, "-B", "-u", "-c",
               "from pathlib import Path; import sys; from video_mcp.cache import file_lock\n"
               "with file_lock(Path(sys.argv[1])):\n print('ready'); sys.stdin.read()",
               str(lock_path)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(TimeoutError), file_lock(lock_path, timeout_sec=0):
                pass
        finally:
            child.kill()
            child.wait(timeout=5)
    with file_lock(lock_path, timeout_sec=0):
        assert lock_path.is_file()


@pytest.mark.parametrize("multipart", [False, True])
def test_streaming_upload_stages_without_lock_and_commits_once(tmp_path, multipart):
    uploads = UploadManager(tmp_path)
    ticket = uploads.create_upload()
    uid, token = ticket["upload_id"], ticket["upload_ticket"]
    boundary = "sample"
    body = (b"--sample\r\nContent-Disposition: form-data; name=\"video\"; filename=\"a.mp4\""
            b"\r\n\r\ndelayed\r\n--sample--\r\n") if multipart else b"delayed"

    async def exercise():
        started = asyncio.Event()
        resume = asyncio.Event()

        async def paused():
            started.set()
            await resume.wait()
            return {"type": "http.request", "body": body}

        save = (uploads.save_uploaded_asgi_multipart if multipart else uploads.save_uploaded_asgi_raw)
        argument = f"multipart/form-data; boundary={boundary}" if multipart else "a.mp4"
        first = asyncio.create_task(save(uploads.verify_ticket(uid, token), argument, paused))
        await started.wait()
        with file_lock(uploads._entry_dir(uid) / ".os-lock", timeout_sec=0):
            assert uploads.load_record(uid) is None

        async def finished():
            return {"type": "http.request", "body": b"winner"}

        await uploads.save_uploaded_asgi_raw(uploads.verify_ticket(uid, token), "b.mp4", finished)
        resume.set()
        with pytest.raises(UploadAlreadyConsumedError):
            await first
        assert uploads.resolve_upload_source("upload:" + uid).read_bytes() == b"winner"
        assert not list(uploads._entry_dir(uid).glob(".upload-*"))

    asyncio.run(exercise())


@pytest.mark.parametrize("uri", ["https://example.invalid/a#fragment", "https://user@example.invalid/a",
                                 "https://example.invalid:invalid/a", "http://example.invalid/a"])
def test_invalid_oauth_redirects_rejected(tmp_path, uri):
    with pytest.raises(ValueError, match="registered redirect URI"):
        SingleUserOAuthProvider(public_base_url="https://server.invalid", mcp_path="/mcp",
                                admin_passphrase="fixture-password", state_path=tmp_path / "oauth.json",
                                static_client_id="fixture", static_redirect_uri=uri)


def test_static_oauth_callback_must_match(tmp_path):
    uri = "https://client.invalid/authorize"
    provider = SingleUserOAuthProvider(public_base_url="https://server.invalid", mcp_path="/mcp",
                                       admin_passphrase="fixture-password", state_path=tmp_path / "oauth.json",
                                       static_client_id="fixture", static_redirect_uri=uri)
    assert provider._resolve_client("fixture", uri).redirect_uris == [uri]
    with pytest.raises(ValueError, match="redirect_uri"):
        provider._resolve_client("fixture", uri + "/other")


def test_eof_candidates_and_negative_pts(monkeypatch, tmp_path):
    from test_video_mcp import _make_solid_png

    monkeypatch.setattr("video_mcp.adaptive.scene_and_motion", lambda *_: ([0.2, 0.2, 0.99], {}))
    points, cuts = zoom_sample_timestamps("ffmpeg", tmp_path / "fixture.mp4", 0, 1, 0.9, 4)
    assert cuts == [0.2] and len(set(points)) == 4 and max(points) <= 0.9

    def negative_pts(args):
        assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
        _make_solid_png(Path(args[-1]), 20, 16, (100, 0, 0))
        return subprocess.CompletedProcess(args, 0, "", "config in time_base: 1/1000\nn: 0 pts: -250 pts_time:-0.25")

    frame, = extract_frames(tmp_path / "fixture.mp4", [0.0, 0.0, 0.01], tmp_path, runner=negative_pts)
    assert frame["timestamp"] == "-00:00.250" and frame["timestamp_sec"] == -0.25


def test_real_ffmpeg_frames_and_local_audio_cleanup(tmp_path):
    from PIL import Image
    from video_mcp.config import Settings
    from video_mcp.service import VideoMCPService

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    assert ffmpeg and ffprobe, "FFmpeg and FFprobe are needed for media acceptance"
    source = tmp_path / "clip.mp4"
    cmd = [ffmpeg, "-loglevel", "error", "-nostdin",
           "-f", "lavfi", "-i", "color=red:s=96x64:r=12:d=1",
           "-f", "lavfi", "-i", "color=blue:s=96x64:r=12:d=1",
           "-f", "lavfi", "-i", "sine=duration=2",
           "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
           "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-c:a", "aac", str(source)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=20)
    service = VideoMCPService(Settings("gemini-4-hydrogen", tmp_path / "cache", 6000, "", ffmpeg, ffprobe, "yt-dlp"))
    result = service.zoom_in_frames(str(source), 0, 2, count=6, pad_sec=0, as_grid=False, image_format="png")
    timestamps = [frame["timestamp_sec"] for frame in result["frames"]]
    assert len(set(timestamps)) == len(timestamps) >= 4 and max(timestamps) < 2
    colors = []
    for frame in result["frames"]:
        with Image.open(frame["path"]) as image:
            r, _, b = image.getpixel((10, 10))
            colors.append("red" if r > b else "blue")
    assert "red" in colors and "blue" in colors
    report = service.inspect_video(str(source), engine="local")
    assert "Mean active loudness" in report["markdown"]
    assert not list(service.settings.cache_dir.rglob("*.wav"))
