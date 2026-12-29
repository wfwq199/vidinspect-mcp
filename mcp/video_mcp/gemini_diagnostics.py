"""Sanitized diagnostics at the Gemini SDK boundary."""

from base64 import b64decode
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from email.utils import format_datetime, parsedate_to_datetime
from importlib import import_module
import json
import logging
import re
import sqlite3
import sys
from time import monotonic
from uuid import uuid4

from .gemini_profiles import ProfileError

_log = logging.getLogger(__name__)
EVENT_PREFIX = "GEMINI_DIAGNOSTIC "
GOOGLE_STATUSES = frozenset("""
CANCELLED UNKNOWN INVALID_ARGUMENT DEADLINE_EXCEEDED NOT_FOUND ALREADY_EXISTS PERMISSION_DENIED
RESOURCE_EXHAUSTED FAILED_PRECONDITION ABORTED OUT_OF_RANGE UNIMPLEMENTED INTERNAL UNAVAILABLE
DATA_LOSS UNAUTHENTICATED OK
""".split())
SECRET_LIKE = re.compile(r"AIza[A-Za-z0-9_-]{20,}|AQ\.[A-Za-z0-9_-]{20,}", re.IGNORECASE)


def _inline_auth(match):
    """Outside headers, a scheme can also be an ordinary word in a transcript."""
    prefix, token = match.groups()
    if prefix.lower().startswith("basic"):
        try:
            if b":" not in b64decode(token.rstrip("."), validate=True):
                return match[0]
        except ValueError:
            return match[0]
    elif token.rstrip(".").isalpha():
        return match[0]
    return prefix + "[redacted]"


def redact_error(message, credential="", *, video_text=False):
    """Share credential rules while keeping stricter defaults for errors and logs."""
    message = str(message)
    from urllib.parse import quote, quote_plus
    for secret in (credential,) if isinstance(credential, str) else credential:
        if secret and (secret in message or "%" in message or "+" in message):
            for form in {secret, quote(secret, safe=""), quote_plus(secret)}:
                message = message.replace(form, "[redacted]")
    message = SECRET_LIKE.sub("<credential>", message)
    message = re.sub(r"gvm_(?:at|rt)_[A-Za-z0-9_-]+", "<credential>", message)
    boundary = r"(?:\b|(?<=\\[nrt]))"  # Also recognize headers after escaped JSON whitespace.
    cookie = r"(?:set-)?cookie"
    if video_text:
        cookie += r"""(?=["']|\s*=|\s*:\s*[^=;,\s"\\]+\s*=)"""
    message = re.sub(rf'(?i)({boundary}(?:(?:proxy-)?authorization|{cookie})\s*:\s*)'
                     r'(?:\\+"|"(?:\\.|[^"\\\r\n])*"(?=[;\s]|$)|[^"\\\r\n])+',
                     r"\1[redacted]", message)
    message = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[redacted]@", message)
    if video_text:
        message = re.sub(rf"(?i)({boundary}(?:Bearer|Basic)[ \t]+)([a-z0-9._~+/-]+=*)", _inline_auth, message)
    else:
        message = re.sub(r"(?i)(\b(?:Bearer|Basic)\s+)[^\s,;'\"}\\]+", r"\1[redacted]", message)
    message = re.sub(r"(?i)([?&#](?:key|code|ticket|auth_key|auth|passcode|[\w-]*(?:signature|credential|token)|"
                     r"policy|key-pair-id|w_rid|wssecret|sign|sig)=)[^&\s#\"'<>\\]*", r"\1[redacted]", message)

    def assignment(match):
        if video_text and re.fullmatch(r"(?i)token[ \t]*:[ \t]*\d+", match[0]):
            return match[0]
        return match.expand(r"\1\2[redacted]\2")

    return re.sub(
        rf"(?ix)({boundary}(?:x-goog-api-key|api[-_ ]?key|authorization|{cookie}|"
        r"""(?:access_|refresh_|id_)?token|password|passphrase|passcode|client_secret|code_verifier|credential|signature|sig)\b
                   ["']?\s*[:=]\s*)(?:(["'])(?:\\.|(?!\2)[^\\\r\n])*\2|[^&\s,;}"'\\]+)""",
        assignment, message,
    )


def diagnostic_id():
    return uuid4().hex


def safe_identifier(value, credential):
    if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]{1,128}", value)
            and not SECRET_LIKE.search(value) and not (credential and credential in value)
            and "://" not in value):
        return value
    return None


