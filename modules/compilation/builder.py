# -*- coding: utf-8 -*-
"""合成管线（阶段2）：下载单曲 -> ffmpeg 合并 -> 成品五件套 -> 显式投稿。

复用现有能力，不重复造：
- 下载：modules.youtube_handler.download_video_data（容器内 yt-dlp/cookies/代理沿用 config）
- ffmpeg 路径：modules.ffmpeg_manager.get_ffmpeg_path
- 投稿：modules.bilibili_uploader.BilibiliUploader（转载、source 非空）
- CC BY 核验 fetcher：容器内直接调 yt-dlp（旧脚本是 docker exec 自调用，这里去掉那层）

英文集中文字幕：开关 COMPILATION_ZH_SUBTITLES 默认关——不翻译/不烧录，
subtitle_status='skipped'，标题/标签不带「中文字幕」，靠 B站 AI 字幕；
开关开时走 subtitles.EnglishSubtitleProcessor（合并->翻译->烧录），
未注入处理器标 'pending' 并拦截投稿。字幕代码保留，可恢复。

投稿必须显式调用 publish_episode，build_episode 永不投稿。
"""

from __future__ import annotations

import glob
import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

from .catalog import LANG_OF_CATEGORY, detect_language_exclusion
from .metadata import (build_metadata, build_stem, initial_subtitle_status,
                       posting_info_text, zh_subtitles_enabled)
from .planner import validate_plan_language
from .progress import (DownloadProgressTracker, FfmpegProgressParser,
                       MonotonicProgress, clamp_percent, format_bytes)

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_ROOT = os.path.expanduser("~/Downloads/儿歌视频自媒体")


class BuildError(RuntimeError):
    pass


@dataclass
class BuildRequest:
    episode_no: int
    language: str
    items: list[dict] = field(default_factory=list)  # 每项: video_id/name|title/duration/category
    video_ids: list[str] = field(default_factory=list)  # 兼容阶段1：无 items 时按此构造
    output_root: str = ""  # 空=默认 ~/Downloads/儿歌视频自媒体（或环境变量 COMPILATION_OUTPUT_ROOT）
    work_dir: str = ""  # 中间文件目录，空=成品目录旁 .work-epNN
    author: str = "wekiz song"
    brand: str = "wekiz"
    extra: dict = field(default_factory=dict)
    # 真实进度回调 (stage, percent 0-100, detail)；routes 写 DB 供页面轮询
    progress_callback: Optional[Callable[[str, float, str], None]] = None

    def normalized_items(self) -> list[dict]:
        if self.items:
            return [dict(i) for i in self.items]
        return [{"video_id": v, "name": v, "duration": 0} for v in self.video_ids]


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
    subtitle_status: str = "not_needed"  # not_needed / skipped / pending / done
    subtitle_report: dict = field(default_factory=dict)  # 字幕覆盖/缺失记录（阶段4）
    bvid: Optional[str] = None


class SubtitleProcessor(Protocol):
    """英文集中文字幕处理器：输入编排与各单曲下载结果，返回合并后中文字幕 srt 路径或 None。"""

    def __call__(self, items: list[dict], downloads: list[dict], work_dir: str) -> Optional[str]:
        ...


@dataclass
class BuildDeps:
    """可注入依赖，便于单测用假下载/假合并。None=用真实实现。"""

    downloader: Optional[Callable[[dict], dict]] = None  # item -> {video_path, subtitles_paths, duration?}
    merger: Optional[Callable[[list[str], str], None]] = None  # (输入路径列表, 输出mp4)
    prober: Optional[Callable[[str], float]] = None  # 路径 -> 时长秒
    cover_maker: Optional[Callable[[str, str, str], None]] = None  # (视频, 横版路径, 竖版路径)
    subtitle_processor: Optional[SubtitleProcessor] = None
    # (路径, 时长) -> 是否带 wekiz 品牌片尾；None=真实抽帧检测
    outro_detector: Optional[Callable[[str, float], bool]] = None
    zh_subtitles: Optional[bool] = None  # None=读开关 COMPILATION_ZH_SUBTITLES（默认关）
    progress_callback: Optional[Callable[[str, float, str], None]] = None


# ---------------------------------------------------------------- 进度上报

# 整集进度权重：核验 0-5（routes 上报），其余阶段在此映射
# 各阶段 (起, 止)；字幕关时英文集与中文集相同，翻译占比并入下载/合并
_WEIGHTS_NO_SUBTITLE = {"download": (5, 45), "subtitle": (45, 45), "merge": (45, 95)}
_WEIGHTS_ZH_SUBTITLES = {"download": (5, 35), "subtitle": (35, 50), "merge": (50, 95)}


def _weights(language: str, zh_subtitles: bool) -> dict:
    if language == "英文" and zh_subtitles:
        return _WEIGHTS_ZH_SUBTITLES
    return _WEIGHTS_NO_SUBTITLE


