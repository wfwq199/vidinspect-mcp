"""Read-only, credential-free readiness checks for one Chat HTTPS origin."""
from http.client import HTTPSConnection, HTTPException, RemoteDisconnected
import json
from queue import Empty, Queue
import socket
import ssl
from threading import Thread
import time
from urllib.parse import urlsplit
from urllib.request import parse_http_list

from .native_delivery import https_origin

CHECKS = (
    ("resource", "GET", "/.well-known/oauth-protected-resource", 200),
    ("authorization", "GET", "/.well-known/oauth-authorization-server", 200),
    ("media", "HEAD", "/v/" + "0" * 43 + "/video.mp4", 404),
)


def _request(origin, method, path, remaining):
    url = urlsplit(origin)
    connection = HTTPSConnection(url.hostname, url.port, timeout=min(remaining, 8))
    try:
        connection.request(method, path)
        response = connection.getresponse()
        # HTTPResponse.getheader joins repeated challenge fields in wire order.
        headers = {key: response.getheader(key, "") for key in ("www-authenticate", "x-vidinspect-media")}
        return response.status, headers, response.read(65537)
    finally:
        connection.close()


def _supports(payload, field, *required):
    values = payload.get(field)
    return (isinstance(values, list) and all(isinstance(v, str) for v in values)
            and all(v in values for v in required))


def _bearer_metadata(challenge, expected):
    # Commas separate both challenges and parameters. A quoted realm may contain commas.
    bearer = False
    for item in parse_http_list(challenge):
        name, _, value = item.partition("=")
        parts = name.split()
        if not value or len(parts) not in (1, 2):
            bearer = False
            continue
        if len(parts) == 2:
            bearer = parts[0].lower() == "bearer"
        if bearer and parts[-1].lower() == "resource_metadata" and value.strip() == f'"{expected}"':
            return True
    return False


def _validate(origin, mcp_path, name, headers, payload):
    if name == "mcp":
        return _bearer_metadata(headers.get("www-authenticate", ""),
                                origin + "/.well-known/oauth-protected-resource")
    if name == "media":
        return headers.get("x-vidinspect-media") == "1"
    if not isinstance(payload, dict) or not _supports(payload, "scopes_supported", "mcp:tools"):
        return False
    if name == "resource":
        return payload.get("resource") == origin + mcp_path and payload.get("authorization_servers") == [origin]
    return (payload.get("issuer") == origin and _supports(payload, "code_challenge_methods_supported", "S256")
            and _supports(payload, "grant_types_supported", "authorization_code", "refresh_token")
            and all(payload.get(key + "_endpoint") == origin + "/oauth/" + path for key, path in
                    (("authorization", "authorize"), ("token", "token"), ("registration", "register"))))


def check_chat(origin, *, mcp_path="/mcp", window=120, request=_request, clock=time.monotonic,
               sleep=time.sleep, progress=None):
    """Only retry the failed read-only stage, within one shared attempt and time budget."""
    origin = https_origin(origin)
    mcp_path = "/" + mcp_path.strip().lstrip("/")
    if any(c in mcp_path for c in "?#") or any(c.isspace() for c in mcp_path):
        raise ValueError("Specify the same plain MCP path as the server.")
    deadline = clock() + window
    events = [] if progress is None else progress
    attempt = 1
    for name, method, path, expected in (("mcp", "GET", mcp_path, 401), *CHECKS):
        while True:
            retry = False
            began = clock()
            remaining = deadline - began
            if remaining <= 0:
                return {"ready": False, "reason": "deadline", "checks": events}
            row = dict(attempt=attempt, stage=name, http_status=None, rpc_code=None)
            events.append(row)
            try:
                status, headers, body = request(origin, method, path, remaining)
                row["http_status"] = status
                if 500 <= status < 600:
                    row["failure"] = "gateway"
                    retry = True
                else:
                    data = json.loads(body) if status == 200 and method != "HEAD" else None
                    error = data.get("error") if isinstance(data, dict) else None
                    if isinstance(error, dict) and type(error.get("code")) is int:
                        row["rpc_code"] = error["code"]
                        row["failure"] = "rpc"
                    elif status != expected:
                        row["failure"] = "unexpected_status"
                    elif _validate(origin, mcp_path, name, headers, data):
                        break
                    else:
                        row["failure"] = "definition"
            except ssl.SSLCertVerificationError:
                row["failure"] = "certificate"
            except socket.gaierror:
                row["failure"], retry = "dns", True
            except TimeoutError:
                row["failure"], retry = "timeout", True
            except (ConnectionRefusedError, PermissionError):
                row["failure"] = "refused"
            except RemoteDisconnected:
                row["failure"], retry = "connection", True
            except ssl.SSLError:
                row["failure"] = "tls"
            except (HTTPException, ValueError, TypeError):
                row["failure"] = "protocol"
            except OSError:
                row["failure"], retry = "connection", True
            finally:
                row["elapsed_sec"] = round(clock() - began, 3)
            if not retry or attempt == 30 or deadline - clock() <= 4:
                return {"ready": False, "checks": events}
            sleep(4)
            attempt += 1
    return {"ready": clock() < deadline, "checks": events}


def bounded_check(origin, window=120, *, mcp_path="/mcp", request=_request):
    # DNS can outlive a socket timeout. Keep a snapshot of completed stages and the pending request.
    progress = []
    results = Queue()

    def run():
        try:
            results.put(check_chat(origin, window=window, mcp_path=mcp_path, request=request, progress=progress))
        except Exception as exc:
            results.put(exc)

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        result = results.get(timeout=window)
    except Empty:
        rows = [row.copy() for row in progress]
        if rows and "elapsed_sec" not in rows[-1]:
            rows[-1]["failure"] = "deadline"
        return {"ready": False, "reason": "deadline", "checks": rows}
    if isinstance(result, Exception):
        raise result
    return result
