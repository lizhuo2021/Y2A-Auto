# -*- coding: utf-8 -*-
"""视频合成页面与 JSON API（阶段3）。

最小侵入：Flask Blueprint，app.py 只注册；登录校验复用 app 传入的
login_required 装饰器（未传入时按相同规则自校验：启用密码保护且未登录
则跳登录页）。

合成动作偏差说明：现有 task_manager 是单曲搬运管线（add_task 只收
YouTube URL、状态机固定为下载/字幕/审核/上传），把合集塞进去要改
10125 行大文件多处；本阶段用后台线程执行合成 + 页面轮询集状态，
built 后在本页确认投稿信息再投稿（承担 manual_review 的确认角色），
不硬改 task_manager。
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
import threading
import time
from functools import wraps
from typing import Callable, Optional

from flask import Blueprint, jsonify, redirect, render_template, request, send_file, session, url_for

from .builder import (WEKIZ_OUTRO_SECONDS, BuildDeps, BuildRequest, build_episode,
                      make_license_fetcher, make_placeholder_covers, publish_episode)
from .subtitles import EnglishSubtitleProcessor
from .catalog import (ALLOWED_CATEGORIES, build_pool,
                      detect_language_exclusion, get_author_pool, get_monitor_authors,
                      is_bilingual_text, normalize_author,
                      get_monitor_videos, sync_monitor_pool, verify_license)
from .cover import COVER_SIZES, CoverSizeError, validate_cover_size
from .metadata import (build_metadata, build_title, initial_subtitle_status,
                       normalize_subtitle_status, posting_info_text,
                       validate_metadata_edit, zh_subtitles_enabled)
from .progress import annotate_stall
from .planner import MixedLanguageError, next_episode_number, plan_episode, validate_plan_language
from .state import CompilationState
from .task_sync import sync_episode_task

_jobs: dict[int, dict] = {}
_jobs_lock = threading.Lock()
# 每集投稿并发锁：同一集同时只允许一个投稿请求进入校验/上传，
# 重复点击或并发请求直接 409，不会重复调上传器。
_publish_locks: dict[int, threading.Lock] = {}
_publish_locks_guard = threading.Lock()


def _publish_lock(ep_no: int) -> threading.Lock:
    with _publish_locks_guard:
        return _publish_locks.setdefault(int(ep_no), threading.Lock())


def _parse_trim(value):
    """修剪秒数：None/空=自动，数字（含 0）=手动；非法抛 ValueError。"""
    if value is None or value == "":
        return None
    seconds = float(value)
    if seconds < 0:
        raise ValueError("修剪秒数不能为负")
    return seconds


def _effective_duration(duration: float, trim_start, trim_end,
                        is_last: bool) -> float:
    """编排预览时长：手动修剪按数字，未设置片尾按自动规则估算
    （非末首去品牌片尾 7.7 秒；合成时检测不到品牌帧则不裁，
    成品时长以实际为准）。"""
    head = float(trim_start) if trim_start is not None else 0.0
    if trim_end is not None:
        tail = float(trim_end)
    else:
        tail = 0.0 if is_last else WEKIZ_OUTRO_SECONDS
    return max(0.0, float(duration or 0) - head - tail)


def _default_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        try:
            from ..config_manager import load_config

            config = load_config() or {}
        except Exception:
            config = {}
        if config.get("password_protection_enabled") and "logged_in" not in session:
            if request.path.startswith("/compilation/api/"):
                return jsonify({"success": False, "message": "请先登录"}), 401
            return redirect(url_for("login", next=request.full_path))
        return f(*args, **kwargs)

    return decorated


def _item_dict(item) -> dict:
    if isinstance(item, dict):
        d = dict(item)
    else:
        d = {
            "video_id": item.video_id, "title": item.title, "category": item.category,
            "duration": item.duration, "channel": item.channel,
            "channel_id": item.channel_id, "url": item.url,
            "source": item.source, "cc_by": item.cc_by,
            "description": getattr(item, "description", ""),
            "exclusion_reason": getattr(item, "exclusion_reason", ""),
        }
    d.setdefault("language", "")
    d.setdefault("exclusion_reason", "")
    # 防御：存量误归（标题/简介含韩语等）即使分类写着英文也不可选
    excluded = detect_language_exclusion(d.get("title") or "",
                                         d.get("description") or "")
    if excluded:
        d["language"], d["exclusion_reason"] = excluded
        d["category"] = ""
    elif d.get("category") in ("English single", "Chinese single") \
            and is_bilingual_text(d.get("title") or "",
                                  d.get("description") or ""):
        # 存量误归纯英文/中文的中英双语，展示与筛选按双语（集语言仍英文）
        d["category"] = "EN+ZH bilingual single"
        d["language"] = "英文"
    if not d["language"] and d.get("category"):
        from .catalog import LANG_OF_CATEGORY

        d["language"] = LANG_OF_CATEGORY.get(d["category"], "")
    if d.get("cc_by") is not None:
        d["cc_by"] = bool(d["cc_by"])
    d["license_status"] = ("unverified" if d.get("cc_by") is None else
                           "cc_by" if d["cc_by"] else "non_cc_by")
    d["selectable"] = bool(d.get("category") in ALLOWED_CATEGORIES
                           and not d.get("exclusion_reason")
                           and d.get("cc_by") is not False)
    # 展示标签：双语单独标「中英双语」，language 仍为集语言（英文集）
    d["language_label"] = ("中英双语"
                           if d.get("category") == "EN+ZH bilingual single"
                           else d["language"])
    return d


def create_compilation_blueprint(
    *,
    login_required: Optional[Callable] = None,
    state_factory: Optional[Callable[[], CompilationState]] = None,
    pool_loader: Optional[Callable[[CompilationState], list]] = None,
    build_runner: Optional[Callable] = None,
    publish_runner: Optional[Callable] = None,
    tasks_db_path: Optional[str] = None,
    monitor_db_path: Optional[str] = None,
    license_fetcher: Optional[Callable] = None,
    cover_restorer: Optional[Callable] = None,
    run_async: bool = True,
    zh_subtitles: Optional[bool] = None,  # None=读开关（默认关，不处理中文字幕）
) -> Blueprint:
    """创建合集 Blueprint。依赖可注入，便于单测用假数据。"""
    bp = Blueprint("compilation", __name__, url_prefix="/compilation")

    def zh_subs() -> bool:
        return zh_subtitles_enabled(zh_subtitles)
    guard = login_required or _default_login_required
    make_state = state_factory or (lambda: CompilationState())

    # 容器重启残留恢复：新进程无构建/投稿线程，building/uploading
    # 一律是中断残留（同进程活跃任务不误杀）。
    try:
        _boot_state = make_state()
        try:
            with _jobs_lock:
                _active_building = [no for no, j in _jobs.items()
                                    if j.get("status") == "building"]
                _active_uploading = {no for no, j in _jobs.items()
                                     if j.get("status") == "uploading"}
            with _publish_locks_guard:
                _active_uploading |= {
                    no for no, lock in _publish_locks.items() if lock.locked()}
            _recovered = _boot_state.recover_stale_building(_active_building)
            _recovered += _boot_state.recover_stale_uploading(
                _active_uploading)
            for _ep_no in _recovered:
                _ep = _boot_state.get_episode(_ep_no)
                if _ep:
                    sync_episode_task(_ep, tasks_db_path)
        finally:
            _boot_state.close()
    except Exception:
        pass

    def load_pool(state, sync_report: Optional[dict] = None) -> list[dict]:
        if pool_loader is not None:
            return [_item_dict(i) for i in pool_loader(state)]
        # 候选池与监控作者同步：打开/刷新即把监控历史 upsert 进池
        report = sync_monitor_pool(state, monitor_db_path)
        if sync_report is not None:
            sync_report.update(report)
        cache = state.license_cache()
        merged = {}
        for row in state.get_pool_items():
            item = _item_dict(row)
            if item["video_id"] in cache:
                item["cc_by"] = bool(cache[item["video_id"]].get("cc_by"))
                item = _item_dict(item)
            merged[item["video_id"]] = item
        return list(merged.values())

    def sync_single_posted(state) -> int:
        """读 Y2A 任务库（db/tasks.db）已投稿单条，标 used。只读打开。"""
        path = tasks_db_path
        if path is None:
            try:
                from ..utils import get_app_subdir
                path = os.path.join(get_app_subdir("db"), "tasks.db")
            except Exception:
                path = ""
        if not path or not os.path.exists(path):
            return len(state.single_posted_ids())
        entries = []
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            if "youtube_url" not in cols:
                conn.close()
                return len(state.single_posted_ids())
            resp_cols = [c for c in ("bilibili_upload_response", "acfun_upload_response")
                         if c in cols]
            rows = conn.execute(
                "SELECT id, youtube_url, status"
                + (", " + ", ".join(resp_cols) if resp_cols else "")
                + " FROM tasks").fetchall()
            conn.close()
        except Exception:
            return len(state.single_posted_ids())
        for row in rows:
            uploaded = row["status"] == "completed" or any(
                (row[c] or "").strip() for c in resp_cols)
            if not uploaded:
                continue
            m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{3,})",
                          row["youtube_url"] or "")
            if m:
                entries.append((m.group(1), str(row["id"])))
        return state.sync_single_posted(entries)

    def err(message, status=400):
        return jsonify({"success": False, "message": message}), status

    def episode_view(ep: dict) -> dict:
        ep = dict(ep)
        # 英文集字幕状态归一：开关关 pending/空->skipped 可投稿；开且空->pending
        ep["subtitle_status"] = normalize_subtitle_status(
            ep.get("language") or "", ep.get("subtitle_status") or "", zh_subs())
        ep["can_publish"] = (
            ep.get("status") == "built" and ep.get("subtitle_status") != "pending"
        )
        ep["progress"] = annotate_stall(ep.get("progress") or {},
                                        ep.get("status") or "")
        ep.pop("progress_json", None)
        with _jobs_lock:
            job = _jobs.get(int(ep["episode"]))
        if job:
            ep["job"] = dict(job)
        return ep

    def sync_task(state, ep_no, metadata=None):
        """合集状态同步到任务列表（方案A，best-effort 不阻断主流程）。"""
        try:
            ep = state.get_episode(ep_no)
            if ep:
                sync_episode_task(ep, tasks_db_path, metadata=metadata)
        except Exception:
            pass

    # ---------------- 页面 ----------------
    @bp.route("/")
    @guard
    def index():
        return render_template("compilation.html", zh_subtitles=zh_subs())

    # ---------------- API：候选池 ----------------
    @bp.route("/api/pool")
    @guard
    def api_pool():
        state = make_state()
        try:
            synced = sync_single_posted(state)
            report: dict = {}
            items = load_pool(state, report)
            used = state.used_video_ids()
            skip = state.permanent_skip_ids()
            language = request.args.get("language", "").strip()
            author = request.args.get("author", "").strip()
            q = request.args.get("q", "").strip().lower()
            monitor_authors = (report.get("authors")
                               or get_monitor_authors(monitor_db_path))
            for it in items:
                it["author"] = normalize_author(
                    it.get("channel") or "", it.get("channel_id") or "",
                    monitor_authors)
            out = []
            for it in items:
                if it["video_id"] in skip or it.get("cc_by") is False:
                    continue
                if language == "中英双语":
                    if it.get("category") != "EN+ZH bilingual single":
                        continue
                elif language and (it.get("language") != language
                                   or it.get("category")
                                   == "EN+ZH bilingual single"):
                    # 英文/中文筛选只看纯语言，双语单独筛
                    continue
                if author and author != it.get("author") \
                        and author != (it.get("channel_id") or ""):
                    continue
                if q and q not in (it.get("title") or "").lower():
                    continue
                it = dict(it)
                it["used"] = it["video_id"] in used
                out.append(it)
            # 下拉只列归一化后作者（存量频道全称/空 channel 已归一到监控作者名）
            authors = sorted({i.get("author") for i in items if i.get("author")}
                             | {a["name"] for a in monitor_authors
                                if a.get("name") and not a.get("blacklisted")})
            return jsonify({
                "success": True, "items": out, "authors": authors,
                "author_pool": [a.channel_id for a in get_author_pool(monitor_db_path)],
                "monitor_sync": report or state.last_sync_report(),
                "next_episode": next_episode_number(state.get_episodes()),
                "synced_single_count": synced,
            })
        finally:
            state.close()

    @bp.route("/api/pool/sync", methods=["POST"])
    @guard
    def api_pool_sync():
        """手动刷新：监控作者/历史同步进候选池，返回同步报告。"""
        state = make_state()
        try:
            if pool_loader is not None:
                return jsonify({"success": True,
                                "monitor_sync": state.last_sync_report()})
            report = sync_monitor_pool(state, monitor_db_path)
            return jsonify({"success": True, "monitor_sync": report,
                            "synced_single_count": sync_single_posted(state)})
        finally:
            state.close()

    @bp.route("/api/pool/<video_id>/verify", methods=["POST"])
    @guard
    def api_pool_verify(video_id):
        """触发单条 CC BY 核验（复用现有 fetcher）；非 CC BY 永久跳过不可选。"""
        state = make_state()
        try:
            pool = {i["video_id"]: i for i in load_pool(state)}
            item = pool.get(video_id)
            if item is None:
                return err("候选池里没有这首歌", 404)
            if item.get("cc_by") is not None:
                return jsonify({"success": True, "item": item, "cached": True})
            fetcher = license_fetcher or make_license_fetcher()
            cache = state.license_cache()
            try:
                info = verify_license(video_id, fetcher, cache,
                                      expected_channel=item.get("channel") or None)
            except Exception as e:  # 网络失败不缓存不跳过
                return err(f"核验失败（未标记，可重试）: {e}")
            state.save_license(video_id, info)
            item = dict(item, cc_by=bool(info.get("cc_by")))
            state.upsert_pool_items([item])
            return jsonify({"success": True, "item": _item_dict(item),
                            "license": info})
        finally:
            state.close()

    @bp.route("/api/auto-plan", methods=["POST"])
    @guard
    def api_auto_plan():
        state = make_state()
        try:
            pool_items = load_pool(state)
            from .catalog import PoolItem

            pool = [PoolItem(
                video_id=i["video_id"], title=i.get("title", ""),
                category=i["category"], duration=float(i.get("duration") or 0),
                channel=i.get("channel", ""), channel_id=i.get("channel_id", ""),
                cc_by=i.get("cc_by"),
                description=i.get("description", ""),
                detected_language=i.get("language", ""),
                exclusion_reason=i.get("exclusion_reason", ""),
            ) for i in pool_items if i.get("category")]
            ep_no = next_episode_number(state.get_episodes())
            plan = plan_episode(pool, used_ids=state.used_video_ids(),
                                skip_ids=state.permanent_skip_ids(), episode_no=ep_no)
            if not plan:
                return err("候选池无可用歌曲，无法自动选集")
            return jsonify({
                "success": True, "episode": ep_no, "language": plan["language"],
                "total_duration": plan["total_duration"],
                "title": build_title(plan["language"], plan["total_duration"], ep_no,
                                         zh_subtitles=zh_subs()),
                "items": [_item_dict(i) for i in plan["items"]],
                "unverified": plan["unverified"],
            })
        finally:
            state.close()

    # ---------------- API：保存计划 ----------------
    @bp.route("/api/plan", methods=["POST"])
    @guard
    def api_save_plan():
        data = request.get_json(silent=True) or {}
        video_ids = data.get("video_ids") or []
        if not video_ids:
            return err("空编排：没有歌曲")
        if len(set(video_ids)) != len(video_ids):
            return err("编排里有重复歌曲")
        state = make_state()
        try:
            pool = {i["video_id"]: i for i in load_pool(state)}
            missing = [v for v in video_ids if v not in pool]
            if missing:
                return err(f"候选池里没有这些歌曲: {missing}")
            items = [pool[v] for v in video_ids]

            class _I:
                def __init__(self, d):
                    self.video_id = d.get("video_id", "")
                    self.language = d.get("language", "")
                    self.category = d.get("category", "")
                    self.exclusion_reason = d.get("exclusion_reason", "")

            try:
                language = validate_plan_language([_I(i) for i in items])
            except (MixedLanguageError, ValueError) as e:
                return err(str(e))
            bad = [i["video_id"] for i in items if i.get("cc_by") is False]
            if bad:
                return err(f"以下歌曲非 CC BY，不能加入本集: {bad}")
            unclassified = [i["video_id"] for i in items
                            if i.get("category") not in ALLOWED_CATEGORIES]
            if unclassified:
                reasons = {i["video_id"]: i.get("exclusion_reason") or "非单曲/待确认"
                           for i in items if i["video_id"] in unclassified}
                return err(f"以下歌曲不能加入本集: {reasons}")
            ep_no = int(data.get("episode") or next_episode_number(state.get_episodes()))
            existing = state.get_episode(ep_no)
            if existing and existing.get("status") in ("building", "uploading", "published"):
                return err(f"第{ep_no}集状态为 {existing['status']}，不能改计划")
            used_elsewhere = state.used_video_ids() - set(
                existing["video_ids"] if existing else [])
            conflict = [v for v in video_ids if v in used_elsewhere]
            if conflict:
                return err(f"以下歌曲已被其他集占用: {conflict}")
            # 每首手动修剪 {video_id: {trim_start, trim_end}}，空=自动
            raw_trims = data.get("trims") or {}
            trims = {}
            try:
                for i in items:
                    raw = raw_trims.get(i["video_id"]) or {}
                    head = _parse_trim(raw.get("trim_start"))
                    tail = _parse_trim(raw.get("trim_end"))
                    duration = float(i.get("duration") or 0)
                    if duration and (head or 0) + (tail or 0) >= duration - 1:
                        return err(f"《{i.get('title', i['video_id'])}》修剪太多："
                                   f"片头 {head or 0}s + 片尾 {tail or 0}s，"
                                   f"歌曲时长 {duration:.0f}s，保留段至少 1 秒")
                    trims[i["video_id"]] = (head, tail)
            except (TypeError, ValueError) as e:
                return err(f"修剪设置不合法: {e}")
            total = sum(_effective_duration(
                i.get("duration"), *trims[i["video_id"]],
                is_last=(idx == len(items) - 1))
                for idx, i in enumerate(items))
            title = build_title(language, total, ep_no, zh_subtitles=zh_subs())
            state.upsert_episode({
                "episode": ep_no, "language": language, "status": "planned",
                "title": title, "total_duration": total,
                "subtitle_status": initial_subtitle_status(language, zh_subs()),
                "error_message": "",
                "items": [{"video_id": i["video_id"], "title": i.get("title", ""),
                           "category": i.get("category", ""), "language": language,
                           "duration": float(i.get("duration") or 0),
                           "trim_start": trims[i["video_id"]][0],
                           "trim_end": trims[i["video_id"]][1]} for i in items],
            })
            return jsonify({"success": True, "episode": ep_no, "language": language,
                            "title": title, "total_duration": total})
        finally:
            state.close()

    # ---------------- API：集列表 / 投稿信息 ----------------
    @bp.route("/api/episodes")
    @guard
    def api_episodes():
        state = make_state()
        try:
            episodes = state.get_episodes()
            for e in episodes:  # 往集回填任务列表，upsert 同一条不刷屏
                sync_episode_task(e, tasks_db_path)
            return jsonify({"success": True,
                            "episodes": [episode_view(e) for e in episodes]})
        finally:
            state.close()

    EDITABLE_META = ("title", "partition_id", "tags", "source", "description",
                     "douyin_caption", "author")

    def _output_file(output_dir: str, suffix: str) -> str:
        if output_dir and os.path.isdir(output_dir):
            for name in sorted(os.listdir(output_dir)):
                if name.endswith(suffix):
                    return os.path.join(output_dir, name)
        return ""

    def _metadata_for(state, ep_no: int):
        ep = state.get_episode(ep_no)
        if not ep:
            return None, None
        items = [{"video_id": t["video_id"], "name": t["title"],
                  "duration": _effective_duration(
                      t["duration"], t.get("trim_start"), t.get("trim_end"),
                      is_last=(idx == len(ep["items"]) - 1))}
                 for idx, t in enumerate(ep["items"])]
        meta = build_metadata(episode_no=ep_no, language=ep["language"] or "中文",
                              items=items, zh_subtitles=zh_subs())
        meta_path = _output_file(ep.get("output_dir") or "", "-metadata.json")
        if meta_path:
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta.update(json.load(f))
            except Exception:
                pass
        # 人工编辑过的元数据（DB）覆盖生成值，重合成后也不丢
        if ep.get("metadata_json"):
            try:
                saved = json.loads(ep["metadata_json"])
                for k in EDITABLE_META:
                    if k in saved:
                        meta[k] = saved[k]
            except Exception:
                pass
        if ep.get("title"):
            meta.setdefault("title", ep["title"])
        meta["subtitle_status"] = normalize_subtitle_status(
            ep["language"] or "",
            ep.get("subtitle_status") or meta.get("subtitle_status") or "",
            zh_subs())
        return ep, meta

    def _write_metadata_files(ep: dict, meta: dict) -> list[str]:
        """把编辑后的元数据同步回成品目录 metadata.json 与投稿信息.txt。"""
        written = []
        output_dir = ep.get("output_dir") or ""
        if not output_dir or not os.path.isdir(output_dir):
            return written
        meta_path = _output_file(output_dir, "-metadata.json")
        info_path = _output_file(output_dir, "-投稿信息.txt")
        stem = meta.get("stem") or os.path.basename(output_dir)
        meta_path = meta_path or os.path.join(output_dir, f"{stem}-metadata.json")
        info_path = info_path or os.path.join(output_dir, f"{stem}-投稿信息.txt")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        with open(info_path, "w", encoding="utf-8") as f:
            f.write(posting_info_text(meta))
        return [meta_path, info_path]

    def _subtitle_info(ep: dict, meta: dict) -> dict:
        report = meta.get("subtitle_report") or {}
        zh_text = ""
        zh_path = meta.get("subtitle_path") or _output_file(
            ep.get("output_dir") or "", "-中文字幕.srt")
        if zh_path and os.path.exists(zh_path):
            zh_text = open(zh_path, encoding="utf-8", errors="replace").read()[:20000]
        return {
            "enabled": zh_subs(),
            "note": "" if zh_subs() else "不处理（B站AI字幕）",
            "status": meta.get("subtitle_status", ""),
            "missing": report.get("missing", []),
            "with_subtitle": report.get("with_subtitle"),
            "total_tracks": report.get("total_tracks"),
            "zh_srt_path": zh_path or "",
            "zh_text": zh_text,
        }

    @bp.route("/api/episodes/<int:ep_no>/posting-info")
    @guard
    def api_posting_info(ep_no):
        state = make_state()
        try:
            ep, meta = _metadata_for(state, ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            return jsonify({"success": True, "metadata": meta,
                            "posting_info": posting_info_text(meta),
                            "episode": episode_view(ep)})
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/mark-published", methods=["POST"])
    @guard
    def api_mark_published(ep_no):
        data = request.get_json(silent=True) or {}
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            if ep.get("status") == "uploading":
                return err(f"第{ep_no}集正在投稿，不能手动标记", 409)
            state.mark_published(ep_no, data.get("bvid", ""))
            sync_task(state, ep_no)
            return jsonify({"success": True})
        finally:
            state.close()

    # ---------------- API：合成 / 投稿 ----------------
    def _progress_reporter(state, ep_no: int):
        """进度回调：节流写 DB 并同步任务列表（detail 含已下载/总大小，
        任务列表 upload_progress 随 detail 一起显示大小）。
        同阶段至少间隔 1 秒写一次（下载大小每 tick 都变，避免刷 DB），
        百分比跳 ≥2 或阶段变化立即写；updated_at 随写更新，卡死判定以此为准。"""
        last = {"stage": None, "detail": None, "percent": -1.0, "at": 0.0}
        peak = [0.0]  # 同一次构建进度只增不减（阶段切换/多流重置不倒退）

        def report(stage, percent, detail=""):
            percent = peak[0] = max(peak[0], min(100.0, float(percent or 0)))
            now = time.monotonic()
            if (stage == last["stage"] and now - last["at"] < 1
                    and abs(percent - last["percent"]) < 2):
                return
            last.update(stage=stage, detail=detail, percent=percent, at=now)
            try:
                state.set_progress(ep_no, stage, percent, detail)
                sync_task(state, ep_no)
                with _jobs_lock:
                    if ep_no in _jobs:
                        _jobs[ep_no]["progress"] = {
                            "stage": stage, "percent": percent, "detail": detail}
            except Exception:
                pass

        return report

    def _run_build(ep_no: int):
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                raise RuntimeError(f"第{ep_no}集不存在")
            report = _progress_reporter(state, ep_no)
            items = [{"video_id": t["video_id"], "name": t["title"], "title": t["title"],
                      "duration": t["duration"], "category": t["category"],
                      "trim_start": t.get("trim_start"),
                      "trim_end": t.get("trim_end")}
                     for t in ep["items"]]
            # 构建前逐条核 CC BY（与 CLI 一致）
            pool = {i["video_id"]: i for i in load_pool(state)}
            unverified = [i for i in items
                          if pool.get(i["video_id"], {}).get("cc_by") is None]
            if unverified and build_runner is None:
                fetcher = make_license_fetcher()
                cache = state.license_cache()
                for vi, i in enumerate(unverified):
                    report("verify", vi / len(unverified) * 5,
                           f"核验 CC BY 授权 {vi + 1}/{len(unverified)}")
                    info = verify_license(
                        i["video_id"], fetcher, cache,
                        expected_channel=pool[i["video_id"]].get("channel") or None)
                    state.save_license(i["video_id"], info)
                bad = [i["video_id"] for i in items
                       if cache.get(i["video_id"], {}).get("cc_by") is False]
                if bad:
                    raise RuntimeError(f"以下歌曲非 CC BY，已永久跳过，请重新编排: {bad}")
            runner = build_runner or (
                lambda req: build_episode(req, deps=BuildDeps(
                    zh_subtitles=zh_subs(),
                    subtitle_processor=EnglishSubtitleProcessor(
                        task_id=f"compilation-ep{ep_no}") if zh_subs() else None)))
            report("download", 5, "开始下载")
            result = runner(BuildRequest(episode_no=ep_no, language=ep["language"],
                                         items=items, progress_callback=report))
            result.subtitle_status = normalize_subtitle_status(
                ep["language"] or "", result.subtitle_status or "", zh_subs())
            if ep.get("metadata_json"):
                # 人工编辑过的元数据在重合成后写回成品文件
                _, merged = _metadata_for(state, ep_no)
                merged["subtitle_status"] = result.subtitle_status
                if getattr(result, "subtitle_report", None):
                    merged["subtitle_report"] = result.subtitle_report
                _write_metadata_files({**ep, "output_dir": result.output_dir}, merged)
            state.upsert_episode({
                "episode": ep_no, "language": ep["language"], "status": "built",
                "title": ep.get("title", ""), "total_duration": result.total_duration,
                "output_dir": result.output_dir, "video_path": result.video_path,
                "subtitle_status": result.subtitle_status, "error_message": "",
                "items": items,
            })
            report("done", 100, "合成完成")
            sync_task(state, ep_no)
            with _jobs_lock:
                _jobs[ep_no] = {"status": "built", "output_dir": result.output_dir}
        except Exception as e:  # noqa: BLE001 页面要看到失败原因，绝不永久 building
            try:
                ep = state.get_episode(ep_no)
                if ep:
                    percent = (ep.get("progress") or {}).get("percent") or 0
                    state.upsert_episode({**ep, "status": "failed",
                                          "error_message": str(e),
                                          "items": ep["items"]})
                    state.set_progress(ep_no, "failed", percent,
                                       f"合成失败：{e}")
            except Exception:
                try:  # upsert 失败也要把状态落 failed
                    state.update_episode_fields(
                        ep_no, status="failed", error_message=str(e))
                except Exception:
                    pass
            sync_task(state, ep_no)
            with _jobs_lock:
                _jobs[ep_no] = {"status": "failed", "error": str(e)}
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/build", methods=["POST"])
    @guard
    def api_build(ep_no):
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在，先保存计划", 404)
            if ep.get("status") == "building":
                return err(f"第{ep_no}集正在合成")
            if ep.get("status") == "uploading":
                return err(f"第{ep_no}集正在投稿，不能重新合成")
            if ep.get("status") == "published":
                return err(f"第{ep_no}集已投稿，不能重新合成")
            state.upsert_episode({**ep, "status": "building", "error_message": "",
                                  "items": ep["items"]})
            state.set_progress(ep_no, "queued", 0, "排队等待合成")
            sync_task(state, ep_no)
        finally:
            state.close()
        with _jobs_lock:
            _jobs[ep_no] = {"status": "building"}
        if run_async:
            threading.Thread(target=_run_build, args=(ep_no,), daemon=True).start()
            return jsonify({"success": True, "status": "building"})
        _run_build(ep_no)
        with _jobs_lock:
            job = dict(_jobs.get(ep_no, {}))
        return jsonify({"success": job.get("status") == "built", **job})

    def _call_publish_runner(runner, metadata_path, progress_callback):
        """调投稿 runner；支持 progress_callback 的才传（注入的假 runner
        多为 lambda path: ...，不能因多传参数 TypeError 后重试上传）。"""
        try:
            params = inspect.signature(runner).parameters
            accepts = ("progress_callback" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in params.values()))
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            return runner(metadata_path, progress_callback=progress_callback)
        return runner(metadata_path)

    def _run_publish(ep_no: int, metadata_path: str, meta: dict, lock):
        """后台投稿：状态已由 api_publish 原子抢占为 uploading。

        成功 -> published；失败 -> 回 built 并记 error_message，可重试。
        全程写 progress（上传百分比若上传器可得），页面轮询展示。
        lock 由 api_publish 取得、这里释放（覆盖整个上传过程）。
        """
        try:
            state = make_state()
        except Exception:
            lock.release()
            raise
        peak = [0.0]
        last = {"at": 0.0, "percent": -1.0}

        def on_progress(value):
            percent = None
            detail = ""
            if isinstance(value, dict):
                percent = value.get("percent")
                detail = str(value.get("detail") or "")
            else:
                text = str(value or "").strip()
                m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
                if m:
                    percent = float(m.group(1))
                detail = text
            if percent is not None:
                peak[0] = max(peak[0], min(100.0, float(percent)))
            now = time.monotonic()
            if (now - last["at"] < 1
                    and abs(peak[0] - last["percent"]) < 2):
                return
            last.update(at=now, percent=peak[0])
            label = detail if detail and "%" not in detail else "投稿上传中"
            try:
                state.set_progress(ep_no, "uploading", peak[0],
                                   f"{label} {peak[0]:.1f}%")
                sync_task(state, ep_no, metadata=meta)
                with _jobs_lock:
                    _jobs[ep_no] = {"status": "uploading",
                                    "progress": {"stage": "uploading",
                                                 "percent": peak[0],
                                                 "detail": label}}
            except Exception:
                pass

        try:
            runner = publish_runner or publish_episode
            bvid = _call_publish_runner(runner, metadata_path, on_progress)
            if not state.complete_publish(ep_no, bvid or ""):
                # 上传已成功但状态被人工改动：以 B 站结果为准落 published
                ep = state.get_episode(ep_no)
                if ep and ep.get("status") != "published":
                    state.mark_published(ep_no, bvid or "")
            state.set_progress(ep_no, "published", 100,
                               f"投稿成功 {bvid or ''}".strip())
            sync_task(state, ep_no, metadata=meta)
            with _jobs_lock:
                _jobs[ep_no] = {"status": "published", "bvid": bvid or ""}
        except Exception as e:  # noqa: BLE001 失败回 built 可重试，绝不永久 uploading
            message = str(e)
            try:
                state.fail_publish(ep_no, message)
                state.set_progress(ep_no, "upload_failed", peak[0],
                                   f"投稿失败：{message}")
            except Exception:
                pass
            sync_task(state, ep_no, metadata=meta)
            with _jobs_lock:
                _jobs[ep_no] = {"status": "built", "error": message}
        finally:
            state.close()
            lock.release()

    @bp.route("/api/episodes/<int:ep_no>/publish", methods=["POST"])
    @guard
    def api_publish(ep_no):
        """投稿（幂等）：每集并发锁 + built->uploading 原子抢占。

        重复点击/并发请求：锁被占或状态 uploading/published 一律 409，
        上传器只会被调用一次。run_async 时立即返回 uploading，
        上传在后台线程跑，页面轮询进度；失败回 built 可重试。
        """
        lock = _publish_lock(ep_no)
        if not lock.acquire(blocking=False):
            return err(f"第{ep_no}集正在投稿，请勿重复点击", 409)
        proceed = False  # 校验+抢占成功后 lock 交给 _run_publish 释放
        claimed = False
        state = make_state()
        try:
            ep, meta = _metadata_for(state, ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            status = ep.get("status")
            if status == "uploading":
                return err(f"第{ep_no}集正在投稿，请勿重复点击", 409)
            if status == "published":
                return err(f"第{ep_no}集已投稿，不能重复投稿", 409)
            if status != "built":
                return err(f"第{ep_no}集状态为 {status}，须 built 后确认投稿信息再投稿")
            if zh_subs() and ep["language"] == "英文" and (
                    ep.get("subtitle_status") == "pending"
                    or meta.get("subtitle_status") == "pending"):
                return err("英文集中文字幕未完成（pending），禁止投稿")
            output_dir = ep.get("output_dir") or ""
            metadata_path = ""
            if output_dir and os.path.isdir(output_dir):
                for name in sorted(os.listdir(output_dir)):
                    if name.endswith("-metadata.json"):
                        metadata_path = os.path.join(output_dir, name)
                        break
            if not metadata_path:
                return err("找不到成品 metadata.json，不能投稿")
            if not state.claim_for_publish(ep_no):
                # 并发下另一请求已抢占（或状态刚变化）：幂等拒绝
                current = (state.get_episode(ep_no) or {}).get("status")
                if current == "published":
                    return err(f"第{ep_no}集已投稿，不能重复投稿", 409)
                return err(f"第{ep_no}集正在投稿，请勿重复点击", 409)
            claimed = True
            state.set_progress(ep_no, "uploading", 0, "投稿上传中 0.0%")
            with _jobs_lock:
                _jobs[ep_no] = {"status": "uploading",
                                "progress": {"stage": "uploading",
                                             "percent": 0,
                                             "detail": "投稿上传中"}}
            sync_task(state, ep_no, metadata=meta)
            proceed = True
        except Exception as e:  # noqa: BLE001
            if claimed:
                try:
                    state.fail_publish(ep_no, str(e))
                except Exception:
                    pass
            return err(str(e))
        finally:
            state.close()
            if not proceed:
                # 校验失败/被拒：释放锁，后续可重试；成功路径由
                # _run_publish 在上传结束后释放（覆盖整个上传过程）。
                lock.release()
        if run_async:
            try:
                threading.Thread(
                    target=_run_publish,
                    args=(ep_no, metadata_path, meta, lock),
                    daemon=True).start()
            except Exception as e:  # noqa: BLE001 线程起不来回 built 可重试
                lock.release()
                state = make_state()
                try:
                    state.fail_publish(ep_no, str(e))
                    sync_task(state, ep_no, metadata=meta)
                finally:
                    state.close()
                return err(str(e))
            return jsonify({"success": True, "status": "uploading"}), 202
        _run_publish(ep_no, metadata_path, meta, lock)
        with _jobs_lock:
            job = dict(_jobs.get(ep_no, {}))
        if job.get("status") == "published":
            return jsonify({"success": True, "status": "published",
                            "bvid": job.get("bvid", "")})
        return err(job.get("error") or "投稿失败")

    # ---------------- API：往集详情 / 全可编辑 ----------------
    @bp.route("/api/episodes/<int:ep_no>")
    @guard
    def api_episode_detail(ep_no):
        state = make_state()
        try:
            ep, meta = _metadata_for(state, ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            view = episode_view(ep)
            view.pop("metadata_json", None)
            return jsonify({
                "success": True, "episode": view, "metadata": meta,
                "posting_info": posting_info_text(meta),
                "tracks_readonly": ep.get("status") in ("published", "building", "uploading"),
                "can_load_plan": ep.get("status") not in ("published", "building", "uploading"),
                "covers": {
                    o: bool(_cover_path(ep, o)) for o in COVER_SIZES},
                "subtitle": _subtitle_info(ep, meta),
                "synced_single_count": len(state.single_posted_ids()),
            })
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/metadata", methods=["POST"])
    @guard
    def api_edit_metadata(ep_no):
        data = request.get_json(silent=True) or {}
        state = make_state()
        try:
            ep, meta = _metadata_for(state, ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            for k in EDITABLE_META:
                if k in data:
                    meta[k] = data[k]
            if isinstance(meta.get("tags"), str):
                meta["tags"] = [t.strip() for t in re.split(r"[,，、]", meta["tags"])
                                if t.strip()]
            try:
                meta["partition_id"] = int(meta.get("partition_id"))
            except (TypeError, ValueError):
                pass  # 交给校验报错
            errors, warnings = validate_metadata_edit(meta, ep.get("language", ""))
            if errors:
                return err("；".join(errors))
            saved = {k: meta[k] for k in EDITABLE_META if k in meta}
            state.update_episode_fields(
                ep_no, title=meta["title"],
                metadata_json=json.dumps(saved, ensure_ascii=False))
            written = _write_metadata_files(ep, meta)
            sync_task(state, ep_no, metadata=meta)
            return jsonify({"success": True, "metadata": meta,
                            "posting_info": posting_info_text(meta),
                            "warnings": warnings, "written_files": written})
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/load-plan", methods=["POST"])
    @guard
    def api_load_plan(ep_no):
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            if ep.get("status") in ("published", "building", "uploading"):
                return err(f"第{ep_no}集已{ep['status']}，曲目只读，不能载入编排")
            pool = {i["video_id"]: i for i in load_pool(state)}
            items = []
            for t in ep["items"]:
                item = dict(pool.get(t["video_id"]) or {
                    "video_id": t["video_id"], "title": t["title"],
                    "category": t["category"], "duration": t["duration"],
                    "language": t["language"] or ep["language"], "channel": "",
                    "cc_by": None})
                item["used"] = False  # 本集自己的歌，编排区可增删
                item["trim_start"] = t.get("trim_start")
                item["trim_end"] = t.get("trim_end")
                items.append(item)
            return jsonify({"success": True, "episode": ep_no,
                            "language": ep["language"], "items": items})
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/publication", methods=["POST"])
    @guard
    def api_edit_publication(ep_no):
        """发布状态/BV号回填：手动投稿后填 BV、标 published 或取消标记。"""
        data = request.get_json(silent=True) or {}
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            if ep.get("status") == "uploading":
                return err(f"第{ep_no}集正在投稿，不能改发布状态", 409)
            if data.get("unmark"):
                status = state.unmark_published(ep_no)
                if "bvid" in data:
                    state.update_episode_fields(ep_no, bvid=str(data["bvid"] or ""))
                sync_task(state, ep_no)
                return jsonify({"success": True, "status": status})
            bvid = str(data.get("bvid", ep.get("bvid") or "") or "")
            if data.get("mark_published") or ep.get("status") == "published":
                state.mark_published(ep_no, bvid)
                sync_task(state, ep_no)
                return jsonify({"success": True, "status": "published", "bvid": bvid})
            state.update_episode_fields(ep_no, bvid=bvid)
            sync_task(state, ep_no)
            return jsonify({"success": True, "status": ep.get("status"), "bvid": bvid})
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/retranslate", methods=["POST"])
    @guard
    def api_retranslate(ep_no):
        """重新翻译/烧录：重跑合成管线（下载字幕->翻译->烧录），未投稿英文集可用。"""
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            if not zh_subs():
                return err("中文字幕不处理（B站AI字幕），无需重新翻译")
            if ep.get("language") != "英文":
                return err("中文集不需要翻译字幕")
            if ep.get("status") in ("published", "building", "uploading"):
                return err(f"第{ep_no}集状态 {ep['status']}，不能重新翻译")
            state.upsert_episode({**ep, "status": "building", "error_message": "",
                                  "items": ep["items"]})
            state.set_progress(ep_no, "queued", 0, "排队等待合成")
            sync_task(state, ep_no)
        finally:
            state.close()
        with _jobs_lock:
            _jobs[ep_no] = {"status": "building", "retranslate": True}
        if run_async:
            threading.Thread(target=_run_build, args=(ep_no,), daemon=True).start()
            return jsonify({"success": True, "status": "building"})
        _run_build(ep_no)
        with _jobs_lock:
            job = dict(_jobs.get(ep_no, {}))
        return jsonify({"success": job.get("status") == "built", **job})

    @bp.route("/api/sync-single-posted", methods=["POST"])
    @guard
    def api_sync_single():
        state = make_state()
        try:
            return jsonify({"success": True,
                            "synced_single_count": sync_single_posted(state)})
        finally:
            state.close()

    # ---------------- API：封面预览 / 替换 ----------------
    def _cover_path(ep: dict, orientation: str) -> str:
        output_dir = ep.get("output_dir") or ""
        suffix = "-横版封面.jpg" if orientation == "horizontal" else "-竖版封面.jpg"
        if output_dir and os.path.isdir(output_dir):
            for name in os.listdir(output_dir):
                if name.endswith(suffix):
                    return os.path.join(output_dir, name)
        return ""

    @bp.route("/api/episodes/<int:ep_no>/cover/<orientation>")
    @guard
    def api_cover_preview(ep_no, orientation):
        if orientation not in COVER_SIZES:
            return err("未知封面方向", 404)
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            path = _cover_path(ep, orientation)
            if not path or not os.path.exists(path):
                return err("封面不存在（合成后才有）", 404)
            return send_file(path, mimetype="image/jpeg")
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/cover/<orientation>", methods=["POST"])
    @guard
    def api_cover_replace(ep_no, orientation):
        if orientation not in COVER_SIZES:
            return err("未知封面方向", 404)
        upload = request.files.get("cover")
        if upload is None or not upload.filename:
            return err("没有上传封面文件")
        from PIL import Image, UnidentifiedImageError

        try:
            with Image.open(upload.stream) as img:
                width, height = img.width, img.height
                img.verify()
        except (UnidentifiedImageError, OSError):
            return err("上传的不是有效图片")
        try:
            validate_cover_size(width, height, orientation)
        except CoverSizeError as e:
            return err(str(e))
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            path = _cover_path(ep, orientation)
            if not path:
                return err("成品目录不存在，先合成再换封面")
            upload.stream.seek(0)
            with Image.open(upload.stream) as img:
                img.convert("RGB").save(path, "JPEG", quality=92)
            return jsonify({"success": True, "cover_path": path,
                            "width": width, "height": height})
        finally:
            state.close()

    @bp.route("/api/episodes/<int:ep_no>/cover/<orientation>/restore", methods=["POST"])
    @guard
    def api_cover_restore(ep_no, orientation):
        if orientation not in COVER_SIZES:
            return err("未知封面方向", 404)
        state = make_state()
        try:
            ep = state.get_episode(ep_no)
            if ep is None:
                return err(f"第{ep_no}集不存在", 404)
            video = ep.get("video_path") or _output_file(
                ep.get("output_dir") or "", ".mp4")
            h_path = _cover_path(ep, "horizontal")
            v_path = _cover_path(ep, "vertical")
            if not video or not os.path.exists(video) or not h_path or not v_path:
                return err("成品视频/封面路径不存在，先合成再恢复抽帧封面")
            (cover_restorer or make_placeholder_covers)(video, h_path, v_path)
            return jsonify({"success": True, "restored": orientation})
        except Exception as e:  # noqa: BLE001
            return err(str(e))
        finally:
            state.close()

    return bp
