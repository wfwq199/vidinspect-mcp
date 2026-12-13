"""Runtime analysis preferences through the actual service and its cache."""

import json
from pathlib import Path
import tempfile
import unittest

from video_mcp.config import Settings
from video_mcp.service import VideoMCPService


class GlobalVideoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / "fixture.mp4"
        self.video.write_bytes(b"fixture")
        env = self.root / "test-profile.env"
        env.write_text("GEMINI_API_KEY_FREE=fixture\n")
        self.settings = Settings("gemini-4-hydrogen", self.root / "cache", 6000,
                                 "", "unused", "unused", "unused", gemini_env_files=(env,))
        self.settings.cache_dir.mkdir()
        self.prefs = self.settings.cache_dir / "runtime_prefs.json"
        self.prefs.write_text(json.dumps({
            "quality_mode": "Deep", "video_type": "体育视频", "video_fps": 8,
            "media_resolution": "high", "adaptive_sampling": False,
            "retained_field": "unchanged",
        }), encoding="utf-8")

    def service(self):
        def gemini(*_args, **kwargs):
            # The remote API is replaced here. Config selection, reports and cache remain real.
            kwargs["request_receipts"].append({"fps": kwargs["video_fps"], "resolution": kwargs["media_resolution"],
                                               "tokens": {"totalTokenCount": 24}})
            return '{"summary":"a scene","segments":[{"start_sec":0,"end_sec":3}]}'

        return VideoMCPService(self.settings, gemini_caller=gemini)

    def test_explicit_override_and_cache_isolate_effective_parameters(self):
        service = self.service()
        self.assertEqual(service.get_runtime_preferences().get("video_fps"), 8)
        first = service.inspect_video(str(self.video))
        override = service.inspect_video(str(self.video), video_fps=2.5, media_resolution="medium")
        again = self.service().inspect_video(str(self.video))
        self.assertEqual(first["effective_analysis"]["video_fps"], 8)
        self.assertEqual(first["effective_analysis"]["media_resolution"], "high")
        self.assertEqual(first["api_token_usage"]["totalTokenCount"], 24)
        self.assertEqual(override["effective_analysis"]["video_fps"], 2.5)
        self.assertNotEqual(override["cache_key"], first["cache_key"])
        self.assertTrue(again["cache_hit"])
        self.assertEqual(again["cache_key"], first["cache_key"])
        self.assertIsNone(again["api_token_usage"])

    def test_legacy_partial_write_preserves_video_fields(self):
        service = self.service()
        self.assertIn("adaptive_sampling", service.get_runtime_preferences())
        service.update_runtime_preferences(thinking_level="auto")
        raw = json.loads(self.prefs.read_text(encoding="utf-8"))
        self.assertEqual((raw["video_fps"], raw["retained_field"]), (8, "unchanged"))

    def test_explicit_fps_passes_through_without_a_local_ceiling(self):
        service = self.service()
        self.assertEqual(service.get_runtime_preferences().get("video_fps"), 8)
        result = service.inspect_video(str(self.video), gemini_video_model="gemini-2.5-flash", video_fps=9.125)
        self.assertEqual(result["effective_analysis"]["video_fps"], 9.125)
        nearby = service.inspect_video(str(self.video), gemini_video_model="gemini-2.5-flash", video_fps=9.124)
        self.assertNotEqual(nearby["cache_key"], result["cache_key"])

    def test_saved_segment_duration_uses_shared_preferences_and_reset(self):
        service = self.service()
        self.assertEqual(service.get_runtime_preferences()["segment_duration_sec"], 120)
        service.update_runtime_preferences(segment_duration_sec="90000")
        self.assertEqual(self.service().get_runtime_preferences()["segment_duration_sec"], 90000)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            service.update_runtime_preferences(segment_duration_sec="0")
        self.assertEqual(service.update_runtime_preferences(reset_analysis=True)["segment_duration_sec"], 120)


def test_t42_example_uses_supported_defaults():
    from video_mcp.config import DEFAULT_PROFILE_MODELS, load_dotenv_file, normalize_media_resolution

    root = Path(__file__).resolve().parents[1]
    env = load_dotenv_file(root / "env_example.txt", apply=False)
    assert normalize_media_resolution(env["VIDEO_MCP_MEDIA_RESOLUTION"]) == "medium"
    assert env["VIDEO_MCP_INLINE_CHAR_LIMIT"] == "6000"
    for profile, model in DEFAULT_PROFILE_MODELS.items():
        assert env["GEMINI_VIDEO_MODEL_" + profile.upper()] == model
        assert not env["GEMINI_API_KEY_" + profile.upper()]
