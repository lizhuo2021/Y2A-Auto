# -*- coding: utf-8 -*-
"""作者池与候选池。

作者池 = Y2A YouTube 监控已配置的频道（db/youtube_monitor.db 的
monitor_configs.channel_ids，逗号分隔），合集只读消费，不另建频道配置；
监控里增删作者，合集池自动跟随。这里直接只读打开监控的 sqlite 库，
不实例化 YouTubeMonitor（它会起调度器和 API 客户端）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

ALLOWED_CATEGORIES = {"Chinese single", "English single", "EN+ZH bilingual single"}
NEEDS_SUBS_CATEGORIES = {"English single", "EN+ZH bilingual single"}
# 期语言：中文单曲=中文期；英文单曲/英中双语=英文期（规范第3节）
LANG_OF_CATEGORY = {
    "Chinese single": "中文",
    "English single": "英文",
    "EN+ZH bilingual single": "英文",
}
CC_BY_LICENSE = "Creative Commons Attribution license (reuse allowed)"

# 禁搬品牌与排除项（规范第1节）：入池即拦截
BLACKLISTED_CHANNEL_KEYWORDS = (
    "super simple songs",
    "cocomelon",
    "bebefinn",
    "pinkfong",
    "peppa pig",
    "babytiger",
    "贝乐虎",
    "碰碰狐",
    "粉狐狸",
)

# 长合集/非单曲标题特征
_COMPILATION_RE = re.compile(
    r"合集|compilation|collection|full album|non-?stop|小时|hour|分钟超长|超长版",
    re.IGNORECASE,
)
_KOREAN_RE = re.compile(r"[가-힣]")
_CJK_RE = re.compile(r"[一-鿿]")
_LATIN_RE = re.compile(r"[A-Za-z]")
# 单曲时长上限（秒）：超过视为长合集，不进单曲池
MAX_SINGLE_DURATION_S = 600


@dataclass
class Author:
    channel_id: str
    config_id: Optional[int] = None
    config_name: str = ""


@dataclass
class PoolItem:
    video_id: str
    title: str
    category: str  # ALLOWED_CATEGORIES 之一
    duration: float  # 秒
    channel: str = ""
    channel_id: str = ""
    url: str = ""
    source: str = "monitor"  # monitor / catalog / manual
    cc_by: Optional[bool] = None  # None=未核验
    extra: dict = field(default_factory=dict)

    @property
    def language(self) -> str:
        return LANG_OF_CATEGORY[self.category]

    @property
    def needs_zh_subs(self) -> bool:
        return self.category in NEEDS_SUBS_CATEGORIES


def _default_monitor_db_path() -> str:
    try:
        from ..utils import get_app_subdir

        return os.path.join(get_app_subdir("db"), "youtube_monitor.db")
    except Exception:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, "db", "youtube_monitor.db")


def get_author_pool(db_path: Optional[str] = None, enabled_only: bool = True) -> list[Author]:
    """从 YouTube 监控配置读作者池（频道列表），去重保序。

    监控库不存在或无频道配置时返回空列表，不报错。
    """
    path = db_path or _default_monitor_db_path()
    if not os.path.exists(path):
        return []
    authors: list[Author] = []
    seen: set[str] = set()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, name, enabled, channel_ids, exclude_channel_ids "
                "FROM monitor_configs ORDER BY created_time DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    for row in rows:
        if enabled_only and not row["enabled"]:
            continue
        excluded = {
            ch.strip()
            for ch in str(row["exclude_channel_ids"] or "").split(",")
            if ch.strip()
        }
        for ch in str(row["channel_ids"] or "").split(","):
            ch = ch.strip()
            if ch and ch not in seen and ch not in excluded:
                seen.add(ch)
                authors.append(
                    Author(channel_id=ch, config_id=row["id"], config_name=row["name"] or "")
                )
    return authors


def get_monitor_videos(db_path: Optional[str] = None) -> list[dict]:
    """读监控历史发现的视频（monitor_history），作为候选来源之一。"""
    path = db_path or _default_monitor_db_path()
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT video_id, video_title, channel_title, duration, published_at "
                "FROM monitor_history ORDER BY run_time DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]
    finally:
        conn.close()


def is_blacklisted_channel(channel_name: str) -> bool:
    name = (channel_name or "").lower()
    return any(kw in name for kw in BLACKLISTED_CHANNEL_KEYWORDS)


def classify_single(
    title: str,
    duration: Optional[float] = None,
    category_hint: Optional[str] = None,
) -> Optional[str]:
    """把一条视频分类为单曲类别；非单曲/排除项返回 None。

    已有明确分类（如 catalog 快照导入的 category）优先采用；
    否则按标题特征启发式判断，拿不准的宁可不入池。
    """
    if category_hint in ALLOWED_CATEGORIES:
        return category_hint
    if category_hint:  # 明确标了其他类别（合集/英韩等）
        return None
    title = title or ""
    if _KOREAN_RE.search(title):  # 英韩双语排除
        return None
    if _COMPILATION_RE.search(title):
        return None
    if duration is not None and duration > MAX_SINGLE_DURATION_S:
        return None
    lowered = title.lower()
    if "双语" in title or "bilingual" in lowered:
        return "EN+ZH bilingual single"
    if "中文版" in title or "国语" in title or "中文儿歌" in title:
        return "Chinese single"
    if "英文版" in title or "english version" in lowered:
        return "English single"
    cjk = len(_CJK_RE.findall(title))
    latin = len(_LATIN_RE.findall(title))
    if cjk and not latin:
        return "Chinese single"
    if latin and not cjk:
        return "English single"
    # 中英混排标题（如 wekiz「中文歌名 | English Title」）无法仅凭标题定语言，
    # 需 catalog 分类或人工确认，不自动入池。
    return None


def build_pool(
    videos: Iterable[dict],
    *,
    skip_ids: Iterable[str] = (),
) -> list[PoolItem]:
    """把原始视频 dict 列表过滤成候选池（单曲、非黑名单、去重）。"""
    skip = set(skip_ids)
    pool: list[PoolItem] = []
    seen: set[str] = set()
    for v in videos:
        vid = v.get("id") or v.get("video_id") or ""
        if not vid or vid in seen or vid in skip:
            continue
        if v.get("published_single_on_bilibili") or v.get("in_ep01_local_download"):
            continue
        channel = v.get("channel") or v.get("channel_title") or ""
        if is_blacklisted_channel(channel):
            continue
        duration = float(v.get("duration") or 0)
        category = classify_single(v.get("title") or v.get("video_title") or "", duration, v.get("category"))
        if category is None:
            continue
        seen.add(vid)
        pool.append(
            PoolItem(
                video_id=vid,
                title=v.get("title") or v.get("video_title") or "",
                category=category,
                duration=duration,
                channel=channel,
                channel_id=v.get("channel_id") or "",
                url=v.get("url") or f"https://www.youtube.com/watch?v={vid}",
                source=v.get("source") or "monitor",
            )
        )
    return pool


# CC BY 核验：实际抓取（yt-dlp/cookies/代理）在阶段2接 youtube_handler，
# 这里只定接口与缓存语义。fetcher(video_id) -> {"license": str|None, "channel": str}
LicenseFetcher = Callable[[str], dict]


def verify_license(
    video_id: str,
    fetcher: LicenseFetcher,
    cache: dict,
    *,
    expected_channel: Optional[str] = None,
    checked_at: str = "",
) -> dict:
    """核验单条 CC BY，结果写 cache；非 CC BY 由调用方标记永久跳过。

    fetcher 抛异常（网络失败）时向上抛，不缓存、不跳过——与现脚本一致。
    """
    if video_id in cache:
        return cache[video_id]
    raw = fetcher(video_id)
    lic = (raw.get("license") or "").strip()
    if lic in ("", "NA", "None"):
        lic = ""
    channel = (raw.get("channel") or "").strip()
    cc_by = lic == CC_BY_LICENSE and (
        expected_channel is None or channel == expected_channel
    )
    info = {
        "license": lic or None,
        "channel": channel,
        "cc_by": cc_by,
        "checked_at": checked_at,
    }
    cache[video_id] = info
    return info
