"""Count local resolver calls, never DNS packets or wall time."""
from collections import Counter
import json
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_chat_routes import BV, URL, invoke
from test_public_bv import setup_public, clips
from video_mcp import security, url_fetcher as uf
from video_mcp.server import build_mcp_server


@pytest.mark.parametrize("case,explicit,environment,bypass,expected", [
    ("direct", "", "", "", ""),
    ("explicit", "http://proxy.test:8888", "https://environment.test", "", "http://proxy.test:8888"),
    ("environment", "", "https://environment.test", "", "https://environment.test"),
    ("bypass", "http://proxy.test:8888", "", "bilibili.com", ""),
    ("off", "off", "https://environment.test", "", ""),
    ("none", "none", "https://environment.test", "", ""),
    ("disabled", "direct", "https://environment.test", "", ""),
    ("redirect", "", "", "", ""),
])
def test_resolver_boundaries(setup_public, monkeypatch, case, explicit, environment, bypass, expected):
    svc, delivery, runner, _, _ = setup_public
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("VIDEO_MCP_UPSTREAM_PROXY", explicit)
    monkeypatch.setenv("HTTPS_PROXY", environment)
    monkeypatch.setattr(uf, "validate_outbound_redirects", security.validate_outbound_redirects)
    counts = Counter()
    proxies = []
    def resolve(name, port, *, resolve_dns=True, require_dns=False, dns_resolver=None):
        if resolve_dns:
            counts[phase[0] if not require_dns else ("connection" if phase[0] == "connection" else "probe")] += 1
        return resolve_real(name, port, resolve_dns=resolve_dns, require_dns=require_dns, dns_resolver=dns_resolver)

    resolve_real = security.resolve_and_validate_outbound_host
    phase = ["entry"]
    monkeypatch.setattr(security, "resolve_and_validate_outbound_host", resolve)
    def connection(ip, host, port, timeout, upstream_proxy):
        assert ip == "93.184.216.34"
        proxies.append(upstream_proxy)
        redirect = case == "redirect" and len(proxies) == 1
        return SimpleNamespace(request=lambda *a, **k: None, close=lambda: None, getresponse=lambda:
            SimpleNamespace(status=302 if redirect else 200, getheader=lambda key: URL + "/" if redirect else None))
    monkeypatch.setattr(security, "_PinnedIPHTTPSConnection", connection)
    direct = Mock()
    tunnel = Mock()
    monkeypatch.setattr(security.socket, "create_connection", direct)
    monkeypatch.setattr(security, "_open_upstream_proxy_tunnel", tunnel)
    original = uf.validate_outbound_url
    def command(url, **kwargs):
        phase[0] = "download_url"
        return original(url, **kwargs)
    monkeypatch.setattr(uf, "validate_outbound_url", command)
    def download(args):
        if args[0] == "yt-dlp":
            phase[0] = "connection"
            security.OutboundSSRFProxy()._connect_validated("www.bilibili.com", 443, scheme="https")
        return runner(args)
    svc.runner = download
    source = uf.parse_source(BV)
    delivery.prepare(source, 0, None)
    n = 2 if case == "redirect" else 1
    assert counts == {"entry": n, "probe": n, "download_url": 1, "connection": 1}
    assert proxies == [expected] * n and len(runner.commands) == 1
    if expected:
        assert tunnel.call_args.args == (expected, "93.184.216.34", 443) and not direct.called
    else:
        assert direct.call_args.args == (("93.184.216.34", 443),) and not tunnel.called
    cold = counts.copy()
    counts.clear()
    delivery.prepare(source, 0, None)
    assert not counts and len(runner.commands) == 1
    print(json.dumps({"case": case, "cold": cold, "hot": sum(counts.values()), "downloads": 1}))


@pytest.mark.parametrize("error,code", [("dns", "URL_PROBE_FAILED"), ("private", "OUTBOUND_TARGET_DENIED"),
                                        ("cert", "URL_PROBE_FAILED"), ("403", "MEDIA_HTTP_403"),
                                        ("cookie", "MEDIA_ACCESS_CONTEXT_REQUIRED")])
def test_failures_are_distinct(setup_public, monkeypatch, error, code):
    svc, delivery, runner, calls, redirect = setup_public
    if error in ("dns", "private", "cert"):
        monkeypatch.setattr(uf, "validate_outbound_redirects", security.validate_outbound_redirects)
        if error == "dns":
            monkeypatch.setattr(security, "_default_dns_resolver", Mock(side_effect=socket.gaierror()))
        elif error == "private":
            monkeypatch.setattr(security, "_default_dns_resolver", lambda h, p: [(2, 1, 6, "", ("127.0.0.1", p))])
        else:
            monkeypatch.setattr(security, "_PinnedIPHTTPSConnection", Mock(side_effect=ssl.SSLCertVerificationError()))
    else:
        runner.fail = "HTTP Error 403: Forbidden" if error == "403" else "fresh cookies are needed"
    result = invoke(build_mcp_server(svc, delivery=delivery), source=BV)
    assert result["error_code"] == code and "upload" not in result["suggested_action"]
    assert not delivery._tickets and not calls and len(runner.commands) == int(error in ("403", "cookie"))
