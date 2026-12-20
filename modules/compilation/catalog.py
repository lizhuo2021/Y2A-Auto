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
from datetime import datetime
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from modules.time_display import format_utc_as_shanghai

ALLOWED_CATEGORIES = {"Chinese single", "English single", "EN+ZH bilingual single"}
NEEDS_SUBS_CATEGORIES = {"English single"}  # 双语自带中文，不烧字幕
# 集语言三类（zhuo 2026-12-20 定）：中文集/英文集/中英双语集，互不混编
LANG_OF_CATEGORY = {
    "Chinese single": "中文",
    "English single": "英文",
    "EN+ZH bilingual single": "中英双语",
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
    r"合集|compilation|collection|full album|non-?stop|小时|hour|分钟超长|超长版|"
    r"\band more\b",
    re.IGNORECASE,
)
# 语言文字检测（入池阶段提前识别，不等合成）：
# 谚文音节 U+AC00–D7A3、谚文字母 U+1100–11FF 及兼容/扩展字母区。
_KOREAN_RE = re.compile(
    r"[\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\uac00-\ud7a3\ud7b0-\ud7ff]")
_JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9d]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff\u0500-\u052f]")
# 其他非中英文字（阿拉伯/希伯来/泰/天城/希腊/亚美尼亚/格鲁吉亚等）同样不归英文
_OTHER_SCRIPT_RE = re.compile(
    r"[\u0370-\u03ff\u0530-\u058f\u0590-\u05ff\u0600-\u06ff\u0900-\u097f"
    r"\u0e00-\u0e7f\u10a0-\u10ff\u1780-\u17ff]")
_CJK_RE = re.compile(r"[一-鿿]")
_LATIN_RE = re.compile(r"[A-Za-z]")
# 标题/简介明说韩语/日语版（无谚文/假名时也排除）
_KOREAN_TEXT_RE = re.compile(
    r"한국어|한국\s*동요|韩语|韓語|korean\s+(version|song|nursery)|in\s+korean|"
    r"en\s*[-+/&]\s*ko\b|ko\s*[-+/&]\s*en\b|english\s*[-+/&]\s*korean|"
    r"korean\s*[-+/&]\s*english", re.IGNORECASE)
_JAPANESE_TEXT_RE = re.compile(
    r"日本語|日语|japanese\s+(version|song|nursery)|in\s+japanese", re.IGNORECASE)
# 单曲时长上限（秒）：超过视为长合集，不进单曲池
MAX_SINGLE_DURATION_S = 600
# 中英双语标记：wekiz 双语单曲标题固定带「English & Chinese」
# （catalog 实测 13 首全是这个写法），另兼容双语/bilingual/Eng Chi 等。
_BILINGUAL_RE = re.compile(
    r"双语|bilingual|english\s*[-+/&]\s*chinese|chinese\s*[-+/&]\s*english|"
    r"english\s+and\s+chinese|chinese\s+and\s+english|"
    r"\beng\s*[-+/]?\s*chi\b|\ben\s*[-+/]\s*zh\b|\bzh\s*[-+/]\s*en\b|中英|英中",
    re.IGNORECASE)


def is_bilingual_text(title: str = "", description: str = "") -> bool:
    return bool(_BILINGUAL_RE.search(title or "")
                or _BILINGUAL_RE.search(description or ""))


