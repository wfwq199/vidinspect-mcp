from dataclasses import replace
import json
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from test_p0_p1 import fixture
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app
from video_mcp.service import VideoMCPService
from video_mcp.timeline import validate
from video_mcp.web_login import SingleUserOAuthProvider


def assemble(pages):
    result = {"cache_key": pages[0]["cache_key"]}
    for page in pages:
        assert page["cache_key"] == result["cache_key"] and page["items"] and "content_text" not in page
        for item in page["items"]:
            node = result
            path = item["path"]
            for k, nxt in zip(path, path[1:]):
                child = [] if isinstance(nxt, int) else {}
                if isinstance(node, dict):
                    node.setdefault(k, child)
                elif k == len(node):
                    node.append(child)
                node = node[k]
            k = path[-1]
            if "text" in item and item["offset"]:
                assert len(node[k]) == item["offset"]
                node[k] += item["text"]
            else:
                value = item["value"] if "value" in item else item["text"]
                if isinstance(node, dict):
                    assert k not in node
                    node[k] = value
                else:
                    assert k == len(node)
                    node.append(value)
            if "text" in item:
                assert item["text"] and len(node[k]) <= item["length"]
    return result


def report(svc, key, version, count, text):
    path = svc.cache.report_json_path(key)
    path.parent.mkdir(exist_ok=True)
    source = "https://media.test/video?sig=private-value"
    raw = {"schema_version":version, "cache_key":key, "source":source, "engine_used":"gemini:offline",
           "metadata":{"source":source, "source_type":"url", "duration_sec":40},
           "warnings":["Bearer private-auth"], "summary":"fixture " + key,
           "segments":[{"start_sec":i,"end_sec":i+1,"visual":f"{i} {text}","dialogue":"对白"} for i in range(count)]}
    if not count:
        raw["raw_model_output"] = text
        if version == 4:
            raw["analysis_capture"] = {"timeline_validation":validate([],40,0,40)}
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


@pytest.mark.parametrize("version,count", [(4,32),(4,1),(4,0),(3,0),(3,32)])
def test_t38_t39_t40_roundtrip(tmp_path, monkeypatch, version, count):
    template, _, _ = fixture(tmp_path, None, monkeypatch)
    svc = VideoMCPService(replace(template.settings, expose_host_paths=False, inline_char_limit=1000))
    key = "bbd2a64c96ea1dca676e" if version == 3 else "a"*20
    text = ('字幕🎵"\\\t\r\n' * (1 if count > 1 else 1500)) + " free-test-key 末行"
    path = report(svc, key, version, count, text)
    saved = path.read_bytes()
    expected = VideoMCPService(replace(svc.settings,inline_char_limit=None)).read_timeline_chunk(key)
    assert "private-" not in str(expected) and "free-test-key" not in str(expected)
    pages, cursor = [], None
    while True:
        page = svc.read_timeline_chunk(key, cursor=cursor)
        assert len(json.dumps(page,ensure_ascii=False,separators=(",",":"))) <= svc.settings.inline_char_limit
        assert page == svc.read_timeline_chunk(key, cursor=cursor)
        assert page not in pages
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(pages) > 1 and assemble(pages) == expected
    assert path.read_bytes() == saved
    items = [i for p in pages for i in p["items"]]
    if count > 1:
        assert [i["path"] for i in items if i["path"][0]=="segments"] == [["segments",j] for j in range(count)]
    else:
        field = ["segments",0,"visual"] if count else ["raw_model_output"]
        pieces = [i for i in items if i["path"] == field]
        assert len(pieces)>1 and pieces[-1]["offset"] + len(pieces[-1]["text"]) == pieces[0]["length"]
        assert "".join(i["text"] for i in pieces).endswith("末行")
        if not count:
            assert expected["segments"] == []
    print("T38-40 schema",version,"chapters",count,"pages",len(pages),"safe reconstruction exact")
    cursor = pages[0]["next_cursor"]
    with pytest.raises(ValueError, match="changed"):
        svc.read_timeline_chunk(key,cursor="999."+cursor.split(".",1)[1])
    other = "b"*20
    report(svc, other, version, count, text)
    for args in (dict(cache_key=other),dict(cache_key=key,start_time=0,end_time=1),
                 dict(cache_key=key,content_offset=0)):
        with pytest.raises(ValueError):
            svc.read_timeline_chunk(**args,cursor=cursor)
    if count > 1:
        selected = [svc.read_timeline_chunk(key, 3, 21)]
        while more := selected[-1]["next_cursor"]:
            selected.append(svc.read_timeline_chunk(key, 3, 21, cursor=more))
        assert assemble(selected) == svc._safe_view(svc.cache.read_chunk(key, 3, 21))
    report(svc, key, version, count, text+"changed")
    with pytest.raises(ValueError,match="changed"):
        svc.read_timeline_chunk(key,cursor=cursor)


