"""Local history, measured usage and CSV export."""

from __future__ import annotations

import csv
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3

HISTORY_SCHEMA_VERSION = 1
DATABASE_TIMEOUT_SEC = 15


def connect(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "usage.sqlite3", timeout=DATABASE_TIMEOUT_SEC)
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] != HISTORY_SCHEMA_VERSION:
            with db:
                db.execute("BEGIN IMMEDIATE")
                _initialize(db)
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("Could not enable WAL for the Manager history database.")
    except BaseException:
        db.close()
        raise
    return db


def _initialize(db):
    version, = db.execute("PRAGMA user_version").fetchone()
    if version == HISTORY_SCHEMA_VERSION:
        return
    if version or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise sqlite3.DatabaseError("Unsupported Manager history database schema. Initialize an empty Manager data directory.")
    db.execute("""CREATE TABLE jobs (
        id INTEGER PRIMARY KEY, created TEXT NOT NULL, kind TEXT NOT NULL, report TEXT NOT NULL,
        analysis_id INTEGER REFERENCES jobs(id)
    )""")
    db.execute(f"PRAGMA user_version={HISTORY_SCHEMA_VERSION}")


def save_job(data_dir: Path, report: dict, *, kind: str = "video", analysis_id: int | None = None) -> int:
    with closing(connect(data_dir)) as db, db:
        cursor = db.execute(
            "INSERT INTO jobs(created, kind, report, analysis_id) VALUES(?,?,?,?)",
            (datetime.now().astimezone().isoformat(timespec="seconds"), kind,
             json.dumps(report, ensure_ascii=False), analysis_id),
        )
        return cursor.lastrowid


def chapter_count(report):
    return len(report.get("timeline", [])) + sum(len(w["chapters"]) for w in report.get("unverified_chapters", []))


def usage_row(identity: int, when: str, kind: str, report: dict, analysis_id: int | None) -> dict:
    requests = report.get("requests", [])
    reported = [item["tokens"]["totalTokenCount"] for item in requests
                if item.get("tokens") and item["tokens"].get("totalTokenCount") is not None]
    scope = report.get("scope")
    fps = report.get("fps")
    try:
        fps = float(fps)
        fps = fps if math.isfinite(fps) else None
    except (TypeError, ValueError):
        fps = None
    return {
        "id": identity, "created": when, "kind": kind, "analysis_id": analysis_id or "",
        "source": report.get("source_label", ""), "mode": report.get("mode", ""), "fps": fps,
        "duration_sec": round(scope[1] - scope[0], 3) if scope and scope[1] is not None and kind == "video" else "",
        "estimated_frames": report.get("estimated_frames", ""),
        "extracted_frames": report.get("frame_count", report.get("local_analysis_frames", "")),
        "segments": report.get("planned_windows", len(report.get("plan") or report.get("segments", []))),
        "cache_hits": report.get("cache_hits", ""),
        "generate_requests": report.get("generate_requests", len(requests)),
        "chapter_count": report["chapter_count"] if "chapter_count" in report else chapter_count(report),
        "measured_tokens": sum(reported) if reported else "",
        "responses_with_token_count": len(reported), "elapsed_sec": report.get("elapsed", ""),
        "model": (report.get("effective_analysis") or {}).get("gemini_video_model")
        or next((item["model"] for item in requests if item.get("model")), ""),
        "profiles": ", ".join(report.get("api_profiles") or []),
        "estimated_cost_usd": report.get("estimated_cost_usd"),
    }


def rows_in_period(data_dir: Path, period: str) -> list[dict]:
    today = datetime.now().astimezone()
    first = today.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "本周":
        first -= timedelta(days=first.weekday())
    elif period == "本月":
        first = first.replace(day=1)
    with closing(connect(data_dir)) as db:
        rows = db.execute(
            "SELECT id, created, kind, report, analysis_id FROM jobs WHERE created >= ? ORDER BY id DESC",
            (first.isoformat(timespec="seconds"),),
        ).fetchall()
    return [usage_row(identity, when, kind, json.loads(report), analysis_id)
            for identity, when, kind, report, analysis_id in rows]


def aggregate(rows: list[dict]) -> dict:
    videos = [row for row in rows if row["kind"] == "video"]
    calls = sum(row["generate_requests"] for row in rows)
    measured = sum(row["responses_with_token_count"] for row in rows)
    segments = sum(row["segments"] for row in videos)
    hits = sum(int(row["cache_hits"] or 0) for row in videos)
    return {
        "videos": len(videos), "duration": sum(float(row["duration_sec"] or 0) for row in videos),
        "frames": sum(int(row["extracted_frames"] or 0) for row in rows),
        "modes": Counter(row["mode"] for row in videos), "fps": Counter(row["fps"] for row in videos),
        "requests": calls, "reported": measured,
        "tokens": sum(int(row["measured_tokens"] or 0) for row in rows) if measured else None,
        "cache_rate": hits / segments if segments else None,
        "elapsed": sum(float(row["elapsed_sec"] or 0) for row in rows),
    }


def export_csv(destination: Path, rows: list[dict]) -> None:
    columns = list(usage_row(0, "", "", {}, None))
    with destination.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                key: ("'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t")) else value)
                for key, value in row.items()
            })


def load_job(data_dir: Path, identity: int) -> dict:
    with closing(connect(data_dir)) as db:
        row = db.execute("SELECT report FROM jobs WHERE id = ?", (identity,)).fetchone()
    if row is None:
        raise LookupError(identity)
    return {**json.loads(row[0]), "job_id": identity}
