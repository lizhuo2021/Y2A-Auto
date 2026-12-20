# -*- coding: utf-8 -*-
"""英文集中文字幕链路（阶段4）：英文字幕偏移合并 -> 翻译 -> 烧录。

链路：
1. 从每首单曲下载结果的 subtitles_paths 里挑英文字幕（yt-dlp --convert-subs srt，
   文件名形如 video.en.srt / video.en-orig.srt；人工字幕优先于自动字幕）。
   注意：下载字幕受 config 的 YOUTUBE_AUTO_GENERATED_SUBTITLES_ENABLED 控制，
   关着时 subtitles_paths 为空，见 youtube_handler._build_subtitle_download_args。
2. builder.merge_srt_with_offsets 按章节起始偏移合并成整集英文 srt。
3. 复用 modules.subtitle_translator.create_translator_from_config 翻译
   （SUBTITLE_OPENAI_* 配置，zhuo 现配置为 DeepSeek；不新造 key 配置）。
4. 返回中文 srt 路径，builder.merge_videos 用 subtitles 滤镜烧录
   （fontsdir=fonts + force_style 字体沿用 SUBTITLE_FONT_NAME）。

无英文字幕的歌曲：跳过该首字幕并记录在 last_report['missing']（一首缺字幕
不该毁掉整集 30 分钟合成）；但整集一首英文字幕都没有时抛 BuildError，
绝不把无字幕标成 done。翻译器未配置（无 key）/翻译失败/译文无中文，
同样抛 BuildError 明确报错，不假装完成。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# 人工英文字幕 > 自动英文字幕(en-orig) > 其他 en 变体
_EN_PATTERNS = (
    re.compile(r"\.en\.srt$", re.I),
    re.compile(r"\.en-orig\.srt$", re.I),
    re.compile(r"\.en[-.][^.]+\.srt$", re.I),
)


def pick_english_srt(subtitles_paths) -> Optional[str]:
    paths = [p for p in (subtitles_paths or []) if p and os.path.exists(p)]
    for pat in _EN_PATTERNS:
        for p in paths:
            if pat.search(os.path.basename(p)):
                return p
    return None


class EnglishSubtitleProcessor:
    """builder.SubtitleProcessor 的具体实现。

    translator 可注入（单测假翻译器）：(英文srt路径, 中文srt路径) -> bool。
    None 时用 subtitle_translator.create_translator_from_config(现有 config)。
    """

    def __init__(self, translator: Optional[Callable[[str, str], bool]] = None,
                 config: Optional[dict] = None, task_id: str = "compilation"):
        self._translator = translator
        self._config = config
        self._task_id = task_id
        self.last_report: dict = {}

    def _translate(self, src: str, dst: str) -> bool:
        if self._translator is not None:
            return bool(self._translator(src, dst))
        from ..subtitle_translator import create_translator_from_config
        from .builder import BuildError, _load_config

        config = self._config if self._config is not None else _load_config()
        translator = create_translator_from_config(config, self._task_id)
        if translator is None:
            raise BuildError(
                "字幕翻译器未配置（SUBTITLE_OPENAI_API_KEY/OPENAI_API_KEY 为空），"
                "英文集无法生成中文字幕")
        return bool(translator.translate_file(src, dst))

    def __call__(self, items: list[dict], downloads: list[dict],
                 work_dir: str, progress_callback=None) -> Optional[str]:
        """progress_callback(percent 0-100, detail)：逐首翻译上报。"""
        from .builder import BuildError, merge_srt_with_offsets

        def report(percent, detail):
            if progress_callback:
                try:
                    progress_callback(percent, detail)
                except Exception:
                    logger.debug("字幕进度上报失败", exc_info=True)

        parts: list[tuple[str, float, dict]] = []
        missing: list[str] = []
        offset = 0.0
        for item, dl in zip(items, downloads):
            srt = pick_english_srt(dl.get("subtitles_paths"))
            if srt:
                # 片头修剪后字幕整体前移裁掉的秒数，与画面对齐
                head_trim = float(item.get("trim_start_applied")
                                  or item.get("trim_start") or 0)
                parts.append((srt, offset - head_trim, item))
            else:
                missing.append(item.get("video_id") or item.get("name") or "?")
            offset += float(item.get("duration") or 0)
        self.last_report = {
            "total_tracks": len(items),
            "with_subtitle": len(parts),
            "missing": missing,
        }
        if missing:
            logger.warning("以下歌曲无英文字幕，跳过其字幕: %s", missing)
        if not parts:
            raise BuildError(
                "整集无任何英文字幕（检查 YOUTUBE_AUTO_GENERATED_SUBTITLES_ENABLED "
                "是否开启、原视频是否有英文字幕），拒绝标字幕完成")

        os.makedirs(work_dir, exist_ok=True)
        en_path = os.path.join(work_dir, "subtitles-en.srt")
        zh_path = os.path.join(work_dir, "subtitles-zh.srt")
        merged = merge_srt_with_offsets([(p, o) for p, o, _ in parts])
        if "-->" not in merged:
            raise BuildError("英文字幕合并后为空（字幕文件无有效条目）")
        with open(en_path, "w", encoding="utf-8") as f:
            f.write(merged)

        # 逐首翻译（每首完成上报进度，长翻译不再像卡死）；译文按偏移合并
        zh_parts: list[tuple[str, float]] = []
        for idx, (srt, offset, item) in enumerate(parts):
            name = item.get("name") or item.get("title") or item.get("video_id", "")
            report(idx / len(parts) * 100,
                   f"翻译字幕第{idx + 1}/{len(parts)}首 {name}")
            part_zh = os.path.join(work_dir, f"subtitles-zh-part{idx + 1}.srt")
            if not self._translate(srt, part_zh):
                raise BuildError(
                    f"字幕翻译失败（第{idx + 1}首 {name}，"
                    "subtitle_translator 返回 False），见日志")
            if not os.path.exists(part_zh) or os.path.getsize(part_zh) == 0:
                raise BuildError(f"字幕翻译无产物（第{idx + 1}首 {name}）")
            zh_parts.append((part_zh, offset))
            report((idx + 1) / len(parts) * 100,
                   f"已翻译字幕 {idx + 1}/{len(parts)} 首")
        with open(zh_path, "w", encoding="utf-8") as f:
            f.write(merge_srt_with_offsets(zh_parts))
        if os.path.getsize(zh_path) == 0:
            raise BuildError("字幕翻译无产物")
        self.last_report["translated_tracks"] = len(zh_parts)
        text = open(zh_path, encoding="utf-8", errors="replace").read()
        if not re.search(r"[\u4e00-\u9fff]", text):
            raise BuildError("译文字幕不含中文，判定翻译失败")
        self.last_report["en_srt"] = en_path
        self.last_report["zh_srt"] = zh_path
        return zh_path
