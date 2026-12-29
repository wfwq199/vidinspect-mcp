import hashlib
import json
from subprocess import CompletedProcess

import pytest

from conftest import fixture_download
from video_mcp import url_fetcher
from video_mcp.tool_diagnostics import tool_error, traced


SOURCE = "https://example.com/media?token=source-secret"
PREFIX = "VIDEO_MEDIA_DIAGNOSTIC "


def read_diagnostic(capsys):
    row, = [line for line in capsys.readouterr().err.splitlines() if line.startswith(PREFIX)]
    return json.loads(row.removeprefix(PREFIX))


@pytest.mark.parametrize("stderr,error_code,statuses", [
    ("ERROR: HTTP Error 503: Service Unavailable", "MEDIA_FETCH_FAILED", [503]),
    ("ERROR: HTTP Error 403: Forbidden", "MEDIA_HTTP_403", [403]),
    ("ERROR: 403 Forbidden", "MEDIA_HTTP_403", [403]),
    ("ERROR: HTTP/1.1 504 Gateway Timeout", "MEDIA_FETCH_FAILED", [504]),
    ("ERROR: http503 and download failed after 503 seconds", "MEDIA_FETCH_FAILED", []),
])
def test_download_failure_keeps_evidence_and_tool_id(tmp_path, capsys, public_media_dns, stderr, error_code, statuses):
    detail = (stderr + " 中文下载失败 https://example.com/media?sig=url-secret Cookie: cookie-secret\n"
              "Authorization: Bearer bearer-secret\napi_key=key-secret\n"
              "--password \"flag-secret secret-tail\" {\"token\":\"json-secret\"}")
    calls = []

    def runner(argv):
        calls.append(argv)
        return CompletedProcess(argv, 13, "", detail)

    @traced
    def inspect_video():
        return fixture_download(SOURCE, tmp_path, runner=runner)

    with pytest.raises(RuntimeError) as caught:
        inspect_video()
    response = json.loads(tool_error(caught.value, SOURCE))
    assert response["error_code"] == error_code and response["retryable"] is False
    row = read_diagnostic(capsys)
    assert row["diagnostic_id"] == response["diagnostic_id"]
    assert row["exception_class"] == type(caught.value).__name__
    assert row["exception_message"] == str(caught.value)
    assert row["source_host"] == "example.com"
    assert row["source_sha256"] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert row["ytdlp_exit_code"] == 13 and row["reported_http_statuses"] == statuses
    assert "中文下载失败" in row["ytdlp_stderr"]
    assert "secret" not in row["ytdlp_stderr"]
    argv, = calls
    assert "--ignore-config" in argv and "--proxy" in argv


def test_download_process_exception_has_no_exit_status(tmp_path, capsys, public_media_dns):
    def runner(_):
        raise OSError("connection reset token=private-value")

    with pytest.raises(OSError) as caught:
        fixture_download(SOURCE, tmp_path, runner=runner)
    response = json.loads(tool_error(caught.value, SOURCE))
    row = read_diagnostic(capsys)
    assert row["diagnostic_id"] == response["diagnostic_id"] and response["retryable"] is False
    assert row["exception_class"] == "OSError"
    assert "connection reset" in row["exception_message"] and "private-value" not in row["exception_message"]
    assert row["ytdlp_exit_code"] is None and row["ytdlp_stderr"] is None and not row["reported_http_statuses"]


def test_missing_download_after_exit_zero_preserves_process_receipt(tmp_path, capsys, public_media_dns):
    def runner(argv):
        return CompletedProcess(argv, 0, "", "WARNING: output file unavailable")

    with pytest.raises(FileNotFoundError) as caught:
        fixture_download(SOURCE, tmp_path, runner=runner)
    response = json.loads(tool_error(caught.value, SOURCE))
    row = read_diagnostic(capsys)
    assert row["diagnostic_id"] == response["diagnostic_id"] and response["retryable"] is False
    assert row["ytdlp_exit_code"] == 0 and row["ytdlp_stderr"] == "WARNING: output file unavailable"
    assert not row["reported_http_statuses"]


