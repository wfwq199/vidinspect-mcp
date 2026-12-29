import asyncio
from contextlib import closing
from dataclasses import replace
from importlib.metadata import version
import logging
import json
import socket
import sqlite3
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace

import httpx2 as httpx
import pytest
import uvicorn
from google import genai
from google.genai.errors import ClientError, ServerError
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import await_analysis
from test_p0_p1 import fixture
from video_mcp.service import VideoMCPService
from video_mcp import engines
from video_mcp.gemini_diagnostics import GeminiRequestError
from video_mcp.gemini_files import FileProcessingFailed, FileProcessingTimeout
from video_mcp.gemini_profiles import ProfileError
from video_mcp.processes import MediaCommandTimeout
from video_mcp.tool_diagnostics import tool_error
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app

MODEL = "gemini-3.5-flash-lite"
SECRET = "AQ.synthetic-test-key-never-log-this"
URI = "https://example.test/private/video?credential=secret-value"
BODY = "The selected media format is unavailable."
HEAD = "synthetic-sensitive-response-header"


def fake_error(kind, headers=True):
    if isinstance(kind, type):
        return kind(f"{SECRET} {URI} {BODY}")
    cls = ClientError if kind < 500 else ServerError
    status = {400:"INVALID_ARGUMENT",401:"UNAUTHENTICATED",403:"PERMISSION_DENIED",404:"NOT_FOUND",
              429:"RESOURCE_EXHAUSTED",500:"INTERNAL",503:"UNAVAILABLE",504:"DEADLINE_EXCEEDED"}[kind]
    response = httpx.Response(kind, headers={"x-unrelated-secret": HEAD,
        **({"x-request-id":"req-synthetic-42", "retry-after":"17"} if headers else {})})
    return cls(kind, {"error":{"status":status,"message":f"{SECRET} {URI} {BODY}"}}, response)


def prepare(tmp_path, monkeypatch, failure, *, paid=False, model=MODEL):
    dummy, media, env = fixture(tmp_path, None, monkeypatch, free_enabled=not paid, paid_enabled=paid,
                                daily_usd=2, monthly_usd=2)
    env.write_text(f"GEMINI_API_KEY_FREE={SECRET}\nGEMINI_API_KEY_PAID=paid-synthetic-test-key\n")
    steps = []
    def call(stage, result):
        steps.append(stage)
        if stage in failure:
            raise failure[stage]
        return result
    file_obj = SimpleNamespace(name="files/test", uri=URI, mime_type="video/mp4", state="ACTIVE")
    upload_obj = SimpleNamespace(**vars(file_obj))
    if "files_poll" in failure:
        upload_obj.state = "PROCESSING"
    monkeypatch.setattr("video_mcp.gemini_files.sleep", lambda _: None)
    fake = SimpleNamespace(
        files=SimpleNamespace(upload=lambda **_:call("files_upload", upload_obj),
                              get=lambda **_:call("files_poll", file_obj),
                              delete=lambda **_:call("files_delete", None)),
        models=SimpleNamespace(generate_content=lambda **_:call("generate_content",SimpleNamespace(
                                   text='{"summary":"synthetic success"}',
                                   usage_metadata=SimpleNamespace(prompt_token_count=50,candidates_token_count=12,
                                                                  total_token_count=62)))),
        close=lambda:call("client_close",None))
    monkeypatch.setattr(genai,"Client",lambda **_:fake)
    # Retain the engine's real upload, validation, generation and cleanup implementation.
    service=VideoMCPService(replace(dummy.settings,gemini_video_model_free=model))
    return service,media,steps


def invoke_http(service, media, model=MODEL, **overrides):
    assert version("mcp").split(".")[0] == "2"
    mcp = build_mcp_server(service)
    app = build_streamable_http_asgi_app(mcp, service, json_response=True)
    server=uvicorn.Server(uvicorn.Config(app,log_config=None,access_log=False))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1",0))
        port=listener.getsockname()[1]
        thread=Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
        thread.start()
        try:
            deadline=monotonic()+8
            while not server.started and thread.is_alive() and monotonic()<deadline:
                sleep(.02)
            assert server.started
            async def session_call():
                async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read,write):
                    async with ClientSession(read,write) as session:
                        await session.initialize()
                        return await await_analysis(session.call_tool,{"source":str(media),
                                                      "gemini_video_model":model,"model_override_authorized":True,
                                                      "paid_authorized":overrides.get("api_profile") == "paid",
                                                      "force_refresh":True, **overrides})
            async def bounded_call():
                return await asyncio.wait_for(session_call(),8)
            return asyncio.run(bounded_call())
        finally:
            server.should_exit=True
            thread.join(8)
            assert not thread.is_alive()


