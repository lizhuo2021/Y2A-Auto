# -*- coding: utf-8 -*-
"""合成管线接口骨架（阶段2 实现）。

阶段2 将在这里接：youtube_handler 下载、ffmpeg_manager 合并剪辑、
subtitle_* 英文期中文字幕、bilibili_uploader 投稿。
阶段1 不假装实现，调用直接抛 NotImplementedError。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class BuildRequest:
    episode_no: int
    language: str
    video_ids: list[str]
    output_root: str = ""  # 默认 ~/Downloads/儿歌视频自媒体
    author: str = "wekiz song"
    brand: str = "wekiz"
    extra: dict = field(default_factory=dict)


@dataclass
class BuildResult:
    episode_no: int
    output_dir: str
    video_path: str
    cover_path: str
    cover_vertical_path: str
    metadata_path: str
    posting_info_path: str
    total_duration: float
    bvid: Optional[str] = None


def build_episode(request: BuildRequest) -> BuildResult:
    raise NotImplementedError("阶段2 实现：下载/ffmpeg 合并/字幕/成品五件套")


def publish_episode(episode_no: int) -> str:
    raise NotImplementedError("阶段2 实现：经 manual_review 后调 bilibili_uploader 投稿")