def _report(cb, stage: str, percent: float, detail: str = "") -> None:
    if cb is None:
        return
    try:
        cb(stage, clamp_percent(percent), detail)
    except Exception:  # 进度上报失败不阻断合成
        logger.debug("进度上报失败", exc_info=True)


def _stage_percent(language: str, stage: str, local_percent: float,
                   zh_subtitles: bool = False) -> float:
    lo, hi = _weights(language, zh_subtitles)[stage]
    return lo + (hi - lo) * clamp_percent(local_percent) / 100


def _call_with_progress(fn, args: tuple, progress_cb):
    """依赖函数支持多一个进度回调参数就传，不支持按旧签名调用（单测假件兼容）。"""
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(*args)
    positional = [q for q in params if q.kind in
                  (q.POSITIONAL_ONLY, q.POSITIONAL_OR_KEYWORD)]
    if any(q.kind == q.VAR_POSITIONAL for q in params) or len(positional) > len(args):
        return fn(*args, progress_cb)
    return fn(*args)


# ---------------------------------------------------------------- 真实实现

def _load_config() -> dict:
    try:
        from ..config_manager import load_config

        return load_config() or {}
    except Exception:
        return {}


_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v")
_YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{3,})")


def _downloads_root() -> str:
    root = os.environ.get("COMPILATION_DOWNLOADS_ROOT")
    if root:
        return root
    try:
        from ..utils import get_app_subdir

        return get_app_subdir("downloads")
    except Exception:
        return "downloads"


def _tasks_db_path() -> str:
    path = os.environ.get("COMPILATION_TASKS_DB")
    if path:
        return path
    try:
        from ..utils import get_app_subdir

        return os.path.join(get_app_subdir("db"), "tasks.db")
    except Exception:
        return ""


def _reuse_candidates(video_id: str, downloads_root: str,
                      tasks_db_path: str) -> list[str]:
    """已下载文件候选（按优先序）：合集缓存 -> 单曲任务 -> downloads 内按 id 命名。"""
    out: list[str] = []

    def add(path):
        if path and path not in out:
            out.append(path)

    # 1) 合集自己下过的：downloads/compilation-<vid>/「歌名 [vid].<ext>」
    #    （新命名优先）或旧命名 video.<ext>；不认 video.f137.mp4 等分片
    cache_dir = os.path.join(downloads_root, f"compilation-{video_id}")
    for ext in _VIDEO_EXTS:
        for path in sorted(glob.glob(os.path.join(
                cache_dir, f"*[{glob.escape(video_id)}]{ext}"))):
            add(path)
    for ext in _VIDEO_EXTS:
        add(os.path.join(cache_dir, f"video{ext}"))
    # 2) 单曲任务下过的：tasks.db youtube_url 对上 id 的 video_path_local，
    #    以及该任务目录下的 video.<ext>
    if tasks_db_path and os.path.exists(tasks_db_path):
        try:
            conn = sqlite3.connect(f"file:{tasks_db_path}?mode=ro",
                                   uri=True, timeout=5)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
                if "youtube_url" in cols:
                    sel = "id, youtube_url" + (
                        ", video_path_local" if "video_path_local" in cols else "")
                    for row in conn.execute(f"SELECT {sel} FROM tasks"):
                        m = _YT_ID_RE.search(row[1] or "")
                        if not m or m.group(1) != video_id:
                            continue
                        if len(row) > 2:
                            add(row[2])
                        for ext in _VIDEO_EXTS:
                            add(os.path.join(downloads_root, str(row[0]),
                                             f"video{ext}"))
            finally:
                conn.close()
        except Exception:
            logger.debug("读 tasks.db 查已下载失败", exc_info=True)
    # 3) downloads 内以 video_id 命名的文件（旧脚本 raw/<vid>.mp4 等，限深 3 层）
    for pattern in (f"*{video_id}*", f"*/*{video_id}*", f"*/*/*{video_id}*"):
        for path in sorted(glob.glob(os.path.join(downloads_root, pattern))):
            if os.path.splitext(path)[1].lower() in _VIDEO_EXTS:
                add(path)
    return out


