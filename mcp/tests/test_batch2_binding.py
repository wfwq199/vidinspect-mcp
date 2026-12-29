from dataclasses import replace
import os
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from test_batch1_uploads import raw_fixture

from test_p0_p1 import fixture
from video_mcp import cache
from video_mcp.service import VideoMCPService
from video_mcp.tool_diagnostics import WindowPlanError
from video_mcp.url_fetcher import completed_media, shared_media_dir


def setup(tmp_path, monkeypatch):
    seen = []

    def caller(key, model, local, *a, **kw):
        seen.append(local.read_bytes())
        return '{"summary":"saved result"}'

    def run(argv):
        if argv[0] == "ffprobe":
            return CompletedProcess(argv, 0, '{"format":{"duration":5},"streams":['
                '{"codec_type":"video","codec_name":"h264","width":160,"height":96},'
                '{"codec_type":"audio","codec_name":"aac"}]}', "")
        Path(argv[argv.index("-o")+1]).write_bytes(b"sourceA")
        return CompletedProcess(argv, 0, "{}", "")

    svc, media, _ = fixture(tmp_path, caller, monkeypatch)
    monkeypatch.setattr("video_mcp.adaptive.encode_clip", lambda _, local, *a: local)
    service = VideoMCPService(svc.settings, runner=run, gemini_caller=caller)
    spy = Mock(wraps=cache.compute_file_sha256)
    monkeypatch.setattr(cache, "compute_file_sha256", spy)
    return service, media, seen, spy


def prepare(svc, source):
    result = svc.inspect_video(str(source), adaptive_sampling=True, staged_segments=True, segment_duration_sec=2)
    assert len(result["windows"]) == 3
    return result["analysis_key"]


def change(path):
    original = path.stat()
    path.write_bytes(b"X" * original.st_size)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert path.stat().st_mtime_ns == original.st_mtime_ns


def test_t14_t18_rebind_after_hash_and_detect_same_stat(tmp_path, monkeypatch):
    svc, media, seen, spy = setup(tmp_path, monkeypatch)
    data = media.read_bytes()
    key = prepare(svc, media)
    new = media.rename(tmp_path / "new.mp4")
    other = tmp_path / "other.mp4"
    other.write_bytes(b"other")
    with pytest.raises(WindowPlanError):
        svc.inspect_video(analysis_key=key, segment_index=1, source=str(other))
    assert not seen and svc._load_segment_plan(key)["source"] == str(media)
    remote = VideoMCPService(replace(svc.settings, allow_local_files=False))
    with pytest.raises(PermissionError):
        remote.inspect_video(analysis_key=key, segment_index=1, source=str(new))
    first = svc.inspect_video(analysis_key=key, segment_index=1, source=str(new))
    assert svc._load_segment_plan(key)["cache_inputs"]["source"] == str(new)
    moved = new.rename(tmp_path / "again.mp4")
    assert prepare(svc, moved) == key
    assert svc._load_segment_plan(key)["source"] == str(moved)
    hit = svc.inspect_video(analysis_key=key, segment_index=1)
    assert hit["cache_hit"] and hit["source"] == str(moved)
    svc.inspect_video(analysis_key=key, segment_index=2)
    assert seen == [data, data]
    change(moved)
    with pytest.raises(WindowPlanError):
        svc.inspect_video(analysis_key=key, segment_index=3)
    assert prepare(svc, moved) != key and len(seen) == 2
    assert svc.read_timeline_chunk(first["cache_key"])["summary"].endswith("saved result")
    print("T14/T18 external rehash", spy.call_count, "generations", len(seen))


def test_t18_upload_digest_reuse(tmp_path, monkeypatch):
    svc, _, seen, spy = setup(tmp_path, monkeypatch)
    ticket = svc.uploads.create_upload()
    record = raw_fixture(svc.uploads, ticket, "upload.mp4", b"uploaded")
    source = ticket["source_ref"]
    key = prepare(svc, source)
    assert svc._load_segment_plan(key)["media_identity"] == "sha256:" + record.sha256
    for i in (1, 2):
        svc.inspect_video(analysis_key=key, segment_index=i)
    assert seen == [b"uploaded"] * 2 and not spy.called
    print("T18 upload rehash", spy.call_count)
    change(svc.uploads.resolve_upload_source(source))
    with pytest.raises(ValueError, match="media changed"):
        svc.inspect_video(analysis_key=key, segment_index=3)
    assert len(seen) == 2


def test_t15_same_final_url_different_bytes(tmp_path, monkeypatch, public_media_dns):
    svc, _, seen, spy = setup(tmp_path, monkeypatch)
    short, url = "https://b23.tv/test", "https://media.test/asset?id=3"
    redirect = Mock(return_value=url)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", redirect)
    key = prepare(svc, short)
    for i in (1, 2):
        report = svc.inspect_video(analysis_key=key, segment_index=i)
    assert [call.args[0] for call in redirect.call_args_list] == [short]  # Offline continuation must not revalidate the site.
    assert spy.call_count == 1 and seen == [b"sourceA"] * 2
    print("T15 URL hashes including preparation", spy.call_count)
    path = completed_media(shared_media_dir(tmp_path, url))
    change(path)
    with pytest.raises(WindowPlanError, match="changed"):
        svc.inspect_video(analysis_key=key, segment_index=3)
    assert len(seen) == 2
    # A replaced private file is untrusted. The origin still serves A, so resume A.
    recovered = prepare(svc, short)
    assert recovered == key
    assert svc.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]
    svc.inspect_video(analysis_key=key, segment_index=3)
    assert seen == [b"sourceA"] * 3 and path.read_bytes() != seen[-1]
    redirect.side_effect = AssertionError("No preflight on report read")
    assert svc.read_timeline_chunk(report["cache_key"])["summary"].endswith("saved result")
    assert svc.get_video_analysis_progress(key)["pending_windows"] == 0


def test_t18_changed_while_cutting_is_not_sent(tmp_path, monkeypatch):
    svc, media, seen, _ = setup(tmp_path, monkeypatch)
    key = prepare(svc, media)

    def encode(*_):
        change(media)
        return media

    monkeypatch.setattr("video_mcp.adaptive.encode_clip", encode)
    with pytest.raises(WindowPlanError, match="changed while preparing"):
        svc.inspect_video(analysis_key=key, segment_index=1)
    assert not seen