def test_restricted_dns_guidance_keeps_error_contract():
    import socket
    from video_mcp.security import validate_outbound_url

    def resolve(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ("1.1.1.1", "198.18.0.42")]

    with pytest.raises(PermissionError) as caught:
        validate_outbound_url(SOURCE, dns_resolver=resolve)
    reply = json.loads(tool_error(caught.value, SOURCE))
    assert reply["error_code"] == "OUTBOUND_TARGET_DENIED" and not reply["retryable"]
    assert "Fake-IP" in reply["suggested_action"]
    assert "198.18." not in str(reply) and "example.com" not in str(reply)
    with pytest.raises(PermissionError) as literal:
        validate_outbound_url("https://127.0.0.1/")
    assert "Fake-IP" not in json.loads(tool_error(literal.value))["suggested_action"]


@pytest.mark.parametrize("reason,expected", [
    ("Upstream proxy CONNECT hidden failed: 407", "CONNECT"),
    ("timeout", "NO_PROXY"),
])
def test_probe_hint_does_not_disclose_proxy_details(reason, expected, monkeypatch):
    from video_mcp.security import validate_outbound_redirects
    from video_mcp.tool_diagnostics import stage

    monkeypatch.setattr("video_mcp.tool_diagnostics.diagnostic_id", lambda: "a" * 29 + "407")

    def probe(*args):
        raise OSError(reason + " proxy-secret")

    with pytest.raises(PermissionError) as caught, stage("redirect_validation"):
        validate_outbound_redirects(SOURCE, dns_resolver=lambda *_: [], probe_fn=probe)
    data = json.loads(tool_error(caught.value, SOURCE))
    assert data["error_code"] == "URL_PROBE_FAILED" and data["retryable"]
    assert data["stage"] == "redirect_validation" and expected in data["suggested_action"]
    # A random hex ID may contain the digits 407 without disclosing the proxy response.
    assert data.pop("diagnostic_id") == "a" * 29 + "407"
    assert "secret" not in str(data) and "407" not in str(data)


def test_dns_failure_with_proxy_keeps_local_resolution(monkeypatch):
    import socket
    from video_mcp.security import OutboundSSRFProxy
    from video_mcp.tool_diagnostics import stage

    def unresolved(*args):
        raise socket.gaierror("sensitive-dns")

    def unexpected(*args, **kwargs):
        pytest.fail("A failed DNS lookup must not contact the proxy")

    monkeypatch.setattr("video_mcp.security._open_upstream_proxy_tunnel", unexpected)
    proxy = OutboundSSRFProxy(dns_resolver=unresolved, upstream_proxy="http://proxy.example:8080")
    with pytest.raises(PermissionError) as caught, stage("redirect_validation"):
        proxy._connect_validated("media.example", 443)
    reply = json.loads(tool_error(caught.value))
    assert reply["error_code"] == "URL_PROBE_FAILED" and reply["retryable"]
    assert "Local DNS" in reply["suggested_action"] and "sensitive-dns" not in str(reply)


def test_proxy_guidance_is_specific_to_network_errors():
    from video_mcp.security import _open_upstream_proxy_tunnel

    with pytest.raises(PermissionError) as caught:
        _open_upstream_proxy_tunnel("socks5://user:fixture@proxy.example:8080", "1.1.1.1", 443, timeout=1)
    reply = json.loads(tool_error(caught.value))
    assert reply["error_code"] == "ACCESS_DENIED" and not reply["retryable"]
    assert "VIDEO_MCP_UPSTREAM_PROXY" in reply["suggested_action"] and "fixture" not in str(reply)
    with pytest.raises(PermissionError) as blocked:
        url_fetcher._raise_if_ytdlp_failed(CompletedProcess([], 1), "video download", blocked_targets=["hidden"])
    data = json.loads(tool_error(blocked.value))
    assert "outbound check" in data["suggested_action"] and "hidden" not in str(data)
    local = json.loads(tool_error(PermissionError("fixture")))
    assert local["suggested_action"] == "Check the source URL or the configured access policy."
