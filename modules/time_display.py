# -*- coding: utf-8 -*-
"""展示层时间转换。

SQLite CURRENT_TIMESTAMP 存的是 UTC naive 字符串（与容器 TZ 无关），
页面直接显示会比 Asia/Shanghai 慢 8 小时。这里只做展示转换，
不改存储语义：naive 按 UTC 解析，aware 按其时区转换，
解析失败原样返回。
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

DISPLAY_TZ = ZoneInfo("Asia/Shanghai")


def format_utc_as_shanghai(value):
    """UTC 时间字符串 -> Asia/Shanghai 显示字符串。"""
    if not value:
        return value or ""
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
