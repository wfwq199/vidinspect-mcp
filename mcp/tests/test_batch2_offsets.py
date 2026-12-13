import json
from types import SimpleNamespace

from google import genai
import httpx2
import pytest

from test_p0_p1 import fixture, report_caller
from video_mcp.models import parse_timestamp
from video_mcp.engines import _build_gemini_video_metadata, _default_gemini_caller


def test_t11_sdk_wire_offsets(monkeypatch):
    assert parse_timestamp('01:59.999999999') == 119.999999999
    bodies = []

    def send(self, request, **kwargs):
        metadata = json.loads(request.content)["contents"][0]["parts"][0]["videoMetadata"]
        bodies.append(metadata)
        return httpx2.Response(200, request=request, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "fixture"}]}}]})

    monkeypatch.setattr(httpx2.Client, "send", send)
    monkeypatch.setattr("video_mcp.gemini_profiles.client_for", lambda p: genai.Client(
        api_key="offline-placeholder", http_options={"base_url": "http://127.0.0.1:1"}))
    for start, end in [(1.001, 1.004), (10001.000000001, 10001.000000002)]:
        receipts = []
        _default_gemini_caller("", "gemini-fixture", None, "https://example.invalid/fixture", "describe",
                               profile=SimpleNamespace(name="free", key="offline-placeholder"),
                               request_receipts=receipts, start_sec=start, end_sec=end)
        print("T11 SDK JSON", bodies[-1])
        assert bodies[-1] == {"start_offset": f"{start}s", "end_offset": f"{end}s"}
        assert receipts[0]["offsets"] == [f"{start}s", f"{end}s"]
    assert len(bodies) == 2


def test_t11_refuse_invalid_or_lossy_range(tmp_path, monkeypatch):
    calls = []
    svc, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    for a, b in [(1, 1), (2, 1), (None, 0), (1, 1.0000000001)]:
        with pytest.raises(ValueError, match="end_time|fractional digits"):
            svc.inspect_video(str(media), start_time=a, end_time=b)
    for raw in ("1.00000000000000001", "100000000.000000001", "00:01.0000000000000001"):
        with pytest.raises(ValueError, match="precision loss"):
            svc.inspect_video(str(media), start_time=0, end_time=raw)
    assert calls == []

    class Lossy:
        def model_dump(self, **kw):
            return {"startOffset": "1s", "endOffset": "1s"}

    with pytest.raises(ValueError, match="serialization changed"):
        _build_gemini_video_metadata(SimpleNamespace(VideoMetadata=lambda **_: Lossy()),
                                     start_sec=1.001, end_sec=1.004)