@dataclass
class Author:
    channel_id: str
    config_id: Optional[int] = None
    config_name: str = ""
    enabled: bool = True
    last_run_time: str = ""

    @property
    def blacklisted(self) -> bool:
        return is_blacklisted_channel(self.config_name)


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
    description: str = ""
    detected_language: str = ""  # 排除类语言（韩语/日语/其他语言）
    exclusion_reason: str = ""  # 非空=语言排除，不可选
    extra: dict = field(default_factory=dict)

    @property
    def language(self) -> str:
        return LANG_OF_CATEGORY.get(self.category, self.detected_language)

    @property
    def selectable(self) -> bool:
        return self.category in ALLOWED_CATEGORIES and not self.exclusion_reason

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
            cols = {r[1] for r in conn.execute("PRAGMA table_info(monitor_history)")}
            if not cols:
                return []
            has_cfg = "config_id" in cols
            # 简介/语言元数据列若存在（未来监控扩展）一并读出供语言判定
            optional = [c for c in ("description", "video_description",
                                    "language", "audio_language",
                                    "default_audio_language", "default_language")
                        if c in cols]
            extra_cols = "".join(f", h.{c}" for c in optional)
            rows = conn.execute(
                "SELECT h.video_id, h.video_title, h.channel_title, h.duration, "
                "h.published_at, h.run_time" + extra_cols
                + (", h.config_id, c.name AS config_name, c.channel_ids "
                   "FROM monitor_history h LEFT JOIN monitor_configs c "
                   "ON c.id = h.config_id " if has_cfg else
                   ", NULL AS config_id, '' AS config_name, '' AS channel_ids "
                   "FROM monitor_history h ")
                + "ORDER BY h.run_time DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]
    finally:
        conn.close()



def parse_duration_seconds(value) -> float:
    """监控历史 duration 是 ISO8601（PT2M3S），catalog 是秒数，统一成秒。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    m = re.fullmatch(
        r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", text)
    if not m:
        return 0.0
    d, h, mi, sec = (float(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


def get_monitor_authors(db_path: Optional[str] = None) -> list[dict]:
    """监控配置全部作者（含停用/黑名单），供页面展示同步状态，不静默消失。"""
    path = db_path or _default_monitor_db_path()
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(monitor_configs)")}
        if not cols:
            return []
        def col(name, default="''"):
            return name if name in cols else f"{default} AS {name}"
        try:
            rows = conn.execute(
                "SELECT id, name, enabled, channel_ids, exclude_channel_ids, "
                + ", ".join(col(c) for c in (
                    "last_run_time", "channel_mode", "start_date", "end_date",
                    "historical_offset", "historical_progress_date"))
                + ", " + col("max_results", "0")
                + " FROM monitor_configs ORDER BY created_time DESC"
            ).fetchall()
            hist = {}
            hcols = {r[1] for r in conn.execute("PRAGMA table_info(monitor_history)")}
            if hcols and "config_id" in hcols:
                for r in conn.execute(
                        "SELECT config_id, COUNT(*) AS total, MAX(run_time) AS last_run "
                        "FROM monitor_history GROUP BY config_id"):
                    hist[r["config_id"]] = {"history_total": r["total"],
                                            "last_history_run": r["last_run"] or "",
                                            "last_run_discovered": 0}
                if "run_time" in hcols:
                    for cid, h in hist.items():
                        if h["last_history_run"]:
                            h["last_run_discovered"] = conn.execute(
                                "SELECT COUNT(*) FROM monitor_history "
                                "WHERE config_id=? AND run_time=?",
                                (cid, h["last_history_run"])).fetchone()[0]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    authors = []
    for row in rows:
        excluded = {c.strip() for c in str(row["exclude_channel_ids"] or "").split(",") if c.strip()}
        channel_ids = [c.strip() for c in str(row["channel_ids"] or "").split(",")
                       if c.strip() and c.strip() not in excluded]
        name = row["name"] or ""
        diag = dict(hist.get(row["id"], {"history_total": 0,
                                    "last_history_run": "",
                                    "last_run_discovered": 0}))
        diag["last_history_run"] = format_utc_as_shanghai(diag["last_history_run"])
        mode = row["channel_mode"] or "latest"
        hint = ""
        if mode == "historical" and not diag["last_run_discovered"]:
            hint = ("历史模式最近运行无新发现：可能 offset 已越过候选、"
                    "候选已全部在历史记录中去重、日期范围无视频，"
                    "或抓取失败（看监控日志）")
        authors.append({
            "config_id": row["id"], "name": name, "channel_ids": channel_ids,
            "enabled": bool(row["enabled"]),
            "last_run_time": format_utc_as_shanghai(row["last_run_time"] or ""),
            "blacklisted": is_blacklisted_channel(name),
            "diagnostics": {
                "channel_mode": mode,
                "start_date": row["start_date"] or "",
                "end_date": row["end_date"] or "",
                "historical_offset": row["historical_offset"] or 0,
                "historical_progress_date": row["historical_progress_date"] or "",
                "max_results": row["max_results"] or 0,
                "last_run_time": format_utc_as_shanghai(row["last_run_time"] or ""),
                **diag, "hint": hint,
            },
        })
    return authors


def is_blacklisted_channel(channel_name: str) -> bool:
    name = (channel_name or "").lower()
    return any(kw in name for kw in BLACKLISTED_CHANNEL_KEYWORDS)


def _norm_author_key(name: str) -> str:
    """作者名归一化键：小写、去空白/标点（wekiz song==wekizsong）。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (name or "").lower())


