import json
import logging
from dataclasses import replace
from unittest.mock import Mock

from test_p0_p1 import fixture
from video_mcp import http_app
from video_mcp.gemini_diagnostics import redact_error
from video_mcp.service import VideoMCPService


def test_t22_t23_raw_and_remote_views(tmp_path, monkeypatch):
    ordinary = "ffmpeg -i /clips/demo.mp4 01:02.345 key='video_fps' prompt_token=123 max_output_tokens=456"
    private = "Bearer abc-private https://cdn.test/video?id=7&X-Amz-Signature=signed-private"
    text = ordinary + " " + private + " free-test-key " + tmp_path.as_posix() + "/private.mp4"
    raw = json.dumps({"summary": text, "segments": [{"start_sec":0,"end_sec":2,"visual":text}]})
    caller = Mock(return_value=raw)
    svc, file, _ = fixture(tmp_path, caller, monkeypatch)
    svc = VideoMCPService(replace(svc.settings, expose_host_paths=False,inline_char_limit=None),gemini_caller=caller)
    result = svc.inspect_video(str(file))
    key = result["cache_key"]
    path = svc.cache.report_json_path(key)
    original = path.read_bytes()
    saved = json.loads(original)
    assert saved["raw_model_output"] == raw and saved["summary"] == text and saved["segments"][0]["visual"] == text
    for view in (result,svc.inspect_video(str(file)),svc.read_timeline_chunk(key)):
        assert ordinary in str(view) or ordinary in view.get("markdown","") or ordinary in view.get("summary","")
        assert all(value not in str(view) for value in ("abc-private","signed-private","free-test-key","private.mp4"))
    assert path.read_bytes() == original and caller.call_count == 1
    assert redact_error(ordinary) == ordinary
    assert "private" not in json.loads(redact_error('{"access_token":"private"}'))["access_token"]
    print("T22/T23", svc.read_timeline_chunk(key)["summary"])


def test_t23_single_access_filter_and_fallback(monkeypatch):
    cfg = http_app.build_redacted_uvicorn_log_config()
    assert "redact_query" not in cfg["handlers"]["access"].get("filters", [])
    monkeypatch.setattr(http_app,"RedactingAccessLogFilter", Mock(side_effect=RuntimeError()))
    fallback = cfg["filters"]["redact_query"]["()"]()
    record = logging.makeLogRecord({"args":("client","GET","/private?token=secret","1.1",403),"msg":"unsafe"})
    assert fallback(record) and "403" in record.getMessage()
    assert "private" not in record.getMessage() and "secret" not in record.getMessage()
    print("T23 access filter fallback",record.getMessage())


def test_t23_header_in_raw_text_preserves_following_fields():
    raw = {"content":"Cookie: fixture-secret", "access_token":"x'y", "other":"chapter two",
           "command":"ffmpeg -i /clips/song.mp4", "line":"Authorization: Digest secret-value\nlast line"}
    safe = json.loads(redact_error(json.dumps(raw)))
    assert "fixture-secret" not in str(safe) and "x'y" not in str(safe) and "secret-value" not in str(safe)
    assert safe["other"] == raw["other"] and safe["command"] == raw["command"]
    assert safe["line"].endswith("last line")


