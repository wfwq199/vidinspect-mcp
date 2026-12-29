from unittest.mock import Mock

from starlette.testclient import TestClient

from test_p0_p1 import fixture
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app


def test_t29_static_settings_no_anonymous_read(tmp_path, monkeypatch):
    service, _, _ = fixture(tmp_path, None, monkeypatch)
    service.update_runtime_preferences(profile_analysis={"free":{"gemini_video_model":"gemini-private"}})
    read = Mock(wraps=service.get_runtime_preferences)
    monkeypatch.setattr(service,"get_runtime_preferences",read)
    app = build_streamable_http_asgi_app(build_mcp_server(service), service, auth_token="fixture",
                                        allowed_hosts=["testserver"])
    with TestClient(app) as client:
        page = client.get("/settings")
        assert page.status_code == 200 and 'type="password"' in page.text
        assert all(k not in page.text for k in ("gemini-private","free","paid","defaultEngine"))
        assert client.get("/settings",headers={"Authorization":"Bearer wrong"}).status_code == 401
        assert client.get("/settings",headers={"Accept":"application/json"}).status_code == 401
        assert not read.called
        auth={"Authorization":"Bearer fixture"}
        assert "gemini-private" in client.get("/settings",headers=auth).text
        assert client.post("/settings",json={"media_resolution":"high"}).status_code == 401
        assert client.post("/settings",headers=auth,json={"media_resolution":"high"}).status_code == 200
        assert client.get("/settings",headers={**auth,"Accept":"application/json"}).json()["media_resolution"] == "high"
        (tmp_path / "runtime_prefs.json").write_text('{"video_fps":"invalid-private"}')
        for response in (client.get("/settings",headers=auth),client.post("/settings",headers=auth,json={})):
            assert response.status_code in (400,500) and "video_fps" in response.text
            assert "invalid-private" not in response.text and tmp_path.name not in response.text
        print("T29 login only, anonymous config reads 0, bearer read and write OK")