def database(path, sql):
    with closing(sqlite3.connect(path / "gemini_usage.sqlite3")) as db:
        db.row_factory=sqlite3.Row
        return [dict(row) for row in db.execute(sql)]


@pytest.mark.parametrize("kind",[400,401,403,404,429,500,503,504,
                                  httpx.RemoteProtocolError,httpx.ConnectError,httpx.ReadTimeout])
def test_real_sdk_http_distinguishes_failure(tmp_path, monkeypatch, capsys, kind):
    err=fake_error(kind)
    service, media, steps=prepare(tmp_path,monkeypatch,{"generate_content":err})
    result=invoke_http(service,media)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    message=json.dumps(outcome["error"], ensure_ascii=False)
    assert "stage=generate_content" in message
    assert f"exception_class={type(err).__name__}" in message
    expected=kind if isinstance(kind,int) else None
    assert f"http_status={expected if expected is not None else 'null'}" in message
    row,=database(tmp_path,"SELECT * FROM requests")
    diag,=database(tmp_path,"SELECT * FROM request_diagnostics")
    assert row["diagnostic_id"]==diag["diagnostic_id"] and row["diagnostic_id"] in message
    assert diag["request_row_id"]==row["id"]
    assert diag["stage"]=="generate_content" and diag["attempt"]==1
    assert diag["exception_class"]==type(err).__name__ and diag["http_status"]==expected
    assert diag["google_status"]==getattr(err,"status",None)
    assert diag["request_id"]==("req-synthetic-42" if expected else None)
    assert diag["retry_after"]==("17" if expected else None)
    assert diag["model"]==MODEL and diag["profile"]=="free"
    assert diag["elapsed"]==row["elapsed"] and diag["occurred_at"]
    assert all(row[k] is None for k in ("input_tokens","output_tokens","total_tokens"))
    assert row["cost_micro"]==(0 if expected and expected<500 else None)
    assert row["status"]==("quota" if expected==429 else "error")
    log=capsys.readouterr().err
    assert "GEMINI_DIAGNOSTIC " in log and row["diagnostic_id"] in log
    assert not any(field in message+log+str(diag) for field in (SECRET, "secret-value", HEAD))
    assert BODY in message
    assert "req-synthetic-42" not in message and "retry_after" not in message
    assert steps.count("generate_content")==1


@pytest.mark.parametrize("phase", ["generate_content", "files_upload"])
def test_provider_cause_is_available_without_logging_provider_body(tmp_path, monkeypatch, caplog, phase):
    original = fake_error(503)
    service, media, _ = prepare(tmp_path, monkeypatch, {phase: original})
    with caplog.at_level(logging.DEBUG, logger="video_mcp.gemini_diagnostics"):
        with pytest.raises(GeminiRequestError) as captured:
            service.inspect_video(str(media), gemini_video_model=MODEL)
    assert captured.value.__cause__ is original
    assert BODY not in caplog.text
    assert captured.value.diagnostic.diagnostic_id in caplog.text
    assert BODY in str(captured.value)


@pytest.mark.parametrize("phase",["files_upload","files_poll"])
def test_files_fail_before_generation(tmp_path,monkeypatch,phase):
    service,media,steps=prepare(tmp_path,monkeypatch,{phase:fake_error(503,False)})
    result=invoke_http(service,media)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert outcome["error"]["stage"] == phase and f"stage={phase}" in outcome["error"]["message"]
    assert not database(tmp_path,"SELECT * FROM requests")
    diag,=database(tmp_path,"SELECT * FROM request_diagnostics")
    assert diag["request_row_id"] is None and diag["request_id"] is None and diag["retry_after"] is None
    assert "generate_content" not in steps


def test_cleanup_errors_preserve_generation_error_and_success(tmp_path,monkeypatch):
    failure={"generate_content":fake_error(503),"files_delete":fake_error(404),
             "client_close":httpx.ReadTimeout(BODY)}
    service,media,_=prepare(tmp_path,monkeypatch,failure)
    bad=invoke_http(service,media)
    rejected, outcome = bad
    assert not rejected and outcome["status"] == "failed"
    assert "stage=generate_content" in outcome["error"]["message"]
    saved=database(tmp_path,"SELECT * FROM request_diagnostics ORDER BY rowid")
    assert [row["stage"] for row in saved]==["generate_content","files_delete","client_close"]
    assert saved[0]["diagnostic_id"] == outcome["error"]["diagnostic_id"]
    del failure["generate_content"]
    good=invoke_http(service,media)
    rejected, outcome = good
    assert not rejected and outcome["status"] == "completed"
    receipt=outcome["api_requests"][0]
    assert receipt["tokens"]["totalTokenCount"]==62 and receipt["diagnostic_id"]
    assert len(database(tmp_path,"SELECT * FROM request_diagnostics"))==5