def find_reusable_download(video_id: str, expected_duration: float = 0,
                           prober=None, downloads_root: str = "",
                           tasks_db_path: str = "") -> Optional[dict]:
    """查本地已下载且完整的单曲，命中返回下载结果 dict（reused=True），否则 None。

    完整 = 文件存在、非空、ffprobe 时长 >0；编排时长已知时还要达到其
    一半以上（防半截文件探出一点时长就被当完整复用）。不完整返回 None，
    调用方走正常下载（download_video_data 会清空合集缓存目录重下）。
    """
    prober = prober or probe_duration
    root = downloads_root or _downloads_root()
    db = tasks_db_path or _tasks_db_path()
    for path in _reuse_candidates(video_id, root, db):
        try:
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                continue
            duration = float(prober(path) or 0)
        except Exception:
            continue
        if duration <= 0:
            continue
        if expected_duration and duration < float(expected_duration) * 0.5:
            continue
        subs = sorted(glob.glob(os.path.join(os.path.dirname(path), "*.srt")))
        logger.info("复用已下载 %s: %s (%.1fs)", video_id, path, duration)
        return {"video_path": path, "subtitles_paths": subs,
                "duration": duration, "reused": True,
                "file_size": os.path.getsize(path)}
    return None


def cache_filename(title: str, video_id: str, ext: str) -> str:
    """合集缓存文件名「歌名 [video_id].mp4」：一眼看出是什么视频。

    歌名清洗文件系统非法字符/控制字符、折叠空白、截断 80 字；
    清洗后为空用 video_id 兜底。
    """
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(title or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    # 歌名自带 [vid] 后缀时不重复拼
    name = re.sub(rf"\s*\[{re.escape(video_id)}\]\s*$", "", name).strip(" .")
    name = name[:80].strip(" .") or video_id
    if not ext.startswith("."):
        ext = f".{ext}"
    return f"{name} [{video_id}]{ext.lower()}"


def _rename_download_to_cache_name(item: dict, result: dict) -> dict:
    """下载产物 video.<ext> 改名为「歌名 [vid].<ext>」（字幕同步改前缀）。

    只动合集缓存目录内的文件；改名失败保留原名不阻断合成。
    单曲任务管线不改名：video.* 是其合并/字幕/封面发现的既有约定，
    全局改名风险大，合集复用单曲文件时按原名读取即可。
    """
    video_path = result.get("video_path") or ""
    if not video_path or not os.path.isfile(video_path):
        return result
    vid = item["video_id"]
    title = item.get("name") or item.get("title") or ""
    ext = os.path.splitext(video_path)[1]
    target = os.path.join(os.path.dirname(video_path),
                          cache_filename(title, vid, ext))
    if os.path.abspath(target) == os.path.abspath(video_path):
        return result
    try:
        os.replace(video_path, target)
    except OSError:
        logger.warning("缓存改名失败，保留原名 %s", video_path, exc_info=True)
        return result
    result = dict(result)
    result["video_path"] = target
    new_subs = []
    for sub in result.get("subtitles_paths") or []:
        base = os.path.basename(sub)
        if base.startswith("video."):
            renamed = os.path.join(
                os.path.dirname(sub),
                os.path.splitext(os.path.basename(target))[0] + base[len("video"):])
            try:
                os.replace(sub, renamed)
                sub = renamed
            except OSError:
                pass
        new_subs.append(sub)
    result["subtitles_paths"] = new_subs
    return result


def default_downloader(item: dict, progress_callback=None) -> dict:
    """复用 youtube_handler 下载单曲（cookies/代理/画质沿用 config）。

    先查本地已下载（合集缓存/单曲任务），完整则直接复用不重下；
    progress_callback(info dict) 透传 yt-dlp 进度（percent +
    downloaded_bytes/total_bytes[_estimate]），供页面显示大小。
    """
    vid = item["video_id"]
    reused = find_reusable_download(
        vid, expected_duration=float(item.get("duration") or 0))
    if reused:
        if progress_callback:
            size = reused.get("file_size") or 0
            progress_callback({"percent": 100, "downloaded_bytes": size,
                               "total_bytes": size, "reused": True})
        return reused
    from ..youtube_handler import download_video_data

    config = _load_config()
    ok, result = download_video_data(
        f"https://www.youtube.com/watch?v={vid}",
        task_id=f"compilation-{vid}",
        cookies_file_path=config.get("YOUTUBE_COOKIES_PATH") or None,
        progress_callback=progress_callback,
    )
    if not ok or not isinstance(result, dict) or not result.get("video_path"):
        raise BuildError(f"下载失败 {vid}: {result}")
    return _rename_download_to_cache_name(item, result)


def _ffmpeg() -> str:
    from ..ffmpeg_manager import get_ffmpeg_path

    path = get_ffmpeg_path() or shutil.which("ffmpeg")
    if not path:
        raise BuildError("找不到 ffmpeg")
    return path


def probe_duration(path: str) -> float:
    from ..ffmpeg_manager import get_ffprobe_path

    ffprobe = get_ffprobe_path() or shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    res = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=60,
    )
    try:
        return float((res.stdout or "").strip())
    except ValueError:
        return 0.0


