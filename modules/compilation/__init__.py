# -*- coding: utf-8 -*-
"""儿歌合集功能（阶段1：核心模块）。

作者池来自 Y2A 的 YouTube 监控配置（modules/youtube_monitor.py），
合集模块单向依赖现有模块，现有模块不反向依赖合集。
规则见《儿歌视频搬运与合集规范》：语言不混排、只用逐条核过 CC BY 的单曲。
"""

from .catalog import (
    ALLOWED_CATEGORIES,
    LANG_OF_CATEGORY,
    Author,
    PoolItem,
    classify_single,
    classify_with_reason,
    detect_language_exclusion,
    get_author_pool,
    is_blacklisted_channel,
)
from .metadata import build_metadata, build_title, douyin_caption, posting_info_text
from .planner import (
    MixedLanguageError,
    estimate_remaining,
    next_episode_number,
    plan_episode,
    validate_plan_language,
)
from .state import CompilationState

__all__ = [
    "ALLOWED_CATEGORIES",
    "LANG_OF_CATEGORY",
    "Author",
    "PoolItem",
    "classify_single",
    "classify_with_reason",
    "detect_language_exclusion",
    "get_author_pool",
    "is_blacklisted_channel",
    "build_metadata",
    "build_title",
    "douyin_caption",
    "posting_info_text",
    "MixedLanguageError",
    "estimate_remaining",
    "next_episode_number",
    "plan_episode",
    "validate_plan_language",
    "CompilationState",
]