def test_allowlisted_structured_google_fields_and_only_safe_headers(tmp_path, monkeypatch, capsys):
    err = ClientError(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": BODY, "details": [
        {"@type": "type.googleapis.com/google.rpc.RequestInfo", "requestId": "rpc-accept-1",
         "servingData": SECRET},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "1.500s"},
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "metadata": {"media": URI}},
    ]}}, httpx.Response(429, headers={"x-goog-request-id": SECRET, "retry-after": URI,
                                     "set-cookie": HEAD}))
    service, media, _ = prepare(tmp_path, monkeypatch, {"generate_content": err})
    result = invoke_http(service, media)
    event, = database(tmp_path, "SELECT * FROM request_diagnostics")
    assert event["request_id"] == "rpc-accept-1" and event["retry_after"] == "1.500s"
    assert not any(secret in json.dumps(result) + capsys.readouterr().err for secret in (SECRET, URI, HEAD))


def test_paid_known_client_failure_records_zero_cost(tmp_path, monkeypatch):
    service, media, _ = prepare(tmp_path, monkeypatch, {"generate_content": fake_error(400)}, paid=True)
    result = invoke_http(service, media, api_profile="paid")
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert "http_status=400" in outcome["error"]["message"]
    row, = database(tmp_path, "SELECT * FROM requests")
    assert row["cost_micro"] == 0 and row["total_tokens"] is None
    from video_mcp.gemini_usage import Usage
    summary = Usage(tmp_path).summary(service.gemini_admin().policy)
    assert summary["daily"][0]["unknown_cost_requests"] == 0


def test_ambiguous_transport_error_does_not_invent_http_status(tmp_path, monkeypatch):
    error = httpx.ReadTimeout(BODY)
    error.code = 504
    error.response = httpx.Response(504, headers={"x-request-id": SECRET})
    service, media, _ = prepare(tmp_path, monkeypatch, {"generate_content": error})
    result = invoke_http(service, media)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert "http_status=null" in outcome["error"]["message"]
    row, = database(tmp_path, "SELECT * FROM request_diagnostics")
    assert row["http_status"] is None and row["request_id"] is None


def test_missing_quota_metadata_preserves_the_failure_receipt(tmp_path, monkeypatch):
    service, media, _ = prepare(tmp_path, monkeypatch, {"generate_content": fake_error(429, False)})
    result = invoke_http(service, media)
    assert not result[0] and result[1]["status"] == "failed"
    new, = database(tmp_path, "SELECT * FROM requests")
    event, = database(tmp_path, "SELECT * FROM request_diagnostics")
    assert new["id"] == event["request_row_id"] and event["request_id"] is None and event["retry_after"] is None


def test_http_504_generation_is_attempted_once(tmp_path, monkeypatch):
    model = "gemini-4-hydrogen"
    service, media, steps = prepare(tmp_path, monkeypatch, {"generate_content": fake_error(504)}, model=model)
    result = invoke_http(service, media, model)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert "http_status=504" in outcome["error"]["message"]
    event, = database(tmp_path, "SELECT * FROM request_diagnostics")
    assert event["attempt"] == 1 and event["http_status"] == 504
    assert event["diagnostic_id"] == outcome["error"]["diagnostic_id"]
    assert steps.count("generate_content") == 1


def test_diagnostic_write_failure_preserves_usage_record(tmp_path, monkeypatch):
    from video_mcp.gemini_usage import Usage

    service, media, _ = prepare(tmp_path, monkeypatch, {"generate_content":fake_error(400)}, paid=True)
    with closing(Usage(tmp_path).connect()) as db, db:
        db.execute("""CREATE TRIGGER reject_diagnostics BEFORE INSERT ON request_diagnostics
                   BEGIN SELECT RAISE(ABORT, 'test diagnostic insert failure'); END""")
    rejected, outcome = invoke_http(service, media, api_profile="paid")
    assert not rejected and outcome["status"] == "failed"
    row, = database(tmp_path, "SELECT * FROM requests")
    assert row["status"] == "error" and row["cost_micro"] == 0 and row["total_tokens"] is None
    assert row["diagnostic_id"] == outcome["error"]["diagnostic_id"]
    assert database(tmp_path, "SELECT * FROM request_diagnostics") == []


