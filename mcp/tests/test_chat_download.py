"""Run the actual yt-dlp selector, downstream HTTP proxy and FFmpeg merge with fixture streams."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread

import pytest

from test_chat_routes import BV, URL
from test_public_bv import clips, setup_public
from video_mcp import security, url_fetcher as uf
from video_mcp.media import default_command_runner, probe_video


@pytest.mark.parametrize("variant", ["native", "analysis", "subtitles", "private_silent", "private_missing"])
def test_real_ytdlp_merge(setup_public, monkeypatch, tmp_path, clips, variant):
    svc, delivery, _, _, _ = setup_public
    inputs = {}
    seen = []
    routed = []

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(inputs[self.path])))
            self.end_headers()
            self.wfile.write(inputs[self.path])

        def log_message(self, *args):
            pass

    for name, stream in [("v.mp4", "0:v"), ("a.m4a", "0:a")]:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(clips["av"]), "-map", stream, "-c", "copy",
                        str(tmp_path / name)], check=True)
        inputs["/" + name] = (tmp_path / name).read_bytes()
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connect = socket.create_connection

        def synthetic_destination(address, *args, **kwargs):
            assert address == ("93.184.216.34", 80)
            routed.append(address)
            return connect(server.server_address, *args, **kwargs)

        monkeypatch.setattr(security.socket, "create_connection", synthetic_destination)
        source = tmp_path / "streams.json"
        source.write_text(json.dumps({"id": BV, "title": "synthetic", "extractor": "BiliBili",
                          "extractor_key": "BiliBili", "webpage_url": URL, "duration": 6,
                          "formats": [
                              {"format_id": "v", "ext": "mp4", "url": "http://fixture.test/v.mp4",
                               "vcodec": "avc1.64001F", "acodec": "none", "height": 96},
                              {"format_id": "a", "ext": "m4a", "url": "http://fixture.test/a.m4a",
                               "vcodec": "none", "acodec": "mp4a.40.2"}]}))

        if variant == "analysis":
            inputs["/alt.mp4"] = clips["unsupported"].read_bytes()
            info = json.loads(source.read_bytes())
            info["formats"] = [{"format_id": "alt", "ext": "mp4", "url": "http://fixture.test/alt.mp4",
                                "vcodec": "mp4v.20.9", "acodec": "mp4a.40.2", "height": 96}]
            source.write_text(json.dumps(info))

        if variant in {"private_silent", "private_missing"}:
            info = json.loads(source.read_bytes())
            info["formats"] = info["formats"][:1]
            if variant == "private_missing":
                info["formats"][0]["acodec"] = "mp4a.40.2"
            source.write_text(json.dumps(info))

        def run(args):
            if args[0] == "yt-dlp":
                assert args[-1] == URL
                # The extractor alone is substituted. No external site or account participates.
                args = [sys.executable, "-B", "-m", "yt_dlp", "--load-info-json", str(source), *args[1:-1]]
            return default_command_runner(args)

        try:
            if variant in {"private_silent", "private_missing"}:
                settings = replace(svc.settings, public_bv_cache=False)
                if variant == "private_silent":
                    path, meta = uf.analysis_video(settings, URL, run)
                    assert not meta.has_audio and meta.source == str(path)
                    assert uf.analysis_video(settings, URL, run)[0] == path
                else:
                    with pytest.raises(uf.MissingAudioTrack):
                        uf.analysis_video(settings, URL, run)
                    assert uf.analysis_video(settings, URL, run, frames_only=True)[0].is_file()
                assert seen == ["/v.mp4"] and not delivery._tickets
                return
            if variant == "subtitles":
                directory = tmp_path / "work"
                info = json.loads(source.read_bytes())
                inputs["/subs.vtt"] = b"WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nOnly_this_request\n"
                info["subtitles"] = {"en": [{"url": "http://fixture.test/subs.vtt", "ext": "vtt"}]}
                source.write_text(json.dumps(info))
                first = uf.fetch_url_metadata_and_subtitles(URL, directory, runner=run)
                assert [cue.text for cue in first.subtitle_cues] == ["Only_this_request"]
                del info["subtitles"]
                source.write_text(json.dumps(info))
                second = uf.fetch_url_metadata_and_subtitles(URL, directory, runner=run)
                assert not second.subtitle_cues and second.warnings
                assert seen == ["/subs.vtt"] and not list(directory.iterdir())
                return
            if variant == "analysis":
                path, meta = uf.analysis_video(svc.settings, URL, run)
                assert meta.video_codec == "mpeg4" and meta.audio_codec == "aac"
                assert path.parent.name == "analysis" and uf.analysis_video(svc.settings, URL, run)[0] == path
                assert seen == ["/alt.mp4"] and not delivery._tickets
                return
            published = uf.public_video(svc.settings, uf.parse_source(BV), run)
            assert len(routed) == 2 and sorted(seen) == ["/a.m4a", "/v.mp4"]
            meta = probe_video(published.path)
            assert meta.video_codec == "h264" and meta.audio_codec == "aac" and meta.duration_sec >= 6
            assert uf.public_video(svc.settings, uf.parse_source(BV), run).cache_hit and len(routed) == 2
        finally:
            server.shutdown()
            thread.join(5)
