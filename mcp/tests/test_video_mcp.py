"""Comprehensive offline unit and end-to-end tests for vidinspect-mcp."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import pytest
import wave
from pathlib import Path
from textwrap import dedent

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import setup_check
from video_mcp.audio import analyze_wav_envelope
from video_mcp.cache import AnalysisCache, build_cache_key, format_report_for_context, normalize_url
from video_mcp.config import Settings, load_dotenv_file
from video_mcp.diagnostics import collect_environment_report
from video_mcp.engines import GeminiNativeEngine, LocalFallbackEngine, choose_engine
from video_mcp.media import (
    compute_sample_timestamps,
    extract_frames,
    probe_video,
    stitch_grid_sheet,
)
from video_mcp.models import TimelineSegment, VideoAnalysisReport, VideoMetadata, format_timestamp, parse_timestamp
from video_mcp.service import VideoMCPService
from video_mcp.subtitles import (
    SubtitleCue,
    filter_asr_hallucinations,
    find_sidecar_subtitles,
    load_subtitle_file,
    parse_bilibili_json,
    parse_srt_or_vtt,
)
from video_mcp.url_fetcher import detect_platform, download_video, fetch_url_metadata_and_subtitles


def _make_synthetic_wav(path: Path, segment_amplitudes: list[tuple[float, float]], sample_rate: int = 8000) -> None:
    """Create a 16-bit mono PCM WAV with controlled per-segment sine amplitudes (0.0..1.0)."""
    frames = bytearray()
    for duration_sec, amp in segment_amplitudes:
        n_samples = int(round(duration_sec * sample_rate))
        for i in range(n_samples):
            val = int(round(amp * 30000.0 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate))))
            val = max(-32767, min(32767, val))
            frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


def _make_solid_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    from PIL import Image

    Image.new("RGB", (width, height), rgb).save(path)


def _mock_png_result(argv):
    pts = round(float(argv[argv.index("-ss") + 1]) * 1_000_000)
    return subprocess.CompletedProcess(argv, 0, stdout="",
        stderr=f"config in time_base: 1/1000000\nn: 0 pts: {pts} pts_time: {pts / 1_000_000}")


def free_profile_env(directory: Path, key: str) -> tuple[Path, ...]:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "test-profile.env"
    path.write_text(f"GEMINI_API_KEY_FREE={key}\n")
    return (path,)


class TestModelsAndConfig(unittest.TestCase):
    def test_timestamp_roundtrip(self) -> None:
        self.assertEqual(format_timestamp(0), "00:00")
        self.assertEqual(format_timestamp(75.2), "01:15")
        self.assertEqual(format_timestamp(3661), "01:01:01")
        self.assertAlmostEqual(parse_timestamp("01:15.5"), 75.5)
        self.assertAlmostEqual(parse_timestamp("01:02:03,250"), 3723.25)
        self.assertAlmostEqual(parse_timestamp(42), 42.0)
        with self.assertRaises(ValueError):
            parse_timestamp("1:2:3:4")

    def test_dotenv_loader_and_settings(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            env_file = Path(tmp) / "test.env"
            env_file.write_text(
                "# comment\n"
                "GEMINI_VIDEO_MODEL='gemini-2.5-pro'\n"
                "export VIDEO_MCP_INLINE_CHAR_LIMIT=2400\n"
                "VIDEO_MCP_CACHE_DIR=" + str(Path(tmp) / "cache") + "\n",
                encoding="utf-8",
            )
            parsed = load_dotenv_file(env_file, override=False)
            self.assertEqual(parsed["GEMINI_VIDEO_MODEL"], "gemini-2.5-pro")
            self.assertEqual(parsed["VIDEO_MCP_INLINE_CHAR_LIMIT"], "2400")

    def test_diagnostics_windows_hints(self) -> None:
        report = collect_environment_report(
            system_name="Windows",
            which_fn=lambda name: "C:/bin/ffmpeg.exe" if name in {"ffmpeg", "ffprobe"} else None,
            pkg_fn=lambda pkg: pkg == "PIL",
            env={"GEMINI_API_KEY_FREE": ""},
        )
        self.assertEqual(report["os"], "Windows")
        self.assertTrue(report["engines_ready"]["local_media"])
        self.assertFalse(report["engines_ready"]["gemini_native"])
        ytdlp_entry = next(d for d in report["dependencies"] if d["name"] == "yt-dlp")
        self.assertIn("winget", ytdlp_entry["install_hint"])


class TestSubtitlesAndAudio(unittest.TestCase):
    def test_parse_srt_vtt_and_bilibili_json(self) -> None:
        srt = (
            "1\n00:00:01,000 --> 00:00:03,500\n<b>Hello</b> world\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nThanks for watching\n"
        )
        cues = parse_srt_or_vtt(srt)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, "Hello world")

        cleaned, flagged = filter_asr_hallucinations(cues)
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(len(flagged), 1)

        bili = json.dumps({"body": [{"from": 1.5, "to": 4.2, "content": "欢迎来到教程"}]})
        bili_cues = parse_bilibili_json(bili)
        self.assertEqual(len(bili_cues), 1)
        self.assertEqual(bili_cues[0].text, "欢迎来到教程")

    def test_filter_repeated_asr_hallucination_loop(self) -> None:
        cues = [
            SubtitleCue(0, 1, "la"),
            SubtitleCue(1, 2, "la"),
            SubtitleCue(2, 3, "la"),
            SubtitleCue(3, 4, "la"),
            SubtitleCue(4, 6, "Actual sentence"),
        ]
        cleaned, flagged = filter_asr_hallucinations(cues)
        self.assertGreaterEqual(len(flagged), 2)
        self.assertEqual(cleaned[-1].text, "Actual sentence")

    def test_wav_envelope_detects_silence_peak_drop_and_bgm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "track.wav"
            # 3s silence, 4s quiet speech-level, 4s loud BGM climax (no subtitles), 2s quiet drop
            _make_synthetic_wav(
                wav_path,
                [(3.0, 0.0), (4.0, 0.08), (4.0, 0.85), (2.0, 0.10)],
            )
            cues = [SubtitleCue(3.0, 7.0, "Narrator speaking before music drop.")]
            res = analyze_wav_envelope(wav_path, window_sec=1.0, subtitle_cues=cues)
            kinds = {e.kind for e in res["events"]}
            self.assertIn("silence", kinds)
            self.assertIn("peak", kinds)
            self.assertIn("drop", kinds)
            self.assertIn("music_or_nonvocal", kinds)
            self.assertGreater(res["dynamic_range_db"], 10.0)


class TestMediaCacheAndUrlFunnel(unittest.TestCase):
    def test_grid_sheet_stitching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            entries = []
            colors = [(220, 40, 40), (40, 200, 40), (40, 80, 220), (220, 200, 40)]
            for idx, rgb in enumerate(colors):
                p = tmp_dir / f"f{idx}.png"
                _make_solid_png(p, 16, 12, rgb)
                entries.append({"path": str(p), "timestamp": format_timestamp(idx * 5)})

            out = stitch_grid_sheet(entries, tmp_dir / "grid.png", cols=2, tile_width=32, tile_height=24)
            self.assertTrue(out.is_file())
            self.assertTrue(out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            from PIL import Image

            with Image.open(out) as image:
                self.assertEqual(image.size, (64, 48))

    def test_cache_save_load_spill_and_chunk(self) -> None:
        from video_mcp.timeline import validate

        with tempfile.TemporaryDirectory() as tmp:
            cache = AnalysisCache(Path(tmp) / "cache")
            meta = VideoMetadata(source="/tmp/demo.mp4", source_type="local", title="Demo", duration_sec=180.0)
            segments = [
                TimelineSegment(
                    start_sec=i * 15.0,
                    end_sec=(i + 1) * 15.0,
                    visual="Detailed visual movement " * 6,
                    dialogue="Spoken explanation " * 6,
                    bgm_and_audio="Synth bassline builds steadily.",
                )
                for i in range(12)
            ]
            report = VideoAnalysisReport(
                cache_key="abc1234567890def1234",
                source="/tmp/demo.mp4",
                engine_used="gemini:gemini-2.5-flash",
                detail="high",
                summary="A 3-minute demo video.",
                music_overview="Upbeat synthwave at ~118 BPM.",
                metadata=meta,
                segments=segments,
                analysis_capture={"timeline_validation": validate(segments, 180, 0, 180)},
            )
            _, md_path = cache.save(report)
            loaded = cache.load(report.cache_key)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(len(loaded.segments), 12)

            spilled = format_report_for_context(loaded, md_path=md_path, inline_char_limit=600)
            self.assertTrue(spilled["spilled_to_disk"])
            self.assertIn("read_timeline_chunk", spilled["markdown"])

            chunk = cache.read_chunk(report.cache_key, 30.0, 60.0)
            self.assertGreaterEqual(chunk["segment_count"], 2)

    @pytest.mark.usefixtures("public_media_dns")
    def test_url_normalization_and_ytdlp_funnel(self) -> None:
        u1 = normalize_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=share")
        u2 = normalize_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(u1, u2)
        self.assertEqual(detect_platform("https://www.bilibili.com/video/BV1xx411c7mD"), "bilibili")

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"

            def fake_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                if "--skip-download" in argv:
                    (work / "subs.zh-Hans.vtt").write_text(
                        "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n第一句字幕\n",
                        encoding="utf-8",
                    )
                    meta_json = json.dumps({"title": "B站测试", "duration": 65, "width": 1280, "height": 720})
                    return subprocess.CompletedProcess(argv, 0, stdout=meta_json, stderr="")
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="ERROR: HTTP Error 403: Forbidden")

            res = fetch_url_metadata_and_subtitles(
                "https://www.bilibili.com/video/BV1xx411c7mD", work, runner=fake_runner
            )
            self.assertEqual(res.metadata.title, "B站测试")
            self.assertEqual(len(res.subtitle_cues), 1)

            with self.assertRaises(RuntimeError) as ctx:
                download_video(
                    "https://www.bilibili.com/video/BV1xx411c7mD", work, runner=fake_runner
                )
            self.assertIn("403", str(ctx.exception))


class TestDualEngineServiceAndMCPProtocol(unittest.TestCase):
    def _build_mock_media_runner(self, wav_template: Path) -> callable:
        def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            prog = Path(argv[0]).name
            if prog == "ffprobe":
                payload = {
                    "format": {"duration": "24.0"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                        },
                        {"codec_type": "audio", "codec_name": "aac"},
                    ],
                }
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
            if prog == "ffmpeg":
                out_path = Path(argv[-1])
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if out_path.suffix == ".wav":
                    out_path.write_bytes(wav_template.read_bytes())
                elif out_path.suffix == ".png":
                    _make_solid_png(out_path, 20, 12, (60, 120, 200))
                if Path(argv[-1]).suffix == ".png":
                    return _mock_png_result(argv)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected command")

        return runner

    def test_engine_routing_and_gemini_native_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "clip.mp4"
            video.write_bytes(b"synthetic-mp4-bytes")
            wav_tpl = tmp_dir / "tpl.wav"
            _make_synthetic_wav(wav_tpl, [(4.0, 0.2)])

            settings_no_key = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache1",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
            )
            chosen, warns = choose_engine("auto", settings_no_key)
            self.assertEqual(chosen, "local")
            self.assertTrue(warns)
            with self.assertRaises(RuntimeError):
                choose_engine("gemini", settings_no_key)

            settings_with_key = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache2",
                gemini_env_files=free_profile_env(tmp_dir / "cache2", "synthetic-local-test-token"),
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
            )

            call_counter = {"n": 0}

            def fake_gemini(cred, model, local_path, yt_url, prompt, **kwargs):
                call_counter["n"] += 1
                self.assertEqual(model, "gemini-2.5-flash")
                self.assertEqual(local_path, video.resolve())
                return json.dumps(
                    {
                        "summary": "A dancer executes a choreographed jump synced to an electronic drop.",
                        "music_overview": "Future bass track at ~128 BPM with a sharp synth drop at 00:08.",
                        "segments": [
                            {
                                "start_sec": 0.0,
                                "end_sec": 8.0,
                                "visual": "Slow camera dolly as dancer prepares.",
                                "dialogue": "[non-vocal]",
                                "bgm_and_audio": "Filtered piano chords and rising snare roll.",
                                "sync_notes": "Lighting flashes on every quarter-note snare hit.",
                                "tags": ["buildup"],
                            },
                            {
                                "start_sec": 8.0,
                                "end_sec": 16.0,
                                "visual": "Hard cut to wide angle as dancer leaps.",
                                "dialogue": "[non-vocal]",
                                "bgm_and_audio": "Full bass drop with supersaw chords.",
                                "sync_notes": "Exact frame-accurate cut on beat 1 at 00:08.",
                                "tags": ["beat-drop", "sync-cut"],
                            },
                        ],
                    }
                )

            service = VideoMCPService(
                settings=settings_with_key,
                runner=self._build_mock_media_runner(wav_tpl),
                gemini_caller=fake_gemini,
            )

            first = service.inspect_video(str(video), engine="auto", focus="Analyze BGM beat sync")
            self.assertFalse(first["cache_hit"])
            self.assertIn("Future bass", first["markdown"])
            self.assertIn("00:08", first["markdown"])
            self.assertEqual(call_counter["n"], 1)

            # Second call hits local disk cache without re-invoking Gemini.
            second = service.inspect_video(str(video), engine="auto", focus="Analyze BGM beat sync")
            self.assertTrue(second["cache_hit"])
            self.assertEqual(call_counter["n"], 1)

    def test_stdio_mcp_protocol_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "lesson.mp4"
            video.write_bytes(b"fake-video-content")
            (tmp_dir / "lesson.srt").write_text(
                "1\n00:00:00,000 --> 00:00:05,000\nIntro to video MCP.\n\n"
                "2\n00:00:05,500 --> 00:00:08,000\nThanks for watching\n",
                encoding="utf-8",
            )
            wav_tpl = tmp_dir / "lesson.wav"
            _make_synthetic_wav(wav_tpl, [(5.0, 0.10), (5.0, 0.80), (4.0, 0.0)])

            # Only media subprocesses are faked. The CLI and SDK use real pipes.
            bootstrap = dedent('''
                import ipaddress
                import sys
                from pathlib import Path
                from functools import partial

                def block_network(event, args):
                    if event == "socket.connect":
                        address = args[1]
                        if not isinstance(address, tuple) or not ipaddress.ip_address(address[0]).is_loopback:
                            raise AssertionError("STDIO fixture must remain offline")

                sys.addaudithook(block_network)
                from test_video_mcp import TestDualEngineServiceAndMCPProtocol
                from video_mcp import adaptive, server
                adaptive.scene_and_motion = lambda *_: ([], {})

                runner = TestDualEngineServiceAndMCPProtocol()._build_mock_media_runner(Path("lesson.wav"))
                server.VideoMCPService = partial(server.VideoMCPService, runner=runner)
                raise SystemExit(server.main(["--transport", "stdio"]))
            ''')
            tests_dir = Path(__file__).resolve().parent
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", "-c", bootstrap],
                cwd=tmp_dir,
                env={
                    "PYTHONPATH": os.pathsep.join((str(tests_dir.parent), str(tests_dir), os.environ.get("PYTHONPATH", ""))),
                    "HOME": str(tmp_dir),
                    "USERPROFILE": str(tmp_dir),
                    "VIDEO_MCP_CACHE_DIR": str(tmp_dir / "cache"),
                },
            )

            async def exchange():
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as client:
                        initialized = await client.initialize()
                        self.assertEqual(initialized.server_info.name, "vidinspect-mcp")
                        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                        self.assertEqual(set(tools), {
                            "inspect_video", "probe_video", "read_timeline_chunk", "zoom_in_frames",
                            "create_video_upload", "get_video_analysis_progress", "get_video_upload_status",
                            "check_environment",
                        })
                        for tool in tools.values():
                            self.assertEqual(tool.annotations.read_only_hint, tool.name != "inspect_video")
                            self.assertFalse(tool.annotations.destructive_hint)
                        properties = tools["zoom_in_frames"].input_schema["properties"]
                        self.assertIs(properties["return_images"]["default"], True)
                        self.assertNotIn("encode_base64", properties)
                        self.assertNotIn("include_grid", tools["inspect_video"].input_schema["properties"])

                        environment = await client.call_tool("check_environment")
                        self.assertFalse(environment.is_error)
                        self.assertTrue(json.loads(environment.content[0].text)["engines_ready"]["stdio"])

                        from conftest import task_outcome
                        reply = await client.call_tool("inspect_video", {
                            "source": str(video), "engine": "local", "detail": "balanced",
                        })
                        self.assertFalse(reply.is_error)
                        report = json.loads(reply.content[0].text)
                        if report["status"] in ("queued", "running"):
                            task_id = report["task_id"]
                            report = await task_outcome(client.call_tool, task_id)
                            self.assertEqual(report["task_id"], task_id)
                        else:
                            self.assertNotIn("task_id", report)
                        self.assertEqual(report["status"], "completed")
                        self.assertEqual(report["effective_analysis"]["analysis_method"], "local")
                        self.assertNotIn("grid_images", report)
                        md = (tmp_dir / "cache" / report["cache_key"] / "report.md").read_text(encoding="utf-8")
                        if "task_id" in report:
                            self.assertNotIn("markdown", report)  # Progress returns a compact receipt.
                        else:
                            self.assertEqual(report["markdown"], md)
                        self.assertIn("Intro to video MCP", md)
                        self.assertIn("Audio Energy & Dynamic Events", md)
                        self.assertFalse(list((tmp_dir / "cache" / report["cache_key"]).rglob("*.png")))

                        chunk = await client.call_tool("read_timeline_chunk", {
                            "cache_key": report["cache_key"], "start_time": "00:00", "end_time": "00:15",
                        })
                        self.assertFalse(chunk.is_error)
                        self.assertIsNone(chunk.structured_content)
                        self.assertGreaterEqual(json.loads(chunk.content[0].text)["segment_count"], 1)

                        zoom = await client.call_tool("zoom_in_frames", {
                            "source": str(video), "start_time": "00:02", "end_time": "00:10",
                            "count": 4, "as_grid": True, "return_images": True, "image_format": "png",
                        })
                        self.assertFalse(zoom.is_error)
                        self.assertIsNone(zoom.structured_content)
                        text, picture = zoom.content
                        self.assertEqual(text.type, "text")
                        self.assertEqual(picture.type, "image")
                        self.assertEqual(picture.mime_type, "image/png")
                        metadata = json.loads(text.text)
                        self.assertEqual(metadata["images"], [{
                            "path": metadata["grid_image"], "width": 960, "height": 540, "mime_type": "image/png",
                            "timestamps_sec": [frame["timestamp_sec"] for frame in metadata["frames"]],
                        }])
                        from PIL import Image
                        with Image.open(io.BytesIO(base64.b64decode(picture.data))) as image:
                            image.load()
                            self.assertEqual(image.format, "PNG")
                            self.assertEqual(image.size, (960, 540))

                        error = await client.call_tool("inspect_video", {
                            "source": str(video), "segment_index": "1",
                        })
                        self.assertTrue(error.is_error)
                        self.assertEqual(error.structured_content, json.loads(error.content[0].text))
                        self.assertEqual(error.structured_content["error_code"], "SEGMENT_INDEX_INVALID")

            asyncio.run(asyncio.wait_for(exchange(), timeout=20))

    def test_setup_check_cli_json(self) -> None:
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            code = setup_check.main(["--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("dependencies", parsed)
        self.assertIn("engines_ready", parsed)
        self.assertIn("mcp_sdk_mode", parsed)


class TestMCPSDKCompatibility(unittest.TestCase):
    """Exercise MCP startup and HTTP policy."""

    def _install_fake_mcp_v2(self) -> dict[str, object]:
        import types as pytypes
        from mcp.server.mcpserver import exceptions

        mcp_pkg = pytypes.ModuleType("mcp")
        mcp_server_pkg = pytypes.ModuleType("mcp.server")
        mcp_server_mod = pytypes.ModuleType("mcp.server.mcpserver")
        mcp_sec_mod = pytypes.ModuleType("mcp.server.transport_security")

        class FakeTransportSecuritySettings:
            def __init__(
                self,
                *,
                enable_dns_rebinding_protection: bool = True,
                allowed_hosts: list[str] | None = None,
                allowed_origins: list[str] | None = None,
            ) -> None:
                self.enable_dns_rebinding_protection = enable_dns_rebinding_protection
                self.allowed_hosts = list(allowed_hosts or [])
                self.allowed_origins = list(allowed_origins or [])

        class FakeMCPServer:
            def __init__(self, name: str, *, version: str = "") -> None:
                # Strict v2 constructor: host/port must NOT be passed here.
                self.name = name
                self.version = version
                self.tools: dict[str, tuple[object, object]] = {}
                self.app_kwargs: dict[str, object] = {}

            def tool(self, *, annotations=None, structured_output=None, title=None, meta=None):
                def decorator(fn):
                    self.tools[fn.__name__] = (fn, annotations)
                    return fn

                return decorator

            def streamable_http_app(
                self,
                *,
                host: str = "127.0.0.1",
                streamable_http_path: str = "/mcp",
                stateless_http: bool = False,
                json_response: bool = False,
                transport_security=None,
            ):
                self.app_kwargs = {
                    "host": host,
                    "streamable_http_path": streamable_http_path,
                    "stateless_http": stateless_http,
                    "json_response": json_response,
                    "transport_security": transport_security,
                    "tools": dict(self.tools),
                }

                async def inner_app(scope, receive, send):
                    if scope["type"] == "lifespan":
                        return
                    if scope.get("path") != streamable_http_path:
                        await send({"type": "http.response.start", "status": 404, "headers": []})
                        await send({"type": "http.response.body", "body": b"Not Found"})
                        return
                    body = b'{"ok":true}'
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 200,
                            "headers": [(b"content-type", b"application/json")],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})

                inner_app.meta = self.app_kwargs  # type: ignore[attr-defined]
                return inner_app

        mcp_server_mod.MCPServer = FakeMCPServer  # type: ignore[attr-defined]
        mcp_server_pkg.MCPServer = FakeMCPServer  # type: ignore[attr-defined]
        mcp_sec_mod.TransportSecuritySettings = FakeTransportSecuritySettings  # type: ignore[attr-defined]

        return {
            "mcp": mcp_pkg,
            "mcp.server": mcp_server_pkg,
            "mcp.server.mcpserver": mcp_server_mod,
            "mcp.server.mcpserver.exceptions": exceptions,
            "mcp.server.transport_security": mcp_sec_mod,
        }

    def test_public_http_requires_explicit_authorization(self) -> None:
        from unittest import mock
        from video_mcp import server as srv

        args = [
            "--transport", "streamable-http", "--host", "127.0.0.1",
            "--port", "8765", "--path", "/video-mcp", "--allowed-host", "video.example.com",
            "--stateless-http", "--json-response",
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            "os.environ", {"VIDEO_MCP_CACHE_DIR": tmp, "VIDEO_MCP_AUTH_TOKEN": "", "VIDEO_MCP_OAUTH_PASSCODE": ""}
        ), mock.patch("uvicorn.run") as run:
            self.assertEqual(srv.main(args), 2)
            run.assert_not_called()
            self.assertEqual(srv.main(args + ["--allow-anonymous"]), 0)

        (app,), kwargs = run.call_args
        self.assertEqual(kwargs["port"], 8765)
        self.assertEqual(app.mcp_path, "/video-mcp")
        self.assertIn("/video-mcp", {route.path for route in app.app.routes})

    def test_mcp_sdk_v2_authenticated_streamable_http_asgi(self) -> None:
        import asyncio
        import contextlib
        import types as pytypes
        from unittest import mock
        from video_mcp import server as srv

        uvicorn_calls: list[dict[str, object]] = []
        fake_uvicorn = pytypes.ModuleType("uvicorn")

        def fake_uvicorn_run(app, *, host: str, port: int, log_config: dict):
            uvicorn_calls.append({"app": app, "host": host, "port": port})

        fake_uvicorn.run = fake_uvicorn_run  # type: ignore[attr-defined]
        fake_mods = self._install_fake_mcp_v2()
        fake_mods["uvicorn"] = fake_uvicorn

        with mock.patch.dict("sys.modules", fake_mods):
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = srv.main(
                    [
                        "--transport",
                        "streamable-http",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8777",
                        "--allowed-host",
                        "video.example.com",
                        "--auth-token",
                        "s3cr3t-token-xyz",
                    ]
                )

        self.assertEqual(rc, 0)
        self.assertEqual(len(uvicorn_calls), 1)
        self.assertEqual(uvicorn_calls[0]["port"], 8777)
        asgi_app = uvicorn_calls[0]["app"]

        async def _call_http(host_hdr: str, auth_hdr: str | None = None) -> tuple[int, dict[bytes, bytes]]:
            headers = [(b"host", host_hdr.encode("latin-1"))]
            if auth_hdr is not None:
                headers.append((b"authorization", auth_hdr.encode("latin-1")))
            sent: list[dict[str, object]] = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(event):
                sent.append(event)

            await asgi_app({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive, send)
            start = next(e for e in sent if e["type"] == "http.response.start")
            return int(start["status"]), {k.lower(): v for k, v in start.get("headers", [])}

        # 1. Disallowed Host -> 421
        st_421, _ = asyncio.run(_call_http("evil.example.com", "Bearer s3cr3t-token-xyz"))
        self.assertEqual(st_421, 421)

        # 2. Allowed Host without token -> 401 + WWW-Authenticate
        st_401_missing, hdrs_401 = asyncio.run(_call_http("video.example.com"))
        self.assertEqual(st_401_missing, 401)
        self.assertIn(b"www-authenticate", hdrs_401)

        # 3. Allowed Host with wrong token -> 401
        st_401_wrong, _ = asyncio.run(_call_http("video.example.com", "Bearer wrong-token"))
        self.assertEqual(st_401_wrong, 401)

        # 4. Allowed Host with valid Bearer token -> 200
        st_200, _ = asyncio.run(_call_http("video.example.com:443", "Bearer s3cr3t-token-xyz"))
        self.assertEqual(st_200, 200)

        # 5. Lifespan scope forwards cleanly
        async def _noop(event=None):
            return {}

        asyncio.run(asgi_app({"type": "lifespan"}, _noop, _noop))

        # 6. Verify default URL-only local-file sandbox was applied in streamable-http mode
        check_fn = asgi_app.app.meta["tools"]["check_environment"][0]
        env_info = json.loads(check_fn())
        self.assertFalse(env_info["security"]["allow_local_files"])
        self.assertTrue(env_info["security"]["http_auth_configured"])

    def test_missing_mcp_rejects_both_transports_cleanly(self) -> None:
        import contextlib
        from unittest import mock
        from video_mcp import server as srv

        missing_mods = {
            "mcp": None,
            "mcp.server": None,
            "mcp.server.mcpserver": None,
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            "os.environ", {"VIDEO_MCP_CACHE_DIR": tmp}
        ), mock.patch.dict("sys.modules", missing_mods), mock.patch("sys.stdin", io.StringIO()):
            for transport in ("stdio", "streamable-http"):
                with self.subTest(transport=transport):
                    stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stderr(stderr_buf), contextlib.redirect_stdout(stdout_buf):
                        rc = srv.main(["--transport", transport])
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout_buf.getvalue(), "")
                    self.assertIn(transport, stderr_buf.getvalue())
                    self.assertIn("mcp>=2.3.0,<3", stderr_buf.getvalue())

    def test_diagnostics_reports_official_mcp_transport_readiness(self) -> None:
        rep_v2 = collect_environment_report(
            system_name="Windows",
            which_fn=lambda _: None,
            pkg_fn=lambda name: name in {"mcp", "mcp.server.mcpserver"},
            env={},
        )
        self.assertEqual(rep_v2["mcp_sdk_mode"], "v2 (MCPServer)")
        self.assertTrue(rep_v2["engines_ready"]["streamable_http"])
        self.assertTrue(rep_v2["engines_ready"]["stdio"])

        rep_unsupported = collect_environment_report(
            system_name="Windows",
            which_fn=lambda _: None,
            pkg_fn=lambda name: name in {"mcp", "mcp.server.fastmcp"},
            env={},
        )
        self.assertFalse(rep_unsupported["engines_ready"]["mcp_sdk"])
        self.assertFalse(rep_unsupported["engines_ready"]["streamable_http"])
        self.assertFalse(rep_unsupported["engines_ready"]["stdio"])


class TestSecuritySandboxingAndPackaging(unittest.TestCase):
    """Verify local path sandboxing, cache_key validation, and packaged vidinspect-check entrypoint."""

    def test_url_only_mode_blocks_local_files_and_file_uris(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            secret = tmp_dir / "secret.mp4"
            secret.write_bytes(b"sensitive")
            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=False,
            )
            service = VideoMCPService(settings=settings)
            with self.assertRaises(PermissionError):
                service.inspect_video(str(secret), engine="local")
            with self.assertRaises(PermissionError):
                service.zoom_in_frames(str(secret), "00:00", "00:02")
            with self.assertRaises(PermissionError):
                service.inspect_video(f"file://{secret}", engine="local")

    def test_allowed_media_dir_sandbox_blocks_outside_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            allowed = tmp_dir / "allowed"
            outside = tmp_dir / "outside"
            allowed.mkdir()
            outside.mkdir()

            ok_video = allowed / "ok.mp4"
            ok_video.write_bytes(b"ok-video")
            outside_video = outside / "private.mp4"
            outside_video.write_bytes(b"private-video")

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=True,
                allowed_media_dirs=(allowed,),
            )

            def fake_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                if Path(argv[0]).name == "ffprobe":
                    payload = {"format": {"duration": "4.0"}, "streams": [{"codec_type": "video", "width": 640, "height": 360}]}
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no-op")

            service = VideoMCPService(settings=settings, runner=fake_runner)

            # Outside path and dot-dot traversal must raise PermissionError (not FileNotFoundError).
            with self.assertRaises(PermissionError):
                service.inspect_video(str(outside_video), engine="local")
            with self.assertRaises(PermissionError):
                service.inspect_video(str(allowed / ".." / "outside" / "private.mp4"), engine="local")
            with self.assertRaises(PermissionError):
                service.inspect_video(str(outside / "nonexistent.mp4"), engine="local")

            # Inside allowed dir works normally.
            res = service.inspect_video(str(ok_video), engine="local", detail="low")
            self.assertEqual(res["engine_used"], "local:ffmpeg+envelope")

            # Cache key path traversal is rejected.
            with self.assertRaises(ValueError):
                service.read_timeline_chunk("../../etc/passwd", "00:00", "00:05")

    def test_packaged_check_cli_entrypoint(self) -> None:
        import contextlib
        import tomllib
        from video_mcp import check_cli

        pyproject = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
        script_target = pyproject["project"]["scripts"]["vidinspect-check"]
        self.assertEqual(script_target, "video_mcp.check_cli:main")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = check_cli.main(["--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("mcp_sdk_mode", parsed)


class TestOAuthAndPrivateVideoUpload(unittest.TestCase):
    """End-to-end offline tests for ChatGPT Web OAuth 2.1 + private browser video upload workflow."""

    def test_obsolete_upload_setting_and_signed_size_claim_are_inert(self) -> None:
        import asyncio
        import hashlib
        import hmac
        import os
        import time
        from unittest.mock import patch
        from video_mcp.http_app import VideoHttpASGIApp
        from video_mcp.uploads import _b64url_encode

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VIDEO_MCP_CACHE_DIR": tmp, "VIDEO_MCP_MAX_UPLOAD_MB": "95",
        }):
            svc = VideoMCPService(Settings.from_env([Path(tmp) / ".env"]))
            ticket = svc.create_video_upload()
            uid = ticket["upload_id"]
            self.assertNotIn("max_bytes", ticket)
            self.assertNotIn("max_upload_mb", svc.check_environment()["security"])
            now = int(time.time())
            old_claim = _b64url_encode(json.dumps({"u": uid, "i": now, "e": now + 60, "m": 1024 * 1024}).encode())
            signature = hmac.new(svc.uploads._signing_key, old_claim.encode(), hashlib.sha256).digest()
            old_ticket = f"{old_claim}.{_b64url_encode(signature)}"
            body = b"v" * (1024 * 1024 + 1)
            app = VideoHttpASGIApp(lambda s, r, send: None, allowed_hosts=["video.example.com"], upload_manager=svc.uploads)
            status, _, page = asyncio.run(self._asgi_request(app, "GET", f"/upload/{uid}"))
            self.assertEqual(status, 200)
            self.assertNotIn("上限".encode(), page)
            status, _, receipt = asyncio.run(self._asgi_request(app, "POST", f"/upload/{uid}", headers={
                "content-type": "video/mp4", "x-filename": "sample.mp4", "x-upload-token": old_ticket,
                "content-length": str(len(body)),
            }, body=body))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(receipt)["size_bytes"], len(body))
            self.assertNotIn("max_bytes", json.loads(receipt))

    async def _asgi_request(
        self,
        app,
        method: str,
        path: str,
        *,
        host: str = "video.example.com",
        query: str = "",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        raw_headers = [(b"host", host.encode("latin-1"))]
        for k, v in (headers or {}).items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        sent: list[dict[str, object]] = []
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(event):
            sent.append(event)

        scope = {
            "type": "http",
            "method": method.upper(),
            "path": path,
            "query_string": query.encode("latin-1"),
            "headers": raw_headers,
        }
        await app(scope, receive, send)
        start = next(e for e in sent if e["type"] == "http.response.start")
        resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
        resp_body = b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body")
        return int(start["status"]), resp_headers, resp_body

    @unittest.mock.patch("video_mcp.adaptive.scene_and_motion", return_value=([], {}))
    def test_oauth21_full_handshake_pkce_refresh_and_private_upload(self, _scan) -> None:
        import asyncio
        import base64
        import contextlib
        import hashlib
        import os
        import re
        import types as pytypes
        from unittest import mock
        from urllib.parse import parse_qs, urlencode, urlsplit
        from video_mcp import server as srv

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cache_dir = tmp_dir / "cache"

            uvicorn_calls: list[dict[str, object]] = []
            fake_uvicorn = pytypes.ModuleType("uvicorn")

            def fake_uvicorn_run(app, *, host: str, port: int, log_config: dict):
                uvicorn_calls.append({"app": app, "host": host, "port": port})

            fake_uvicorn.run = fake_uvicorn_run  # type: ignore[attr-defined]
            fake_mods = TestMCPSDKCompatibility()._install_fake_mcp_v2()
            fake_mods["uvicorn"] = fake_uvicorn

            env_patch = {
                "VIDEO_MCP_CACHE_DIR": str(cache_dir),
                "VIDEO_MCP_AUTH_TOKEN": "",
                "VIDEO_MCP_OAUTH_PASSCODE": "",
            }
            with mock.patch.dict(os.environ, env_patch), mock.patch.dict("sys.modules", fake_mods):
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    rc = srv.main(
                        [
                            "--transport",
                            "streamable-http",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            "8788",
                            "--public-base-url",
                            "https://video.example.com",
                            "--oauth-passcode",
                            "my-owner-code-2026",
                        ]
                    )

            self.assertEqual(rc, 0)
            self.assertEqual(len(uvicorn_calls), 1)
            asgi_app = uvicorn_calls[0]["app"]

            async def run_flow() -> None:
                # 1. Wrong host rejected with 421
                st, _, _ = await self._asgi_request(asgi_app, "GET", "/.well-known/oauth-protected-resource", host="bad.test")
                self.assertEqual(st, 421)

                # 2. Unauthenticated /mcp returns 401 with RFC 9728 resource_metadata pointer
                st, hdrs, _ = await self._asgi_request(asgi_app, "POST", "/mcp")
                self.assertEqual(st, 401)
                self.assertIn("resource_metadata=", hdrs.get("www-authenticate", ""))

                # 3. Protected resource metadata (RFC 9728) & authorization server metadata (RFC 8414)
                st, _, body = await self._asgi_request(asgi_app, "GET", "/.well-known/oauth-protected-resource")
                self.assertEqual(st, 200)
                prm = json.loads(body.decode("utf-8"))
                self.assertEqual(prm["resource"], "https://video.example.com/mcp")
                self.assertEqual(prm["authorization_servers"], ["https://video.example.com"])

                st, _, body = await self._asgi_request(asgi_app, "GET", "/.well-known/oauth-authorization-server")
                self.assertEqual(st, 200)
                asm = json.loads(body.decode("utf-8"))
                self.assertIn("S256", asm["code_challenge_methods_supported"])
                self.assertIn("offline_access", asm["scopes_supported"])

                # 4. Dynamic Client Registration (RFC 7591)
                dcr_req = json.dumps(
                    {
                        "client_name": "ChatGPT Web",
                        "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                        "token_endpoint_auth_method": "none",
                    }
                ).encode("utf-8")
                st, _, body = await self._asgi_request(
                    asgi_app, "POST", "/oauth/register", headers={"content-type": "application/json"}, body=dcr_req
                )
                self.assertEqual(st, 201)
                client_id = json.loads(body.decode("utf-8"))["client_id"]

                # 5. GET /oauth/authorize with PKCE S256
                verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk-extra-entropy"
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )
                auth_params = {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                    "state": "xyz-state",
                    "scope": "mcp:tools offline_access",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "https://video.example.com/mcp",
                }
                st, _, html_bytes = await self._asgi_request(
                    asgi_app, "GET", "/oauth/authorize", query=urlencode(auth_params)
                )
                self.assertEqual(st, 200)
                html_text = html_bytes.decode("utf-8")
                m = re.search(r'name="csrf_nonce"\s+value="([^"]+)"', html_text)
                self.assertIsNotNone(m)
                csrf_nonce = m.group(1)

                # 6. Wrong passcode returns 401 and fresh csrf_nonce
                bad_form = urlencode({**auth_params, "csrf_nonce": csrf_nonce, "passcode": "wrong", "decision": "approve"}).encode("utf-8")
                st, _, retry_html = await self._asgi_request(
                    asgi_app,
                    "POST",
                    "/oauth/authorize",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    body=bad_form,
                )
                self.assertEqual(st, 401)
                m2 = re.search(r'name="csrf_nonce"\s+value="([^"]+)"', retry_html.decode("utf-8"))
                self.assertIsNotNone(m2)
                csrf_nonce_2 = m2.group(1)

                # 7. Correct passcode redirects with authorization code
                ok_form = urlencode(
                    {**auth_params, "csrf_nonce": csrf_nonce_2, "passcode": "my-owner-code-2026", "decision": "approve"}
                ).encode("utf-8")
                st, hdrs, _ = await self._asgi_request(
                    asgi_app,
                    "POST",
                    "/oauth/authorize",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    body=ok_form,
                )
                self.assertEqual(st, 302)
                redirect_qs = parse_qs(urlsplit(hdrs["location"]).query)
                self.assertEqual(redirect_qs["state"][0], "xyz-state")
                auth_code = redirect_qs["code"][0]

                # 8. Exchange code + PKCE verifier for access + refresh grant
                tok_form = urlencode(
                    {
                        "grant_type": "authorization_code",
                        "client_id": client_id,
                        "code": auth_code,
                        "redirect_uri": auth_params["redirect_uri"],
                        "code_verifier": verifier,
                        "resource": "https://video.example.com/mcp",
                    }
                ).encode("utf-8")
                st, _, body = await self._asgi_request(
                    asgi_app,
                    "POST",
                    "/oauth/token",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    body=tok_form,
                )
                self.assertEqual(st, 200)
                tok_data = json.loads(body.decode("utf-8"))
                access_val = tok_data["access_token"]
                refresh_val = tok_data["refresh_token"]
                self.assertTrue(access_val.startswith("gvm_at_"))
                self.assertTrue(refresh_val.startswith("gvm_rt_"))

                # 9. Authenticated /mcp succeeds with 200
                st, _, _ = await self._asgi_request(
                    asgi_app, "POST", "/mcp", headers={"authorization": f"Bearer {access_val}"}
                )
                self.assertEqual(st, 200)

                # 10. Refresh token rotates and issues new working access token
                ref_form = urlencode(
                    {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_val}
                ).encode("utf-8")
                st, _, body = await self._asgi_request(
                    asgi_app,
                    "POST",
                    "/oauth/token",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    body=ref_form,
                )
                self.assertEqual(st, 200)
                rotated_access = json.loads(body.decode("utf-8"))["access_token"]
                st, _, _ = await self._asgi_request(
                    asgi_app, "POST", "/mcp", headers={"authorization": f"Bearer {rotated_access}"}
                )
                self.assertEqual(st, 200)

                # 11. Stateless read-only upload ticket & hardened header-only single-use upload flow
                tools = asgi_app.app.meta["tools"]
                for name, (_, ann) in tools.items():
                    self.assertEqual(ann.read_only_hint, name != "inspect_video")

                uploads_dir = cache_dir / "uploads"
                self.assertFalse(uploads_dir.exists())
                create_res = json.loads(tools["create_video_upload"][0](valid_minutes=15))
                # Stateless ticket creation MUST NOT write anything to disk.
                self.assertFalse(uploads_dir.exists())
                upload_id = create_res["upload_id"]
                upload_ticket = create_res["upload_ticket"]
                source_ref = create_res["source_ref"]
                self.assertTrue(create_res["single_use"])
                self.assertTrue(create_res["requires_passcode"])
                # Ticket lives in URL #fragment, NEVER in query string (?token=...)
                self.assertIn("#ticket=", create_res["upload_url"])
                self.assertNotIn("?token=", create_res["upload_url"])

                # Status before upload reports pending cleanly without error
                pending_res = json.loads(tools["get_video_upload_status"][0](upload_id=upload_id))
                self.assertEqual(pending_res["status"], "pending")
                self.assertFalse(pending_res["ready"])

                # Passing ?token= or ?ticket= in query string is strictly rejected with 400
                st, _, _ = await self._asgi_request(
                    asgi_app, "GET", f"/upload/{upload_id}", query="token=leak-attempt"
                )
                self.assertEqual(st, 400)
                st, _, _ = await self._asgi_request(
                    asgi_app, "POST", f"/upload/{upload_id}", query="ticket=leak-attempt", body=b"abc"
                )
                self.assertEqual(st, 400)

                # Clean GET /upload/<id> returns 200 HTML shell with no secret in URL
                st, hdrs, page_bytes = await self._asgi_request(asgi_app, "GET", f"/upload/{upload_id}")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                self.assertIn(source_ref, page_bytes.decode("utf-8"))

                # POST without X-Upload-Token returns 403
                st, _, _ = await self._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{upload_id}",
                    headers={"content-type": "video/mp4", "x-filename": "demo_clip.mp4"},
                    body=b"synthetic-uploaded-mp4-payload-bytes",
                )
                self.assertEqual(st, 403)

                # POST with valid ticket but missing/wrong X-Owner-Passcode returns 401 in OAuth mode
                st, _, _ = await self._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{upload_id}",
                    headers={
                        "content-type": "video/mp4",
                        "x-filename": "demo_clip.mp4",
                        "x-upload-token": upload_ticket,
                    },
                    body=b"synthetic-uploaded-mp4-payload-bytes",
                )
                self.assertEqual(st, 401)

                # POST with valid X-Upload-Token + X-Owner-Passcode succeeds (200)
                st, _, up_body = await self._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{upload_id}",
                    headers={
                        "content-type": "video/mp4",
                        "x-filename": "demo_clip.mp4",
                        "x-upload-token": upload_ticket,
                        "x-owner-passcode": "my-owner-code-2026",
                    },
                    body=b"synthetic-uploaded-mp4-payload-bytes",
                )
                self.assertEqual(st, 200)
                up_meta = json.loads(up_body.decode("utf-8"))
                self.assertEqual(up_meta["status"], "ready")
                self.assertTrue(up_meta["ready"])
                self.assertEqual(up_meta["filename"], "demo_clip.mp4")

                # Reusing the same single-use ticket MUST fail with 409 Conflict
                st, _, _ = await self._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{upload_id}",
                    headers={
                        "content-type": "video/mp4",
                        "x-filename": "overwrite.mp4",
                        "x-upload-token": upload_ticket,
                        "x-owner-passcode": "my-owner-code-2026",
                    },
                    body=b"overwrite-attempt",
                )
                self.assertEqual(st, 409)

                # Status tool reflects ready state
                status_res = json.loads(tools["get_video_upload_status"][0](upload_id=upload_id))
                self.assertEqual(status_res["status"], "ready")
                self.assertEqual(status_res["source_ref"], source_ref)

                # check_environment in streamable-http mode reports expose_host_paths=False
                env_res = json.loads(tools["check_environment"][0]())
                self.assertFalse(env_res["security"]["expose_host_paths"])
                self.assertTrue(env_res["security"]["upload_single_use"])
                self.assertTrue(env_res["security"]["upload_requires_passcode"])

            asyncio.run(run_flow())

            # 12. Verify upload:<id> inspection & zoom_in_frames redact all host absolute paths in remote HTTP mode
            remote_http_settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=cache_dir,
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=False,
                expose_host_paths=False,
            )

            def fake_media(argv: list[str]) -> subprocess.CompletedProcess[str]:
                prog = Path(argv[0]).name
                if prog == "ffprobe":
                    payload = {"format": {"duration": "6.0"}, "streams": [{"codec_type": "video", "width": 640, "height": 360}]}
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
                if prog == "ffmpeg":
                    out_path = Path(argv[-1])
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    if out_path.suffix == ".png":
                        _make_solid_png(out_path, 20, 12, (80, 160, 220))
                    if Path(argv[-1]).suffix == ".png":
                        return _mock_png_result(argv)
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="skip")

            svc = VideoMCPService(settings=remote_http_settings, runner=fake_media)
            upload_dirs = [p.name for p in (cache_dir / "uploads").iterdir() if p.is_dir()]
            self.assertEqual(len(upload_dirs), 1)
            ref = f"upload:{upload_dirs[0]}"

            res = svc.inspect_video(ref, engine="local", detail="balanced")
            self.assertEqual(res["engine_used"], "local:ffmpeg+envelope")
            self.assertEqual(res["source"], ref)
            self.assertTrue(res["report_path"].startswith("cache:"))
            self.assertNotIn("grid_images", res)
            self.assertNotIn(str(cache_dir), json.dumps(res))
            self.assertNotIn(str(tmp_dir), json.dumps(res))

            zoom_res = svc.zoom_in_frames(ref, "00:01", "00:05", count=4, as_grid=True, encode_base64=True)
            self.assertEqual(zoom_res["source"], ref)
            self.assertTrue(str(zoom_res["grid_image"]).startswith("cache:"))
            for fr in zoom_res["frames"]:
                self.assertTrue(str(fr["path"]).startswith("cache:"))
            for img in zoom_res["images_base64"]:
                self.assertTrue(str(img["path"]).startswith("cache:"))
            zoom_meta_only = {k: v for k, v in zoom_res.items() if k != "images_base64"}
            self.assertNotIn(str(cache_dir), json.dumps(zoom_meta_only))
            self.assertNotIn(str(tmp_dir), json.dumps(zoom_meta_only))

            # Arbitrary local path outside uploads is still blocked
            outside_file = tmp_dir / "host_secret.mp4"
            outside_file.write_bytes(b"nope")
            with self.assertRaises(PermissionError):
                svc.inspect_video(str(outside_file), engine="local")


class TestRuntimeEngineAndResolutionControls(unittest.TestCase):
    """Verify manual default_engine switch, media_resolution routing/caching, and /settings hot-reload."""

    @unittest.mock.patch("video_mcp.adaptive.scene_and_motion", return_value=([], {}))
    def test_default_engine_switch_and_media_resolution_routing(self, _scan) -> None:
        from video_mcp.engines import _build_gemini_generation_config

        class FakeMediaResEnum:
            MEDIA_RESOLUTION_LOW = "ENUM_LOW"
            MEDIA_RESOLUTION_MEDIUM = "ENUM_MEDIUM"
            MEDIA_RESOLUTION_HIGH = "ENUM_HIGH"

        class FakeGenConfig:
            def __init__(self, *, media_resolution=None) -> None:
                self.media_resolution = media_resolution

        class FakeTypesMod:
            MediaResolution = FakeMediaResEnum
            GenerateContentConfig = FakeGenConfig

        cfg_low = _build_gemini_generation_config(FakeTypesMod, "low")
        cfg_high = _build_gemini_generation_config(FakeTypesMod, "high")
        self.assertEqual(cfg_low.media_resolution, "MEDIA_RESOLUTION_LOW")
        self.assertEqual(cfg_high.media_resolution, "MEDIA_RESOLUTION_HIGH")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "clip.mp4"
            video.write_bytes(b"synthetic-mp4-for-routing")
            wav_tpl = tmp_dir / "tpl.wav"
            _make_synthetic_wav(wav_tpl, [(4.0, 0.2)])

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                gemini_env_files=free_profile_env(tmp_dir / "cache", "fake-key-present"),
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                default_engine="local",
                media_resolution="low",
            )

            seen_resolutions: list[str] = []

            def fake_gemini(api_key, model, local_path, yt_url, prompt, *, media_resolution="medium", **kwargs):
                seen_resolutions.append(media_resolution)
                return json.dumps(
                    {
                        "summary": f"Analyzed at {media_resolution}",
                        "music_overview": "Steady synth pulse.",
                        "segments": [
                            {
                                "start_sec": 0.0,
                                "end_sec": 4.0,
                                "visual": "Test scene",
                                "dialogue": "[non-vocal]",
                                "bgm_and_audio": "Synth",
                                "sync_notes": "",
                                "tags": [media_resolution],
                            }
                        ],
                    }
                )

            runner = TestDualEngineServiceAndMCPProtocol()._build_mock_media_runner(wav_tpl)
            svc = VideoMCPService(settings=settings, runner=runner, gemini_caller=fake_gemini)

            # 1. With default_engine='local', default call stays free/local even though the Free Profile is configured.
            res_local = svc.inspect_video(str(video))
            self.assertEqual(res_local["engine_used"], "local:ffmpeg+envelope")
            self.assertEqual(res_local["media_resolution"], "low")
            self.assertEqual(seen_resolutions, [])

            # 2. Explicitly requesting engine='gemini' inherits default media_resolution='low'.
            res_gem_low = svc.inspect_video(str(video), engine="gemini")
            self.assertEqual(res_gem_low["engine_used"], "gemini:gemini-2.5-flash")
            self.assertEqual(res_gem_low["media_resolution"], "low")
            self.assertFalse(res_gem_low["cache_hit"])
            self.assertEqual(seen_resolutions, ["low"])

            # 3. Switching media_resolution='high' bypasses the 'low' cache and invokes Gemini with 'high'.
            res_gem_high = svc.inspect_video(str(video), engine="gemini", media_resolution="high")
            self.assertEqual(res_gem_high["media_resolution"], "high")
            self.assertFalse(res_gem_high["cache_hit"])
            self.assertNotEqual(res_gem_low["cache_key"], res_gem_high["cache_key"])
            self.assertEqual(seen_resolutions, ["low", "high"])

            # 4. Repeating 'high' hits cache without another Gemini call.
            res_gem_high_cached = svc.inspect_video(str(video), engine="gemini", media_resolution="high")
            self.assertTrue(res_gem_high_cached["cache_hit"])
            self.assertEqual(seen_resolutions, ["low", "high"])

            # 5. zoom_in_frames respects manual resolution override.
            z_low = svc.zoom_in_frames(str(video), "00:00", "00:04", count=4, as_grid=True, resolution="low")
            z_high = svc.zoom_in_frames(str(video), "00:00", "00:04", count=4, as_grid=True, resolution="high")
            self.assertEqual(z_low["media_resolution"], "low")
            self.assertEqual(z_high["media_resolution"], "high")
            self.assertNotEqual(z_low["grid_image"], z_high["grid_image"])

    def test_settings_http_ui_auth_and_hot_reload(self) -> None:
        import asyncio
        import contextlib
        import os
        import types as pytypes
        from unittest import mock
        from video_mcp import server as srv

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cache_dir = tmp_dir / "cache"

            uvicorn_calls: list[dict[str, object]] = []
            fake_uvicorn = pytypes.ModuleType("uvicorn")

            def fake_uvicorn_run(app, *, host: str, port: int, log_config: dict):
                uvicorn_calls.append({"app": app, "host": host, "port": port})

            fake_uvicorn.run = fake_uvicorn_run  # type: ignore[attr-defined]
            fake_mods = TestMCPSDKCompatibility()._install_fake_mcp_v2()
            fake_mods["uvicorn"] = fake_uvicorn

            env_patch = {
                "VIDEO_MCP_CACHE_DIR": str(cache_dir),
                "VIDEO_MCP_AUTH_TOKEN": "",
                "VIDEO_MCP_OAUTH_PASSCODE": "",
                "VIDEO_MCP_DEFAULT_ENGINE": "",
                "VIDEO_MCP_MEDIA_RESOLUTION": "",
            }
            with mock.patch.dict(os.environ, env_patch), mock.patch.dict("sys.modules", fake_mods):
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    rc = srv.main(
                        [
                            "--transport",
                            "streamable-http",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            "8799",
                            "--public-base-url",
                            "https://video.example.com",
                            "--oauth-passcode",
                            "switch-pass-2026",
                            "--default-engine",
                            "local",
                            "--media-resolution",
                            "low",
                        ]
                    )

            self.assertEqual(rc, 0)
            asgi_app = uvicorn_calls[0]["app"]
            helper = TestOAuthAndPrivateVideoUpload()

            async def run_settings_checks() -> None:
                # 1. Anonymous GET returns only the login form. The owner gets the HTML panel.
                st, hdrs, html_bytes = await helper._asgi_request(asgi_app, "GET", "/settings")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                html_text = html_bytes.decode("utf-8")
                self.assertNotIn("defaultEngine", html_text)
                self.assertNotIn("mediaResolution", html_text)
                self.assertIn('type="password"', html_text)
                st, _, html_bytes = await helper._asgi_request(
                    asgi_app, "GET", "/settings", headers={"x-owner-passcode":"switch-pass-2026"})
                self.assertEqual(st, 200)
                html_text = html_bytes.decode("utf-8")
                self.assertIn("defaultEngine", html_text)
                self.assertIn("mediaResolution", html_text)

                # 2. Query string passcode is rejected (400)
                st, _, _ = await helper._asgi_request(asgi_app, "GET", "/settings", query="passcode=leak")
                self.assertEqual(st, 400)

                # 3. JSON GET without Bearer token is rejected (401)
                st, _, _ = await helper._asgi_request(
                    asgi_app, "GET", "/settings", headers={"accept": "application/json"}
                )
                self.assertEqual(st, 401)

                # 4. POST without valid X-Owner-Passcode is rejected (401)
                st, _, _ = await helper._asgi_request(
                    asgi_app,
                    "POST",
                    "/settings",
                    headers={"content-type": "application/json"},
                    body=json.dumps({"default_engine": "gemini", "media_resolution": "high"}).encode("utf-8"),
                )
                self.assertEqual(st, 401)

                # 5. POST with valid X-Owner-Passcode updates & persists prefs immediately (200)
                st, _, body = await helper._asgi_request(
                    asgi_app,
                    "POST",
                    "/settings",
                    headers={
                        "content-type": "application/json",
                        "x-owner-passcode": "switch-pass-2026",
                    },
                    body=json.dumps({"default_engine": "gemini", "media_resolution": "high"}).encode("utf-8"),
                )
                self.assertEqual(st, 200)
                updated = json.loads(body.decode("utf-8"))
                self.assertTrue(updated["ok"])
                self.assertEqual(updated["default_engine"], "gemini")
                self.assertEqual(updated["media_resolution"], "high")
                self.assertTrue(updated["override_active"])

                # 6. Invalid enum value returns 400
                st, _, _ = await helper._asgi_request(
                    asgi_app,
                    "POST",
                    "/settings",
                    headers={
                        "content-type": "application/json",
                        "x-owner-passcode": "switch-pass-2026",
                    },
                    body=json.dumps({"default_engine": "invalid-engine"}).encode("utf-8"),
                )
                self.assertEqual(st, 400)

                # 7. check_environment reflects hot-reloaded routing state without restart
                check_fn = asgi_app.app.meta["tools"]["check_environment"][0]
                env_info = json.loads(check_fn())
                self.assertEqual(env_info["routing"]["default_engine"], "gemini")
                self.assertEqual(env_info["routing"]["default_media_resolution"], "high")
                self.assertTrue(env_info["routing"]["runtime_override_active"])
                self.assertEqual(env_info["routing"]["settings_url"], "https://video.example.com/settings")

            asyncio.run(run_settings_checks())

            # 8. Persisted prefs survive into a fresh VideoMCPService instance
            fresh_svc = VideoMCPService(
                settings=Settings(
                    gemini_video_model_free="gemini-2.5-flash",
                    cache_dir=cache_dir,
                    gemini_env_files=free_profile_env(cache_dir, "fake-key"),
                    inline_char_limit=6000,
                    ytdlp_cookies_from_browser="",
                    ffmpeg_bin="ffmpeg",
                    ffprobe_bin="ffprobe",
                    ytdlp_bin="yt-dlp",
                    default_engine="local",
                    media_resolution="low",
                )
            )
            prefs = fresh_svc.get_runtime_preferences()
            self.assertEqual(prefs["default_engine"], "gemini")
            self.assertEqual(prefs["media_resolution"], "high")
            self.assertTrue(prefs["override_active"])

    @unittest.mock.patch("video_mcp.adaptive.scene_and_motion", return_value=([], {}))
    def test_video_fps_clip_reanalysis_fact_inference_cache_binding_and_zoom_padding(self, _scan) -> None:
        from video_mcp.engines import _build_gemini_video_metadata

        class FakeVideoMetadata:
            def __init__(self, **kwargs) -> None:
                self.kwargs = kwargs

        class FakeTypes:
            VideoMetadata = FakeVideoMetadata

        vm = _build_gemini_video_metadata(FakeTypes, video_fps=2.0, start_sec=65.0, end_sec=92.5)
        self.assertIsNotNone(vm)
        self.assertEqual(vm.kwargs, {"fps": 2.0, "start_offset": "65s", "end_offset": "92.5s"})
        self.assertIsNone(_build_gemini_video_metadata(FakeTypes))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "fastcut.mp4"
            video.write_bytes(b"synthetic-fastcut-mp4-bytes")
            wav_tpl = tmp_dir / "tpl.wav"
            _make_synthetic_wav(wav_tpl, [(6.0, 0.2), (6.0, 0.8), (12.0, 0.2)])

            runner = TestDualEngineServiceAndMCPProtocol()._build_mock_media_runner(wav_tpl)
            seen_calls: list[dict[str, object]] = []

            def fake_gemini(
                api_key,
                model,
                local_path,
                yt_url,
                prompt,
                *,
                media_resolution="medium",
                video_fps=0.0,
                start_sec=None,
                end_sec=None,
                **kwargs,
            ):
                seen_calls.append(
                    {
                        "model": model,
                        "media_resolution": media_resolution,
                        "video_fps": video_fps,
                        "start_sec": start_sec,
                        "end_sec": end_sec,
                    }
                )
                return json.dumps(
                    {
                        "summary": f"Observed clip by {model} at {video_fps or 1.0}fps.",
                        "music_overview": "Fast drum-and-bass percussion.",
                        "segments": [
                            {
                                "start_sec": start_sec if start_sec is not None else 0.0,
                                "end_sec": end_sec if end_sec is not None else 12.0,
                                "visual": "Rapid jump cuts across 3 camera angles.",
                                "dialogue": "[non-vocal]",
                                "bgm_and_audio": "Snare rolls at ~170 BPM.",
                                "sync_notes": "Cuts align with snare hits.",
                                "inference_notes": "Likely styled as a high-energy montage opener.",
                                "tags": ["fast-cut"],
                            }
                        ],
                    }
                )

            # 1. Inspect clip window with video_fps=2.0 on gemini-2.5-flash
            settings_flash = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                gemini_env_files=free_profile_env(tmp_dir / "cache", "fake-key"),
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
            )
            svc_flash = VideoMCPService(settings=settings_flash, runner=runner, gemini_caller=fake_gemini)
            clip_res = svc_flash.inspect_video(
                str(video),
                engine="gemini",
                video_fps=2.0,
                start_time="00:05",
                end_time="00:15",
            )
            self.assertFalse(clip_res["cache_hit"])
            self.assertEqual(clip_res["video_fps"], 2.0)
            self.assertEqual(clip_res["clip_window"], "5s-15s")
            self.assertIn("fact_inference_separation", clip_res["capability_scope"])
            self.assertIn("Visual (Observed)", clip_res["markdown"])
            self.assertIn("Model Inference / Interpretation", clip_res["markdown"])
            self.assertEqual(seen_calls[-1]["video_fps"], 2.0)
            self.assertEqual(seen_calls[-1]["start_sec"], 5.0)
            self.assertEqual(seen_calls[-1]["end_sec"], 15.0)

            # 2. Upgrading GEMINI_VIDEO_MODEL MUST NOT reuse stale cache from gemini-2.5-flash
            settings_pro = Settings(
                gemini_video_model_free="gemini-2.5-pro",
                cache_dir=tmp_dir / "cache",
                gemini_env_files=free_profile_env(tmp_dir / "cache", "fake-key"),
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
            )
            svc_pro = VideoMCPService(settings=settings_pro, runner=runner, gemini_caller=fake_gemini)
            pro_res = svc_pro.inspect_video(
                str(video),
                engine="gemini",
                video_fps=2.0,
                start_time="00:05",
                end_time="00:15",
            )
            self.assertFalse(pro_res["cache_hit"])
            self.assertNotEqual(clip_res["cache_key"], pro_res["cache_key"])
            self.assertEqual(seen_calls[-1]["model"], "gemini-2.5-pro")

            # 3. Changing video_fps (e.g. default 1.0 vs 2.0) gets its own cache bucket
            fps1_res = svc_flash.inspect_video(
                str(video),
                engine="gemini",
                video_fps=0.0,
                start_time="00:05",
                end_time="00:15",
            )
            self.assertFalse(fps1_res["cache_hit"])
            self.assertNotEqual(clip_res["cache_key"], fps1_res["cache_key"])

            # Invalid video_fps rejected
            with self.assertRaises(ValueError):
                svc_flash.inspect_video(str(video), engine="gemini", video_fps=-1.0)

            # 4. Local offline engine respects clip window and marks acoustic-energy-only boundary clearly
            local_clip = svc_flash.inspect_video(
                str(video),
                engine="local",
                start_time="00:05",
                end_time="00:15",
            )
            self.assertEqual(local_clip["clip_window"], "5s-15s")
            self.assertIn("acoustic_energy_only", local_clip["capability_scope"])
            self.assertIn("does not classify music genre/mood", local_clip["markdown"])

            # 5. zoom_in_frames defaults to ±2s drift padding (clamped to [0, 24s]) and supports pad_sec=0
            z_padded = svc_flash.zoom_in_frames(str(video), "00:10", "00:12", count=4, as_grid=True)
            self.assertEqual(z_padded["pad_sec"], 2.0)
            self.assertEqual(z_padded["requested_window"], "[00:10 - 00:12]")
            self.assertEqual(z_padded["effective_window"], "[00:08 - 00:14]")
            self.assertEqual(z_padded["frames"][0]["timestamp_sec"], 8.0)
            self.assertEqual(z_padded["frames"][-1]["timestamp_sec"], 14.0)

            # Near video end (duration=24s): 00:23 + 2s clamps to 24s
            z_clamped = svc_flash.zoom_in_frames(str(video), "00:22", "00:23", count=3, as_grid=False)
            self.assertEqual(z_clamped["effective_window"], "[00:20 - 00:24]")

            # Exact bounds with pad_sec=0
            z_exact = svc_flash.zoom_in_frames(str(video), "00:10", "00:12", count=3, as_grid=False, pad_sec=0.0)
            self.assertEqual(z_exact["pad_sec"], 0.0)
            self.assertEqual(z_exact["effective_window"], "[00:10 - 00:12]")
            self.assertEqual(z_exact["frames"][0]["timestamp_sec"], 10.0)
            self.assertEqual(z_exact["frames"][-1]["timestamp_sec"], 12.0)


class TestAuditHardeningRegressions(unittest.TestCase):
    """Regression suite covering all blocking, medium, and low findings from the R33 external audit."""

    def test_upload_sessions_with_different_subtitles_never_collide(self) -> None:
        import asyncio
        from video_mcp.http_app import VideoHttpASGIApp

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cache_dir = tmp_dir / "cache"
            wav_tpl = tmp_dir / "tpl.wav"
            _make_synthetic_wav(wav_tpl, [(4.0, 0.2)])
            runner = TestDualEngineServiceAndMCPProtocol()._build_mock_media_runner(wav_tpl)

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=cache_dir,
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=False,
                expose_host_paths=False,
            )
            svc = VideoMCPService(settings=settings, runner=runner)

            async def _upload_mp4_with_srt(mp4_bytes: bytes, srt_text: str) -> str:
                created = svc.create_video_upload(valid_minutes=15)
                uid = created["upload_id"]
                ticket = created["upload_ticket"]
                boundary = "----AuditBoundary98765"
                body = (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="video"; filename="same.mp4"\r\n'
                    f"Content-Type: video/mp4\r\n\r\n"
                ).encode("utf-8") + mp4_bytes + (
                    f"\r\n--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="subtitle"; filename="sub.srt"\r\n'
                    f"Content-Type: text/plain\r\n\r\n"
                    f"{srt_text}"
                    f"\r\n--{boundary}--\r\n"
                ).encode("utf-8")

                # Stream body in tiny 19-byte chunks to exercise incremental streaming multipart parser.
                chunk_size = 19
                chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)]
                idx = 0

                async def receive():
                    nonlocal idx
                    if idx < len(chunks):
                        part = chunks[idx]
                        idx += 1
                        return {"type": "http.request", "body": part, "more_body": idx < len(chunks)}
                    return {"type": "http.request", "body": b"", "more_body": False}

                rec = await svc.uploads.save_uploaded_asgi_multipart(
                    svc.uploads.verify_ticket(uid, ticket), f"multipart/form-data; boundary={boundary}", receive
                )
                self.assertTrue(rec.subtitle_relpath.endswith(".srt"))
                return created["source_ref"]

            same_mp4 = b"identical-mp4-binary-payload-bytes"
            ref1 = asyncio.run(
                _upload_mp4_with_srt(same_mp4, "1\n00:00:00,000 --> 00:00:03,000\nAlpha session caption\n")
            )
            ref2 = asyncio.run(
                _upload_mp4_with_srt(same_mp4, "1\n00:00:00,000 --> 00:00:03,000\nBeta session caption\n")
            )

            res1 = svc.inspect_video(ref1, engine="local", detail="low")
            res2 = svc.inspect_video(ref2, engine="local", detail="low")
            self.assertNotEqual(res1["cache_key"], res2["cache_key"])
            self.assertFalse(res2["cache_hit"])
            self.assertIn("Alpha session caption", res1["markdown"])
            self.assertIn("Beta session caption", res2["markdown"])
            self.assertNotIn("Alpha session caption", res2["markdown"])

            # Also verify upload page HTML uses safe DOM textContent (no innerHTML).
            dummy_app = VideoHttpASGIApp(
                lambda s, r, se: None,
                allowed_hosts=["video.example.com"],
                upload_manager=svc.uploads,
            )
            helper = TestOAuthAndPrivateVideoUpload()
            st, _, html_bytes = asyncio.run(
                helper._asgi_request(dummy_app, "GET", f"/upload/{ref1.split(':', 1)[1]}")
            )
            self.assertEqual(st, 200)
            self.assertNotIn("innerHTML", html_bytes.decode("utf-8"))

    def test_access_log_filter_strips_query_strings(self) -> None:
        import logging
        from video_mcp.http_app import RedactingAccessLogFilter, build_redacted_uvicorn_log_config

        flt = RedactingAccessLogFilter()
        rec = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:50000", "GET", "/upload/0123456789abcdef0123456789abcdef?token=SECRET123&passcode=PW", "1.1", 400),
            exc_info=None,
        )
        self.assertTrue(flt.filter(rec))
        rendered = rec.getMessage()
        self.assertIn("/upload/0123456789abcdef0123456789abcdef", rendered)
        self.assertNotIn("SECRET123", rendered)
        self.assertNotIn("passcode", rendered)
        self.assertNotIn("?", rendered)

        cfg = build_redacted_uvicorn_log_config()
        self.assertIn("redact_query", cfg["filters"])
        self.assertIn("redact_query", cfg["loggers"]["uvicorn.access"]["filters"])

    def test_oauth_audience_and_scope_validation(self) -> None:
        import asyncio
        from video_mcp.http_app import VideoHttpASGIApp
        from video_mcp.web_login import SessionGrantRecord, SingleUserOAuthProvider

        with tempfile.TemporaryDirectory() as tmp:
            provider = SingleUserOAuthProvider(
                public_base_url="https://video.example.com",
                mcp_path="/mcp",
                admin_passphrase="owner-pass",
                state_path=Path(tmp) / "oauth_state.json",
            )
            client = provider.register_client(
                {
                    "client_name": "Audit Client",
                    "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                }
            )
            # Wrong resource audience at authorize endpoint must be rejected.
            with self.assertRaises(ValueError):
                provider.validate_authorize_params(
                    {
                        "response_type": "code",
                        "client_id": client["client_id"],
                        "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                        "code_challenge": "abc",
                        "code_challenge_method": "S256",
                        "resource": "https://other.example.com/mcp",
                    }
                )

            # Inject a token with wrong audience and a token lacking mcp:tools scope.
            import hashlib
            import time as _time

            wrong_aud_token = "gvm_at_wrong_aud"
            provider._grants[hashlib.sha256(wrong_aud_token.encode()).hexdigest()] = SessionGrantRecord(
                digest=hashlib.sha256(wrong_aud_token.encode()).hexdigest(),
                client_id=client["client_id"],
                scope="mcp:tools",
                resource="https://other.example.com/mcp",
                expires_at=_time.time() + 3600,
                kind="access",
            )
            low_scope_token = "gvm_at_no_tools_scope"
            provider._grants[hashlib.sha256(low_scope_token.encode()).hexdigest()] = SessionGrantRecord(
                digest=hashlib.sha256(low_scope_token.encode()).hexdigest(),
                client_id=client["client_id"],
                scope="offline_access",
                resource="https://video.example.com/mcp",
                expires_at=_time.time() + 3600,
                kind="access",
            )

            self.assertEqual(
                provider.verify_access_token_detailed(wrong_aud_token),
                (False, "invalid_audience"),
            )
            self.assertEqual(
                provider.verify_access_token_detailed(low_scope_token),
                (False, "insufficient_scope"),
            )

            async def dummy_mcp(scope, receive, send):
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})

            asgi = VideoHttpASGIApp(
                dummy_mcp,
                allowed_hosts=["video.example.com"],
                oauth_provider=provider,
            )
            helper = TestOAuthAndPrivateVideoUpload()
            st_aud, _, _ = asyncio.run(
                helper._asgi_request(asgi, "POST", "/mcp", headers={"authorization": f"Bearer {wrong_aud_token}"})
            )
            st_scope, hdrs_scope, _ = asyncio.run(
                helper._asgi_request(asgi, "POST", "/mcp", headers={"authorization": f"Bearer {low_scope_token}"})
            )
            self.assertEqual(st_aud, 401)
            self.assertEqual(st_scope, 403)
            self.assertIn("insufficient_scope", hdrs_scope.get("www-authenticate", ""))

    def test_ssrf_outbound_url_and_redirect_boundary(self) -> None:
        from video_mcp.security import validate_outbound_redirects, validate_outbound_url

        for blocked in (
            "http://127.0.0.1:8000/secret.mp4",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal.mp4",
            "http://192.168.1.10/cam.mp4",
            "http://[::1]/local.mp4",
            "http://[::ffff:127.0.0.1]/mapped.mp4",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://user:pass@example.com/video.mp4",
        ):
            with self.assertRaises(PermissionError, msg=f"Should block {blocked}"):
                validate_outbound_url(blocked, resolve_dns=False)

        # DNS resolving to private IP must be blocked.
        def fake_private_dns(host: str, port: int):
            return [(2, 1, 6, "", ("10.20.30.40", port))]

        with self.assertRaises(PermissionError):
            validate_outbound_url("https://rebind.example.com/v.mp4", dns_resolver=fake_private_dns)

        # Redirect from public URL to loopback/metadata must be blocked.
        def fake_public_dns(host: str, port: int):
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        def fake_redirect_probe(target: str, timeout: float):
            if "start.example.com" in target:
                return 302, "http://169.254.169.254/latest/meta-data/"
            return 200, None

        with self.assertRaises(PermissionError):
            validate_outbound_redirects(
                "https://start.example.com/video.mp4",
                dns_resolver=fake_public_dns,
                probe_fn=fake_redirect_probe,
            )

    def test_arbitrary_host_path_redaction_and_atomic_upload_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            allowed = tmp_dir / "allowed"
            allowed.mkdir()
            video = allowed / "demo.mp4"
            video.write_bytes(b"video-bytes-for-redaction")

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=True,
                allowed_media_dirs=(allowed,),
                expose_host_paths=False,
            )

            # Inject unrelated Windows and POSIX absolute paths into ffprobe stderr.
            def leaky_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr=r"Cannot open C:\Users\Owner\SecretTool\ffprobe.exe or /etc/nginx/conf.d/private.conf",
                )

            svc = VideoMCPService(settings=settings, runner=leaky_runner)
            first = svc.inspect_video(str(video), engine="local", detail="low")
            second = svc.inspect_video(str(video), engine="local", detail="low")
            self.assertTrue(second["cache_hit"])
            for resp in (first, second):
                dumped = json.dumps(resp, ensure_ascii=False)
                self.assertNotIn("C:\\\\Users\\\\Owner", dumped)
                self.assertNotIn("SecretTool", dumped)
                self.assertNotIn("/etc/nginx/conf.d/private.conf", dumped)
                self.assertIn("<host-path>", dumped)

            # A storage failure during the subtitle commit must also roll back the video.
            import errno
            from unittest.mock import patch

            created = svc.create_video_upload(valid_minutes=15)
            uid = created["upload_id"]
            original_replace = Path.replace

            def fail_subtitle_commit(source, target):
                if source.name == "subtitle":
                    raise OSError(errno.ENOSPC, "simulated disk capacity failure")
                return original_replace(source, target)

            async def receive():
                body = (b'--sample\r\nContent-Disposition: form-data; name="video"; filename="movie.mp4"\r\n\r\n'
                        b'valid-video-bytes\r\n--sample\r\nContent-Disposition: form-data; name="subtitle"; '
                        b'filename="movie.srt"\r\n\r\nsubtitle bytes\r\n--sample--\r\n')
                return {"type": "http.request", "body": body}

            claims = svc.uploads.verify_ticket(uid, created["upload_ticket"])
            with patch.object(Path, "replace", fail_subtitle_commit), self.assertRaises(OSError):
                asyncio.run(svc.uploads.save_uploaded_asgi_multipart(claims, "multipart/form-data; boundary=sample", receive))
            entry_dir = svc.uploads._entry_dir(uid)
            leftovers = [p.name for p in entry_dir.iterdir()] if entry_dir.exists() else []
            self.assertEqual(leftovers, [".os-lock"])
            self.assertEqual(svc.get_video_upload_status(uid)["status"], "pending")

    @unittest.mock.patch("video_mcp.adaptive.scene_and_motion", return_value=([], {}))
    def test_frame_at_eof_and_out_of_range_clip(self, _scan) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "nine_sec.mp4"
            video.write_bytes(b"nine-sec-synthetic-video")

            # Simulate real ffmpeg behavior on a 9.0s video: seeking >= 8.95s exits 0 without writing PNG!
            def eof_ffmpeg_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                prog = Path(argv[0]).name
                if prog == "ffprobe":
                    payload = {
                        "format": {"duration": "9.0"},
                        "streams": [{"codec_type": "video", "width": 640, "height": 360}],
                    }
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
                if prog == "ffmpeg":
                    ss_idx = argv.index("-ss")
                    ts = float(argv[ss_idx + 1])
                    out_path = Path(argv[-1])
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    if ts < 8.95:
                        _make_solid_png(out_path, 20, 12, (40, 180, 120))
                    # else: simulate EOF exit 0 with no output file written
                    return _mock_png_result(argv)
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="skip")

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
            )
            svc = VideoMCPService(settings=settings, runner=eof_ffmpeg_runner)

            # 2. Requesting 4 frames at the end of a 9s video produces 4 image files.
            z_end = svc.zoom_in_frames(str(video), "00:07", "00:09", count=4, as_grid=False, pad_sec=0.0)
            self.assertEqual(z_end["frame_count"], 4)
            self.assertEqual(len(z_end["frames"]), 4)
            for fr in z_end["frames"]:
                p = Path(fr["path"])
                self.assertTrue(p.is_file() and p.stat().st_size > 0)

            # 3. Requesting 12-15s on a 9s video must raise ValueError (never produce a bogus 9-12s report).
            with self.assertRaises(ValueError):
                svc.inspect_video(str(video), engine="local", start_time="12", end_time="15")
            with self.assertRaises(ValueError):
                svc.zoom_in_frames(str(video), "12", "15", count=4)

    @pytest.mark.usefixtures("public_media_dns")
    def test_r37_fixes_ssrf_proxy_no_proto_spaced_paths_and_upload_rollback(self) -> None:
        import asyncio
        import http.client
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import socket as _sock
        import threading
        from unittest import mock
        from video_mcp import url_fetcher as uf_mod
        from video_mcp.http_app import VideoHttpASGIApp
        from video_mcp.security import OutboundSSRFProxy, redact_host_paths, validate_outbound_redirects
        from video_mcp.url_fetcher import download_video, fetch_url_metadata_and_subtitles

        def _af_inet_available() -> bool:
            try:
                s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
                s.close()
                return True
            except OSError:
                return False

        has_af_inet = _af_inet_available()

        # 1. yt-dlp command MUST NOT pass unsupported --proto, and MUST pass --proxy regardless of which runner executes yt-dlp.
        seen_cmds: list[list[str]] = []

        def capturing_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(list(argv))
            if "--skip-download" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"title": "Public MP4", "duration": 10}), stderr=""
                )
            out_idx = argv.index("-o") + 1
            Path(argv[out_idx]).write_bytes(b"mp4-bytes")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        class _StubProxy:
            proxy_url = "http://127.0.0.1:43210"
            blocked_targets: list[str] = []

            def __enter__(self) -> "_StubProxy":
                return self

            def __exit__(self, exc_type, exc, tb) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            if has_af_inet:
                fetch_url_metadata_and_subtitles(
                    "https://example.com/public.mp4", work, runner=capturing_runner
                )
                download_video(
                    "https://example.com/public.mp4", work, runner=capturing_runner
                )
            else:
                with mock.patch.object(uf_mod, "OutboundSSRFProxy", _StubProxy):
                    fetch_url_metadata_and_subtitles(
                        "https://example.com/public.mp4", work, runner=capturing_runner
                    )
                    download_video(
                        "https://example.com/public.mp4", work, runner=capturing_runner
                    )

        self.assertEqual(len(seen_cmds), 2)
        for cmd in seen_cmds:
            self.assertNotIn("--proto", cmd)
            self.assertIn("--proxy", cmd)
            proxy_arg = cmd[cmd.index("--proxy") + 1]
            self.assertTrue(proxy_arg.startswith("http://127.0.0.1:"))

        # 2. validate_outbound_redirects fails closed on probe errors instead of silently passing.
        def fake_public_dns(host: str, port: int):
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        def failing_probe(target: str, timeout: float):
            raise OSError("simulated network/TLS error")

        with self.assertRaises(PermissionError):
            validate_outbound_redirects(
                "https://example.com/v.mp4",
                dns_resolver=fake_public_dns,
                probe_fn=failing_probe,
            )

        # 3a. Always exercise OutboundSSRFProxy._handle_client directly via in-memory fake sockets
        # (runs deterministically even in containers where AF_INET is disabled).
        class _MemSocket:
            def __init__(self, incoming: bytes) -> None:
                self._in = bytearray(incoming)
                self.sent = bytearray()
                self.closed = False

            def settimeout(self, t: float) -> None:
                pass

            def recv(self, n: int) -> bytes:
                if not self._in:
                    return b""
                chunk = bytes(self._in[:n])
                del self._in[:n]
                return chunk

            def sendall(self, data: bytes) -> None:
                self.sent.extend(data)

            def close(self) -> None:
                self.closed = True

        proxy_mem = OutboundSSRFProxy(upstream_proxy="")
        c_get_loopback = _MemSocket(b"GET http://127.0.0.1:8080/secret HTTP/1.1\r\nHost: 127.0.0.1:8080\r\n\r\n")
        proxy_mem._handle_client(c_get_loopback)  # type: ignore[arg-type]
        self.assertTrue(c_get_loopback.sent.startswith(b"HTTP/1.1 403 Forbidden"))

        c_connect_priv = _MemSocket(b"CONNECT 10.0.0.5:443 HTTP/1.1\r\nHost: 10.0.0.5:443\r\n\r\n")
        proxy_mem._handle_client(c_connect_priv)  # type: ignore[arg-type]
        self.assertTrue(c_connect_priv.sent.startswith(b"HTTP/1.1 403 Forbidden"))

        # Simulate upstream public.test returning HTTP 302 -> http://169.254.169.254/latest/meta-data/
        upstream_redir_sock = _MemSocket(
            b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest/meta-data/\r\nContent-Length: 0\r\n\r\n"
        )
        proxy_mem._connect_validated = lambda host, port, **kw: upstream_redir_sock  # type: ignore[method-assign,assignment]
        c_redir = _MemSocket(b"GET http://public.test/redir HTTP/1.1\r\nHost: public.test\r\n\r\n")
        proxy_mem._handle_client(c_redir)  # type: ignore[arg-type]
        self.assertTrue(c_redir.sent.startswith(b"HTTP/1.1 403 Forbidden"))
        self.assertIn(b"Blocked SSRF redirect", c_redir.sent)
        self.assertTrue(any("Redirect blocked" in b for b in proxy_mem.blocked_targets))

        # 3b. When host OS permits AF_INET, also verify OutboundSSRFProxy end-to-end over real TCP loopback.
        if has_af_inet:
            class RedirectHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    if self.path == "/redir-meta":
                        self.send_response(302)
                        self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")

                def log_message(self, format: str, *args: object) -> None:
                    return

            srv = HTTPServer(("127.0.0.1", 0), RedirectHandler)
            srv_port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with OutboundSSRFProxy(upstream_proxy="") as proxy:
                    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
                    conn.request("GET", f"http://127.0.0.1:{srv_port}/ok")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 403)
                    conn.close()

                    conn2 = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
                    conn2.request("CONNECT", f"127.0.0.1:{srv_port}")
                    resp2 = conn2.getresponse()
                    self.assertEqual(resp2.status, 403)
                    conn2.close()
                    self.assertGreaterEqual(len(proxy.blocked_targets), 2)

                with OutboundSSRFProxy(upstream_proxy="") as proxy2:
                    orig_connect = proxy2._connect_validated

                    def fake_connect(host: str, port: int, **kw):
                        if host == "public.test":
                            return _sock.create_connection(("127.0.0.1", srv_port), timeout=5)
                        return orig_connect(host, port, **kw)

                    proxy2._connect_validated = fake_connect  # type: ignore[method-assign]
                    conn3 = http.client.HTTPConnection("127.0.0.1", proxy2.port, timeout=5)
                    conn3.request("GET", "http://public.test/redir-meta", headers={"Host": "public.test"})
                    resp3 = conn3.getresponse()
                    body3 = resp3.read().decode("utf-8", errors="ignore")
                    self.assertEqual(resp3.status, 403)
                    self.assertIn("Blocked SSRF redirect", body3)
                    conn3.close()
                    self.assertTrue(any("Redirect blocked" in b for b in proxy2.blocked_targets))
            finally:
                srv.shutdown()
                srv.server_close()

        # 4. Path redaction removes entire Windows/UNC/POSIX paths WITH SPACES (including words like "in"/"and").
        spaced_samples = [
            r"ffprobe failed at C:\Program Files\FFmpeg Bin\bin\ffprobe.exe returned 1",
            r"Cannot open C:\Users\示例 User\Work in Progress\my video and audio 01.mp4: missing",
            r"Error reading \\fileserver\Shared Folder\Team Dir\private video.mp4 (denied)",
            r"Failed at /Users/John Doe/Library/Application Support/My Tool/raw clip.mp4: error",
            r'Quoted "C:\Users\Alice Smith\My Docs\clip final.mp4" failed',
        ]
        for sample in spaced_samples:
            redacted = redact_host_paths(sample)
            self.assertIn("<host-path>", redacted, msg=f"Failed to redact: {sample} -> {redacted}")
            for leak in (
                "FFmpeg Bin",
                "ffprobe.exe",
                "Work in Progress",
                "my video and audio",
                "Shared Folder",
                "private video.mp4",
                "Application Support",
                "raw clip.mp4",
                "Alice Smith",
                "clip final.mp4",
            ):
                self.assertNotIn(leak, redacted, msg=f"Leaked {leak!r} in {redacted!r}")

        # 5. Multipart .txt subtitle MUST fail with 400 (never silently dropped) and roll back cleanly.
        # 6. Raw ASGI http.disconnect mid-upload & Content-Length truncation MUST fail and keep ticket unconsumed.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=False,
                expose_host_paths=False,
            )
            svc = VideoMCPService(settings=settings)
            asgi_app = VideoHttpASGIApp(
                lambda s, r, se: None,
                allowed_hosts=["video.example.com"],
                upload_manager=svc.uploads,
            )
            helper = TestOAuthAndPrivateVideoUpload()

            # 5a. Upload valid MP4 + invalid .txt subtitle via multipart -> MUST return 400, zero leftovers, pending.
            c_txt = svc.create_video_upload(valid_minutes=15)
            uid_txt = c_txt["upload_id"]
            boundary = "----TxtRejectBoundary"
            mp_body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="video"; filename="clip.mp4"\r\n'
                f"Content-Type: video/mp4\r\n\r\n"
                f"valid-mp4-bytes"
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="subtitle"; filename="notes.txt"\r\n'
                f"Content-Type: text/plain\r\n\r\n"
                f"not a valid subtitle format"
                f"\r\n--{boundary}--\r\n"
            ).encode("utf-8")

            st_txt, _, body_txt = asyncio.run(
                helper._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{uid_txt}",
                    headers={
                        "content-type": f"multipart/form-data; boundary={boundary}",
                        "x-upload-token": c_txt["upload_ticket"],
                    },
                    body=mp_body,
                )
            )
            self.assertEqual(st_txt, 400, msg=body_txt.decode("utf-8", errors="ignore"))
            self.assertEqual(svc.get_video_upload_status(uid_txt)["status"], "pending")
            dir_txt = svc.uploads._entry_dir(uid_txt)
            leftovers_txt = [p.name for p in dir_txt.iterdir()] if dir_txt.exists() else []
            self.assertEqual(leftovers_txt, [])

            # 6a. Raw upload with mid-stream ASGI http.disconnect MUST fail, leave no files, keep ticket pending.
            c_disc = svc.create_video_upload(valid_minutes=15)
            uid_disc = c_disc["upload_id"]
            disc_events = iter(
                [
                    {"type": "http.request", "body": b"partial-mp4-chunk", "more_body": True},
                    {"type": "http.disconnect"},
                ]
            )

            async def disconnect_receive():
                return next(disc_events)

            with self.assertRaises(ValueError):
                asyncio.run(
                    svc.uploads.save_uploaded_asgi_raw(
                        svc.uploads.verify_ticket(uid_disc, c_disc["upload_ticket"]), "broken.mp4", disconnect_receive
                    )
                )
            self.assertEqual(svc.get_video_upload_status(uid_disc)["status"], "pending")
            dir_disc = svc.uploads._entry_dir(uid_disc)
            leftovers_disc = [p.name for p in dir_disc.iterdir()] if dir_disc.exists() else []
            self.assertEqual(leftovers_disc, [])

            # Ticket must still be usable after failed disconnect rollback!
            st_retry, _, _ = asyncio.run(
                helper._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{uid_disc}",
                    headers={
                        "content-type": "video/mp4",
                        "x-filename": "complete.mp4",
                        "x-upload-token": c_disc["upload_ticket"],
                        "content-length": str(len(b"full-mp4-payload")),
                    },
                    body=b"full-mp4-payload",
                )
            )
            self.assertEqual(st_retry, 200)
            self.assertEqual(svc.get_video_upload_status(uid_disc)["status"], "ready")

            # 6b. Truncated body shorter than Content-Length MUST return 400 and roll back.
            c_trunc = svc.create_video_upload(valid_minutes=15)
            uid_trunc = c_trunc["upload_id"]
            st_trunc, _, body_trunc = asyncio.run(
                helper._asgi_request(
                    asgi_app,
                    "POST",
                    f"/upload/{uid_trunc}",
                    headers={
                        "content-type": "video/mp4",
                        "x-filename": "trunc.mp4",
                        "x-upload-token": c_trunc["upload_ticket"],
                        "content-length": str(501 * 1024 * 1024),
                    },
                    body=b"only-10-by",
                )
            )
            self.assertEqual(st_trunc, 400)
            self.assertIn("Incomplete upload", json.loads(body_trunc)["message"])
            self.assertEqual(svc.get_video_upload_status(uid_trunc)["status"], "pending")

    @pytest.mark.usefixtures("public_media_dns")
    def test_r42_fixes_upstream_proxy_pinned_ip_bracket_paths_and_direct_mp4_metadata(self) -> None:
        import socket as _sock
        from unittest import mock
        from video_mcp import security as sec_mod
        from video_mcp.security import OutboundSSRFProxy, redact_host_paths, validate_outbound_redirects

        # 1. Upstream proxy mode MUST fail closed on local DNS error (never delegate DNS to upstream proxy).
        def failing_dns(host: str, port: int):
            raise _sock.gaierror("simulated local DNS failure")

        proxy_fail = OutboundSSRFProxy(
            upstream_proxy="http://10.99.0.1:8080",
            dns_resolver=failing_dns,
        )
        with self.assertRaises(PermissionError):
            proxy_fail._connect_validated("unresolved.example.com", 443)

        # 2. Upstream proxy mode MUST block private DNS resolution BEFORE dialing upstream proxy.
        dialed_upstream: list[tuple[str, int]] = []

        def fake_create_connection(addr, *args, **kwargs):
            dialed_upstream.append(addr)
            raise AssertionError("Should not dial upstream proxy for blocked private IP")

        def private_dns(host: str, port: int):
            return [(2, 1, 6, "", ("10.0.0.8", port))]

        proxy_priv = OutboundSSRFProxy(
            upstream_proxy="http://10.99.0.1:8080",
            dns_resolver=private_dns,
        )
        with mock.patch.object(_sock, "create_connection", side_effect=fake_create_connection):
            with self.assertRaises(PermissionError):
                proxy_priv._connect_validated("internal.example.com", 443)
        self.assertEqual(dialed_upstream, [])

        # 3. Upstream proxy mode MUST tunnel ONLY to the locally validated IP literal (CONNECT <ip>:<port>),
        # NEVER passing the raw hostname to the upstream proxy for resolution.
        class _FakeUpstreamSocket:
            def __init__(self) -> None:
                self.sent = bytearray()
                self._resp = bytearray(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.closed = False

            def sendall(self, data: bytes) -> None:
                self.sent.extend(data)

            def recv(self, n: int) -> bytes:
                if not self._resp:
                    return b""
                chunk = bytes(self._resp[:n])
                del self._resp[:n]
                return chunk

            def close(self) -> None:
                self.closed = True

        fake_up_sock = _FakeUpstreamSocket()

        def public_dns(host: str, port: int):
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        proxy_ok = OutboundSSRFProxy(
            upstream_proxy="http://proxy.corp.local:3128",
            dns_resolver=public_dns,
        )
        with mock.patch.object(_sock, "create_connection", return_value=fake_up_sock) as m_conn:
            tun = proxy_ok._connect_validated("media.example.com", 443)
            self.assertIs(tun, fake_up_sock)
            m_conn.assert_called_once()
        sent_req = fake_up_sock.sent.decode("ascii")
        self.assertTrue(sent_req.startswith("CONNECT 93.184.216.34:443 HTTP/1.1\r\n"))
        self.assertNotIn("media.example.com", sent_req)

        # 4. validate_outbound_redirects with upstream proxy also fails closed on local DNS failure.
        with mock.patch.dict("os.environ", {"VIDEO_MCP_UPSTREAM_PROXY": "http://proxy.corp.local:3128"}):
            with self.assertRaises(PermissionError):
                validate_outbound_redirects(
                    "https://media.example.com/flower.mp4",
                    dns_resolver=failing_dns,
                )

        # 5. Unquoted paths containing parentheses/brackets like Program Files (x86) must not leak trailing path.
        bracket_samples = [
            r"ffprobe failed at C:\Program Files (x86)\FFmpeg Vendor\bin\ffprobe.exe returned 1",
            r"Cannot open C:\Program Files (x86)\My Tools (2026)\clip [final].mp4: denied",
            r"Error reading \\fileserver\Program Files (x86)\Team (A)\private clip (1).mp4 (denied)",
            r"Failed (/Users/John Doe/Apps (x86)/My Tool/raw clip (1).mp4)",
            r"Missing dir C:\Program Files (x86)\Hidden Folder",
        ]
        for sample in bracket_samples:
            redacted = redact_host_paths(sample)
            self.assertIn("<host-path>", redacted, msg=f"Failed to redact: {sample} -> {redacted}")
            for leak in (
                "(x86)",
                "FFmpeg Vendor",
                "ffprobe.exe",
                "My Tools",
                "clip [final].mp4",
                "Team (A)",
                "private clip",
                "Apps (x86)",
                "raw clip",
                "Hidden Folder",
            ):
                self.assertNotIn(leak, redacted, msg=f"Leaked {leak!r} in {redacted!r}")
        # Verify outer enclosing parentheses around a path are preserved cleanly.
        self.assertEqual(
            redact_host_paths("Failed (/Users/John Doe/Apps (x86)/My Tool/raw clip (1).mp4)"),
            "Failed (<host-path>)",
        )

        # End-to-end inspect_video warning redaction (first call + cache_hit) with Program Files (x86).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            allowed = tmp_dir / "allowed"
            allowed.mkdir()
            video = allowed / "demo.mp4"
            video.write_bytes(b"mp4-for-x86-redaction")

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=True,
                allowed_media_dirs=(allowed,),
                expose_host_paths=False,
            )

            def x86_leaky_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr=r"Failed executing C:\Program Files (x86)\Secret Vendor\bin\ffprobe.exe",
                )

            svc = VideoMCPService(settings=settings, runner=x86_leaky_runner)
            r1 = svc.inspect_video(str(video), engine="local", detail="low")
            r2 = svc.inspect_video(str(video), engine="local", detail="low")
            self.assertTrue(r2["cache_hit"])
            for r in (r1, r2):
                blob = json.dumps(r, ensure_ascii=False)
                self.assertNotIn("(x86)", blob)
                self.assertNotIn("Secret Vendor", blob)
                self.assertNotIn("ffprobe.exe", blob)

        # 6. Direct MP4 URL whose yt-dlp metadata omits duration/dimensions gets backfilled via ffprobe.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wav_tpl = tmp_dir / "tpl.wav"
            _make_synthetic_wav(wav_tpl, [(5.0, 0.25)])

            def direct_mp4_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
                prog = Path(argv[0]).name
                if prog == "yt-dlp" and "--skip-download" in argv:
                    # Simulate generic direct MP4 extractor: title only, duration/width/height omitted (0).
                    return subprocess.CompletedProcess(
                        argv, 0, stdout=json.dumps({"title": "flower"}), stderr=""
                    )
                if prog == "yt-dlp":
                    out_idx = argv.index("-o") + 1
                    p = Path(argv[out_idx])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"downloaded-direct-mp4-bytes")
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if prog == "ffprobe":
                    payload = {
                        "format": {"duration": "5.2", "size": "27"},
                        "streams": [
                            {"codec_type": "video", "width": 640, "height": 360, "r_frame_rate": "30/1", "codec_name": "h264"},
                            {"codec_type": "audio", "codec_name": "aac"},
                        ],
                    }
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
                if prog == "ffmpeg":
                    out_p = Path(argv[-1])
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    if out_p.suffix == ".wav":
                        out_p.write_bytes(wav_tpl.read_bytes())
                    elif out_p.suffix == ".png":
                        _make_solid_png(out_p, 20, 12, (90, 150, 210))
                    if Path(argv[-1]).suffix == ".png":
                        return _mock_png_result(argv)
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected")

            settings = Settings(
                gemini_video_model_free="gemini-2.5-flash",
                cache_dir=tmp_dir / "cache",
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                allow_local_files=False,
                expose_host_paths=False,
            )
            svc_url = VideoMCPService(settings=settings, runner=direct_mp4_runner)
            with mock.patch("video_mcp.service.validate_outbound_redirects", side_effect=lambda u, **kw: u):
                res = svc_url.inspect_video("https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4", engine="local", detail="balanced")
            self.assertIn("640x360 @ 30.00fps", res["markdown"])
            self.assertIn("5.2s", res["markdown"])
            self.assertNotIn("grid_images", res)
            self.assertFalse(list(svc_url.cache.entry_dir(res["cache_key"]).rglob("*.png")))

    def test_r49_tls_in_tls_ipv4_first_failover_and_proxy_env_controls(self) -> None:
        import http.client
        import ssl
        from unittest import mock
        from video_mcp import security as sec_mod
        from video_mcp.security import (
            _PinnedIPHTTPSConnection,
            _PrefixedSocket,
            _TLSOverTLSSocket,
            _get_upstream_proxy_url,
            resolve_and_validate_outbound_host,
            validate_outbound_redirects,
        )

        # 1. Dual-stack DNS prefers IPv4 over IPv6 while still blocking if ANY resolved IP is private.
        def dual_stack_dns(host: str, port: int):
            return [
                (10, 1, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0)),
                (2, 1, 6, "", ("93.184.216.34", port)),
            ]

        ips = resolve_and_validate_outbound_host("example.com", 443, dns_resolver=dual_stack_dns)
        self.assertEqual(ips, ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])

        def mixed_private_v6_dns(host: str, port: int):
            return [
                (2, 1, 6, "", ("93.184.216.34", port)),
                (10, 1, 6, "", ("::1", port, 0, 0)),
            ]

        with self.assertRaises(PermissionError):
            resolve_and_validate_outbound_host("mixed.example.com", 443, dns_resolver=mixed_private_v6_dns)

        # 2. NO_PROXY, bare host:port normalization, and VIDEO_MCP_UPSTREAM_PROXY=direct.
        with mock.patch.dict(
            "os.environ",
            {"VIDEO_MCP_UPSTREAM_PROXY": "", "HTTPS_PROXY": "127.0.0.1:7890", "NO_PROXY": ".mozilla.net,localhost"},
            clear=False,
        ):
            self.assertEqual(_get_upstream_proxy_url("https", host="example.com"), "http://127.0.0.1:7890")
            self.assertEqual(
                _get_upstream_proxy_url("https", host="interactive-examples.mdn.mozilla.net"), ""
            )

        with mock.patch.dict(
            "os.environ",
            {"VIDEO_MCP_UPSTREAM_PROXY": "direct", "HTTPS_PROXY": "http://127.0.0.1:7890", "NO_PROXY": ""},
            clear=False,
        ):
            self.assertEqual(_get_upstream_proxy_url("https", host="example.com"), "")

        # 3. _PinnedIPHTTPSConnection MUST use _TLSOverTLSSocket (MemoryBIO wrap_bio) when outer tunnel is TLS,
        # never calling wrap_socket() on an existing SSLSocket.
        class _FakeOuterTLSSocket:
            is_tls = True

            def __init__(self) -> None:
                self.sent = bytearray()
                self._to_read = bytearray(
                    b"SERVER-HANDSHAKE"
                    + b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
                )
                self._timeout: float | None = 5.0
                self.closed = False

            def sendall(self, data: bytes) -> None:
                self.sent.extend(data)

            def recv(self, n: int) -> bytes:
                if not self._to_read:
                    return b""
                chunk = bytes(self._to_read[:n])
                del self._to_read[:n]
                return chunk

            def settimeout(self, t: float | None) -> None:
                self._timeout = t

            def gettimeout(self) -> float | None:
                return self._timeout

            def close(self) -> None:
                self.closed = True

        class _FakeSSLObject:
            def __init__(self, in_bio: ssl.MemoryBIO, out_bio: ssl.MemoryBIO, server_hostname: str) -> None:
                self.in_bio = in_bio
                self.out_bio = out_bio
                self.server_hostname = server_hostname
                self.handshook = False

            def do_handshake(self) -> None:
                if not self.handshook:
                    self.out_bio.write(b"CLIENT-HELLO:" + self.server_hostname.encode("ascii"))
                    got = self.in_bio.read(16)
                    if not got:
                        raise ssl.SSLWantReadError()
                    self.handshook = True

            def write(self, data: bytes) -> int:
                self.out_bio.write(bytes(data))
                return len(data)

            def read(self, n: int) -> bytes:
                data = self.in_bio.read(n)
                if not data:
                    if self.in_bio.eof:
                        raise ssl.SSLZeroReturnError()
                    raise ssl.SSLWantReadError()
                return data

            def pending(self) -> int:
                return self.in_bio.pending

            def unwrap(self) -> None:
                return None

        class _FakeInnerContext:
            # Python 3.11 HTTPSConnection checks both before using a supplied context.
            verify_mode = ssl.CERT_REQUIRED
            check_hostname = True

            def __init__(self) -> None:
                self.wrap_socket_called = False
                self.sni_seen: list[str] = []

            def wrap_socket(self, *args, **kwargs):
                self.wrap_socket_called = True
                raise AssertionError("wrap_socket MUST NOT be called on an already-TLS outer tunnel")

            def wrap_bio(self, in_bio, out_bio, *, server_hostname: str = ""):
                self.sni_seen.append(server_hostname)
                return _FakeSSLObject(in_bio, out_bio, server_hostname)

        fake_outer = _FakeOuterTLSSocket()
        fake_ctx = _FakeInnerContext()
        with mock.patch.object(sec_mod, "_open_upstream_proxy_tunnel", return_value=fake_outer):
            conn = _PinnedIPHTTPSConnection(
                "93.184.216.34",
                "media.example.com",
                443,
                5.0,
                upstream_proxy="https://proxy.example.net:8443",
                ssl_context=fake_ctx,  # type: ignore[arg-type]
            )
            conn.request("HEAD", "/flower.mp4", headers={"Host": "media.example.com"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            conn.close()

        self.assertFalse(fake_ctx.wrap_socket_called)
        self.assertEqual(fake_ctx.sni_seen, ["media.example.com"])
        self.assertIsInstance(fake_outer.closed, bool)
        self.assertTrue(fake_outer.closed)
        self.assertIn(b"CLIENT-HELLO:media.example.com", fake_outer.sent)
        self.assertIn(b"HEAD /flower.mp4 HTTP/1.1", fake_outer.sent)

        # 4. _PrefixedSocket preserves bytes received right after CONNECT 200 headers.
        pref = _PrefixedSocket(fake_outer, b"early-bytes")
        self.assertEqual(pref.pending(), len(b"early-bytes"))
        self.assertEqual(pref.recv(5), b"early")
        self.assertEqual(pref.recv(10), b"-bytes")

        # 5. Multi-IP failover in validate_outbound_redirects: if IP#1 hits TLS EOF, IP#2 succeeds;
        # but SSLCertVerificationError must abort immediately without failing over.
        attempted_ips: list[str] = []

        def two_v4_dns(host: str, port: int):
            return [
                (2, 1, 6, "", ("93.184.216.34", port)),
                (2, 1, 6, "", ("93.184.216.35", port)),
            ]

        class _FakeFailoverConn:
            def __init__(self, target_ip: str, *args, **kwargs) -> None:
                self.target_ip = target_ip

            def request(self, method: str, path: str, headers=None) -> None:
                attempted_ips.append(self.target_ip)
                if self.target_ip == "93.184.216.34":
                    raise ssl.SSLEOFError("simulated EOF on first IP")

            def getresponse(self):
                class _R:
                    status = 200

                    def getheader(self, name: str):
                        return None

                return _R()

            def close(self) -> None:
                return None

        with mock.patch.object(sec_mod, "_PinnedIPHTTPSConnection", _FakeFailoverConn):
            final_url = validate_outbound_redirects(
                "https://cdn.example.com/clip.mp4",
                dns_resolver=two_v4_dns,
            )
        self.assertEqual(final_url, "https://cdn.example.com/clip.mp4")
        self.assertEqual(attempted_ips, ["93.184.216.34", "93.184.216.35"])

        # Cert mismatch on IP#1 MUST NOT fail over to IP#2 and MUST raise PermissionError.
        cert_attempted: list[str] = []

        class _FakeCertFailConn:
            def __init__(self, target_ip: str, *args, **kwargs) -> None:
                self.target_ip = target_ip

            def request(self, method: str, path: str, headers=None) -> None:
                cert_attempted.append(self.target_ip)
                raise ssl.SSLCertVerificationError("hostname mismatch")

            def close(self) -> None:
                return None

        with mock.patch.object(sec_mod, "_PinnedIPHTTPSConnection", _FakeCertFailConn):
            with self.assertRaises(PermissionError):
                validate_outbound_redirects(
                    "https://badcert.example.com/clip.mp4",
                    dns_resolver=two_v4_dns,
                )
        self.assertEqual(cert_attempted, ["93.184.216.34"])

    def test_thinking_level_and_model_hot_switch(self) -> None:
        import asyncio
        import types as pytypes
        from video_mcp.engines import _build_gemini_generation_config
        from video_mcp.http_app import VideoHttpASGIApp

        # 2. _build_gemini_generation_config wires both media_resolution and ThinkingConfig(thinking_level=...).
        fake_types = pytypes.SimpleNamespace(
            MediaResolution=pytypes.SimpleNamespace(MEDIA_RESOLUTION_LOW="RES_LOW"),
            ThinkingLevel=pytypes.SimpleNamespace(LOW="LVL_LOW", MEDIUM="LVL_MEDIUM"),
            ThinkingConfig=lambda **kw: {"thinking_cfg": kw},
            GenerateContentConfig=lambda **kw: {"gen_cfg": kw},
        )
        cfg_low = _build_gemini_generation_config(fake_types, "low", thinking_level="low")
        self.assertEqual(cfg_low["gen_cfg"]["media_resolution"], "MEDIA_RESOLUTION_LOW")
        self.assertEqual(cfg_low["gen_cfg"]["thinking_config"]["thinking_cfg"]["thinking_level"], "LOW")

        cfg_med = _build_gemini_generation_config(fake_types, "low", thinking_level="medium")
        self.assertEqual(cfg_med["gen_cfg"]["thinking_config"]["thinking_cfg"]["thinking_level"], "MEDIUM")

        cfg_auto = _build_gemini_generation_config(fake_types, "low", thinking_level="auto")
        self.assertNotIn("thinking_config", cfg_auto["gen_cfg"])

        # 3. Runtime /settings hot-switch for gemini_video_model (e.g. gemini-4-hydrogen) + thinking_level
        #    and strict cache key separation between low and medium thinking levels.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video = tmp_dir / "sample.mp4"
            video.write_bytes(b"synthetic-mp4-for-hydrogen-thinking")

            seen_calls: list[tuple[str, str]] = []

            def fake_gemini_caller(
                api_key: str,
                model_name: str,
                local_video: Path | None,
                youtube_url: str | None,
                prompt: str,
                *,
                media_resolution: str = "medium",
                thinking_level: str = "auto",
                **kwargs,
            ) -> str:
                seen_calls.append((model_name, thinking_level))
                return json.dumps(
                    {
                        "summary": f"Analyzed by {model_name} at thinking={thinking_level}",
                        "music_overview": "[no BGM observed]",
                        "segments": [],
                    }
                )

            settings = Settings(
                gemini_video_model_free="gemini-4-hydrogen",
                cache_dir=tmp_dir / "cache",
                gemini_env_files=free_profile_env(tmp_dir / "cache", "AQ.test-key"),
                inline_char_limit=6000,
                ytdlp_cookies_from_browser="",
                ffmpeg_bin="ffmpeg",
                ffprobe_bin="ffprobe",
                ytdlp_bin="yt-dlp",
                default_engine="gemini",
                media_resolution="low",
                thinking_level="low",
            )
            svc = VideoMCPService(settings=settings, gemini_caller=fake_gemini_caller)

            r_low = svc.inspect_video(str(video))
            self.assertFalse(r_low["cache_hit"])
            self.assertIn("gemini-4-hydrogen", r_low["markdown"])

            # Hot-switch thinking_level to medium and model via /settings HTTP POST
            asgi_app = VideoHttpASGIApp(
                lambda s, r, se: None,
                allowed_hosts=["video.example.com"],
                static_auth_token="tok-secret",
                service=svc,
            )
            helper = TestOAuthAndPrivateVideoUpload()
            st, _, raw = asyncio.run(
                helper._asgi_request(
                    asgi_app,
                    "POST",
                    "/settings",
                    headers={
                        "content-type": "application/json",
                        "authorization": "Bearer tok-secret",
                    },
                    body=json.dumps(
                        {
                            "default_engine": "gemini",
                            "media_resolution": "low",
                            "thinking_level": "medium",
                            "profile_analysis": {
                                "free": {"gemini_video_model": "gemini-4-hydrogen"},
                                "paid": {"gemini_video_model": "gemini-4-neon"},
                            },
                        }
                    ).encode("utf-8"),
                )
            )
            self.assertEqual(st, 200)
            updated = json.loads(raw.decode("utf-8"))
            self.assertEqual(updated["thinking_level"], "medium")
            self.assertEqual(updated["profile_analysis"]["free"]["gemini_video_model"], "gemini-4-hydrogen")
            self.assertEqual(updated["profile_analysis"]["paid"]["gemini_video_model"], "gemini-4-neon")

            r_med = svc.inspect_video(str(video))
            self.assertFalse(r_med["cache_hit"])
            self.assertNotEqual(r_low["cache_key"], r_med["cache_key"])
            self.assertEqual(seen_calls, [("gemini-4-hydrogen", "low"), ("gemini-4-hydrogen", "medium")])

            env_report = svc.check_environment()
            self.assertEqual(env_report["routing"]["thinking_level"], "medium")
            self.assertEqual(env_report["api_profiles"]["profiles"]["free"]["defaults"]["gemini_video_model"],
                             "gemini-4-hydrogen")
            self.assertEqual(env_report["routing"]["api_profile_candidates"], ["free"])


if __name__ == "__main__":
    unittest.main()
