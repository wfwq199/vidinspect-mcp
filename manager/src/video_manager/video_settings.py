"""Quality presets, sample estimates and desktop analysis settings."""

from __future__ import annotations

from dataclasses import dataclass
import math

from .operations import OperationError

MODES = {"Fast": (1, "low"), "Balanced": (2, "medium"), "Deep": (4, "high")}
VIDEO_TYPES = {
    "普通视频": 2, "访谈": 1, "教学视频": 2, "电影": 4, "广告": 4, "游戏视频": 8,
    "体育视频": 8, "动作视频": 8, "音乐视频": 4, "动态设计": 4, "自定义": None,
}
def recommend_quality(category: str, duration: float, source_fps: float) -> dict:
    if category == "访谈":
        mode = "Fast"
    elif category in {"电影", "广告", "游戏视频", "体育视频", "动作视频", "音乐视频", "动态设计"}:
        mode = "Deep"
    elif 0 < duration <= 45 and source_fps >= 50:
        mode = "Deep"
    else:
        mode = "Balanced"
    default_fps, resolution = MODES[mode]
    fps = VIDEO_TYPES.get(category) or default_fps
    if mode == "Deep" and source_fps >= 50 and category in {"普通视频", "自定义"}:
        fps = 8
    return {"mode": mode, "fps": fps, "resolution": resolution}


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    fps: float

    @property
    def frames(self) -> int:
        return math.ceil(round((self.end - self.start) * self.fps, 8))


def selected_range(start: str, end: str, duration: float, *, allow_unknown=False) -> tuple[float, float | None]:
    from video_mcp.models import parse_timestamp

    try:
        left = parse_timestamp(start) if start.strip() else 0.0
        right = parse_timestamp(end) if end.strip() else duration
    except (AttributeError, TypeError, ValueError) as exc:
        raise OperationError("时间格式无效。可输入秒数或 HH:MM:SS。") from exc
    if not duration and not end.strip() and allow_unknown:
        return left, None
    if duration:
        right = min(duration, right)
    if not math.isfinite(left) or not math.isfinite(right) or left < 0 or right <= left:
        raise OperationError("请输入有效的起止时间。时长未知时，请填写结束时间。")
    return left, right


