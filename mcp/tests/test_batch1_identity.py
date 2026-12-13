import json
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
import pytest
from starlette.testclient import TestClient

from test_p0_p1 import fixture
from video_mcp import adaptive
from video_mcp.cache import build_cache_key, normalize_url
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app
from video_mcp.service import VideoMCPService
from video_mcp.tool_diagnostics import WindowPlanError
from video_mcp.url_fetcher import shared_media_dir
from video_mcp.web_login import SingleUserOAuthProvider


def test_t03_t04_url_identity(tmp_path):
    urls = ["https://cdn.test/video"+s for s in ("", "/", "?id=1", "?id=2", "?id=", "?id",
            "?id=1&id=2", "?id=2&id=1", "?id=%31", "?utm_source=a", "?sig=a", "?sig=b")]
    for key in (lambda u: build_cache_key(u,engine="gemini"),lambda u: shared_media_dir(tmp_path,u)):
        assert len({key(url) for url in urls}) == len(urls)
        for url, tracking in (("https://www.youtube.com/watch?v=A","utm_source"),
                              ("https://www.bilibili.com/video/BVtest?p=2","spm_id_from")):
            assert key(url) == key(url+"&"+tracking+"=share")
            assert key(url) != key(url+"&lang=zh")
    lookalike = "https://youtube.com.example.test/watch?v=x&utm_source=1"
    assert normalize_url(lookalike) == lookalike


def test_t03_t15_bound_redirect_and_separate_reports(tmp_path, monkeypatch, public_media_dns):
    short = "https://b23.tv/demo"
    a,b = ["https://media.test/play?id="+v for v in "AB"]
    targets = {short:a}
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects",lambda url: targets.get(url,url))
    downloads, calls = [], []
    def run(argv):
        if argv[0] == "ffprobe":
            return CompletedProcess(argv,0,'{"format":{"duration":2},"streams":[]}',"")
        if "--skip-download" not in argv:
            downloads.append(argv[-1])
            Path(argv[argv.index("-o")+1]).write_bytes(argv[-1].encode())
        return CompletedProcess(argv,0,"{}","")
    def caller(_key, model, file, *args, **kw):
        calls.append(file.read_bytes().decode())
        return json.dumps({"summary":"Video "+calls[-1][-1]})
    template, _, _ = fixture(tmp_path,caller,monkeypatch)
    service = VideoMCPService(template.settings,runner=run,gemini_caller=caller)
    monkeypatch.setattr(adaptive,"encode_clip",lambda _, local, *a: local)
    reports = [service.inspect_video(url) for url in (a,b)]
    assert reports[0]["cache_key"] != reports[1]["cache_key"]
    assert calls == [a,b] and downloads == calls
    for url in (a,b):
        assert "Video "+url[-1] in service.inspect_video(url)["markdown"]
    def plan():
        return service.inspect_video(short, adaptive_sampling=True, staged_segments=True)["analysis_key"]
    old = plan()
    targets[short] = b
    new = plan()
    assert new != old
    for key in (old,new):
        service.inspect_video(analysis_key=key, segment_index=1)
    assert calls == [a,b,a,b] and downloads == [a,b]
    targets[a] = b
    # The pinned file, not a new redirect, determines whether this plan is still usable.
    assert service.inspect_video(analysis_key=old,segment_index=1)["cache_hit"]
    (shared_media_dir(tmp_path, a) / "video_low.mp4").write_bytes(b.encode())
    with pytest.raises(WindowPlanError,match="changed"):
        service.inspect_video(analysis_key=old,segment_index=1,force_refresh=True)
    assert len(calls) == 4


def test_t31_t34_authenticated_old_id_and_new_key(tmp_path, monkeypatch):
    old = "bbd2a64c96ea1dca676e"  # v3 key actually produced by the frozen T03 probe
    source = "https://media.test/play?id=A"
    new = build_cache_key(source,engine="gemini")
    assert old != new
    template, _, _ = fixture(tmp_path,None,monkeypatch)
    svc = VideoMCPService(replace(template.settings,expose_host_paths=False,allow_local_files=False))
    oauth = SingleUserOAuthProvider(public_base_url="https://video.example.com",mcp_path="/mcp",
            admin_passphrase="test-passphrase",state_path=tmp_path/"oauth.json")
    token = oauth._issue_grant_pair(client_id="client",scope="mcp:tools",resource=oauth.resource_url,
                                    include_refresh=False)["access_token"]
    app = build_streamable_http_asgi_app(build_mcp_server(svc),svc,json_response=True,stateless_http=True,
                                         oauth_provider=oauth,allowed_hosts=["video.example.com"])
    signed = source+"&sig=private-signature"
    secret = "AIza"+"x"*30
    with TestClient(app,base_url="https://video.example.com") as client:
        for key, version in ((old,3),(new,4)):
            path = svc.cache.report_json_path(key)
            path.parent.mkdir()
            raw = json.dumps({"schema_version":version, "cache_key":key, "source":signed,
                    "engine_used":"gemini:offline", "summary":"saved "+key,
                    "metadata":{"source":signed,"source_type":"url","title":signed},
                    "segments":[{"start_sec":0,"end_sec":1,"visual":"scene "+secret}],
                    "warnings":["Bearer confidential-token"]}).encode()
            path.write_bytes(raw)
            if key == old:
                assert svc.cache.load(old) is None and svc.cache.load(new) is None
            else:
                assert svc.cache.load(new).summary == "saved "+key
            rpc = {"id":1,"jsonrpc":"2.0","method":"tools/call",
                   "params":{"name":"read_timeline_chunk","arguments":{"cache_key":key}}}
            headers = {"Accept":"application/json, text/event-stream"}
            assert client.post("/mcp",headers=headers,json=rpc).status_code == 401
            headers["Authorization"]="Bearer invalid"
            assert client.post("/mcp",headers=headers,json=rpc).status_code == 401
            headers["Authorization"]="Bearer "+token
            reply = client.post("/mcp",headers=headers,json=rpc)
            assert reply.status_code == 200 and not reply.json()["result"].get("isError")
            assert all(s not in reply.text for s in ("private-signature",secret,"confidential-token"))
            data = json.loads(reply.json()["result"]["content"][0]["text"])
            assert data["summary"] == "saved "+key and data["cache_key"] == key
            assert data["segments"][0]["visual"].startswith("scene ")
            assert path.read_bytes() == raw