def test_review_prose_and_credentials_across_pages(tmp_path, monkeypatch):
    from test_batch3_pages import assemble

    ordinary = "Basic English tutorial\nBearer of good news\nCookie: a chocolate dessert"
    access, refresh = "gvm_at_" + "A"*43, "gvm_rt_" + "R"*48
    secrets = ("free-test-key", "privatehttp", "authonly", "dXNlcjpwYXNz", "cookie-value", "quoted-cookie",
               "signed-test", "refresh-test", "private.mp4", "ya29.mock-test", access, refresh)
    private = (
        "free-test-key privatehttp\nAuthorization: Bearer authonly\nProxy-Authorization: Basic dXNlcjpwYXNz\n"
        'Cookie: sid=cookie-value\nSet-Cookie: id="quoted-cookie"; Secure\nhttps://cdn.test/v?sig=signed-test\n'
        "Basic dXNlcjpwYXNz\nBearer ya29.mock-test\nrefresh_token=refresh-test\n"
        f"{tmp_path.as_posix()}/private.mp4\n{tmp_path}\\new\\private.mp4\n{tmp_path}\\test\\private.mp4\n"
        f"{access}\n{refresh}"
    )
    text = ordinary + "\n" + private + "\n" + ordinary
    raw = json.dumps({"summary": text, "segments": [{"start_sec": 0, "end_sec": 2, "dialogue": text}]})
    caller = Mock(return_value=raw)
    template, media, _ = fixture(tmp_path, caller, monkeypatch)
    settings = replace(template.settings, expose_host_paths=False, inline_char_limit=None, http_auth_token="privatehttp")
    svc = VideoMCPService(settings, gemini_caller=caller)
    original = {}
    save = svc.cache.save

    def capture(report):
        files = save(report)
        original.update((p, p.read_bytes()) for p in files)
        return files

    monkeypatch.setattr(svc.cache, "save", capture)
    first = svc.inspect_video(str(media))
    key = first["cache_key"]
    assert json.loads(original[svc.cache.report_json_path(key)])["raw_model_output"] == raw
    assert all(p.read_bytes() == data for p, data in original.items())
    reread = svc.inspect_video(str(media))
    whole = svc.read_timeline_chunk(key)
    paged = VideoMCPService(replace(svc.settings, inline_char_limit=700), gemini_caller=caller)
    pages = [paged.read_timeline_chunk(key)]
    while cursor := pages[-1]["next_cursor"]:
        pages.append(paged.read_timeline_chunk(key, cursor=cursor))
    assert len(pages) > 1 and assemble(pages) == whole
    assert reread["cache_hit"] and caller.call_count == 1
    assert all(p.read_bytes() == data for p, data in original.items())
    print("review prose", whole["summary"].splitlines()[:3], "pages", len(pages), "JSON/MD unchanged",
          "exposed fixture values", sum(any(s in str(v) for v in (first, reread, whole)) for s in secrets))
    for view in (first, reread, whole):
        assert ordinary in view.get("markdown", view.get("summary"))
        assert all(secret not in str(view) for secret in secrets)
    assert whole["summary"].endswith(ordinary)
    assert whole["summary"].count("<host-path>") == 3
    assert "authonly" not in redact_error("Bearer authonly")
    assert whole["unverified_chapters"][0]["chapters"][0]["dialogue"] == whole["summary"]
    assert json.loads(whole["raw_model_output"])["summary"] == whole["summary"]


def test_t16_t22_t23_numeric_dialogue_and_quoted_headers(tmp_path, monkeypatch):
    from video_mcp.adaptive import response_content

    for line in ("3.14", "-0.25", "2026-12-12", "12/12/2026"):
        raw = json.dumps({"segments": [{"start_sec": 0, "end_sec": 1, "dialogue": line}]})
        assert response_content(raw)[1]
    for line in ("00:01.250", "1.25s", "00:00–00:01"):
        assert not response_content(json.dumps({"segments": [{"dialogue": line}]}))[1]

    template, _, _ = fixture(tmp_path, None, monkeypatch)
    svc = VideoMCPService(replace(template.settings, expose_host_paths=False))
    text = 'Token: 300\nAuthorization: "Bearer privateletters"\nCookie: sid="firstpart\\"secondpart"; id=thirdpart'
    raw = json.dumps({"dialogue": text, "visual": "next chapter"})
    safe = svc._safe_view({"dialogue": text, "raw_model_output": raw})
    assert safe["dialogue"].startswith("Token: 300\n")
    assert json.loads(safe["raw_model_output"]) == {"dialogue": safe["dialogue"], "visual": "next chapter"}
    for value in (str(safe), redact_error(text), redact_error(raw)):
        assert not any(word in value for word in ("privateletters", "firstpart", "secondpart", "thirdpart"))
    assert "300" not in redact_error("Token: 300")
    assert "300" not in svc._safe_view({"summary": "access_token: 300"})["summary"]
