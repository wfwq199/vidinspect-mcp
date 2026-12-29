"""Validate model timestamps in the coordinate system of the submitted media."""
from collections import Counter
from decimal import Decimal
import math
import re
from uuid import uuid4

from .models import TimelineSegment

# Precision for decimal comparisons. Endpoint corrections require separate evidence.
EPS = 0.001


def model_seconds(value, *, exact=False):
    """Parse without clamping negative values or inventing missing endpoints."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("Invalid model timestamp.")
    parts = str(value).strip().replace(",", ".").split(":")
    whole = 0
    if len(parts) == 1:
        result = float(parts[0])
    else:
        if len(parts) > 3 or not all(part.isdigit() for part in parts[:-1]):
            raise ValueError("Invalid model timecode.")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", parts[-1]):
            raise ValueError("Invalid timecode seconds.")
        seconds = float(parts[-1])
        if not 0 <= seconds < 60 or (len(parts) == 3 and int(parts[1]) >= 60):
            raise ValueError("Invalid timecode component.")
        whole = sum(int(part) * 60**i for i, part in enumerate(reversed(parts[:-1]), 1))
        result = float(whole + Decimal(parts[-1]))
    if not math.isfinite(result):
        raise ValueError("Nonfinite model timestamp.")
    if exact and Decimal(str(result)) - whole != Decimal(parts[-1]):
        raise ValueError("Timestamp loses precision in seconds.")
    return result


def chapter_content(item):
    fields = ("visual", "dialogue", "bgm_and_audio", "sync_notes", "inference_notes")
    tags = item.get("tags")
    return {**{name: str(item.get(name) or "").strip() for name in fields},
            "tags": [str(tag) for tag in tags if tag is not None and str(tag).strip()] if isinstance(tags, list) else []}


def untimed_chapters(items, reason):
    chapters = []
    for item in items:
        saved_timing = {}
        if isinstance(item, TimelineSegment):
            saved_timing = item.time_validation or {}
            item = vars(item)
        if not isinstance(item, dict):
            continue
        timing = {
            "original": [item.get("start_sec"), item.get("end_sec")],
            "reason": reason,
            **saved_timing,
            "status": "time_unverified",
        }
        chapters.append({**chapter_content(item), "time_validation": timing})
    return chapters


def _last_chapter(items, index, content, start, end, usable):
    """Check for successors without reordering the rows used for diagnostics."""
    from .adaptive import described

    if index == len(items):
        return True
    if not described(content):
        return False
    for pos in range(index, len(items)):  # index is one-based
        item = items[pos]
        if not isinstance(item, dict):
            continue
        try:
            a, b = model_seconds(item.get("start_sec")), model_seconds(item.get("end_sec"))
        except (ValueError, OverflowError):
            continue
        # Earlier at both ends is not a successor, even if the intervals overlap.
        # Tied endpoints still compete for a single correction in response order.
        if a < start and b < end:
            continue
        if a < b and usable(a, b) and described(chapter_content(item)):
            return False
    return True


def window_chapters(items, offset, physical_duration, window_duration=None, *, clip_fps=0):
    """Reconcile piece-local model rows before adding the original-video offset."""
    limit = min(physical_duration, window_duration) if window_duration is not None else physical_duration
    boundary = window_duration if window_duration is not None else physical_duration
    # Only measured clip cadence is evidence here. Sampling FPS is unrelated.
    frame = 1 / clip_fps if clip_fps and clip_fps > 0 else 0
    drift = abs(boundary - physical_duration)
    one_frame = frame > 0 and 0 < drift <= frame + EPS and drift < 1
    accepted, rejected = [], []

    def end_corrections(a, b):
        encoded = one_frame and min(abs(b - physical_duration), abs(b - boundary)) <= EPS
        rounded = (b.is_integer() and b != boundary
                   and math.floor(boundary) <= b <= math.ceil(boundary)
                   and abs(b - boundary) < 1 and abs(b - physical_duration) < 1
                   and (drift <= EPS or one_frame or (not frame and physical_duration >= boundary)))
        if (encoded or rounded or limit < b <= limit + EPS) and all(
                a + offset >= row.start_sec for row in accepted):
            return encoded, rounded
        return None

    def usable(a, b):
        if not 0 <= a < limit:
            return False
        if b <= limit:
            return True
        # If the current row fits unadjusted, it also precedes any later end correction.
        return (end > limit or a >= start) and end_corrections(a, b) is not None

    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            rejected.append({
                **chapter_content({}),
                "time_validation": {"status": "time_unverified", "original": [None, None],
                                    "reason": "INVALID_ROW", "row_index": index},
            })
            continue
        original = [item.get("start_sec"), item.get("end_sec")]
        timing = {"status": "time_unverified", "original": original}
        content = chapter_content(item)
        try:
            start, end = (model_seconds(value) for value in original)
        except (ValueError, OverflowError):
            timing["reason"] = "INVALID_TIMESTAMP"
        else:
            timing["original_clip_seconds"] = [start, end]
            correction = end_corrections(start, end)
            if correction is not None and not _last_chapter(items, index, content, start, end, usable):
                correction = None
            physical_end, rounded_end = correction or (False, False)
            leading = (index == 1 and start < 0 and
                       (start >= -EPS or (0 < frame < 1 and math.isclose(-start, frame))))
            left = 0.0 if leading else start
            right = boundary if physical_end or rounded_end else min(limit, end)
            if end <= start:
                timing["reason"] = "INVALID_INTERVAL"
            elif limit <= 0:
                timing["reason"] = "DURATION_UNVERIFIED"
            elif left < 0 or left >= limit or (end > limit and correction is None):
                timing["reason"] = "OUT_OF_BOUNDS"
            elif right <= left:
                timing["reason"] = "NO_WINDOW_OVERLAP"
            else:
                timing["status"] = "verified"
                if (left, right) != (start, end) or physical_end:
                    reasons = []
                    if leading:
                        reasons.append("FIRST_FRAME_OFFSET" if start < -EPS else "MILLISECOND_ROUNDING")
                    if physical_end or (rounded_end and one_frame):
                        reasons.append("ENCODED_END")
                    if not physical_end and right != end:
                        reasons.append("INTEGER_END_ROUNDING" if rounded_end else "MILLISECOND_ROUNDING")
                    timing.update(status="calibrated", adjusted_clip_seconds=[left, right],
                                  reason="+".join(reasons), physical_duration_sec=physical_duration,
                                  clip_fps=clip_fps)
                accepted.append(TimelineSegment(left + offset, right + offset, **content, time_validation=timing))
                continue
        rejected.append({**content, "time_validation": timing})
    accepted.sort(key=lambda row: row.start_sec)
    return accepted, rejected


def _interval_issues(a, b, left, right):
    if min(a, b) < left - EPS or (right is not None and max(a, b) > right + EPS):
        yield "OUT_OF_BOUNDS"
    if b <= a:
        yield "ZERO_LENGTH" if a == b else "REVERSED_INTERVAL"


def native_chapters(items, duration, start, end, *, issues=(), clip=False):
    """Validate absolute timestamps independently. Physical clips are reconciled by window_chapters."""
    from .adaptive import described

    left = start or 0
    right = end if end is not None else duration
    rows, rejected, errors = [], [], list(issues)

    def rounded(a, b):
        return (0 <= a < duration < b and b.is_integer() and b - duration <= 0.5
                and all(a >= row.start_sec for row in rows))

    def usable(a, b):
        return not any(_interval_issues(a, b, left, right)) or rounded(a, b)

    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            errors.append("INVALID_ROW")
            continue
        original = [item.get("start_sec"), item.get("end_sec")]
        timing = None
        try:
            a, b = map(model_seconds, original)
        except (ValueError, OverflowError):
            reasons = ["INVALID_TIMESTAMP"]
        else:
            content = chapter_content(item)
            if not described(content):
                continue
            # Only the last chapter of the entire file can round up to its nearest whole second.
            if (not clip and duration and left == 0 and right == duration
                    and rounded(a, b) and _last_chapter(items, index, content, a, b, usable)):
                timing = dict(status="calibrated", original=original, original_clip_seconds=[a, b],
                              adjusted_clip_seconds=[a, duration], reason="INTEGER_END_ROUNDING")
                b = duration
            reasons = list(_interval_issues(a, b, left, right)) if duration and not clip else []
            if not reasons:
                rows.append(TimelineSegment(a, b, **content, time_validation=timing))
                continue
        errors.extend(reasons)
        rejected.extend(untimed_chapters([item], reasons[0]))

    check = validate(rows, duration, start, end, issues=errors)
    capture = {"timeline_validation": check}
    if not clip and duration and 0 <= left < right:
        if check["status"] == "invalid" and rows:
            check["status"] = "partial"
        if rejected:
            capture["unverified_chapters"] = rejected
    return rows, capture


def validate(rows, duration, start, end, *, issues=(), basis="model_response"):
    known = duration is not None and math.isfinite(duration) and duration > 0
    left = start if start is not None else 0.0
    right = min(end, duration) if known and end is not None else duration if known else None
    counts = Counter(issues)
    if not known:
        counts["DURATION_UNVERIFIED"] += 1
    elif not 0 <= left < right:
        counts["INVALID_ANALYSIS_SCOPE"] += 1
    if not rows:
        counts["EMPTY_TIMELINE"] += 1
    previous = -math.inf
    for row in rows:
        a, b = row.start_sec, row.end_sec
        if not math.isfinite(a) or not math.isfinite(b):
            counts["INVALID_TIMESTAMP"] += 1
            continue
        counts.update(_interval_issues(a, b, left, right))
        if a < previous - EPS:
            counts["ROW_ORDER"] += 1
        previous = a
    unverified = {"DURATION_UNVERIFIED", "PART_UNVERIFIED"}
    status = "invalid" if counts.keys() - unverified else "unverified" if counts else "valid"
    return {"version": 1, "status": status, "basis": basis, "duration_source": "ffprobe" if known else None,
            "duration_sec": duration if known else None, "scope": [left, right] if known else None,
            "issue_counts": dict(counts), "diagnostic_id": uuid4().hex}


def uncovered_ranges(rows, start, end):
    """Find gaps in the reported intervals without changing any endpoints."""
    gaps = []
    cursor = start
    for row in sorted(rows, key=lambda segment: segment.start_sec):
        left, right = max(start, row.start_sec), min(end, row.end_sec)
        if right <= left:
            continue
        if left > cursor + EPS:
            gaps.append([cursor, left])
        cursor = max(cursor, right)
    if cursor < end - EPS:
        gaps.append([cursor, end])
    return gaps


def row_in_window(row, start, end):
    return start <= row.start_sec < row.end_sec <= end + EPS


def notice(check):
    codes = ", ".join(check["issue_counts"])
    return (f"Timeline {check['status']} ({codes}). Only validated chapters support time lookup. "
            f"Untimed content remains readable. Diagnostic ID {check['diagnostic_id']}.")
