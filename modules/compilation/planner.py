# -*- coding: utf-8 -*-
"""选歌规划：排除已用、语言不混排、凑集、集号、剩余估算。

规则（规范第3节）：每集全中文/全英文/全中英双语，集语言由第一首决定，
异语言跳过留给后续期；合成前校验，混排报错停下。
"""

from __future__ import annotations

from typing import Iterable, Optional

from .catalog import ALLOWED_CATEGORIES, LANG_OF_CATEGORY, PoolItem

# zhuo 2026-12-20 定：每集约 30 分钟（15 首左右），28~33 分钟窗口
TARGET_S = 30 * 60
MIN_S = 28 * 60
MAX_S = 33 * 60


class MixedLanguageError(ValueError):
    """一集里混入了异语言歌曲。"""


def episode_language(items: Iterable[PoolItem]) -> Optional[str]:
    items = list(items)
    return items[0].language if items else None


def validate_plan_language(items: Iterable[PoolItem]) -> str:
    """校验不混排，返回集语言；混排抛 MixedLanguageError，空计划抛 ValueError。"""
    items = list(items)
    if not items:
        raise ValueError("空计划：没有歌曲")
    bad = [i for i in items if getattr(i, "exclusion_reason", "")
           or (hasattr(i, "category")
               and getattr(i, "category", None) not in ALLOWED_CATEGORIES)]
    if bad:
        raise MixedLanguageError(
            "含语言排除/未分类歌曲，拒绝合成: "
            + ", ".join(f"{getattr(i, 'video_id', '?')}({getattr(i, 'exclusion_reason', '') or i.language})"
                        for i in bad))
    langs = {i.language for i in items}
    if len(langs) != 1:
        raise MixedLanguageError(
            f"语言混排 {sorted(langs)}，拒绝合成（须全中文/全英文/全中英双语）"
        )
    return langs.pop()


def plan_episode(
    pool: list[PoolItem],
    *,
    used_ids: Iterable[str] = (),
    skip_ids: Iterable[str] = (),
    episode_no: int = 1,
    target_s: float = TARGET_S,
    min_s: float = MIN_S,
    max_s: float = MAX_S,
) -> Optional[dict]:
    """按池顺序凑一集。已用/永久跳过/非 CC BY（cc_by=False）一律排除。

    cc_by=None（未核验）的可入计划但记入 unverified，构建前必须核验完。
    池为空或无可用歌曲时返回 None。
    """
    used = set(used_ids)
    skip = set(skip_ids)
    items: list[PoolItem] = []
    total = 0.0
    ep_lang: Optional[str] = None
    for item in pool:
        if item.video_id in used or item.video_id in skip:
            continue
        if item.cc_by is False:
            continue
        if getattr(item, "exclusion_reason", "") \
                or item.category not in ALLOWED_CATEGORIES:
            continue
        if ep_lang is not None and item.language != ep_lang:
            continue
        if items and total >= min_s and total + item.duration > max_s:
            break
        if ep_lang is None:
            ep_lang = item.language
        items.append(item)
        total += item.duration
        if total >= target_s:
            break
    if not items:
        return None
    return {
        "episode": episode_no,
        "language": ep_lang,
        "status": "planned",
        "items": items,
        "video_ids": [i.video_id for i in items],
        "total_duration": total,
        "unverified": [i.video_id for i in items if i.cc_by is None],
    }


def _simulate_episode_count(durations: list[float], target_s, min_s, max_s) -> int:
    eps, cur = 0, 0.0
    for d in durations:
        if cur and cur >= min_s and cur + d > max_s:
            eps += 1
            cur = 0.0
        cur += d
        if cur >= target_s:
            eps += 1
            cur = 0.0
    if cur > 0:
        eps += 1
    return eps


def estimate_remaining(
    pool: list[PoolItem],
    *,
    used_ids: Iterable[str] = (),
    skip_ids: Iterable[str] = (),
    target_s: float = TARGET_S,
    min_s: float = MIN_S,
    max_s: float = MAX_S,
) -> dict:
    """剩余可做集数估算，分语言模拟（修现脚本 --plan-all 不分语言的偏差）。"""
    used = set(used_ids)
    skip = set(skip_ids)
    remaining = [
        i
        for i in pool
        if i.video_id not in used and i.video_id not in skip and i.cc_by is not False
        and not getattr(i, "exclusion_reason", "")
        and i.category in ALLOWED_CATEGORIES
    ]
    by_language: dict[str, dict] = {}
    for lang in ("中文", "英文", "中英双语"):
        items = [i for i in remaining if i.language == lang]
        by_language[lang] = {
            "videos": len(items),
            "seconds": sum(i.duration for i in items),
            "unverified_license": sum(1 for i in items if i.cc_by is None),
            "estimated_episodes": _simulate_episode_count(
                [i.duration for i in items], target_s, min_s, max_s
            ),
        }
    return {
        "pool_total_videos": len(pool),
        "remaining_videos": len(remaining),
        "remaining_seconds": sum(i.duration for i in remaining),
        "estimated_remaining_episodes": sum(
            v["estimated_episodes"] for v in by_language.values()
        ),
        "by_language": by_language,
    }


def next_episode_number(episodes: Iterable[dict]) -> int:
    """当前要处理的集号：已 built/uploading 未 published 的优先，否则下一个新集。"""
    eps = sorted(episodes, key=lambda e: int(e["episode"]))
    for ep in eps:
        if ep.get("status") in ("built", "uploading"):
            return int(ep["episode"])
    published = [int(e["episode"]) for e in eps if e.get("status") == "published"]
    return (max(published) + 1) if published else 1
