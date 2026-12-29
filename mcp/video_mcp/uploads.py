"""Stateless-ticket, single-use, sandboxed private video upload manager for ChatGPT Web.

Design highlights:
- `create_upload()` is 100% stateless and performs ZERO disk writes (safe for read-only MCP tool declarations).
- Tickets are HMAC-SHA256 signed and delivered in the URL fragment (`#ticket=...`) rather than query strings,
  so default HTTP/reverse-proxy access logs never record upload credentials.
- Upload tickets default to a short 15-minute TTL and are single-use (consumed atomically on video upload).
- When OAuth mode is active, `POST /upload/<id>` also requires the owner's passcode via header/form.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .cache import file_lock
from .media_storage import publish_file, remove_partial, secure_staged_file, staging_directory

UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
UPLOAD_REF_PREFIX = "upload:"
ALLOWED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".flv",
    ".ts",
    ".mpg",
    ".mpeg",
}
ALLOWED_SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".json"}
DEFAULT_TICKET_MINUTES = 15
DEFAULT_FILE_RETENTION_HOURS = 24


class UploadAlreadyConsumedError(PermissionError):
    """Raised when attempting to reuse a single-use upload ticket."""


@dataclass
class UploadTicketClaims:
    upload_id: str
    issued_at: float
    expires_at: float


@dataclass
class UploadRecord:
    upload_id: str
    status: str  # "ready" | "expired"
    created_at: float
    expires_at: float
    consumed: bool = True
    filename: str = ""
    stored_relpath: str = ""
    size_bytes: int = 0
    sha256: str = ""
    subtitle_relpath: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) >= self.expires_at

    def to_public_dict(self) -> dict[str, Any]:
        expired = self.is_expired()
        status = "expired" if expired else self.status
        return {
            "upload_id": self.upload_id,
            "status": status,
            "ready": status == "ready",
            "source_ref": f"{UPLOAD_REF_PREFIX}{self.upload_id}",
            "created_at": int(self.created_at),
            "expires_at": int(self.expires_at),
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "has_subtitle": bool(self.subtitle_relpath),
        }


def is_upload_ref(source: str) -> bool:
    return (source or "").strip().lower().startswith(UPLOAD_REF_PREFIX)


def extract_upload_id(source: str) -> str:
    raw = (source or "").strip()
    if raw.lower().startswith(UPLOAD_REF_PREFIX):
        raw = raw[len(UPLOAD_REF_PREFIX) :].strip()
    if not UPLOAD_ID_RE.match(raw):
        raise ValueError(f"Invalid upload_id format: {source!r}")
    return raw


def sanitize_upload_filename(filename: str, *, allow_subtitle: bool = False) -> str:
    """Keep only safe basename characters and enforce allowed media/subtitle extension."""
    base = Path((filename or "").replace("\\", "/")).name.strip()
    if not base or base in {".", ".."}:
        base = "video.mp4"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-") or "video"
    ext = Path(base).suffix.lower()
    allowed = ALLOWED_VIDEO_EXTENSIONS | (ALLOWED_SUBTITLE_EXTENSIONS if allow_subtitle else set())
    if ext not in allowed:
        raise ValueError(
            f"Unsupported file extension {ext!r}. Allowed video extensions: "
            f"{', '.join(sorted(ALLOWED_VIDEO_EXTENSIONS))}"
        )
    return f"{stem[:80]}{ext}"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


class UploadManager:
    """Manages stateless upload tickets and isolated single-use uploads inside cache_dir/uploads."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        signing_seed: str = "",
        retention_hours: int = DEFAULT_FILE_RETENTION_HOURS,
    ) -> None:
        self.uploads_root = cache_dir / "uploads"
        self.retention_hours = max(1, min(int(retention_hours), 168))
        seed = (signing_seed or "").strip()
        if seed:
            self._signing_key = hashlib.sha256(f"gpt-video-mcp-upload-v2:{seed}".encode("utf-8")).digest()
        else:
            self._signing_key = secrets.token_bytes(32)

    def _entry_dir(self, upload_id: str) -> Path:
        uid = extract_upload_id(upload_id)
        return self.uploads_root / uid

    def _meta_path(self, upload_id: str) -> Path:
        return self._entry_dir(upload_id) / "meta.json"

    def load_record(self, upload_id: str) -> UploadRecord | None:
        uid = extract_upload_id(upload_id)
        meta_path = self._meta_path(uid)
        if not meta_path.is_file():
            return None
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        return UploadRecord(**payload)

    def _sign_ticket(self, claims: UploadTicketClaims) -> str:
        body = json.dumps(
            {
                "u": claims.upload_id,
                "i": int(claims.issued_at),
                "e": int(claims.expires_at),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        encoded = _b64url_encode(body)
        sig = hmac.new(self._signing_key, encoded.encode("ascii"), hashlib.sha256).digest()
        return f"{encoded}.{_b64url_encode(sig)}"

    def verify_ticket(self, upload_id: str, ticket: str, *, now: float | None = None) -> UploadTicketClaims:
        uid = extract_upload_id(upload_id)
        raw = (ticket or "").strip()
        if "." not in raw:
            raise PermissionError("Missing or malformed upload ticket.")
        encoded, sig_b64 = raw.split(".", 1)
        expected_sig = hmac.new(self._signing_key, encoded.encode("ascii"), hashlib.sha256).digest()
        try:
            supplied_sig = _b64url_decode(sig_b64)
            claims_raw = json.loads(_b64url_decode(encoded).decode("utf-8"))
        except Exception as exc:
            raise PermissionError("Malformed upload ticket encoding.") from exc
        if not hmac.compare_digest(supplied_sig, expected_sig):
            raise PermissionError("Invalid upload ticket signature.")
        if claims_raw.get("u") != uid:
            raise PermissionError("Upload ticket does not match upload_id.")

        exp = float(claims_raw.get("e", 0))
        cur = time.time() if now is None else now
        if cur >= exp:
            raise PermissionError("Upload ticket has expired; request a new upload link.")

        self._require_unused(uid)

        return UploadTicketClaims(
            upload_id=uid,
            issued_at=float(claims_raw.get("i", cur)),
            expires_at=exp,
        )

    def _require_unused(self, uid):
        existing = self.load_record(uid)
        if existing is not None and existing.consumed:
            raise UploadAlreadyConsumedError(
                f"Upload session {uid} has already been used; single-use tickets cannot be reused."
            )

    def create_upload(
        self,
        *,
        valid_minutes: int = DEFAULT_TICKET_MINUTES,
        public_base_url: str = "",
        requires_passcode: bool = False,
    ) -> dict[str, Any]:
        """Statelessly mint a short-lived, single-use upload ticket (zero disk writes)."""
        minutes = max(1, min(int(valid_minutes), 60))
        now = time.time()
        expires_at = now + minutes * 60.0
        upload_id = secrets.token_hex(16)

        claims = UploadTicketClaims(
            upload_id=upload_id,
            issued_at=now,
            expires_at=expires_at,
        )
        ticket = self._sign_ticket(claims)

        base = public_base_url.strip().rstrip("/")
        clean_page_url = f"{base}/upload/{upload_id}" if base else f"/upload/{upload_id}"
        # Ticket is placed in the URL fragment (#ticket=...), which browsers NEVER send in HTTP requests
        # and therefore NEVER appears in Nginx/Caddy/Uvicorn access logs.
        upload_url = f"{clean_page_url}#ticket={ticket}"

        return {
            "upload_id": upload_id,
            "status": "pending",
            "source_ref": f"{UPLOAD_REF_PREFIX}{upload_id}",
            "upload_url": upload_url,
            "upload_page_url": clean_page_url,
            "upload_ticket": ticket,
            "single_use": True,
            "requires_passcode": requires_passcode,
            "valid_minutes": minutes,
            "expires_at": int(expires_at),
            "instructions": (
                "Open upload_url in your browser (the #ticket fragment stays client-side and is never logged in server access logs), "
                "select your local video file (plus optional .srt/.vtt subtitle), submit once, and reply in chat so the model can "
                f"call inspect_video(source='{UPLOAD_REF_PREFIX}{upload_id}')."
            ),
        }

    def _validate_subtitle_meta(self, safe_video_name: str, subtitle_filename: str) -> tuple[str, str]:
        safe_sub = sanitize_upload_filename(subtitle_filename, allow_subtitle=True)
        sub_ext = Path(safe_sub).suffix.lower()
        if sub_ext not in ALLOWED_SUBTITLE_EXTENSIONS:
            raise ValueError(f"Unsupported subtitle extension {sub_ext!r}.")
        matched_sub = f"{Path(safe_video_name).stem}{sub_ext}"
        return safe_sub, matched_sub

    def _commit_streamed(self, upload_id, name, video, size, sha256, subtitle_name="", subtitle=None):
        entry_dir = self._entry_dir(upload_id)
        with file_lock(entry_dir / ".os-lock", timeout_sec=0):
            self._require_unused(upload_id)
            now = time.time()
            record = UploadRecord(
                upload_id=upload_id, status="ready", created_at=now,
                expires_at=now + self.retention_hours * 3600.0, consumed=True,
                filename=name, stored_relpath=name, size_bytes=size, sha256=sha256,
                subtitle_relpath=subtitle_name,
            )
            metadata = video.parent / "meta.json"
            metadata.write_text(json.dumps(asdict(record), ensure_ascii=False, indent=2), encoding="utf-8")
            files = [(video, entry_dir / name)]
            if subtitle_name:
                files.append((subtitle, entry_dir / subtitle_name))
            # Validate all files before publishing any. Metadata consumes the ticket last.
            files.append((metadata, self._meta_path(upload_id)))
            for source, _ in files:
                secure_staged_file(source)
            saved = []
            try:
                for source, target in files:
                    saved.append(publish_file(source, target))
            except OSError:
                for path in saved:
                    remove_partial(path)
                raise
            return record

    async def save_uploaded_asgi_raw(
        self,
        claims: UploadTicketClaims,
        filename: str,
        receive: Any,
        *,
        expected_content_length: int | None = None,
    ) -> UploadRecord:
        """Stream raw binary upload chunks directly from ASGI receive() to disk with O(1) memory."""
        upload_id = claims.upload_id
        safe_name = sanitize_upload_filename(filename, allow_subtitle=False)
        if expected_content_length is not None and expected_content_length <= 0:
            raise ValueError("Uploaded file is empty (0 bytes).")

        entry_dir = self._entry_dir(upload_id)
        entry_dir.mkdir(parents=True, exist_ok=True)
        with staging_directory(entry_dir, prefix=".upload-") as scratch:
            tmp_video = Path(scratch) / "video"
            hasher = hashlib.sha256()
            total = 0
            with tmp_video.open("wb") as fh:
                while True:
                    event = await receive()
                    ev_type = event.get("type")
                    if ev_type == "http.disconnect":
                        raise ValueError("Client disconnected before upload completed.")
                    if ev_type != "http.request":
                        raise ValueError(f"Unexpected ASGI event during upload: {ev_type!r}.")
                    chunk = event.get("body", b"")
                    total += len(chunk)
                    fh.write(chunk)
                    hasher.update(chunk)
                    if not event.get("more_body", False):
                        break
            if not total:
                raise ValueError("Uploaded file is empty (0 bytes).")
            if expected_content_length is not None and total != expected_content_length:
                raise ValueError(f"Incomplete upload: expected {expected_content_length} bytes, received {total} bytes.")
            return self._commit_streamed(upload_id, safe_name, tmp_video, total, hasher.hexdigest())

    async def save_uploaded_asgi_multipart(
        self,
        claims: UploadTicketClaims,
        content_type: str,
        receive: Any,
        *,
        expected_content_length: int | None = None,
    ) -> UploadRecord:
        """Stream multipart/form-data video (+ optional subtitle) directly to temp files with O(1) memory."""
        from email.parser import HeaderParser

        upload_id = claims.upload_id
        boundary_match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, flags=re.IGNORECASE)
        if not boundary_match:
            raise ValueError("Missing multipart boundary in Content-Type header.")
        boundary_str = (boundary_match.group(1) or boundary_match.group(2) or "").strip()
        if not boundary_str:
            raise ValueError("Empty multipart boundary in Content-Type header.")
        delim = b"--" + boundary_str.encode("latin-1")
        next_delim = b"\r\n" + delim

        entry_dir = self._entry_dir(upload_id)
        entry_dir.mkdir(parents=True, exist_ok=True)
        with staging_directory(entry_dir, prefix=".upload-") as scratch:
            tmp_video = Path(scratch) / "video"
            tmp_sub = Path(scratch) / "subtitle"
            video_name = ""
            video_bytes = 0
            video_hasher = hashlib.sha256()
            sub_name = ""
            sub_bytes = 0

            state = "PREAMBLE"
            buf = bytearray()
            total_received = 0
            eof = False
            cur_kind = "ignore"
            cur_fh: Any = None
            header_parser = HeaderParser()

            def _close_cur() -> None:
                nonlocal cur_fh
                if cur_fh is not None:
                    cur_fh.close()
                    cur_fh = None

            def _write_part_data(data: bytes) -> None:
                nonlocal video_bytes, sub_bytes
                if not data or cur_kind == "ignore" or cur_fh is None:
                    return
                if cur_kind == "video":
                    video_bytes += len(data)
                    cur_fh.write(data)
                    video_hasher.update(data)
                elif cur_kind == "subtitle":
                    sub_bytes += len(data)
                    cur_fh.write(data)

            try:
                while True:
                    if not eof:
                        event = await receive()
                        ev_type = event.get("type")
                        if ev_type == "http.disconnect":
                            raise ValueError("Client disconnected before multipart upload completed.")
                        if ev_type != "http.request":
                            raise ValueError(f"Unexpected ASGI event during multipart upload: {ev_type!r}.")
                        chunk = event.get("body", b"")
                        if chunk:
                            total_received += len(chunk)
                            if state != "DONE":
                                buf.extend(chunk)
                        if not event.get("more_body", False):
                            eof = True

                    progressed = True
                    while progressed:
                        progressed = False
                        if state == "PREAMBLE":
                            idx = buf.find(delim)
                            if idx == -1:
                                keep = len(delim) + 4
                                if len(buf) > keep:
                                    del buf[:-keep]
                                break
                            after = idx + len(delim)
                            if len(buf) < after + 2:
                                break
                            tail = bytes(buf[after : after + 2])
                            del buf[: after + 2]
                            if tail == b"--":
                                state = "DONE"
                            elif tail == b"\r\n":
                                state = "HEADERS"
                            else:
                                raise ValueError("Malformed multipart boundary preamble.")
                            progressed = True

                        elif state == "HEADERS":
                            sep = buf.find(b"\r\n\r\n")
                            if sep == -1:
                                if len(buf) > 32 * 1024:
                                    raise ValueError("Multipart part headers too large.")
                                break
                            raw_hdr = bytes(buf[:sep]).decode("latin-1", errors="replace")
                            del buf[: sep + 4]
                            msg = header_parser.parsestr(raw_hdr)
                            fname = msg.get_filename()
                            field_name = str(msg.get_param("name", header="content-disposition") or "").strip().lower()
                            _close_cur()
                            cur_kind = "ignore"
                            if fname:
                                ext = Path(fname).suffix.lower()
                                if field_name in {"subtitle", "sub", "captions"}:
                                    if sub_name:
                                        raise ValueError("Only one subtitle file may be uploaded per session.")
                                    if ext not in ALLOWED_SUBTITLE_EXTENSIONS:
                                        raise ValueError(
                                            f"Unsupported subtitle extension {ext!r}. Allowed: "
                                            f"{', '.join(sorted(ALLOWED_SUBTITLE_EXTENSIONS))}"
                                        )
                                    sanitize_upload_filename(fname, allow_subtitle=True)
                                    sub_name = fname
                                    cur_kind = "subtitle"
                                    cur_fh = tmp_sub.open("wb")
                                elif field_name == "video":
                                    if video_name:
                                        raise ValueError("Only one video file may be uploaded per session.")
                                    sanitize_upload_filename(fname, allow_subtitle=False)
                                    video_name = fname
                                    cur_kind = "video"
                                    cur_fh = tmp_video.open("wb")
                                elif ext in ALLOWED_SUBTITLE_EXTENSIONS and not sub_name:
                                    sanitize_upload_filename(fname, allow_subtitle=True)
                                    sub_name = fname
                                    cur_kind = "subtitle"
                                    cur_fh = tmp_sub.open("wb")
                                elif not video_name:
                                    sanitize_upload_filename(fname, allow_subtitle=False)
                                    video_name = fname
                                    cur_kind = "video"
                                    cur_fh = tmp_video.open("wb")
                                else:
                                    raise ValueError(
                                        f"Unsupported or unexpected uploaded file {fname!r} "
                                        f"(extension {ext!r} is not allowed for subtitle/video)."
                                    )
                            state = "BODY"
                            progressed = True

                        elif state == "BODY":
                            idx = buf.find(next_delim)
                            if idx != -1:
                                _write_part_data(bytes(buf[:idx]))
                                _close_cur()
                                after = idx + len(next_delim)
                                if len(buf) < after + 2:
                                    # Keep boundary prefix in buffer until next chunk provides -- or \r\n
                                    del buf[:idx]
                                    break
                                tail = bytes(buf[after : after + 2])
                                del buf[: after + 2]
                                if tail == b"--":
                                    state = "DONE"
                                elif tail == b"\r\n":
                                    state = "HEADERS"
                                else:
                                    raise ValueError("Malformed multipart boundary delimiter.")
                                progressed = True
                            else:
                                keep = len(next_delim) + 4
                                if len(buf) > keep:
                                    flush_len = len(buf) - keep
                                    _write_part_data(bytes(buf[:flush_len]))
                                    del buf[:flush_len]
                                break

                    # The closing delimiter ends the parts, not necessarily the HTTP body.
                    if eof:
                        break

                _close_cur()
                if state != "DONE":
                    raise ValueError("Incomplete multipart/form-data upload stream.")
                if expected_content_length is not None and total_received != expected_content_length:
                    raise ValueError(
                        f"Incomplete multipart upload: expected {expected_content_length} bytes, received {total_received} bytes."
                    )
                if not video_name or video_bytes == 0:
                    raise ValueError("No non-empty video file field found in multipart/form-data request.")

                safe_name = sanitize_upload_filename(video_name, allow_subtitle=False)
                matched_sub = ""
                if sub_name:
                    _, matched_sub = self._validate_subtitle_meta(safe_name, sub_name)
                    if sub_bytes == 0:
                        raise ValueError("Uploaded subtitle file is empty (0 bytes).")

                return self._commit_streamed(upload_id, safe_name, tmp_video, video_bytes,
                                             video_hasher.hexdigest(), matched_sub, tmp_sub)
            finally:
                _close_cur()

    def get_status(self, upload_id: str) -> dict[str, Any]:
        uid = extract_upload_id(upload_id)
        record = self.load_record(uid)
        if record is None:
            return {
                "upload_id": uid,
                "status": "pending",
                "ready": False,
                "source_ref": f"{UPLOAD_REF_PREFIX}{uid}",
                "filename": "",
                "size_bytes": 0,
                "sha256": "",
            }
        return record.to_public_dict()

    def resolve_upload_source(self, source: str) -> Path:
        """Resolve `upload:<upload_id>` to its isolated file path after expiry & containment checks."""
        uid = extract_upload_id(source)
        record = self.load_record(uid)
        if record is None:
            raise FileNotFoundError(f"Upload session {uid} has no uploaded video yet.")
        if record.is_expired():
            raise PermissionError(f"Upload session {uid} has expired; create a new upload link.")
        if record.status != "ready" or not record.stored_relpath:
            raise FileNotFoundError(
                f"Upload session {uid} has no uploaded video yet (status={record.status!r})."
            )
        entry_dir = self._entry_dir(uid).resolve()
        candidate = (entry_dir / record.stored_relpath).resolve()
        if not candidate.is_relative_to(entry_dir):
            raise PermissionError("Invalid stored upload path.")
        if not candidate.is_file():
            raise FileNotFoundError(f"Uploaded video bytes missing for session {uid}.")
        return candidate

    def confirmed_sha256(self, source: str, path: Path) -> str:
        """The single-use upload commits metadata after the verified video."""
        from .cache import compute_file_sha256, media_stamp

        uid = extract_upload_id(source)
        record = self.load_record(uid)
        if not record or not record.sha256:
            return ""
        video, meta = media_stamp(path), media_stamp(self._meta_path(uid))
        if video and meta and video[2] == record.size_bytes and video[-1] <= meta[-1]:
            return record.sha256
        if compute_file_sha256(path) != record.sha256:
            raise ValueError("Uploaded media changed. Prepare a new upload.")
        return record.sha256

    def cleanup_expired(self, *, now: float | None = None) -> int:
        if not self.uploads_root.is_dir():
            return 0
        removed = 0
        for child in list(self.uploads_root.iterdir()):
            if not child.is_dir() or not UPLOAD_ID_RE.match(child.name):
                continue
            record = self.load_record(child.name)
            if record is not None and record.is_expired(now=now):
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        return removed