# 已知频道别名 -> 归一化键片段。catalog 存量 channel 可能是频道全称
# （Wekiz Nursery Rhymes & Songs For Children）或空，监控作者名是
# wekiz song，不归一化时按作者筛选会把存量全滤掉。
_AUTHOR_ALIASES = (
    ("wekiz", "wekiz"),
)


def normalize_author(channel: str = "", channel_id: str = "",
                     authors: Optional[list] = None) -> str:
    """把条目的 channel/channel_id 归一化为监控作者名。

    优先 channel_id 精确映射监控作者；其次归一化名相等/互为子串；
    再其次已知别名。匹配不到返回原 channel（可能为空）。
    """
    authors = authors or []
    if channel_id:
        for a in authors:
            if channel_id in (a.get("channel_ids") or []):
                return a.get("name") or channel
    key = _norm_author_key(channel)
    if key:
        for a in authors:
            akey = _norm_author_key(a.get("name") or "")
            if akey and (akey == key or akey in key or key in akey):
                return a.get("name") or channel
        for alias, fragment in _AUTHOR_ALIASES:
            if fragment in key:
                for a in authors:
                    if alias in _norm_author_key(a.get("name") or ""):
                        return a.get("name") or channel
                return "wekiz song" if alias == "wekiz" else channel
    return channel or ""



_LANGUAGE_HINT_KEYS = (
    "language", "audio_language", "default_audio_language",
    "default_language", "lang", "locale", "audioLanguage",
    "defaultAudioLanguage", "defaultLanguage",
)


def extract_language_hint(video: dict):
    """从监控/catalog dict 提取语言元数据（无则 None）。"""
    if not isinstance(video, dict):
        return None
    values = [video[k] for k in _LANGUAGE_HINT_KEYS if video.get(k)]
    return values or None


def _normalize_language_hint(hint) -> set:
    """语言元数据 -> {'ko'|'ja'|'zh'|'en'|'other'} 集合。"""
    if hint is None:
        return set()
    if isinstance(hint, dict):
        hint = [hint.get(k) for k in _LANGUAGE_HINT_KEYS if hint.get(k)] \
            or list(hint.values())
    if isinstance(hint, (list, tuple, set)):
        out = set()
        for h in hint:
            out |= _normalize_language_hint(h)
        return out
    text = str(hint).strip().lower()
    if not text:
        return set()
    # 多语言分隔（en/ko、en,ko）
    parts = re.split(r"[,;/+&|]", text)
    if len(parts) > 1:
        out = set()
        for part in parts:
            out |= _normalize_language_hint(part)
        return out
    code = re.split(r"[-_]", text)[0]
    if code in ("ko", "kor") or "korean" in text or "한국" in text or "韩" in text:
        return {"ko"}
    if code in ("ja", "jpn") or "japanese" in text or "日本" in text or "日语" in text:
        return {"ja"}
    if code in ("zh", "chi", "zho", "cmn") or "chinese" in text or "中文" in text \
            or "国语" in text or "普通话" in text:
        return {"zh"}
    if code in ("en", "eng") or "english" in text or "英文" in text:
        return {"en"}
    if re.fullmatch(r"[a-z]{2,3}", code) or text:
        return {"other"}
    return set()


