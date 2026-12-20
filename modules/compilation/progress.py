# -*- coding: utf-8 -*-
"""合集合成真实进度：阶段定义、ffmpeg -progress 解析、卡死判定。

进度结构（存 compilation_episodes.progress_json）：
    {"stage": "download", "percent": 23.5, "detail": "下载第3/12首 …",
     "updated_at": "2026-12-20T14:20:00+08:00"}
percent 为整期总进度 0-100（各阶段按权重映射，见 builder）。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Optional

# 超过该秒数无进度更新，页面提示可能卡住（下载/ffmpeg/逐首翻译正常都会
# 持续上报；单首字幕翻译 API 慢也很少超过 5 分钟）
STALL_THRESHOLD_S = 300

STAGE_LABELS = {
    "queued": "排队中",
    "verify": "核验授权",
    "download": "下载单曲",
    "subtitle": "翻译字幕",
    "merge": "合并视频",
    "merge_burn": "合并并烧录字幕",
    "finalize": "生成封面与投稿信息",
    "done": "合成完成",
    "failed": "合成失败",
}


def clamp_percent(value) -> float:
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def make_progress(stage: str, percent, detail: str = "",
                  updated_at: Optional[str] = None) -> dict:
    return {
        "stage": stage or "",
        "stage_label": STAGE_LABELS.get(stage, stage or ""),
        "percent": round(clamp_percent(percent), 1),
        "detail": detail or "",
        "updated_at": updated_at or datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def parse_progress_json(raw) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def annotate_stall(progress: dict, status: str,
                   now: Optional[datetime] = None) -> dict:
    """给进度 dict 补 stalled/stall_seconds（仅 building 且超阈值无更新）。"""
    progress = dict(progress or {})
    progress["stalled"] = False
    progress["stall_seconds"] = 0
    if status != "building" or not progress.get("updated_at"):
        return progress
    try:
        updated = datetime.fromisoformat(str(progress["updated_at"]))
    except ValueError:
        return progress
    now = now or datetime.now().astimezone()
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=now.tzinfo)
    age = (now - updated).total_seconds()
    progress["stall_seconds"] = max(0, int(age))
    progress["stalled"] = age > STALL_THRESHOLD_S
    return progress


_OUT_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$")


def _out_time_seconds(value: str) -> Optional[float]:
    m = _OUT_TIME_RE.match((value or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


class FfmpegProgressParser:
    """解析 ffmpeg `-progress pipe:1` 的 key=value 行，输出 0-100 百分比。

    关键行：out_time_us=<微秒>（旧版 out_time_ms 同样是微秒，ffmpeg 历史命名）、
    out_time=HH:MM:SS.micro、progress=end。无总时长时只认 end=100。
    """

    def __init__(self, total_duration: float = 0):
        self.total = float(total_duration or 0)
        self.percent = 0.0

    def feed(self, line: str) -> Optional[float]:
        line = (line or "").strip()
        if "=" not in line:
            return None
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        seconds = None
        if key in ("out_time_us", "out_time_ms"):
            try:
                seconds = int(value) / 1_000_000
            except ValueError:
                return None
        elif key == "out_time":
            seconds = _out_time_seconds(value)
            if seconds is None:
                return None
        elif key == "progress":
            if value == "end":
                self.percent = 100.0
                return self.percent
            return None
        else:
            return None
        if self.total > 0:
            # 进度只进不退（ffmpeg 偶有回跳）
            self.percent = max(self.percent,
                               clamp_percent(seconds / self.total * 100))
            return self.percent
        return None
