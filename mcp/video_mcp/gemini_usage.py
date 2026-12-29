"""Shared request accounting for explicit Paid Profiles."""

from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
import json
import logging
import math
from pathlib import Path
import sqlite3
from time import monotonic, sleep

from .gemini_diagnostics import GeminiDiagnostics, GeminiRequestError, diagnostic_id, safe_identifier
from .gemini_profiles import ProfileError, quota_exhausted

_log = logging.getLogger(__name__)
USAGE_SCHEMA_VERSION = 1
DATABASE_TIMEOUT_SEC = 15
REJECTED_HTTP_STATUSES = frozenset({400, 401, 403, 404, 413, 415, 422, 429})


def usage_tokens(response):
    usage = getattr(response, "usage_metadata", None)
    result = {}
    for field, wire in (
        ("total_token_count", "totalTokenCount"), ("prompt_token_count", "promptTokenCount"),
        ("candidates_token_count", "candidatesTokenCount"), ("cached_content_token_count", "cachedContentTokenCount"),
        ("thoughts_token_count", "thoughtsTokenCount"),
    ):
        value = getattr(usage, field, None)
        if isinstance(value, int):
            result[wire] = value
    return result


def pricing_catalog(root):
    path = root / "gemini_prices.json"
    if not path.exists():
        path = Path(__file__).with_name(path.name)
    return json.loads(path.read_text(encoding="utf-8-sig"))


def rates(root, model, day):
    try:
        catalog = pricing_catalog(root)
        price = max((item for item in catalog["models"].get(model, []) if item["from"] <= day),
                    key=lambda item: item["from"])
        input_rate = float(price["input"])
        audio_rate = float(price.get("audio", input_rate))
        output_rate = float(price["output"])
        if any(not math.isfinite(value) or value <= 0 for value in (input_rate, audio_rate, output_rate)):
            raise ValueError("Invalid token rate")
        return input_rate, audio_rate, output_rate, catalog["updated"]
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ProfileError(f"Missing or invalid USD pricing for {model}.") from exc


class LedgerUnavailable(ProfileError):
    """Accounting is unavailable, independently of permission to use a model."""