def detect_language_exclusion(title: str = "", description: str = "",
                              language_hint=None):
    """提前识别非中英语言。返回 (语言标签, 排除原因) 或 None。

    韩语优先：标题或简介含谚文/明说韩语一律判韩语排除，
    即使同时有中文/英文（英韩、韩中混排都不入池）。
    语言元数据与文字检测任一指向非中英即排除（更保守者为准）。
    """
    title = title or ""
    description = description or ""
    hints = _normalize_language_hint(language_hint)
    for label, text in (("标题", title), ("简介", description)):
        if _KOREAN_RE.search(text) or _KOREAN_TEXT_RE.search(text):
            return "韩语", f"含韩语{label}已排除"
    if "ko" in hints:
        return "韩语", "语言元数据为韩语已排除"
    for label, text in (("标题", title), ("简介", description)):
        if _JAPANESE_RE.search(text) or _JAPANESE_TEXT_RE.search(text):
            return "日语", f"含日语{label}已排除"
    if "ja" in hints:
        return "日语", "语言元数据为日语已排除"
    for label, text in (("标题", title), ("简介", description)):
        if _CYRILLIC_RE.search(text):
            return "其他语言", f"含西里尔文字{label}已排除"
        if _OTHER_SCRIPT_RE.search(text):
            return "其他语言", f"含非中英文字{label}已排除"
    if "other" in hints:
        return "其他语言", "语言元数据为非中英语言已排除"
    return None


def classify_with_reason(
    title: str,
    duration: Optional[float] = None,
    category_hint: Optional[str] = None,
    description: str = "",
    language_hint=None,
) -> tuple:
    """分类并给出判定。返回 (category|None, 检测语言, 排除原因)。

    语言排除（韩/日/其他）优先于一切分类提示——catalog 误标
    English single 的韩语视频也在这里被拦下并修正。
    """
    title = title or ""
    excluded = detect_language_exclusion(title, description, language_hint)
    if excluded:
        return None, excluded[0], excluded[1]
    hints = _normalize_language_hint(language_hint)
    hint_text = str(category_hint or "")
    if re.search(r"\bko\b|korean|韩", hint_text, re.IGNORECASE):
        return None, "韩语", "分类标注为韩语已排除"
    if re.search(r"\bja\b|japanese|日语|日本語", hint_text, re.IGNORECASE):
        return None, "日语", "分类标注为日语已排除"
    # 元数据与分类提示冲突：以更保守（排除）为准
    if category_hint in ALLOWED_CATEGORIES and hints:
        cat_lang = LANG_OF_CATEGORY[category_hint]
        if cat_lang == "英文" and hints == {"zh"}:
            return None, "中文", "语言元数据与分类冲突已排除"
        if cat_lang == "中文" and hints == {"en"}:
            return None, "英文", "语言元数据与分类冲突已排除"
    if category_hint and category_hint not in ALLOWED_CATEGORIES:
        return None, "", ""  # 明确标了其他类别（合集等）
    if _COMPILATION_RE.search(title):
        return None, "", ""
    if duration is not None and duration > MAX_SINGLE_DURATION_S:
        return None, "", ""
    lowered = title.lower()
    cjk = len(_CJK_RE.findall(title))
    latin = len(_LATIN_RE.findall(title))
    # 中英双语：标题/简介带 English & Chinese、双语、Eng Chi 等标记
    # 即判双语，优先于 catalog 的英文/中文单曲提示（wekiz 双语单曲
    # 标题全英文，不认标记就会误归纯英文）。
    if is_bilingual_text(title, description) or hints == {"zh", "en"}:
        return "EN+ZH bilingual single", "中英双语", ""
    if category_hint in ALLOWED_CATEGORIES:
        return category_hint, LANG_OF_CATEGORY[category_hint], ""
    if "中文版" in title or "国语" in title or "中文儿歌" in title:
        if hints == {"en"}:
            return None, "英文", "语言元数据与标题冲突已排除"
        return "Chinese single", "中文", ""
    if "英文版" in title or "english version" in lowered:
        if hints == {"zh"}:
            return None, "中文", "语言元数据与标题冲突已排除"
        return "English single", "英文", ""
    if hints == {"zh"}:
        # 元数据说中文但标题纯英文：冲突，保守排除待确认
        if latin and not cjk:
            return None, "中文", "语言元数据与标题冲突已排除"
        return "Chinese single", "中文", ""
    if hints == {"en"}:
        if cjk and not latin:
            return None, "英文", "语言元数据与标题冲突已排除"
        if cjk and latin:
            return None, "", ""  # 中英混排标题仍待确认，不误杀双语
        return "English single", "英文", ""
    if cjk and not latin:
        return "Chinese single", "中文", ""
    if latin and not cjk:
        return "English single", "英文", ""
    # 中英混排标题（如 wekiz「中文歌名 | English Title」）无法仅凭标题定语言，
    # 需 catalog 分类或人工确认，不自动入池。
    return None, "", ""


