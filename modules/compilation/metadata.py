# -*- coding: utf-8 -*-
"""投稿元数据生成：标题/文件名/标签/分类/转载来源/简介/抖音文案。

格式以《儿歌视频搬运与合集规范》第3节为准，与现脚本输出一致。
"""

from __future__ import annotations

import os
from typing import Iterable, Optional

PARTITION_ID = 27  # B站 动画-综合

# 中文字幕开关：默认关（英文歌直接出英文，靠 B站 AI 字幕）；
# 设环境变量 COMPILATION_ZH_SUBTITLES=1 恢复翻译/烧录链路（代码保留）。
ZH_SUBTITLES_ENV = "COMPILATION_ZH_SUBTITLES"


def zh_subtitles_enabled(value: Optional[bool] = None) -> bool:
    """中文字幕是否处理。value 显式传入优先，否则读环境变量，默认关。"""
    if value is not None:
        return bool(value)
    return os.environ.get(ZH_SUBTITLES_ENV, "").strip().lower() in (
        "1", "true", "yes", "on")


def initial_subtitle_status(language: str,
                            zh_subtitles: Optional[bool] = None) -> str:
    """新集字幕状态：英文集开关关=skipped（不处理），开=pending；中文集 not_needed。"""
    if language != "英文":
        return "not_needed"
    return "pending" if zh_subtitles_enabled(zh_subtitles) else "skipped"


def normalize_subtitle_status(language: str, status: str,
                              zh_subtitles: Optional[bool] = None) -> str:
    """存量状态归一：开关关时英文集 pending/空 -> skipped（可投稿，如第2集）。"""
    if language == "英文" and not zh_subtitles_enabled(zh_subtitles) \
            and status in ("", "pending"):
        return "skipped"
    if language == "英文" and zh_subtitles_enabled(zh_subtitles) and not status:
        return "pending"
    return status


TAGS_EN = ["英文儿歌", "儿歌合集", "英语启蒙", "早教", "亲子"]
TAGS_EN_ZH_SUBTITLES = ["英文儿歌", "儿歌合集", "中文字幕", "英语启蒙", "早教", "亲子"]
TAGS_ZH = ["中文儿歌", "儿歌合集", "童谣", "早教", "亲子", "磨耳朵"]
TAGS_BILINGUAL = ["中英双语", "双语儿歌", "儿歌合集", "英语启蒙", "早教", "亲子"]
# 抖音最多 5 个话题，每个话题名后加空格才识别
DOUYIN_TOPICS_EN = ["#英文儿歌 ", "#英语启蒙 ", "#儿歌合集 ", "#早教 ", "#磨耳朵 "]
DOUYIN_TOPICS_ZH = ["#中文儿歌 ", "#儿歌合集 ", "#童谣 ", "#早教 ", "#磨耳朵 "]
DOUYIN_TOPICS_BILINGUAL = ["#中英双语 ", "#双语儿歌 ", "#英语启蒙 ", "#儿歌合集 ", "#磨耳朵 "]

DEFAULT_BRAND = "wekiz"  # 标题里的作者品牌名
DEFAULT_AUTHOR = "wekiz song"  # 署名/转载来源里的作者名


