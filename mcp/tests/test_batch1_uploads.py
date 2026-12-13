import asyncio
import hashlib
import json
import random
from unittest.mock import Mock

import pytest
from video_mcp.http_app import VideoHttpASGIApp
from video_mcp.uploads import UploadManager


VIDEO = bytes(range(256)) * 16
BODY = (b'--sample\r\nContent-Disposition: form-data; name="video"; filename="clip.mp4"\r\n\r\n'
        + VIDEO + b'\r\n--sample--\r\n')


def raw_fixture(uploads, ticket, name, data):
    async def receive():
        return {"type": "http.request", "body": data}

    claims = uploads.verify_ticket(ticket["upload_id"], ticket["upload_ticket"])
    return asyncio.run(uploads.save_uploaded_asgi_raw(claims, name, receive))


def upload(root, chunks, *, disconnect=False, length=len(BODY), raw=False):
    uploads = UploadManager(root)
    uploads.verify_ticket = Mock(wraps=uploads.verify_ticket)
    ticket = uploads.create_upload()
    uid = ticket["upload_id"]
    headers = [(b"host", b"localhost"), (b"x-upload-token", ticket["upload_ticket"].encode()),
               (b"content-type", b"application/octet-stream" if raw else b"multipart/form-data; boundary=sample")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    scope = dict(type="http", method="POST", path="/upload/"+uid, headers=headers)
    app = VideoHttpASGIApp(None,upload_manager=uploads)
    events = [dict(type="http.request",body=chunk,more_body=True) for chunk in chunks]
    if disconnect:
        events.append(dict(type="http.disconnect"))
    else:
        events[-1]["more_body"] = False
    messages = []

    async def receive():
        assert uploads.load_record(uid) is None and not (uploads._entry_dir(uid)/"clip.mp4").exists()
        return events.pop(0)

    async def send(msg):
        messages.append(msg)

    asyncio.run(app(scope,receive,send))
    uploads.verify_ticket.assert_called_once_with(uid, ticket["upload_ticket"])
    assert not events and not list(uploads._entry_dir(uid).glob(".upload-*"))
    return uploads,uid,messages[0]["status"],json.loads(messages[1]["body"])


@pytest.mark.parametrize("mode",["single","crlf","lf","one-byte","random","empty-eof"])
def test_t07_t08_exact_bytes(tmp_path,mode):
    rng = random.Random(123)
    cuts = [0,*sorted(rng.sample(range(1,len(BODY)),180)),len(BODY)]
    chunks = {"single":[BODY],"crlf":[BODY[:-2],BODY[-2:]],"lf":[BODY[:-1],BODY[-1:]],
              "one-byte":[BODY[i:i+1] for i in range(len(BODY))],
              "random":[BODY[i:j] for i,j in zip(cuts,cuts[1:])],"empty-eof":[BODY,b""]}[mode]
    uploads,uid,status,data = upload(tmp_path,chunks)
    assert status == 200 and data["size_bytes"] == len(VIDEO)
    assert data["sha256"] == hashlib.sha256(VIDEO).hexdigest()
    assert uploads.resolve_upload_source("upload:"+uid).read_bytes() == VIDEO


@pytest.mark.parametrize("truncate,disconnect,length",[(2,True,None),(23,True,len(BODY)),
                                                       (1,False,len(BODY)),(6,False,None)])
def test_t09_disconnect_or_mismatch_cleans_up(tmp_path,truncate,disconnect,length):
    uploads,uid,status,data = upload(tmp_path,[BODY[:-truncate]],disconnect=disconnect,length=length)
    assert status == 400 and data["error"] == "bad_request"
    assert ("disconnected" if disconnect else "Incomplete") in data["message"]
    assert not uploads.load_record(uid) and not (uploads._entry_dir(uid)/"clip.mp4").exists()


def test_t07_raw_stream_once(tmp_path):
    uploads, uid, status, data = upload(tmp_path, [VIDEO[:13], VIDEO[13:]], length=len(VIDEO), raw=True)
    assert status == 200 and data["sha256"] == hashlib.sha256(VIDEO).hexdigest()
    assert uploads.resolve_upload_source("upload:" + uid).read_bytes() == VIDEO


def test_upload_storage_error_is_private_and_ticket_stays_pending(tmp_path, monkeypatch, capsys):
    from video_mcp import media_storage, uploads

    def fail(path):
        if path.name == "meta.json":
            raise media_storage.MediaCacheAccessDenied("set_permissions", PermissionError("private-path"))

    monkeypatch.setattr(uploads, "secure_staged_file", fail)
    manager, uid, status, result = upload(tmp_path, [BODY])
    assert status == 500 and result["error"] == "upload_storage_failed"
    assert manager.get_status(uid)["status"] == "pending"
    assert not (manager._entry_dir(uid) / "clip.mp4").exists()
    log = capsys.readouterr().err
    assert result["diagnostic_id"] in log and "private-path" not in log + str(result)
