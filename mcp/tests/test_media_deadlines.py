"""Bounded command and upload processing regressions with synthetic input."""

import sys
from types import SimpleNamespace

import pytest


def test_media_timeout_stops_inherited_pipe_worker(tmp_path):
    from video_mcp.processes import MediaCommandTimeout, run_media_command

    # The descendant inherits both pipes. The command must return by the deadline.
    program = (
        "import subprocess,sys,time;"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']);"
        "time.sleep(20)"
    )
    from time import monotonic
    began = monotonic()
    with pytest.raises(MediaCommandTimeout, match="seconds"):
        run_media_command([sys.executable, "-c", program], timeout=0.8)
    assert monotonic() - began < 6


def test_media_command_preserves_binary_output():
    from video_mcp.processes import run_media_command

    result = run_media_command([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([255,0]))"], text=False)
    assert result.returncode == 0 and result.stdout == b"\xff\x00"


def test_upload_processing_wait_is_bounded(monkeypatch):
    from video_mcp import gemini_files
    from video_mcp.gemini_profiles import ProfileError

    now = [0.0]
    uploaded = SimpleNamespace(state="PROCESSING", name="fixture")
    limits = []
    def get(**kwargs):
        limits.append(kwargs["config"].http_options.timeout)
        return uploaded

    monkeypatch.setattr(gemini_files, "FILE_PROCESSING_TIMEOUT", 1)
    monkeypatch.setattr(gemini_files, "monotonic", lambda: now[0])
    monkeypatch.setattr(gemini_files, "sleep", lambda time: now.__setitem__(0, now[0]+time))
    client = SimpleNamespace(files=SimpleNamespace(get=get))
    with pytest.raises(ProfileError, match="exceeded 1 seconds"):
        gemini_files.wait_for_file(client, uploaded, interval=0.25)
    assert limits == [750,500,250]
    with pytest.raises(ProfileError, match="FAILED"):
        gemini_files.wait_for_file(client, SimpleNamespace(state="FAILED"))
