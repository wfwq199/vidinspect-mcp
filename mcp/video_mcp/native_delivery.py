"""Single-process, short-lived capabilities for verified anonymous BV media."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import re
import secrets
import sys
from threading import Lock
import time
from urllib.parse import urlsplit

from .cache import stream_stamp
from .tool_diagnostics import stage
from .url_fetcher import PublishedVideo, public_video

LIFETIME = 300


def https_origin(value):
    value = value.strip().removesuffix("/")
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname and parts.port != 0
                and re.fullmatch(r"https://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?", value)):
            return value.lower()
    except ValueError:
        pass
    raise ValueError("An explicit HTTPS origin without credentials, path, query or fragment is required.")


def event(stage_name, **fields):
    """Only caller-selected nonsecret counters and timings go to stderr."""
    try:
        print("VIDEO_DELIVERY " + json.dumps(dict(time=time.time(), stage=stage_name, **fields),
                                             separators=(",", ":")), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed supervisor pipe must not turn a completed operation into a failure.


@dataclass(frozen=True)
class Ticket:
    media: PublishedVideo
    deadline: float
    reference: str


class NativeDelivery:
    def __init__(self, service, mode):
        self.mode = mode
        self.service = service
        self.origin = service.settings.public_base_url
        self._tickets: dict[str, Ticket] = {}
        self._lock = Lock()

    def _evict(self, now):
        # Issuance is serialized, so expiry follows insertion order.
        while self._tickets:
            key = next(iter(self._tickets))
            if self._tickets[key].deadline > now:
                break
            del self._tickets[key]

    def _issue(self, media, reference):
        key = secrets.token_urlsafe(32)
        with self._lock:
            now = time.monotonic()
            self._evict(now)
            self._tickets[key] = Ticket(media, now + LIFETIME, reference)
        return f"{self.origin}/v/{key}/video.mp4"

    def prepare(self, source, start, end):
        ref = secrets.token_hex(8)
        began = time.monotonic()
        event("media_request", reference=ref, engine="chatgpt")
        media = public_video(self.service.settings, source, self.service.runner)
        event("media_ready", reference=ref, cache_hit=media.cache_hit,
              elapsed_sec=round(time.monotonic() - began, 3))
        with stage("media_delivery"), media.submission():
            url = self._issue(media, ref)
            event("issued", reference=ref)
        action = "本轮继续按原片时间观看，勿展示临时地址。"
        action += ("连续听取原声，按完整游标续页，只补实际缺口。" if media.has_audio else "来源已确认无声。")
        return {"status": "media_ready", "engine": "chatgpt", "media_url": url,
                "source_range_sec": [start, end], "next_action": action}

    @contextmanager
    def open(self, key):
        with self._lock:
            self._evict(time.monotonic())
            ticket = self._tickets.get(key)
        if ticket is None:
            yield None
            return
        try:
            stream = ticket.media.path.open("rb")
        except OSError:
            yield None
            return
        with stream:
            if stream_stamp(stream) != ticket.media.stamp:
                yield None
                return
            yield ticket, stream