class Usage:
    def __init__(self, root, *, paid_authorized=False, current_policy=None, private=False):
        self.private = private
        self.root = root
        self.paid_authorized = paid_authorized
        self.current_policy = current_policy
        self.media = None  # The selected URL copy also governs every clip derived from it.

    def connect(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LedgerUnavailable("Cannot open the Gemini usage directory.") from exc
        db = sqlite3.connect(self.root / "gemini_usage.sqlite3", timeout=DATABASE_TIMEOUT_SEC)
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != USAGE_SCHEMA_VERSION:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._initialize(db)
            # Concurrent first opens can hit SQLITE_BUSY immediately while
            # switching journal modes. Only retry this pragma, outside any transaction.
            deadline = monotonic() + DATABASE_TIMEOUT_SEC
            for attempt in range(5):
                try:
                    mode, = db.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    delay = 0.02 * (2 ** attempt)
                    if (getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                            or attempt == 4 or monotonic() + delay >= deadline):
                        raise
                    sleep(delay)
            if mode != "wal":
                raise sqlite3.OperationalError("Could not enable WAL for the Gemini usage database.")
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _initialize(db):
        version, = db.execute("PRAGMA user_version").fetchone()
        if version == USAGE_SCHEMA_VERSION:
            return
        if version or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise LedgerUnavailable("Unsupported Gemini usage database schema. Initialize an empty cache directory.")
        db.execute("""CREATE TABLE requests (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, profile TEXT NOT NULL, model TEXT NOT NULL,
            status TEXT NOT NULL, reserved_micro INTEGER NOT NULL, cost_micro INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, elapsed REAL,
            estimate_micro INTEGER, diagnostic_id TEXT, reconciled_at TEXT
        )""")
        db.execute("""CREATE TABLE request_diagnostics (
            diagnostic_id TEXT PRIMARY KEY, request_row_id INTEGER REFERENCES requests(id),
            stage TEXT NOT NULL, model TEXT, profile TEXT, attempt INTEGER NOT NULL,
            exception_class TEXT NOT NULL, http_status INTEGER, google_status TEXT, request_id TEXT,
            retry_after TEXT, elapsed REAL NOT NULL, occurred_at TEXT NOT NULL
        )""")
        db.execute(f"PRAGMA user_version={USAGE_SCHEMA_VERSION}")

    @contextmanager
    def _submission(self, profile, model, policy):
        """Serialize the decision with source updates, never with model I/O."""
        with self.media.submission() if self.media else nullcontext():
            yield self.current_policy(profile, model) if self.current_policy else policy

    def authorize(self, profile, model, policy):
        """Check the current permission and Paid budget without starting a generation."""
        try:
            ledger = closing(self.connect()) if profile == "paid" else nullcontext()
            with ledger as db, self._submission(profile, model, policy) as current:
                if db is not None:
                    self._check_paid(db, datetime.now().astimezone().date().isoformat(), current)
        except (sqlite3.Error, LedgerUnavailable) as exc:
            raise ProfileError("Paid budget unverified: configuration or ledger unavailable.") from exc

    def _check_paid(self, db, day, policy):
        if self.paid_authorized is not True:
            raise ProfileError("Paid analysis requires explicit user authorization.")
        if not policy or policy.get("paid_enabled") is not True:
            raise ProfileError("Paid Profile is not explicitly enabled.")
        if db.execute("SELECT 1 FROM requests WHERE profile='paid' AND status='pending' LIMIT 1").fetchone():
            raise ProfileError("Paid budget unverified: a request is pending. Check the ledger before continuing.")
        for prefix, field in ((day, "daily_usd"), (day[:7], "monthly_usd")):
            limit = policy.get(field)
            if type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0:
                raise ProfileError(f"Paid budget unverified: invalid or missing {field}.")
            if limit == 0:
                continue
            total, unknown = db.execute("""SELECT SUM(cost_micro), COUNT(*) - COUNT(cost_micro)
                FROM requests WHERE profile='paid' AND day LIKE ?""", (prefix + "%",)).fetchone()
            if unknown:
                raise ProfileError(f"Paid {field[:-4]} budget unverified: unresolved cost in the ledger.")
            if (total or 0) >= math.floor(limit * 1_000_000):
                raise ProfileError(f"Recorded Paid costs reached the configured {field[:-4]} budget.")

    def begin(self, day, profile, model, policy, *, event_id=None):
        with closing(self.connect()) as db, db:
            # Wait for other writers before deciding, including for Free.
            db.execute("BEGIN IMMEDIATE")
            with self._submission(profile, model, policy) as current:
                if profile == "paid":
                    self._check_paid(db, day, current)
                # The pending row marks the local decision. No SDK call under either lock.
                cursor = db.execute("""INSERT INTO requests(day,profile,model,status,reserved_micro,diagnostic_id)
                                       VALUES(?,?,?,'pending',0,?)""", (day, profile, model, event_id))
                return cursor.lastrowid

    def finish(self, request, status, tokens, cost, seconds, *, diagnostic=None):
        output = output_tokens(tokens)
        with closing(self.connect()) as db, db:
            cursor = db.execute("""UPDATE requests SET status=?, cost_micro=?, input_tokens=?, output_tokens=?,
                                   total_tokens=?, elapsed=? WHERE id=? AND status='pending' AND cost_micro IS NULL""",
                                (status, cost, tokens.get("promptTokenCount"), output,
                                 tokens.get("totalTokenCount"), seconds, request))
            if cursor.rowcount != 1:
                raise ProfileError("The usage request is no longer pending.")
            if diagnostic is not None:
                try:
                    self._insert_diagnostic(db, diagnostic, request)
                except sqlite3.Error:
                    _log.warning("Could not persist diagnostic %s", diagnostic.diagnostic_id)

    @staticmethod
    def _insert_diagnostic(db, diagnostic, request=None):
        db.execute("""INSERT INTO request_diagnostics (
            diagnostic_id, request_row_id, stage, model, profile, attempt, exception_class,
            http_status, google_status, request_id, retry_after, elapsed, occurred_at)
            VALUES (:diagnostic_id, :request_row_id, :stage, :model, :profile, :attempt, :exception_class,
                    :http_status, :google_status, :request_id, :retry_after, :elapsed, :occurred_at)""",
                   {**asdict(diagnostic), "request_row_id": request})

    def record_diagnostic(self, diagnostic):
        with closing(self.connect()) as db, db:
            self._insert_diagnostic(db, diagnostic)

    def summary(self, policy=None):
        day = datetime.now().astimezone().date().isoformat()
        periods = {"daily": [], "monthly": []}
        if (self.root / "gemini_usage.sqlite3").exists():
            with closing(self.connect()) as db, db:
                db.execute("BEGIN")
                for period, prefix in (("daily", day), ("monthly", day[:7])):
                    periods[period] = [dict(zip(
                        ("profile", "model", "requests", "successful", "quota_errors", "input_tokens",
                         "output_tokens", "total_tokens", "estimated_cost_usd", "unknown_cost_requests", "seconds"), row))
                        for row in db.execute("""SELECT profile,model,COUNT(*),SUM(status='ok'),SUM(status='quota'),
                            SUM(input_tokens),SUM(output_tokens),SUM(total_tokens),SUM(cost_micro)/1000000.0,
                            SUM(cost_micro IS NULL),SUM(elapsed)
                            FROM requests WHERE day LIKE ? GROUP BY profile,model""", (prefix + "%",))]
        if policy is not None:
            periods["budget"] = {
                period: self._remaining(policy[field], periods[period])
                for period, field in (("daily", "daily_usd"), ("monthly", "monthly_usd"))
            }
        return periods

    @staticmethod
    def _remaining(limit, rows):
        paid = [row for row in rows if row["profile"] == "paid"]
        if any(row["unknown_cost_requests"] for row in paid):
            return {"limit_usd": limit, "estimated_cost_usd": None, "remaining_usd": None}
        estimated = sum(row["estimated_cost_usd"] or 0 for row in paid)
        return {"limit_usd": limit, "estimated_cost_usd": round(estimated, 6),
                "remaining_usd": round(max(0, limit - estimated), 6) if limit else None}


def output_tokens(tokens):
    if "candidatesTokenCount" in tokens or "thoughtsTokenCount" in tokens:
        return tokens.get("candidatesTokenCount", 0) + tokens.get("thoughtsTokenCount", 0)
    return None


def generate(client, model, contents, config, *, profile, policy, usage):
    """Record one generation and price actual reported token counts when rates are available."""
    day = datetime.now().astimezone().date().isoformat()
    diagnostics = GeminiDiagnostics(model, profile, usage)
    prices = None
    price_date = None
    if profile.name == "paid" and usage is not None:
        try:
            prices = rates(usage.root, model, day)
        except ProfileError:
            pass
        if prices:
            in_rate, audio_rate, out_rate, price_date = prices
    event_id = diagnostic_id()
    if profile.name == "paid" and usage is None:
        raise ProfileError("Paid budget unverified: missing ledger.")
    began = monotonic()
    ledger_failure = None
    try:
        request = usage.begin(day, profile.name, model, policy, event_id=event_id) if usage else None
    except (sqlite3.Error, LedgerUnavailable) as exc:
        if profile.name == "paid":
            raise ProfileError("Paid budget unverified: configuration or ledger unavailable.") from exc
        # A failed open or BEGIN can precede the decision. Only accounting is optional.
        usage.authorize(profile.name, model, policy)
        ledger_failure = diagnostics.failure("usage_ledger", exc, began)
        request = None
    began = monotonic()
    try:
        from .tool_diagnostics import stage
        with stage("generate_content"):
            response = client.models.generate_content(model=model, contents=contents, config=config)
    except Exception as exc:
        diagnostic = diagnostics.failure("generate_content", exc, began, event_id=event_id)
        if request is not None:
            code = diagnostic.http_status
            cost = 0 if code in REJECTED_HTTP_STATUSES else None
            status = "quota" if quota_exhausted(exc) else "error"
            try:
                usage.finish(request, status, {}, cost, diagnostic.elapsed, diagnostic=diagnostic)
            except (sqlite3.Error, OSError, ProfileError) as ledger_error:
                diagnostics.local_failure("usage_ledger", ledger_error, began)
        raise GeminiRequestError(diagnostic) from exc

    seconds = round(monotonic() - began, 3)
    tokens = usage_tokens(response)
    cost = 0 if profile.name == "free" else None
    if prices and "promptTokenCount" in tokens and output_tokens(tokens) is not None:
        prompt = tokens["promptTokenCount"]
        details = getattr(response.usage_metadata, "prompt_tokens_details", None) or []
        audio = sum(item.token_count or 0 for item in details if str(item.modality).split(".")[-1] == "AUDIO")
        detailed = sum(item.token_count or 0 for item in details)
        if audio_rate > in_rate:
            audio += max(0, prompt - detailed)
        audio = min(prompt, audio)
        cost = math.ceil((prompt - audio) * in_rate + audio * audio_rate + output_tokens(tokens) * out_rate)
    headers = getattr(getattr(response, "sdk_http_response", None), "headers", None) or {}
    request_id = (getattr(response, "request_id", None) or headers.get("x-goog-request-id")
                  or headers.get("x-request-id"))
    receipt = {
        "upstream_status": "succeeded", "ledger_status": "pending",
        "request_id": safe_identifier(request_id, profile.key),
        "response_id": safe_identifier(getattr(response, "response_id", None), profile.key),
        "model": model, "profile": profile.name, "tokens": tokens or None, "elapsed_sec": seconds,
        "estimated_cost_usd": None if cost is None else cost / 1_000_000, "price_updated": price_date,
        "diagnostic_id": event_id,
    }
    if request is not None:
        try:
            with stage("usage_ledger"):
                usage.finish(request, "ok", tokens, cost, seconds)
            receipt["ledger_status"] = "recorded"
        except Exception as exc:  # A local accounting exception cannot revoke a completed generation.
            ledger_failure = diagnostics.failure("usage_ledger", exc, began)
    if ledger_failure:
        receipt.update(ledger_diagnostic_id=ledger_failure.diagnostic_id, estimated_cost_usd=None,
                       warning=f"{profile.name} generation succeeded. Usage ledger unconfirmed. Do not regenerate.")
    return response, receipt