def retry_after_header(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    if re.fullmatch(r"[0-9]{1,10}", value):
        return value
    try:
        date = parsedate_to_datetime(value)
        return format_datetime(date.astimezone(timezone.utc), usegmt=True) if date.tzinfo else format_datetime(date)
    except (TypeError, ValueError, OverflowError):
        return None


def is_transport_error(exc):
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    # Both SDK transports are supported. httpx is optional with current google-genai.
    for package in ("httpx2", "httpx"):
        try:
            transport_error = import_module(package).TransportError
        except ImportError:
            continue
        if isinstance(exc, transport_error):
            return True
    return False


def upstream_fields(exc, credential):
    from google.genai.errors import APIError

    # google-genai normally uses httpx2 now, with httpx available as an optional backend.
    if type(exc).__name__ == "HTTPStatusError" and type(exc).__module__.split(".")[0] in {"httpx", "httpx2"}:
        response = exc.response
    else:
        response = exc.response if isinstance(exc, APIError) else None
    code = getattr(response, "status_code", None)
    if code is None and isinstance(exc, APIError):
        code = exc.code
    status = exc.status if isinstance(exc, APIError) and isinstance(exc.status, str) else None
    headers = getattr(response, "headers", None) or {}
    request_id = safe_identifier(headers.get("x-goog-request-id") or headers.get("x-request-id"), credential)
    delay = retry_after_header(headers.get("retry-after"))
    details = exc.details if isinstance(exc, APIError) else None
    error = details.get("error") if isinstance(details, dict) else None
    items = error.get("details") if isinstance(error, dict) else None
    fps_max = None
    if code == 400 and isinstance(error, dict) and isinstance(error.get("message"), str):
        limit = re.search(r"video_metadata\.fps: \[FIELD_INVALID\] fps must be less than or equal to (\d+(?:\.\d+)?)\b",
                          error["message"])
        if limit:
            fps_max = float(limit[1])
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            rpc_type = item.get("@type")
            if request_id is None and rpc_type == "type.googleapis.com/google.rpc.RequestInfo":
                request_id = safe_identifier(item.get("requestId"), credential)
            if delay is None and rpc_type == "type.googleapis.com/google.rpc.RetryInfo":
                retry_delay = item.get("retryDelay")
                if isinstance(retry_delay, str) and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,9})?s", retry_delay):
                    delay = retry_delay
    return {
        "http_status": code if type(code) is int and 100 <= code <= 599 else None,
        "google_status": status if status in GOOGLE_STATUSES else None,
        "request_id": request_id if request_id and "/" not in request_id else None,
        "retry_after": delay,
        "provider_max_fps": fps_max,
    }


@dataclass(frozen=True)
class Diagnostic:
    diagnostic_id: str
    stage: str
    model: str | None
    profile: str | None
    attempt: int
    exception_class: str
    http_status: int | None
    google_status: str | None
    request_id: str | None
    retry_after: str | None
    elapsed: float
    occurred_at: str
    provider_max_fps: float | None = None
    provider_message: str = ""

    def emit(self, *, private=False):
        # The supervisor consumes this single line. Never serialize the exception itself.
        try:
            if private:
                fields = {k: getattr(self, k) for k in ("diagnostic_id", "stage", "exception_class",
                          "http_status", "google_status", "profile", "attempt", "elapsed", "provider_max_fps")}
            else:
                fields = asdict(self)
            print(EVENT_PREFIX + json.dumps(fields, separators=(",", ":")), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


class GeminiRequestError(ProfileError):
    def __init__(self, diagnostic, reason=""):
        self.diagnostic = diagnostic
        reason = reason or diagnostic.provider_message
        self.code = diagnostic.http_status
        self.status = diagnostic.google_status
        status = diagnostic.http_status if diagnostic.http_status is not None else "null"
        fps = (f" Provider reports FPS must be at most {diagnostic.provider_max_fps:g}."
               if diagnostic.provider_max_fps is not None else "")
        super().__init__(f"Gemini request failed: stage={diagnostic.stage}, "
                         f"exception_class={diagnostic.exception_class}, http_status={status}, "
                         f"diagnostic_id={diagnostic.diagnostic_id}.{fps}" + (f" {reason}" if reason else ""))


class GeminiDiagnostics:
    def __init__(self, model, profile, usage=None):
        self.model = safe_identifier(model, profile.key)
        self.profile = profile.name if profile.name in {"free", "paid"} else None
        self.credential = profile.key
        self.usage = usage

    def failure(self, stage, exc, began, *, event_id=None):
        from .security import redact_host_paths
        reason = redact_error(getattr(exc, "message", None) or str(exc), self.credential)
        record = Diagnostic(
            provider_message=redact_host_paths(reason),
            diagnostic_id=event_id or diagnostic_id(), stage=stage, model=self.model,
            profile=self.profile, attempt=1,
            exception_class=safe_identifier(type(exc).__name__, self.credential) or "Exception",
            **upstream_fields(exc, self.credential),
            elapsed=round(monotonic() - began, 3),
            occurred_at=datetime.now().astimezone().isoformat(timespec="milliseconds"),
        )
        record.emit(private=self.usage is not None and self.usage.private)
        _log.debug(
            "Gemini diagnostic %s stage=%s profile=%s model=%s HTTP=%s",
            record.diagnostic_id, record.stage, record.profile, record.model, record.http_status,
        )
        return record

    def local_failure(self, stage, exc, began):
        record = self.failure(stage, exc, began)
        if self.usage is not None:
            try:
                self.usage.record_diagnostic(record)
            except (sqlite3.Error, OSError, ProfileError):
                # stderr still holds the event even when the local ledger cannot be written.
                pass
        return record

    @contextmanager
    def stage(self, name, *, cleanup=False):
        began = monotonic()
        from .tool_diagnostics import stage
        try:
            with stage(name):
                yield
        except GeminiRequestError:
            if not cleanup:
                raise
        except Exception as exc:
            record = self.local_failure(name, exc, began)
            if not cleanup:
                raise GeminiRequestError(record) from exc