# wekiz 单曲开头/结尾各有一段相同品牌动画（黄底红标+小狮子），实测约 7.7 秒
# （2026-12-20 抽帧核实英文 2 首+中文 1 首，场景切换点均在 7.67-7.70s）。
# 合集规则（zhuo 定）：每首保留片头作衔接，只去掉非末首的片尾，避免
# 上一首片尾+下一首片头连播两段；末首片尾保留作整集结尾。
WEKIZ_OUTRO_SECONDS = 7.7


def _frame_brand_ratios(path: str, at: float) -> Optional[tuple[float, float]]:
    """抽一帧缩小到 64x36，返回 (品牌黄占比, 品牌红占比)；失败 None。"""
    try:
        ffmpeg = _ffmpeg()
    except BuildError:
        return None
    try:
        res = subprocess.run(
            [ffmpeg, "-v", "error", "-ss", f"{max(0.0, at):.3f}", "-i", path,
             "-frames:v", "1", "-vf", "scale=64:36",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, timeout=60,
        )
    except Exception:
        return None
    raw = res.stdout or b""
    pixels = len(raw) // 3
    if res.returncode != 0 or pixels == 0:
        return None
    yellow = red = 0
    for i in range(0, pixels * 3, 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        if r > 200 and 130 < g < 210 and b < 90:
            yellow += 1
        elif r > 170 and g < 80 and b < 80:
            red += 1
    return yellow / pixels, red / pixels


def detect_wekiz_outro(path: str, duration: float) -> bool:
    """末尾两帧（-3s、-1s）都是黄底红标才判定带品牌片尾。

    实测样本两处黄占比 0.70-0.81、红占比约 0.08；正文帧黄占比接近 0。
    检测失败/不像品牌帧一律不裁，宁可多播一段也不误裁正文。
    """
    if not duration or duration <= WEKIZ_OUTRO_SECONDS + 5:
        return False
    for at in (duration - 3.0, duration - 1.0):
        ratios = _frame_brand_ratios(path, at)
        if ratios is None:
            return False
        yellow, red = ratios
        if yellow < 0.55 or red < 0.03:
            return False
    return True


def outro_trims(items: list[dict], downloads: list[dict], detector) -> list[float]:
    """每首要裁掉的片尾秒数：只有非末首且检测到品牌片尾才裁 7.7 秒。"""
    return [tail for _head, tail in plan_trims(items, downloads, detector)]


def plan_trims(items: list[dict], downloads: list[dict],
               detector) -> list[tuple[float, float]]:
    """每首 (片头裁秒, 片尾裁秒)：手动设置优先，未设置走自动规则。

    item.trim_start / trim_end 为 None（页面弹窗留空=自动）时：
    片头不裁；片尾非末首且检测到品牌帧裁 7.7 秒，末首保留。
    手动填了数字（含 0=不裁）就按数字裁，不再自动检测叠加。
    页面预设（去品牌片头/片尾/头尾都去/不修剪）就是往这两个字段填
    7.7/0 的快捷方式，填完仍可改数字。
    """
    trims = []
    for idx, (item, dl) in enumerate(zip(items, downloads)):
        manual_head = item.get("trim_start")
        manual_tail = item.get("trim_end")
        head = float(manual_head) if manual_head is not None else 0.0
        if manual_tail is not None:
            tail = float(manual_tail)
        elif idx < len(items) - 1:
            tail = 0.0
            duration = float(item.get("duration") or 0)
            try:
                if detector(dl["video_path"], duration):
                    tail = WEKIZ_OUTRO_SECONDS
            except Exception:
                logger.warning("品牌片尾检测失败，不裁 %s",
                               item.get("video_id"), exc_info=True)
        else:
            tail = 0.0
        duration = float(item.get("duration") or 0)
        if head < 0 or tail < 0 or (duration and head + tail >= duration - 1):
            raise BuildError(
                f"修剪设置不合理《{item.get('name') or item.get('video_id')}》："
                f"片头裁 {head}s + 片尾裁 {tail}s，歌曲时长 {duration:.0f}s，"
                "保留段至少 1 秒")
        trims.append((head, tail))
    return trims


def _merge_filter_graph(segments: list) -> str:
    """concat 滤镜图；segments[i] 是 (start, end) 保留区间（秒，None=到边），
    也兼容旧写法 float/None（只裁片尾到该秒）。"""
    parts = []
    for i, seg in enumerate(segments):
        if isinstance(seg, (tuple, list)):
            start, end = seg
        else:
            start, end = None, seg
        bounds = []
        if start:
            bounds.append(f"start={float(start):.3f}")
        if end:
            bounds.append(f"end={float(end):.3f}")
        bound = ":".join(bounds)
        vtrim = f"trim={bound},setpts=PTS-STARTPTS," if bound else ""
        atrim = f"atrim={bound},asetpts=PTS-STARTPTS," if bound else ""
        parts.append(
            f"[{i}:v]{vtrim}scale=1920:1080:force_original_aspect_ratio=decrease,"
            f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30,setsar=1[v{i}];"
            f"[{i}:a]{atrim}aresample=48000[a{i}]"
        )
    concat_in = "".join(f"[v{i}][a{i}]" for i in range(len(segments)))
    return ";".join(parts) + f";{concat_in}concat=n={len(segments)}:v=1:a=1[vout][aout]"


def merge_videos(inputs: list[str], output: str, subtitle_srt: Optional[str] = None,
                 progress_callback=None, total_duration: float = 0,
                 trims: Optional[list] = None) -> None:
    """ffmpeg 合并：统一 1920x1080（16:9 不变形，黑边填充）、30fps、H.264/AAC，顺序=输入顺序。

    trims 与 inputs 等长：第 i 首 (片头裁秒, 片尾裁秒)，也兼容单个
    float（只裁片尾）；0=不裁。
    progress_callback(percent 0-100) 来自 ffmpeg -progress 的 out_time/总时长；
    带 subtitle_srt 时同一次编码完成烧录，进度即烧录进度。
    """
    ffmpeg = _ffmpeg()
    cmd = [ffmpeg, "-y"]
    for p in inputs:
        cmd += ["-i", p]
    trims = list(trims or [])
    segments: list[tuple[Optional[float], Optional[float]]] = []
    for i, p in enumerate(inputs):
        trim = trims[i] if i < len(trims) else 0.0
        if isinstance(trim, (tuple, list)):
            head, tail = float(trim[0] or 0), float(trim[1] or 0)
        else:
            head, tail = 0.0, float(trim or 0)
        end = probe_duration(p) - tail if tail > 0 else 0.0
        segments.append((head if head > 0 else None,
                         end if end > 0 else None))
    graph = _merge_filter_graph(segments)
    if subtitle_srt:
        esc = subtitle_srt.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        # 烧录中文字幕：字体用 fonts/ 内置（与 task_manager 一致 fontsdir=fonts，
        # 字体名沿用 config SUBTITLE_FONT_NAME）
        font = os.path.splitext(os.path.basename(
            str(_load_config().get("SUBTITLE_FONT_NAME") or "NotoSansCJKsc-Regular.otf")))[0]
        style = f"FontName={font},FontSize=20,Outline=2,Shadow=1,MarginV=36,Alignment=2"
        graph += (f";[vout]subtitles='{esc}':fontsdir=fonts:charenc=UTF-8"
                  f":force_style='{style}'[vsub]")
        vmap = "[vsub]"
    else:
        vmap = "[vout]"
    cmd += ["-filter_complex", graph, "-map", vmap, "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats", output]
    if not total_duration:
        total_duration = sum(probe_duration(p) for p in inputs)
    parser = FfmpegProgressParser(total_duration)
    # stderr 落临时文件，避免管道塞满死锁；stdout 逐行解析 -progress
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err_f:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_f,
                                text=True, encoding="utf-8", errors="replace")
        killer = threading.Timer(7200, proc.kill)
        killer.daemon = True
        killer.start()
        try:
            for line in proc.stdout:
                percent = parser.feed(line)
                if percent is not None and progress_callback:
                    try:
                        progress_callback(percent)
                    except Exception:
                        logger.debug("ffmpeg 进度上报失败", exc_info=True)
            proc.wait()
        finally:
            killer.cancel()
            if proc.stdout:
                proc.stdout.close()
        err_f.seek(0)
        stderr = err_f.read()
    if proc.returncode != 0 or not os.path.exists(output):
        raise BuildError(f"ffmpeg 合并失败: {(stderr or '')[-800:]}")


def make_placeholder_covers(video_path: str, cover_path: str, cover_vertical_path: str) -> None:
    """抽帧兜底封面（横 4:3 / 竖 3:4 直接裁切生成，不拉伸）。
    正式 AI 模板封面由 Agent 生成后替换，见规范第4节。"""
    ffmpeg = _ffmpeg()
    seek = min(5.0, max(0.0, probe_duration(video_path) / 2))
    for out, w, h in ((cover_path, 1600, 1200), (cover_vertical_path, 1200, 1600)):
        res = subprocess.run(
            [ffmpeg, "-y", "-ss", str(seek), "-i", video_path, "-frames:v", "1",
             "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}",
             "-q:v", "2", out],
            capture_output=True, text=True, timeout=120,
        )
        if res.returncode != 0 or not os.path.exists(out):
            raise BuildError(f"封面生成失败 {out}: {(res.stderr or '')[-400:]}")


def make_license_fetcher() -> Callable[[str], dict]:
    """CC BY 核验 fetcher：容器内直接调 yt-dlp（cookies/代理沿用 config），
    供 catalog.verify_license 注入。网络失败抛异常（不缓存、不跳过）。"""
    def fetch(video_id: str) -> dict:
        from ..youtube_handler import _find_yt_dlp_command, build_proxy_url

        config = _load_config()
        cmd = list(_find_yt_dlp_command(logger))
        proxy = build_proxy_url(config)
        if proxy:
            cmd += ["--proxy", proxy]
        cookies = config.get("YOUTUBE_COOKIES_PATH")
        if cookies and os.path.exists(cookies):
            cmd += ["--cookies", cookies]
        cmd += ["--skip-download", "--no-warnings",
                "--print", "%(license)s\t%(channel)s\t%(upload_date)s\t%(duration)s",
                f"https://www.youtube.com/watch?v={video_id}"]
        last_err = ""
        for _ in range(3):
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            out = (res.stdout or "").strip().splitlines()
            if res.returncode == 0 and out:
                parts = out[-1].split("\t") + ["", "", "", ""]
                return {"license": parts[0].strip(), "channel": parts[1].strip(),
                        "upload_date": parts[2].strip()}
            last_err = (res.stderr or res.stdout or "").strip()[-500:]
        raise BuildError(f"无法核实 {video_id} 的授权（网络/yt-dlp 失败）: {last_err}")

    return fetch


# ---------------------------------------------------------------- 字幕工具

_SRT_TIME_RE = re.compile(r"(\d+):(\d+):(\d+),(\d+)\s*-->\s*(\d+):(\d+):(\d+),(\d+)")


def _srt_ts(h, m, s, ms) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def _fmt_srt_ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def merge_srt_with_offsets(parts: list[tuple[str, float]]) -> str:
    """把多首单曲 srt 按各自在合集中的起始偏移合并成一份 srt 文本。"""
    blocks: list[tuple[float, str]] = []
    for path, offset in parts:
        if not path or not os.path.exists(path):
            continue
        text = open(path, encoding="utf-8", errors="replace").read()
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = [l for l in block.splitlines() if l.strip()]
            if len(lines) < 2:
                continue
            m = next(( _SRT_TIME_RE.search(l) for l in lines if "-->" in l), None)
            if not m:
                continue
            start = _srt_ts(*m.groups()[:4]) + offset
            end = _srt_ts(*m.groups()[4:]) + offset
            body = "\n".join(l for l in lines if "-->" not in l and not l.strip().isdigit())
            if body.strip():
                blocks.append((start, f"{_fmt_srt_ts(start)} --> {_fmt_srt_ts(end)}\n{body}"))
    blocks.sort(key=lambda b: b[0])
    return "\n\n".join(f"{i+1}\n{b}" for i, (_, b) in enumerate(blocks)) + "\n"


# ---------------------------------------------------------------- 主流程

def _output_root(request: BuildRequest) -> str:
    return (request.output_root
            or os.environ.get("COMPILATION_OUTPUT_ROOT")
            or DEFAULT_OUTPUT_ROOT)


def build_episode(request: BuildRequest, deps: Optional[BuildDeps] = None) -> BuildResult:
    """合成一集，产出成品五件套。永不投稿。"""
    deps = deps or BuildDeps()
    items = request.normalized_items()
    if not items:
        raise BuildError("空编排：没有歌曲")

    # 语言不混排校验（有 category 时按 category 定语言）
    class _I:
        def __init__(self, d):
            self.video_id = d.get("video_id") or d.get("id", "")
            excluded = detect_language_exclusion(
                d.get("title") or d.get("name") or "",
                d.get("description") or "")
            self.exclusion_reason = d.get("exclusion_reason") or (
                excluded[1] if excluded else "")
            self.category = "" if self.exclusion_reason else d.get("category", "")
            self.language = excluded[0] if excluded else LANG_OF_CATEGORY.get(
                d.get("category"), request.language)
    language = validate_plan_language([_I(i) for i in items])
    if language != request.language:
        raise BuildError(f"集语言不一致：编排为{language}，请求为{request.language}")

    zh_subtitles = zh_subtitles_enabled(deps.zh_subtitles)
    downloader = deps.downloader or default_downloader
    prober = deps.prober or probe_duration
    raw_cb = deps.progress_callback or request.progress_callback
    # 同一次构建进度只增不减（yt-dlp 多流/重试百分比重置不倒退）
    cb = MonotonicProgress(raw_cb) if raw_cb else None
    n = len(items)

    downloads = []
    for idx, item in enumerate(items):
        name = item.get("name") or item.get("title") or item.get("video_id", "")
        detail = f"下载第{idx + 1}/{n}首 {name}"
        _report(cb, "download",
                _stage_percent(language, "download", idx / n * 100, zh_subtitles), detail)

        tracker = DownloadProgressTracker()

        def _dl_progress(info, idx=idx, detail=detail, tracker=tracker):
            # yt-dlp 视频流/音频流各 0-100，映射成单首 0-100 不重置；
            # 详情带已下载/总大小，如「下载第1/12首 歌名 视频流 12.3MB/45.6MB (27%)」
            song_percent, size_text = tracker.feed(info)
            _report(cb, "download", _stage_percent(
                language, "download", (idx + song_percent / 100) / n * 100,
                zh_subtitles),
                f"{detail} {size_text}" if size_text else detail)

        dl = _call_with_progress(downloader, (item,), _dl_progress)
        if not dl.get("video_path") or not os.path.exists(dl["video_path"]):
            raise BuildError(f"下载产物不存在 {item.get('video_id')}: {dl}")
        downloads.append(dl)
        # 章节时长以实际文件为准（探测不到才用编排时长）
        actual = prober(dl["video_path"]) or float(item.get("duration") or 0)
        item["duration"] = actual
        item.setdefault("name", item.get("title") or item.get("video_id", ""))
        try:
            size_text = format_bytes(
                dl.get("file_size") or os.path.getsize(dl["video_path"]))
        except OSError:
            size_text = ""
        size_suffix = f"（{size_text}）" if size_text else ""
        _report(cb, "download",
                _stage_percent(language, "download", (idx + 1) / n * 100, zh_subtitles),
                f"复用已下载 {idx + 1}/{n} 首 {name}{size_suffix}"
                if dl.get("reused")
                else f"已下载 {idx + 1}/{n} 首 {name}{size_suffix}")

    # 片头/片尾修剪：页面弹窗手动设置（trim_start/trim_end，含预设填的
    # 7.7/0）优先；未设置走自动规则——片头保留作衔接，非末首检测到
    # wekiz 品牌片尾裁 7.7 秒，末首片尾保留。时长/章节/字幕偏移都按
    # 裁后时长算（item duration 改成裁后值，编排原时长不回写 DB）。
    detector = (deps.outro_detector or detect_wekiz_outro) \
        if "wekiz" in f"{request.brand} {request.author}".lower() \
        else (lambda path, duration: False)
    trims = plan_trims(items, downloads, detector)
    for item, (head, tail) in zip(items, trims):
        if head or tail:
            item["duration"] = max(0.0, float(item["duration"]) - head - tail)
            item["trim_start_applied"] = head
            item["trim_end_applied"] = tail
            if tail:
                item["outro_trimmed"] = tail
    if any(head or tail for head, tail in trims):
        logger.info("修剪：%s", [(h, t) for h, t in trims if h or t])

    total = sum(float(i["duration"]) for i in items)
    stem = build_stem(language, total, request.episode_no, request.brand)
    output_dir = os.path.join(_output_root(request), stem)
    os.makedirs(output_dir, exist_ok=True)
    work_dir = request.work_dir or os.path.join(output_dir, ".work")
    os.makedirs(work_dir, exist_ok=True)

    # 英文集中文字幕：开关关=跳过翻译/烧录（skipped）；开=可插拔处理器，未注入 pending
    subtitle_srt = None
    subtitle_status = initial_subtitle_status(language, zh_subtitles)
    subtitle_report: dict = {}
    if language == "英文" and zh_subtitles:
        if deps.subtitle_processor is not None:
            _report(cb, "subtitle",
                    _stage_percent(language, "subtitle", 0, zh_subtitles),
                    "准备字幕翻译")

            def _sub_progress(percent, detail="翻译字幕"):
                _report(cb, "subtitle",
                        _stage_percent(language, "subtitle", percent, zh_subtitles),
                        detail)

            subtitle_srt = _call_with_progress(
                deps.subtitle_processor, (items, downloads, work_dir), _sub_progress)
            subtitle_report = dict(getattr(deps.subtitle_processor, "last_report", {}) or {})
            if subtitle_srt and os.path.exists(subtitle_srt):
                subtitle_status = "done"
            else:
                subtitle_srt = None

    video_path = os.path.join(output_dir, f"{stem}.mp4")
    inputs = [d["video_path"] for d in downloads]
    merge_stage = "merge_burn" if subtitle_srt else "merge"
    merge_detail = ("合并并烧录中文字幕" if subtitle_srt else "合并视频")
    _report(cb, merge_stage,
            _stage_percent(language, "merge", 0, zh_subtitles), merge_detail)

    def _merge_progress(percent):
        _report(cb, merge_stage,
                _stage_percent(language, "merge", percent, zh_subtitles),
                f"{merge_detail} {clamp_percent(percent):.0f}%")

    if deps.merger is not None:
        # 注入的合并器支持 trims 参数才传（旧签名假件兼容）
        try:
            accepts_trims = "trims" in inspect.signature(deps.merger).parameters
        except (TypeError, ValueError):
            accepts_trims = False
        if accepts_trims:
            deps.merger(inputs, video_path, trims=trims)
        else:
            _call_with_progress(deps.merger, (inputs, video_path), _merge_progress)
    else:
        merge_videos(inputs, video_path, subtitle_srt=subtitle_srt,
                     progress_callback=_merge_progress, total_duration=total,
                     trims=trims)
    _report(cb, merge_stage,
            _stage_percent(language, "merge", 100, zh_subtitles), "合并完成")
    if not os.path.exists(video_path):
        raise BuildError(f"合成产物不存在: {video_path}")

    _report(cb, "finalize", 96, "生成封面")
    cover_path = os.path.join(output_dir, f"{stem}-横版封面.jpg")
    cover_vertical_path = os.path.join(output_dir, f"{stem}-竖版封面.jpg")
    (deps.cover_maker or make_placeholder_covers)(video_path, cover_path, cover_vertical_path)

    _report(cb, "finalize", 98, "生成投稿信息")
    meta = build_metadata(
        episode_no=request.episode_no, language=language, items=items,
        author=request.author, brand=request.brand,
        video_path=video_path, cover_path=cover_path,
        cover_vertical_path=cover_vertical_path, total_seconds=total,
        zh_subtitles=zh_subtitles,
    )
    meta["subtitle_status"] = subtitle_status
    if any(tail for _head, tail in trims):
        meta["outro_trimmed_tracks"] = sum(1 for _h, tail in trims if tail)
    if any(head for head, _tail in trims):
        meta["head_trimmed_tracks"] = sum(1 for head, _t in trims if head)
    if subtitle_srt and os.path.exists(subtitle_srt):
        # 中文字幕文本落成品目录，页面可查看/核对（五件套之外）
        zh_copy = os.path.join(output_dir, f"{stem}-中文字幕.srt")
        shutil.copyfile(subtitle_srt, zh_copy)
        meta["subtitle_path"] = zh_copy
    if subtitle_report:
        meta["subtitle_report"] = subtitle_report
    metadata_path = os.path.join(output_dir, f"{stem}-metadata.json")
    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    posting_info_path = os.path.join(output_dir, f"{stem}-投稿信息.txt")
    with open(posting_info_path, "w", encoding="utf-8") as f:
        f.write(posting_info_text(meta))

    _report(cb, "done", 100, "合成完成")
    return BuildResult(
        episode_no=request.episode_no, output_dir=output_dir,
        video_path=video_path, cover_path=cover_path,
        cover_vertical_path=cover_vertical_path, metadata_path=metadata_path,
        posting_info_path=posting_info_path, total_duration=total,
        subtitle_status=subtitle_status,
        subtitle_report=subtitle_report,
    )


def publish_episode(metadata_path: str, *, uploader=None, cookie_file: str = "",
                    progress_callback=None) -> str:
    """显式投稿：读成品 metadata.json，调 BilibiliUploader，返回 BV 号。

    bilibili_uploader.upload_video 的 youtube_url 参数即转载 source；
    合集传纯文本来源（如「wekiz song（CC BY授权）」），非空校验在 metadata 层已做。
    """
    with open(metadata_path, encoding="utf-8") as f:
        meta = json.load(f)
    if not (meta.get("source") or "").strip():
        raise BuildError("转载来源为空，拒绝投稿（B站报 21021）")
    # 开关关时 pending 是存量状态（已迁移 skipped），不拦截；开关开才拦
    if zh_subtitles_enabled() and meta.get("language") == "英文" \
            and meta.get("subtitle_status") == "pending":
        raise BuildError("英文集中文字幕未完成（subtitle_status=pending），拒绝投稿")
    if uploader is None:
        from ..bilibili_uploader import BilibiliUploader

        config = _load_config()
        cookie_file = cookie_file or config.get("BILIBILI_COOKIES_PATH") or "cookies/bili_cookies.json"
        uploader = BilibiliUploader(cookie_file)
    upload_kwargs = dict(
        video_file_path=meta["video_path"],
        cover_file_path=meta["cover_path"],
        title=meta["title"],
        description=meta["description"],
        tags=meta["tags"],
        partition_id=meta["partition_id"],
        youtube_url=meta["source"],
        task_id=f"compilation-ep{meta.get('episode')}",
    )
    if progress_callback is not None:
        # BilibiliUploader 支持 progress_callback（文本百分比）；注入的
        # 假 uploader 若不支持该参数就不传，避免 TypeError 误判投稿失败。
        try:
            params = inspect.signature(uploader.upload_video).parameters
            accepts = ("progress_callback" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in params.values()))
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            upload_kwargs["progress_callback"] = progress_callback
    ok, result = uploader.upload_video(**upload_kwargs)
    if not ok:
        raise BuildError(f"投稿失败: {result}")
    if isinstance(result, dict):
        return result.get("bvid") or result.get("aid") or ""
    return str(result or "")
