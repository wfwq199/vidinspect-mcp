import json

from video_manager.events import DELIVERY_PREFIX, child_event, log_child


def test_delivery_log_does_not_copy_child_text(tmp_path):
    for stage in ("starting", "tool", "media_request", "media_ready", "issued", "request", "range",
                  "written", "interrupted", "failed", "stopped", "report_request"):
        line = DELIVERY_PREFIX + json.dumps({"stage": stage, "reference": "a"*16, "bytes": 512,
              "error_code": "MEDIA_DELIVERY_FAILED", "diagnostic_id": "b"*32, "cache_hit": True,
              "engine": "gemini", "headers": "private", "method": "private", "status": "private",
              "tool": "private", "elapsed_sec": -3, "media_url": "https://private.test/file"})
        log_child(tmp_path, "mcp", line)
    records = [json.loads(line)["event"] for line in (tmp_path / "logs/mcp.log").read_text("utf-8").splitlines()]
    assert len(records) == 12 and "private" not in str(records)
    entry = json.loads(records[-1].removeprefix(DELIVERY_PREFIX))
    assert entry["engine"] == "gemini" and entry["diagnostic_id"] == "b"*32
    assert entry["bytes"] == 512 and "elapsed_sec" not in entry and "method" not in entry
    for code in ("PAID_AUTHORIZATION_REQUIRED", "TOOL_FAILED", "PRIVATE_TEST_STRING"):
        line = DELIVERY_PREFIX + json.dumps({"stage": "failed", "diagnostic_id": "c"*32, "error_code": code})
        event = json.loads(child_event("mcp", line).removeprefix(DELIVERY_PREFIX))
        assert event["diagnostic_id"] == "c"*32
        assert event.get("error_code") == (None if code == "PRIVATE_TEST_STRING" else code)
    for bad in ("not-json", "[]", '{"stage": "private"}', '{"stage":[]}', "a"*5000):
        assert child_event("mcp", DELIVERY_PREFIX + bad) is None
