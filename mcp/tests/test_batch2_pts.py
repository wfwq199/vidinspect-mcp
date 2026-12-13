import subprocess
from pathlib import Path

import pytest

from video_mcp.config import Settings
from video_mcp.service import VideoMCPService


def test_t10_real_pts_before_grid_and_point(tmp_path):
    src = tmp_path / "pts.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=size=96x64:rate=25:duration=2", "-c:v", "libx264", str(src)], check=True)
    service = VideoMCPService(Settings("fixture", tmp_path/"cache", None, "", "ffmpeg", "ffprobe", "yt-dlp"))

    def zoom(left, right, grid=True):
        result = service.zoom_in_frames(str(src), left, right, count=4, as_grid=grid, pad_sec=0, encode_base64=True)
        print("T10", left, right, result["status"], [(f["timestamp_sec"], f.get("delta_sec")) for f in result["frames"]])
        return result

    narrow = zoom(1.001, 1.041)
    assert narrow["window"] == "[00:01.001 - 00:01.041]"
    assert [f["timestamp_sec"] for f in narrow["frames"]] == [1.04]
    assert narrow["grid_image"] is None and len(narrow["images_base64"]) == 1
    empty = zoom(1.01, 1.02)
    assert empty["status"] == "no_frames" and empty["frame_count"] == 0
    assert not any(empty[k] for k in ("grid_image","frames","images","images_base64"))
    point = zoom(1.01, 1.01, False)
    assert point["selection"] == "at_or_after" and point["status"] == "point_sample"
    sample, = point["frames"]
    assert sample["delta_sec"] == pytest.approx(.03) and sample["timestamp_sec"] == 1.04
    assert not sample["in_requested_window"]
    grid = zoom(1, 1.081)
    assert Path(grid["grid_image"]).is_file()
    assert grid["images"][0]["timestamps_sec"] == [1.0, 1.04, 1.08]
    exact = zoom(1.04, 1.08, False)
    assert [f["timestamp_sec"] for f in exact["frames"]] == [1.04, 1.08]
    assert zoom(1.0001, 1.0399999)["frame_count"] == 0
    assert zoom(1.999, 2)["frame_count"] == 0
