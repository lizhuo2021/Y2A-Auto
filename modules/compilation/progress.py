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

from ..download_progress import format_bytes, parse_ytdlp_progress_line

__all__ = ["format_bytes", "parse_ytdlp_progress_line"]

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
    "uploading": "投稿上传",
    "upload_failed": "投稿失败",
    "published": "投稿成功",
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


class MonotonicProgress:
    """同一次构建的进度钳制：percent 只增不减。

    yt-dlp 分别下载视频流/音频流（及重试），每条流百分比都从 0 重来，
    直接映射到整期进度就会 5%→8%→5% 反复倒退。钳制范围是一次构建
    （新一轮构建新建实例，从 0 重新开始，不被上一轮高水位卡住）。
    """

    def __init__(self, callback):
        self._cb = callback
        self.peak = 0.0

    def __call__(self, stage: str, percent, detail: str = "") -> None:
        self.peak = max(self.peak, clamp_percent(percent))
        if self._cb is not None:
            self._cb(stage, self.peak, detail)


class DownloadStreamMapper:
    """单首 yt-dlp 百分比 -> 单首进度 0-100，处理多流重置。

    yt-dlp 通常下两条流（视频+音频后合并），每条 0-100：第一条映射
    0-50，第二条 50-100，百分比明显回落即视为下一条流。更多文件
    （字幕等）或重试也只会把进度推向 99 上限，不倒退；单流格式则
    到 50 后由调用方完成时跳 100。
    """

    def __init__(self):
        self._stream = 0
        self._last_raw = 0.0
        self.percent = 0.0

    def feed(self, raw_percent) -> float:
        raw = clamp_percent(raw_percent)
        if raw + 5 < self._last_raw:  # 明显回落 = 下一条流/重试
            self._stream += 1
        self._last_raw = raw
        local = self._stream * 50 + raw / 2
        self.percent = max(self.percent, min(99.0, local))
        return self.percent


_STREAM_LABELS = ("视频流", "音频流")


class DownloadProgressTracker:
    """单首下载进度：多流映射 + 已下载/总大小文案。

    feed(info) -> (单首百分比 0-99, 大小文案)。info 为 yt-dlp 进度
    dict（downloaded_bytes/total_bytes[_estimate]/percent），兼容旧的
    纯百分比 float。视频流/音频流分别标注，如
    「视频流 12.3MB/45.6MB (27%)」；总大小只有估算时加 ~ 前缀，
    完全未知时只报已下载量。已下载量同流内只增不减（重试不倒退）。
    """

    def __init__(self):
        self._mapper = DownloadStreamMapper()
        self._stream_downloaded: dict[int, int] = {}

    def feed(self, info) -> tuple[float, str]:
        if not isinstance(info, dict):
            return self._mapper.feed(info), ""
        percent = info.get("percent")
        downloaded = info.get("downloaded_bytes")
        total = info.get("total_bytes") or info.get("total_bytes_estimate")
        estimated = not info.get("total_bytes") and bool(
            info.get("total_bytes_estimate"))
        if percent is None and downloaded is not None and total:
            percent = downloaded / total * 100
        song_percent = self._mapper.feed(percent or 0)
        if downloaded is None:
            return song_percent, ""
        stream = self._mapper._stream
        downloaded = max(int(downloaded),
                         self._stream_downloaded.get(stream, 0))
        self._stream_downloaded[stream] = downloaded
        label = (_STREAM_LABELS[stream] if stream < len(_STREAM_LABELS)
                 else f"流{stream + 1}")
        if total:
            stream_percent = clamp_percent(downloaded / total * 100)
            suffix = (f"{label} {format_bytes(downloaded)}/"
                      f"{'~' if estimated else ''}{format_bytes(total)} "
                      f"({stream_percent:.0f}%)")
        else:
            suffix = f"{label} 已下载 {format_bytes(downloaded)}"
        return song_percent, suffix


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
    """给进度 dict 补 stalled/stall_seconds（building/uploading 超阈值无更新）。"""
    progress = dict(progress or {})
    progress["stalled"] = False
    progress["stall_seconds"] = 0
    if status not in ("building", "uploading") or not progress.get("updated_at"):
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
