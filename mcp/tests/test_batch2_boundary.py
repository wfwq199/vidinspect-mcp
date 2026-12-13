import json
import subprocess

import pytest

from video_mcp.adaptive import Segment, encode_clip, retain_window_chapters
from video_mcp.media import probe_video
from video_mcp.timeline import window_chapters


def test_t12_real_encoded_endpoint(tmp_path):
    src = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "color=red:size=64x48:rate=25:duration=121", "-vf",
                    r"select=not(eq(n\,2999))", "-fps_mode", "vfr", "-c:v", "libx264",
                    "-preset", "ultrafast", str(src)], check=True)
    assert probe_video(src).duration_sec == 121
    meta = probe_video(encode_clip("ffmpeg", src, tmp_path, 0, Segment(0, 120, 2)))
    assert meta.duration_sec == 119.96 and meta.fps == 25
    for reported in [120, 119.96]:
        window = dict(start=120, end=240, clip_validation={"duration_sec": meta.duration_sec}, clip_fps=meta.fps)
        raw = json.dumps({"segments": [{"start_sec": 0, "end_sec": reported, "visual": "final"}]})
        row, = retain_window_chapters(window, raw, 240)
        print("T12", row.time_validation)
        assert row.end_sec == 240 and window["status"] == "complete"
        assert row.time_validation["original"] == [0, reported]
        assert row.time_validation["adjusted_clip_seconds"] == [0, 120]
        assert row.time_validation["reason"] == "ENCODED_END"


def test_t12_short_tail_negative_and_integer_timecodes():
    rows, bad = window_chapters([dict(start_sec=-.04, end_sec=1, dialogue="voice")], 240, .72, .72, clip_fps=25)
    assert not bad and rows[0].start_sec == 240 and rows[0].end_sec == 240.72
    assert rows[0].time_validation["reason"] == "FIRST_FRAME_OFFSET+INTEGER_END_ROUNDING"
    print("T12 short tail", rows[0].time_validation)


@pytest.mark.parametrize("a,b,d,fps", [(0,124,119.96,25), (0,120.01,119.96,25),
                                      (0,120,119.92,25), (0,120,119.96,0), (-.03,120,120,25),
                                      (-1,120,120,25), (1,121,120,25)])
def test_t13_no_unexplained_drift(a,b,d,fps):
    rows, bad = window_chapters([dict(start_sec=a, end_sec=b, visual="still readable")], 0, d, 120, clip_fps=fps)
    assert not rows and bad[0]["time_validation"]["reason"] == "OUT_OF_BOUNDS"
    assert bad[0]["visual"] == "still readable" and bad[0]["time_validation"]["original"] == [a,b]
