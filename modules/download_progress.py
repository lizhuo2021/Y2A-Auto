# -*- coding: utf-8 -*-
"""yt-dlp 下载进度解析（单曲管线与合集共用）。

结构化行：download_video_data 给 yt-dlp 加 --progress-template，
每条流输出一行 `[y2a-progress] downloaded_bytes=.. total_bytes=..
total_bytes_estimate=.. speed=.. eta=..`（缺失字段为 NA）。
同时兼容 yt-dlp 默认文本行 `[download] 45.2% of 123.45MiB at ...`
（旧版本/模板未生效时），按百分比与总大小反推已下载字节。

解析结果 dict：percent / downloaded_bytes / total_bytes /
total_bytes_estimate / file_size（总大小可读串）/ speed / eta。
"""

from __future__ import annotations

import re
from typing import Optional

# yt-dlp --progress-template 模板（download 类型），字段缺失输出 NA
YT_DLP_PROGRESS_TEMPLATE = (
    "download:[y2a-progress] "
    "downloaded_bytes=%(progress.downloaded_bytes)s "
    "total_bytes=%(progress.total_bytes)s "
    "total_bytes_estimate=%(progress.total_bytes_estimate)s "
    "speed=%(progress.speed)s eta=%(progress.eta)s"
)

_MARKER = "[y2a-progress]"
_KV_RE = re.compile(r"(\w+)=(\S+)")
_LEGACY_RE = re.compile(
    r"\[download\]\s+([\d.]+)%\s+of\s+(~?)([\d.]+\s*[KMGT]?i?B)"
    r"(?:\s+at\s+(\S+))?(?:\s+ETA\s+(\S+))?")
_SIZE_RE = re.compile(r"^([\d.]+)\s*([KMGT]?i?B)$", re.IGNORECASE)
_SIZE_MULT = {"B": 1, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3,
              "TB": 1000 ** 4, "KIB": 1024, "MIB": 1024 ** 2,
              "GIB": 1024 ** 3, "TIB": 1024 ** 4}


def format_bytes(value) -> str:
    """字节数 -> 可读串：512B / 12.3KB / 45.6MB / 1.2GB（1024 进制）。"""
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    if size < 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)}B"
            text = f"{size:.1f}".rstrip("0").rstrip(".")
            return f"{text}{unit}"
        size /= 1024
    return ""


def parse_size_str(text) -> Optional[int]:
    """'123.45MiB' / '~1.2GiB' / '512KiB' -> 字节数，解析不了 None。"""
    m = _SIZE_RE.match(str(text or "").strip().lstrip("~"))
    if not m:
        return None
    mult = _SIZE_MULT.get(m.group(2).upper())
    if not mult:
        return None
    try:
        return int(float(m.group(1)) * mult)
    except ValueError:
        return None


def _num(text) -> Optional[float]:
    if text is None or str(text).strip() in ("", "NA", "None", "Unknown"):
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _fmt_eta(seconds) -> str:
    sec = _num(seconds)
    if sec is None or sec < 0:
        return ""
    sec = int(sec)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _finish(info: dict) -> dict:
    downloaded = info.get("downloaded_bytes")
    total = info.get("total_bytes") or info.get("total_bytes_estimate")
    if info.get("percent") is None and downloaded is not None and total:
        info["percent"] = max(0.0, min(100.0, downloaded / total * 100))
    if info.get("percent") is None:
        info["percent"] = 0.0
    if not info.get("file_size") and total:
        info["file_size"] = format_bytes(total)
    return info


def parse_ytdlp_progress_line(line: str) -> Optional[dict]:
    """解析一行 yt-dlp 输出为进度 dict，非进度行返回 None。"""
    line = (line or "").strip()
    if _MARKER in line:
        fields = dict(_KV_RE.findall(line.split(_MARKER, 1)[1]))
        downloaded = _num(fields.get("downloaded_bytes"))
        if downloaded is None:
            return None
        total = _num(fields.get("total_bytes"))
        estimate = _num(fields.get("total_bytes_estimate"))
        speed = _num(fields.get("speed"))
        return _finish({
            "percent": None,
            "downloaded_bytes": int(downloaded),
            "total_bytes": int(total) if total else None,
            "total_bytes_estimate": int(estimate) if estimate else None,
            "file_size": "",
            "speed": f"{format_bytes(speed)}/s" if speed else "",
            "eta": _fmt_eta(fields.get("eta")),
        })
    m = _LEGACY_RE.search(line)
    if not m:
        return None
    percent = float(m.group(1))
    total = parse_size_str(m.group(3))
    estimate = bool(m.group(2))
    return _finish({
        "percent": percent,
        "downloaded_bytes": int(total * percent / 100) if total else None,
        "total_bytes": None if estimate else total,
        "total_bytes_estimate": total if estimate else None,
        "file_size": m.group(3).replace(" ", ""),
        "speed": m.group(4) or "",
        "eta": m.group(5) or "",
    })