def test_t34_authenticated_http_cache_task_and_every_page(tmp_path, monkeypatch):
    template, media, _ = fixture(tmp_path,None,monkeypatch)
    model = Mock(return_value="Solo\n" + "🎹" * 2300 + " Bearer private-auth")
    svc = VideoMCPService(replace(template.settings,expose_host_paths=False,allow_local_files=False,
                                  inline_char_limit=700),gemini_caller=model)
    url = "https://www.youtube.com/watch?v=fixture"
    redirect = Mock(return_value=url)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", redirect)
    key = svc.inspect_video(url)["cache_key"]
    redirect.side_effect = AssertionError("unexpected preflight")
    old = "bbd2a64c96ea1dca676e"
    report(svc,old,3,10,"old free-test-key")
    ticket = svc.analysis_tasks.submit("fixture",lambda: {"status":"failed","error":{
        "stage":"media_probe","message":"Bearer private-auth "+str(media),"diagnostic_id":"c"*32}},force_refresh=False)
    svc.analysis_tasks._queue.join()
    oauth = SingleUserOAuthProvider(public_base_url="https://video.example.com",mcp_path="/mcp",
            admin_passphrase="offline-passphrase",state_path=tmp_path/"oauth.json")
    token = oauth._issue_grant_pair(client_id="client",scope="mcp:tools",resource=oauth.resource_url,
                                    include_refresh=False)["access_token"]
    app = build_streamable_http_asgi_app(build_mcp_server(svc),svc,json_response=True,stateless_http=True,
                                         oauth_provider=oauth,allowed_hosts=["video.example.com"])

    def call(name, **args):
        rpc = {"id":1,"jsonrpc":"2.0","method":"tools/call","params":{"name":name,"arguments":args}}
        headers = {"Accept":"application/json, text/event-stream"}
        assert client.post("/mcp", headers=headers,json=rpc).status_code == 401
        headers["Authorization"]="Bearer invalid"
        assert client.post("/mcp", headers=headers,json=rpc).status_code == 401
        headers["Authorization"]="Bearer "+token
        response = client.post("/mcp", headers=headers,json=rpc)
        assert response.status_code == 200 and not response.json()["result"].get("isError")
        assert all(value not in response.text for value in ("private-auth","private-value","free-test-key","video.mp4"))
        text = response.json()["result"]["content"][0]["text"]
        if name == "read_timeline_chunk":
            assert len(text) <= svc.settings.inline_char_limit
        return json.loads(text)

    with TestClient(app,base_url="https://video.example.com") as client:
        hit = call("inspect_video",source=url)
        assert hit["cache_hit"] and hit["cache_key"] == key and "task_id" not in hit
        assert call("inspect_video",source=str(media))["error"]["error_code"] == "ACCESS_DENIED"
        assert call("get_video_analysis_progress",task_id=ticket["task_id"])["error"]["diagnostic_id"] == "c"*32
        for selected in (old,key):
            pages = [call("read_timeline_chunk",cache_key=selected)]
            while cursor := pages[-1]["next_cursor"]:
                pages.append(call("read_timeline_chunk",cache_key=selected,cursor=cursor))
            assert len(pages)>1
            assert assemble(pages) == svc._safe_view(svc.cache.read_chunk(selected,None,None))
            print("T34 OAuth, missing/invalid rejected each page",selected,len(pages))
    assert model.call_count == redirect.call_count == 1