def classify_single(
    title: str,
    duration: Optional[float] = None,
    category_hint: Optional[str] = None,
    description: str = "",
    language_hint=None,
) -> Optional[str]:
    """把一条视频分类为单曲类别；非单曲/排除项返回 None。"""
    return classify_with_reason(
        title, duration, category_hint, description, language_hint)[0]


def build_pool(
    videos: Iterable[dict],
    *,
    skip_ids: Iterable[str] = (),
) -> list[PoolItem]:
    """把原始视频 dict 列表过滤成候选池（单曲、非黑名单、去重）。

    语言排除项（韩/日/其他）保留在池中留痕：category 为空、
    selectable=False、带 exclusion_reason，规划时自动跳过。
    """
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
        duration = parse_duration_seconds(v.get("duration"))
        title = v.get("title") or v.get("video_title") or ""
        description = v.get("description") or v.get("video_description") or ""
        category, detected, reason = classify_with_reason(
            title, duration, v.get("category"), description,
            extract_language_hint(v))
        if category is None and not reason:
            continue
        seen.add(vid)
        pool.append(
            PoolItem(
                video_id=vid,
                title=title,
                category=category or "",
                duration=duration,
                channel=channel,
                channel_id=v.get("channel_id") or "",
                url=v.get("url") or f"https://www.youtube.com/watch?v={vid}",
                source=v.get("source") or "monitor",
                description=description,
                detected_language=detected,
                exclusion_reason=reason,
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


def sync_monitor_pool(state, db_path: Optional[str] = None) -> dict:
    """把监控历史发现的视频同步进 compilation_pool，返回同步报告。

    - 作者 = 监控配置全部频道；停用作者只展示不同步。
    - 黑名单作者（SSS/Pinkfong 等版权品牌）不入池，报告里明确计数，
      页面显示「已排除：版权品牌」，不静默消失，也不移除黑名单。
    - 非单曲（合集/英韩/超长/标题无法分类）仍 upsert 留痕，category 为空、
      不可选；已有 catalog 分类的保留原分类（state upsert 不降级）。
    - 已用/核验状态保留：cc_by 来自 license_cache/permanent_skip，
      used_by_episode 不被 upsert 覆盖。
    """
    authors = get_monitor_authors(db_path)
    videos = get_monitor_videos(db_path)
    cache = state.license_cache()
    skip = state.permanent_skip_ids()
    by_config: dict = {}
    for v in videos:
        by_config.setdefault(v.get("config_id"), []).append(v)

    report_authors = []
    totals = {"discovered": 0, "pooled": 0, "blocked_blacklist": 0,
              "skipped_non_single": 0, "unverified": 0,
              "verified_cc_by": 0, "non_cc_by": 0,
              "excluded_korean": 0, "excluded_other_language": 0,
              "corrected_stock": 0}
    seen_global: set[str] = set()
    for author in authors:
        entry = {**author, "discovered": 0, "pooled": 0,
                 "blocked_blacklist": 0, "skipped_non_single": 0,
                 "unverified": 0, "verified_cc_by": 0, "non_cc_by": 0,
                 "excluded_korean": 0, "excluded_other_language": 0,
                 "corrected_stock": 0, "excluded_reason": ""}
        if author["blacklisted"]:
            entry["excluded_reason"] = "已排除：版权品牌"
        elif not author["enabled"]:
            entry["excluded_reason"] = "已停用"
        items = []
        seen: set[str] = set()
        for v in by_config.get(author["config_id"], []):
            vid = v.get("video_id") or ""
            if not vid or vid in seen:
                continue
            seen.add(vid)
            entry["discovered"] += 1
            channel = v.get("channel_title") or author["name"]
            if author["blacklisted"] or is_blacklisted_channel(channel):
                entry["blocked_blacklist"] += 1
                continue
            if not author["enabled"]:
                continue
            duration = parse_duration_seconds(v.get("duration"))
            description = v.get("description") or v.get("video_description") or ""
            category, detected, reason = classify_with_reason(
                v.get("video_title") or "", duration, v.get("category"),
                description, extract_language_hint(v))
            if reason:
                entry["excluded_korean" if detected == "韩语"
                      else "excluded_other_language"] += 1
            elif category is None:
                entry["skipped_non_single"] += 1
            if vid in skip:
                cc_by = False
                entry["non_cc_by"] += 1
            elif vid in cache:
                cc_by = bool(cache[vid].get("cc_by"))
                entry["verified_cc_by" if cc_by else "non_cc_by"] += 1
            else:
                cc_by = None
                entry["unverified"] += 1
            if vid in seen_global:
                continue
            seen_global.add(vid)
            channel_ids = author["channel_ids"]
            channel = normalize_author(channel, channel_ids[0] if len(channel_ids)==1 else "", authors)
            items.append({
                "video_id": vid, "title": v.get("video_title") or "",
                "category": category or "",
                "language": detected,
                "duration": duration, "channel": channel,
                "channel_id": channel_ids[0] if len(channel_ids) == 1 else "",
                "source": "monitor", "cc_by": cc_by,
                "description": description, "exclusion_reason": reason,
                "force_classification": bool(reason),
            })
        if items:
            state.upsert_pool_items(items)
        entry["pooled"] = len(items)
        for k in totals:
            totals[k] += entry[k]
        report_authors.append(entry)

    # 监控历史里 config 已删/无配置的视频：黑名单仍拦截，其余入池留痕
    orphan = [v for cid, vs in by_config.items()
              if cid not in {a["config_id"] for a in authors} for v in vs]
    if orphan:
        entry = {"config_id": None, "name": "（监控配置已删除）", "channel_ids": [],
                 "enabled": True, "last_run_time": "", "blacklisted": False,
                 "discovered": 0, "pooled": 0, "blocked_blacklist": 0,
                 "skipped_non_single": 0, "unverified": 0,
                 "verified_cc_by": 0, "non_cc_by": 0,
                 "excluded_korean": 0, "excluded_other_language": 0,
                 "corrected_stock": 0, "excluded_reason": ""}
        items = []
        for v in orphan:
            vid = v.get("video_id") or ""
            if not vid or vid in seen_global:
                continue
            entry["discovered"] += 1
            channel = v.get("channel_title") or ""
            if is_blacklisted_channel(channel):
                entry["blocked_blacklist"] += 1
                continue
            seen_global.add(vid)
            duration = parse_duration_seconds(v.get("duration"))
            description = v.get("description") or v.get("video_description") or ""
            category, detected, reason = classify_with_reason(
                v.get("video_title") or "", duration, v.get("category"),
                description, extract_language_hint(v))
            if reason:
                entry["excluded_korean" if detected == "韩语"
                      else "excluded_other_language"] += 1
            elif category is None:
                entry["skipped_non_single"] += 1
            cc_by = False if vid in skip else (
                bool(cache[vid]["cc_by"]) if vid in cache else None)
            entry["unverified" if cc_by is None else
                  "verified_cc_by" if cc_by else "non_cc_by"] += 1
            items.append({"video_id": vid, "title": v.get("video_title") or "",
                          "category": category or "",
                          "language": detected,
                          "duration": duration, "channel": channel,
                          "channel_id": "", "source": "monitor", "cc_by": cc_by,
                          "description": description,
                          "exclusion_reason": reason,
                          "force_classification": bool(reason)})
        if items:
            state.upsert_pool_items(items)
        entry["pooled"] = len(items)
        for k in totals:
            totals[k] += entry[k]
        report_authors.append(entry)

    # 存量修正：已入池误归英文/中文的（不在本次监控历史里也算），
    # 按标题/简介重新判定并强制改类；已用/核验状态保留。
    if hasattr(state, "get_pool_items"):
        fixes = []
        for row in state.get_pool_items():
            excluded = detect_language_exclusion(
                row.get("title") or "", row.get("description") or "")
            if excluded:
                label, reason = excluded
                if not row.get("category") and row.get("language") == label \
                        and row.get("exclusion_reason") == reason:
                    continue
                fixes.append({**row, "category": "", "language": label,
                              "exclusion_reason": reason,
                              "force_classification": True})
            elif row.get("category") in ("English single", "Chinese single", "") \
                    and is_bilingual_text(row.get("title") or "",
                                          row.get("description") or "") \
                    and not _COMPILATION_RE.search(row.get("title") or "") \
                    and float(row.get("duration") or 0) <= MAX_SINGLE_DURATION_S:
                # 存量误归纯英文/中文的中英双语单曲改类（双语独立成集）
                fixes.append({**row, "category": "EN+ZH bilingual single",
                              "language": "中英双语", "exclusion_reason": "",
                              "force_classification": True})
        if fixes:
            state.upsert_pool_items(fixes)
            totals["corrected_stock"] += len(fixes)

    # 存量作者归一化：catalog 条目 channel 为空/频道全称时补监控作者名，
    # 否则选作者筛选会把存量滤掉（不选作者时很多、选 wekiz 后消失很多）。
    if hasattr(state, "get_pool_items") and hasattr(state, "update_pool_author"):
        for row in state.get_pool_items():
            # channel 为空的存量用 CC BY 核验记录里的频道名归属
            known = row.get("channel") or (cache.get(row["video_id"]) or {}).get("channel") or ""
            norm = normalize_author(known, row.get("channel_id") or "", authors)
            cid = row.get("channel_id") or ""
            if not cid:
                for a in authors:
                    if a.get("name") == norm and len(a.get("channel_ids") or []) == 1:
                        cid = a["channel_ids"][0]
            if norm and (norm != (row.get("channel") or "") or cid != (row.get("channel_id") or "")):
                state.update_pool_author(row["video_id"], norm, cid)
                totals["corrected_stock"] += 0  # 仅归一化，不计误归修正
    if hasattr(state, "refresh_used_markers"):
        state.refresh_used_markers()
    report = {"authors": report_authors, "totals": totals,
              "last_sync_at": datetime.now().astimezone().isoformat(timespec="seconds")}
    if hasattr(state, "save_sync_report"):
        state.save_sync_report(report)
    return report
