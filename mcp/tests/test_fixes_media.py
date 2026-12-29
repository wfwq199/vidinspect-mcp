import base64
import io
from pathlib import Path
import subprocess

from PIL import Image
import pytest

from video_mcp.adaptive import scene_and_motion
from video_mcp.config import Settings
from video_mcp.service import VideoMCPService


def make_clip(src, spec, vf):
    subprocess.run(["ffmpeg","-v","error","-nostdin","-f","lavfi","-i",spec,"-vf",vf,
                    "-c:v","libx264","-threads","2","-preset","ultrafast",str(src)], check=True)


def test_original_grid_and_standalone_4k(tmp_path):
    src = tmp_path / "uhd.mp4"
    make_clip(src,"color=teal:s=3840x2160:r=4:d=1","null")
    service = VideoMCPService(Settings("offline",tmp_path/"cache",None,"","ffmpeg","ffprobe","yt-dlp"))

    def zoom(count, grid, resolution="original", fmt="jpeg"):
        result = service.zoom_in_frames(str(src),0,.75,pad_sec=0,count=count,as_grid=grid,
                                        resolution=resolution,image_format=fmt,encode_base64=True)
        assert result["frame_count"] == count
        sizes = []
        for desc, encoded in zip(result["images"],result["images_base64"],strict=True):
            raw = base64.b64decode(encoded["data"], validate=True)
            assert raw == Path(desc["path"]).read_bytes()
            with Image.open(io.BytesIO(raw)) as image:
                assert image.size == (desc["width"],desc["height"])
                assert Image.MIME[image.format] == desc["mime_type"] == f"image/{fmt}"
                image.verify()
                sizes.append(image.size)
        print("4K", grid, count, resolution, result["media_resolution"], sizes)
        return result,sizes

    grid, sizes = zoom(4,True)
    assert grid["requested_resolution"] == "original" and grid["media_resolution"] == "high"
    assert "as_grid=false" in grid["resolution_note"] and sizes == [(1440,810)]
    for f in grid["frames"]:
        with Image.open(f["path"]) as image:
            assert image.size == (f["width"],f["height"]) == (3840,2160)
    full,sizes = zoom(2,False)
    assert full["media_resolution"] == "original" and sizes == [(3840,2160)]*2
    single,sizes = zoom(1,True,fmt="png")
    assert single["grid_image"] is None and sizes == [(3840,2160)]
    normal,sizes = zoom(2,True,"medium")
    assert normal["media_resolution"] == "medium" and sizes == [(960,270)]


@pytest.mark.parametrize("start,end", [(7.25,12.25),(7.25,130.25)])
def test_short_and_long_scan_keep_global_pts_and_short_shots(tmp_path,start,end):
    src = tmp_path / "cuts.mp4"
    make_clip(src, "color=black:s=256x144:r=25:d=131",
              "negate=enable='between(n,216,217)+eq(n,272)+between(n,1782,1826)+gte(n,3208)'")
    cuts, motion = scene_and_motion("ffmpeg",src,start,end)
    print("cuts",start,end,cuts)
    expected = [216,218,272,1782,1827,3208]
    assert cuts == pytest.approx([frame/25 for frame in expected if frame/25<end],abs=.001)
    assert all(0 <= t < end-start for t in motion)