def test_http_paid_requires_explicit_selection_and_reports_sdk_parameters(tmp_path, monkeypatch):
    hydrogen = "gemini-4-hydrogen"
    service, media, steps = prepare(tmp_path, monkeypatch, {}, paid=True, model=hydrogen)
    result = invoke_http(service, media, hydrogen)
    assert result[0] and result[1]["error_code"] == "PAID_AUTHORIZATION_REQUIRED"
    assert steps == []
    result = invoke_http(service, media, hydrogen, api_profile="paid", video_fps=30, media_resolution="medium",
                         thinking_level="medium", detail="balanced", start_time="0", end_time="3")
    rejected, report = result
    assert not rejected and report["status"] == "completed"
    receipt, = report["api_requests"]
    assert (receipt["profile"], receipt["model"], receipt["thinking_level"], receipt["resolution"]) == (
        "paid", hydrogen, "MEDIUM", "MEDIA_RESOLUTION_MEDIUM")
    assert receipt["fps"] == 30 and receipt["offsets"] == ["0s", "3s"]
    assert "detail" not in receipt and receipt["analysis_method"] == "native"
    assert steps.count("generate_content") == 1


def test_unsupported_fps_exposes_only_provider_numeric_limit(tmp_path, monkeypatch):
    error = ClientError(400, {"error": {"status": "INVALID_ARGUMENT", "message":
                        "video_metadata.fps: [FIELD_INVALID] fps must be less than or equal to 24\n" + SECRET}})
    service, media, steps = prepare(tmp_path, monkeypatch, {"generate_content": error})
    result = invoke_http(service, media, video_fps=30)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert "FPS must be at most 24" in outcome["error"]["message"]
    assert SECRET not in json.dumps(outcome)
    assert steps.count("generate_content") == 1


def test_transport_429_metadata_cannot_trigger_fallback(tmp_path, monkeypatch):
    from video_mcp.gemini_profiles import quota_exhausted

    error = httpx.RemoteProtocolError(BODY)
    error.code = 429
    error.status = "RESOURCE_EXHAUSTED"
    assert not quota_exhausted(error)
    service, media, steps = prepare(tmp_path, monkeypatch, {"generate_content":error})
    result = invoke_http(service, media)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    assert "http_status=null" in outcome["error"]["message"]
    row, = database(tmp_path, "SELECT * FROM requests")
    assert row["status"] == "error" and row["cost_micro"] is None
    assert steps.count("generate_content") == 1


@pytest.mark.parametrize("error_type, expected_code", [
    (FileProcessingTimeout, "GEMINI_FILE_PROCESSING_TIMEOUT"),
    (FileProcessingFailed, "GEMINI_FILE_PROCESSING_FAILED"),
])
def test_files_processing_errors_keep_safe_specific_mcp_code(tmp_path, monkeypatch, error_type, expected_code):
    original = error_type(f"{SECRET} Cookie=synthetic-cookie OAuth=synthetic-token")
    service, media, steps = prepare(tmp_path, monkeypatch, {"files_poll": original})
    with pytest.raises(GeminiRequestError) as error:
        service.inspect_video(str(media), gemini_video_model=MODEL)
    assert error.value.__cause__ is original
    assert steps == ["files_upload", "files_poll", "files_delete", "client_close"]

    steps.clear()
    result = invoke_http(service, media)
    rejected, outcome = result
    assert not rejected and outcome["status"] == "failed"
    payload = outcome["error"]
    assert payload["stage"] == "files_poll"
    assert payload["error_code"] == expected_code
    assert payload["suggested_action"] and payload["retryable"] is False
    serialized = json.dumps(outcome)
    assert not any(value in serialized for value in (SECRET, "synthetic-cookie", "synthetic-token"))
    assert steps == ["files_upload", "files_poll", "files_delete", "client_close"]
    diagnostics = database(tmp_path, "SELECT diagnostic_id FROM request_diagnostics")
    assert payload["diagnostic_id"] in {row["diagnostic_id"] for row in diagnostics}
    assert not database(tmp_path, "SELECT * FROM requests")


@pytest.mark.parametrize("error, expected_code", [
    (ProfileError('Invalid profile. API key=synthetic-api-key Cookie="synthetic-cookie" token=synthetic-token'), "GEMINI_PROFILE_ERROR"),
    (MediaCommandTimeout("Media command did not finish within 1 seconds."), "MEDIA_COMMAND_TIMEOUT"),
    (RuntimeError("private failure details"), "TOOL_FAILED"),
])
def test_files_mapping_keeps_other_error_types_separate(error, expected_code):
    payload = json.loads(tool_error(error))
    assert payload["error_code"] == expected_code
    assert not any(value in str(payload) for value in ("synthetic-api-key", "synthetic-cookie", "synthetic-token"))