def fmt_ts(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def build_stem(language: str, total_seconds: float, episode_no: int, brand: str = DEFAULT_BRAND) -> str:
    """视频名/目录名/文件名前缀：分钟数=实际时长四舍五入。"""
    minutes = round(total_seconds / 60)
    return f"{language}儿歌合集｜{brand} 经典启蒙儿歌{minutes}分钟超长版 第{episode_no}集"


def build_title(language: str, total_seconds: float, episode_no: int,
                brand: str = DEFAULT_BRAND,
                zh_subtitles: Optional[bool] = None) -> str:
    """B站标题：仅中文字幕开关开时英文集加「中文字幕」后缀。"""
    title = build_stem(language, total_seconds, episode_no, brand)
    if language == "英文" and zh_subtitles_enabled(zh_subtitles):
        title += " 中文字幕"
    return title


def tags_for(language: str, zh_subtitles: Optional[bool] = None) -> list[str]:
    if language == "中英双语":
        return list(TAGS_BILINGUAL)
    if language != "英文":
        return list(TAGS_ZH)
    return list(TAGS_EN_ZH_SUBTITLES if zh_subtitles_enabled(zh_subtitles)
                else TAGS_EN)


def douyin_topics(language: str) -> list[str]:
    if language == "中英双语":
        return list(DOUYIN_TOPICS_BILINGUAL)
    return list(DOUYIN_TOPICS_EN if language == "英文" else DOUYIN_TOPICS_ZH)


def douyin_caption(title: str, language: str) -> str:
    """抖音文案：标题 + 5 个话题（每个话题后带空格，包括最后一个）。"""
    return f"{title}\n{''.join(douyin_topics(language))}"


def bili_source(author: str = DEFAULT_AUTHOR) -> str:
    """B站转载来源：必须非空（空报 21021），纯文本。"""
    author = (author or "").strip()
    if not author:
        raise ValueError("转载来源作者为空，B站会报 21021「稿件转载来源不能为空」")
    return f"{author}（CC BY授权）"


def attribution(author: str = DEFAULT_AUTHOR) -> str:
    author = (author or "").strip()
    if not author:
        raise ValueError("署名作者为空")
    return f"原视频：{author}，依 CC BY 授权转载。"


def build_chapters(items: Iterable[dict]) -> list[dict]:
    """按编排顺序算章节时间轴。items 每项需含 name、duration。"""
    chapters = []
    offset = 0.0
    for item in items:
        chapters.append(
            {
                "start": offset,
                "timestamp": fmt_ts(offset),
                "name": item["name"],
                "video_id": item.get("video_id", ""),
                "duration": float(item["duration"]),
            }
        )
        offset += float(item["duration"])
    return chapters


def build_metadata(
    *,
    episode_no: int,
    language: str,
    items: list[dict],
    author: str = DEFAULT_AUTHOR,
    brand: str = DEFAULT_BRAND,
    video_path: str = "",
    cover_path: str = "",
    cover_vertical_path: str = "",
    total_seconds: Optional[float] = None,
    zh_subtitles: Optional[bool] = None,
) -> dict:
    """组装一集 metadata（与现脚本 -metadata.json 字段兼容，另加 source）。"""
    chapters = build_chapters(items)
    total = (
        float(total_seconds)
        if total_seconds is not None
        else sum(float(i["duration"]) for i in items)
    )
    title = build_title(language, total, episode_no, brand,
                        zh_subtitles=zh_subtitles)
    stem = build_stem(language, total, episode_no, brand)
    description = (
        "\n".join(f"{c['timestamp']} {c['name']}" for c in chapters)
        + "\n\n"
        + attribution(author)
    )
    return {
        "episode": episode_no,
        "title": title,
        "stem": stem,
        "description": description,
        "language": language,
        "tags": tags_for(language, zh_subtitles=zh_subtitles),
        "partition_id": PARTITION_ID,
        "source": bili_source(author),
        "author": author,
        "video_path": video_path,
        "cover_path": cover_path,
        "cover_vertical_path": cover_vertical_path,
        "duration": total,
        "chapters": chapters,
        "video_ids": [i.get("video_id", "") for i in items],
        "douyin_caption": douyin_caption(title, language),
    }


def posting_info_text(meta: dict) -> str:
    """投稿信息.txt 内容（与现脚本格式一致）。"""
    import os

    def base(p: str) -> str:
        return os.path.basename(p) if p else ""

    return (
        f"标题：{meta['title']}\n"
        f"分类：动画-综合（分区ID {meta['partition_id']}）\n"
        f"标签：{', '.join(meta['tags'])}\n"
        f"转载来源：{meta['source']}\n"
        f"视频：{base(meta.get('video_path', ''))}\n"
        f"横版封面：{base(meta.get('cover_path', ''))}\n"
        f"竖版封面：{base(meta.get('cover_vertical_path', ''))}\n\n"
        f"简介：\n{meta['description']}\n\n"
        f"抖音文案：\n{meta['douyin_caption']}\n"
    )


def validate_metadata_edit(meta: dict, language: str = "") -> tuple[list[str], list[str]]:
    """人工编辑元数据校验，返回 (errors, warnings)。

    红线：转载来源非空、标题非空、分区为正整数、抖音话题≤5且每个话题后带空格。
    标题语言前缀不符只警告（允许人工改，如双语例外标题）。
    """
    import re

    errors: list[str] = []
    warnings: list[str] = []
    if not (meta.get("title") or "").strip():
        errors.append("标题不能为空")
    elif language and not meta["title"].strip().startswith(f"{language}儿歌合集"):
        warnings.append(f"标题未以「{language}儿歌合集」开头，与规范格式不一致（已允许人工修改）")
    if not (meta.get("source") or "").strip():
        errors.append("转载来源不能为空（B站报 21021）")
    try:
        if int(meta.get("partition_id")) <= 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("分类分区ID必须是正整数")
    if not [t for t in (meta.get("tags") or []) if str(t).strip()]:
        warnings.append("标签为空")
    caption = meta.get("douyin_caption") or ""
    topics = re.findall(r"#[^\s#]+", caption)
    if len(topics) > 5:
        errors.append(f"抖音话题 {len(topics)} 个，超过上限 5 个")
    for m in re.finditer(r"#[^\s#]+", caption):
        if m.end() >= len(caption) or caption[m.end()] != " ":
            errors.append(f"抖音话题 {m.group()} 后缺少空格，抖音无法识别")
            break
    if caption and not topics:
        warnings.append("抖音文案没有话题")
    return errors, warnings
