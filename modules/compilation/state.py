# -*- coding: utf-8 -*-
"""合集状态存储：sqlite（沿用 db/ 现有方式，同 youtube_monitor）。

表：compilation_episodes / compilation_tracks / compilation_pool /
compilation_license_cache / compilation_permanent_skip。
兼容旧脚本 state.json 一次性导入。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Iterable, Optional

from .metadata import zh_subtitles_enabled
from .progress import make_progress, parse_progress_json

EPISODE_STATUSES = ("planned", "building", "built", "uploading", "published", "failed")
# 占用歌曲、防重复的状态
OCCUPYING_STATUSES = ("planned", "building", "built", "uploading", "published")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_db_path() -> str:
    try:
        from ..utils import get_app_subdir

        return os.path.join(get_app_subdir("db"), "compilation.db")
    except Exception:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, "db", "compilation.db")


class CompilationState:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_db_path()
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_tables()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _init_tables(self):
        c = self._conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS compilation_episodes (
                episode INTEGER PRIMARY KEY,
                language TEXT DEFAULT '',
                status TEXT DEFAULT 'planned',
                title TEXT DEFAULT '',
                total_duration REAL DEFAULT 0,
                output_dir TEXT DEFAULT '',
                video_path TEXT DEFAULT '',
                bvid TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                published_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS compilation_tracks (
                episode INTEGER NOT NULL,
                position INTEGER NOT NULL,
                video_id TEXT NOT NULL,
                title TEXT DEFAULT '',
                category TEXT DEFAULT '',
                language TEXT DEFAULT '',
                duration REAL DEFAULT 0,
                trim_start REAL DEFAULT NULL,
                trim_end REAL DEFAULT NULL,
                PRIMARY KEY (episode, position)
            );
            CREATE TABLE IF NOT EXISTS compilation_pool (
                video_id TEXT PRIMARY KEY,
                channel TEXT DEFAULT '',
                channel_id TEXT DEFAULT '',
                title TEXT DEFAULT '',
                category TEXT DEFAULT '',
                language TEXT DEFAULT '',
                duration REAL DEFAULT 0,
                cc_by INTEGER DEFAULT NULL,
                source TEXT DEFAULT 'monitor',
                used_by_episode INTEGER DEFAULT NULL
            );
            CREATE TABLE IF NOT EXISTS compilation_license_cache (
                video_id TEXT PRIMARY KEY,
                license TEXT,
                channel TEXT DEFAULT '',
                cc_by INTEGER DEFAULT 0,
                checked_at TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS compilation_single_posted (
                video_id TEXT PRIMARY KEY,
                task_id TEXT DEFAULT '',
                synced_at TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS compilation_sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS compilation_permanent_skip (
                video_id TEXT PRIMARY KEY,
                reason TEXT DEFAULT '',
                license TEXT,
                channel TEXT DEFAULT '',
                at TEXT DEFAULT ''
            );
            """
        )
        c.commit()
        # 阶段3页面需要：字幕状态与失败原因（旧库补列）
        cols = {r[1] for r in c.execute("PRAGMA table_info(compilation_episodes)")}
        for col in ("subtitle_status", "error_message", "metadata_json", "progress_json"):
            if col not in cols:
                c.execute(f"ALTER TABLE compilation_episodes ADD COLUMN {col} TEXT DEFAULT ''")
        # 每首手动修剪（NULL=自动规则，数字含 0=按数字裁）
        track_cols = {r[1] for r in c.execute("PRAGMA table_info(compilation_tracks)")}
        for col in ("trim_start", "trim_end"):
            if col not in track_cols:
                c.execute(f"ALTER TABLE compilation_tracks ADD COLUMN {col} REAL DEFAULT NULL")
        # 语言判定原因/简介（韩语误归修正与页面展示）
        pool_cols = {r[1] for r in c.execute("PRAGMA table_info(compilation_pool)")}
        for col in ("description", "exclusion_reason"):
            if col not in pool_cols:
                c.execute(f"ALTER TABLE compilation_pool ADD COLUMN {col} TEXT DEFAULT ''")
        # 中文字幕开关关：存量英文集 pending 迁移为 skipped，可直接投稿
        if not zh_subtitles_enabled():
            c.execute(
                "UPDATE compilation_episodes SET subtitle_status='skipped' "
                "WHERE language='英文' AND subtitle_status='pending'")
        c.commit()
        self._migrate_episode_naming()

    def _migrate_episode_naming(self) -> None:
        """集数称谓统一「第N集」（zhuo 2026-12-20 定）：存量「第N期」
        标题/成品目录/文件名/投稿信息一并改名。幂等，改完不再触发；
        目录已手动改名或暂不可达时只更新 DB 字符串与新目录对齐。"""
        rows = self._conn.execute(
            "SELECT episode, title, output_dir, video_path, metadata_json "
            "FROM compilation_episodes").fetchall()
        for row in rows:
            ep_no = int(row["episode"])
            old, new = f"第{ep_no}期", f"第{ep_no}集"
            fields = {k: (row[k] or "") for k in
                      ("title", "output_dir", "video_path", "metadata_json")}
            if not any(old in v for v in fields.values()):
                continue
            output_dir = fields["output_dir"]
            if old in output_dir:
                new_dir = output_dir.replace(old, new)
                try:
                    if os.path.isdir(output_dir) and not os.path.exists(new_dir):
                        for name in os.listdir(output_dir):
                            if old in name:
                                os.rename(os.path.join(output_dir, name),
                                          os.path.join(output_dir,
                                                       name.replace(old, new)))
                        os.rename(output_dir, new_dir)
                    if os.path.isdir(new_dir):
                        for name in os.listdir(new_dir):
                            if name.endswith(("-投稿信息.txt", "-metadata.json")):
                                path = os.path.join(new_dir, name)
                                with open(path, encoding="utf-8") as f:
                                    text = f.read()
                                if old in text:
                                    with open(path, "w", encoding="utf-8") as f:
                                        f.write(text.replace(old, new))
                except OSError:
                    pass  # 目录改名失败不阻断启动，DB 标题照常迁移
            self._conn.execute(
                "UPDATE compilation_episodes SET title=?, output_dir=?, "
                "video_path=?, metadata_json=? WHERE episode=?",
                tuple(fields[k].replace(old, new) for k in
                      ("title", "output_dir", "video_path", "metadata_json"))
                + (ep_no,))
        self._conn.commit()

    # ---- episodes ----
    def upsert_episode(self, episode: dict) -> None:
        ep_no = int(episode["episode"])
        status = episode.get("status", "planned")
        if status not in EPISODE_STATUSES:
            raise ValueError(f"未知集状态: {status}")
        now = _now_iso()
        self._conn.execute(
            """
            INSERT INTO compilation_episodes
                (episode, language, status, title, total_duration, output_dir,
                 video_path, bvid, created_at, published_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(episode) DO UPDATE SET
                language=excluded.language, status=excluded.status,
                title=excluded.title, total_duration=excluded.total_duration,
                output_dir=excluded.output_dir, video_path=excluded.video_path,
                bvid=excluded.bvid, published_at=excluded.published_at,
                updated_at=excluded.updated_at
            """,
            (
                ep_no,
                episode.get("language", ""),
                status,
                episode.get("title", ""),
                float(episode.get("total_duration") or episode.get("actual_duration") or 0),
                episode.get("output_dir", ""),
                episode.get("video_path", ""),
                episode.get("bvid", ""),
                episode.get("created_at") or now,
                episode.get("published_at", ""),
                now,
            ),
        )
        if episode.get("subtitle_status") is not None or episode.get("error_message") is not None:
            self._conn.execute(
                "UPDATE compilation_episodes SET subtitle_status=?, error_message=? WHERE episode=?",
                (episode.get("subtitle_status", ""), episode.get("error_message", ""), ep_no),
            )
        if episode.get("progress") is not None:
            prog = episode["progress"]
            self._conn.execute(
                "UPDATE compilation_episodes SET progress_json=? WHERE episode=?",
                (json.dumps(prog, ensure_ascii=False) if isinstance(prog, dict) else str(prog),
                 ep_no))
        items = episode.get("items") or []
        if items:
            self._conn.execute(
                "DELETE FROM compilation_tracks WHERE episode = ?", (ep_no,)
            )
            for pos, item in enumerate(items):
                self._conn.execute(
                    "INSERT INTO compilation_tracks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ep_no,
                        pos,
                        item.get("id") or item.get("video_id", ""),
                        item.get("title") or item.get("name", ""),
                        item.get("category", ""),
                        item.get("language", episode.get("language", "")),
                        float(item.get("duration") or 0),
                        item.get("trim_start"),
                        item.get("trim_end"),
                    ),
                )
                self._conn.execute(
                    "UPDATE compilation_pool SET used_by_episode = ? WHERE video_id = ?",
                    (ep_no, item.get("id") or item.get("video_id", "")),
                )
        self._conn.commit()

    def get_episodes(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM compilation_episodes ORDER BY episode"
        ).fetchall()
        episodes = []
        for row in rows:
            ep = dict(row)
            tracks = self._conn.execute(
                "SELECT * FROM compilation_tracks WHERE episode = ? ORDER BY position",
                (ep["episode"],),
            ).fetchall()
            ep["progress"] = parse_progress_json(ep.get("progress_json"))
            ep["items"] = [dict(t) for t in tracks]
            ep["video_ids"] = [t["video_id"] for t in ep["items"]]
            episodes.append(ep)
        return episodes

    def get_episode(self, episode_no: int):
        for ep in self.get_episodes():
            if ep["episode"] == int(episode_no):
                return ep
        return None

    def get_pool_items(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM compilation_pool ORDER BY channel, title"
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_published(self, episode_no: int, bvid: str = "") -> None:
        self._conn.execute(
            "UPDATE compilation_episodes SET status='published', bvid=?, "
            "published_at=?, updated_at=? WHERE episode=?",
            (bvid, _now_iso(), _now_iso(), int(episode_no)),
        )
        self._conn.commit()

    def claim_for_publish(self, episode_no: int) -> bool:
        """原子抢占投稿：仅 built -> uploading 成功一次。

        这是投稿幂等的最后一道防线：即使前端重复点击、两个请求并发，
        也只有一个请求能把状态从 built 改到 uploading 并真正调上传器；
        uploading/published/其他状态一律抢占失败。
        """
        cur = self._conn.execute(
            "UPDATE compilation_episodes SET status='uploading', "
            "error_message='', updated_at=? "
            "WHERE episode=? AND status='built'",
            (_now_iso(), int(episode_no)),
        )
        self._conn.commit()
        return cur.rowcount == 1

    def complete_publish(self, episode_no: int, bvid: str = "") -> bool:
        """投稿成功落 published；仅 uploading 可转，避免覆盖人工改动。"""
        cur = self._conn.execute(
            "UPDATE compilation_episodes SET status='published', bvid=?, "
            "error_message='', published_at=?, updated_at=? "
            "WHERE episode=? AND status='uploading'",
            (bvid, _now_iso(), _now_iso(), int(episode_no)),
        )
        self._conn.commit()
        return cur.rowcount == 1

    def fail_publish(self, episode_no: int, message: str) -> bool:
        """投稿失败回到 built（可重试）；仅 uploading 可转。"""
        cur = self._conn.execute(
            "UPDATE compilation_episodes SET status='built', "
            "error_message=?, updated_at=? "
            "WHERE episode=? AND status='uploading'",
            (message, _now_iso(), int(episode_no)),
        )
        self._conn.commit()
        return cur.rowcount == 1

    def set_progress(self, episode_no: int, stage: str, percent,
                     detail: str = "") -> dict:
        """写真实进度（stage/percent/detail/updated_at），页面轮询读取。"""
        prog = make_progress(stage, percent, detail)
        self._conn.execute(
            "UPDATE compilation_episodes SET progress_json=?, updated_at=? "
            "WHERE episode=?",
            (json.dumps(prog, ensure_ascii=False), prog["updated_at"],
             int(episode_no)))
        self._conn.commit()
        return prog

    def recover_stale_building(self, active_episodes=()) -> list[int]:
        """容器重启后 building 残留恢复：无活跃构建线程的 building 标 failed。

        启动时调用（新进程 _jobs 为空）；active_episodes 内的不碰，
        避免同进程重复注册 Blueprint 时误杀正在合成的集。
        标 failed 后可载入编排/重新合成（曲目仍占用，不会重复选歌）。
        """
        active = {int(e) for e in (active_episodes or ())}
        rows = self._conn.execute(
            "SELECT episode, progress_json FROM compilation_episodes "
            "WHERE status='building'").fetchall()
        recovered = []
        for row in rows:
            ep_no = int(row["episode"])
            if ep_no in active:
                continue
            prog = parse_progress_json(row["progress_json"])
            last = prog.get("detail") or prog.get("stage_label") or prog.get("stage") or "未知阶段"
            msg = f"合成中断（服务重启或进程退出），最后进度：{last}，可重新合成"
            failed = make_progress("failed", prog.get("percent") or 0, msg)
            self._conn.execute(
                "UPDATE compilation_episodes SET status='failed', "
                "error_message=?, progress_json=?, updated_at=? WHERE episode=?",
                (msg, json.dumps(failed, ensure_ascii=False),
                 failed["updated_at"], ep_no))
            recovered.append(ep_no)
        if recovered:
            self._conn.commit()
        return recovered

    def recover_stale_uploading(self, active_episodes=()) -> list[int]:
        """容器重启后 uploading 残留恢复：无活跃投稿线程的标回 built。

        上传可能已在 B 站成功但响应丢失，所以错误信息明确提醒先确认
        B 站是否已有该稿再重试，避免盲目重复投稿；不自动重试。
        """
        active = {int(e) for e in (active_episodes or ())}
        rows = self._conn.execute(
            "SELECT episode, progress_json FROM compilation_episodes "
            "WHERE status='uploading'").fetchall()
        recovered = []
        for row in rows:
            ep_no = int(row["episode"])
            if ep_no in active:
                continue
            prog = parse_progress_json(row["progress_json"])
            msg = ("投稿中断（服务重启或进程退出），请先确认 B 站是否已投稿，"
                   "确认未投稿后再重试")
            failed = make_progress("upload_failed", prog.get("percent") or 0, msg)
            self._conn.execute(
                "UPDATE compilation_episodes SET status='built', "
                "error_message=?, progress_json=?, updated_at=? WHERE episode=?",
                (msg, json.dumps(failed, ensure_ascii=False),
                 failed["updated_at"], ep_no))
            recovered.append(ep_no)
        if recovered:
            self._conn.commit()
        return recovered

    def used_video_ids(self) -> set[str]:
        placeholders = ",".join("?" * len(OCCUPYING_STATUSES))
        rows = self._conn.execute(
            f"SELECT t.video_id FROM compilation_tracks t "
            f"JOIN compilation_episodes e ON e.episode = t.episode "
            f"WHERE e.status IN ({placeholders})",
            OCCUPYING_STATUSES,
        ).fetchall()
        return {r["video_id"] for r in rows} | self.single_posted_ids()

    # ---- 单条投稿同步标记 ----
    def sync_single_posted(self, entries) -> int:
        """entries: [(video_id, task_id)]，返回同步后总数。"""
        now = _now_iso()
        for vid, task_id in entries:
            if vid:
                self._conn.execute(
                    "INSERT INTO compilation_single_posted VALUES (?, ?, ?) "
                    "ON CONFLICT(video_id) DO UPDATE SET task_id=excluded.task_id, "
                    "synced_at=excluded.synced_at", (vid, task_id or "", now))
        self._conn.commit()
        return len(self.single_posted_ids())

    def single_posted_ids(self) -> set[str]:
        try:
            rows = self._conn.execute(
                "SELECT video_id FROM compilation_single_posted").fetchall()
        except Exception:
            return set()
        return {r["video_id"] for r in rows}

    # ---- 往集编辑 ----
    def update_episode_fields(self, episode_no: int, **fields) -> None:
        allowed = {"title", "bvid", "status", "subtitle_status", "error_message",
                   "output_dir", "video_path", "metadata_json", "published_at",
                   "total_duration", "language", "progress_json"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        if "status" in sets and sets["status"] not in EPISODE_STATUSES:
            raise ValueError(f"未知集状态: {sets['status']}")
        sql = ", ".join(f"{k}=?" for k in sets)
        self._conn.execute(
            f"UPDATE compilation_episodes SET {sql}, updated_at=? WHERE episode=?",
            (*sets.values(), _now_iso(), int(episode_no)))
        self._conn.commit()

    def unmark_published(self, episode_no: int) -> str:
        ep = self.get_episode(episode_no)
        if ep is None:
            raise ValueError(f"第{episode_no}集不存在")
        status = "built" if ep.get("output_dir") else "planned"
        self.update_episode_fields(episode_no, status=status, published_at="")
        return status

    # ---- pool / license / skip ----
    def upsert_pool_items(self, items: Iterable) -> None:
        for item in items:
            get = item.get if isinstance(item, dict) else lambda k, d=None: getattr(item, k, d)
            cc_by = get("cc_by")
            # 语言排除/存量修正时强制覆盖分类（清掉误归的英文），
            # 否则沿用不降级：空分类不覆盖已有 catalog 分类。
            force = bool(get("force_classification") or get("exclusion_reason"))
            self._conn.execute(
                """
                INSERT INTO compilation_pool
                    (video_id, channel, channel_id, title, category, language,
                     duration, cc_by, source, description, exclusion_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    channel=CASE WHEN excluded.channel='' THEN compilation_pool.channel ELSE excluded.channel END,
                    channel_id=CASE WHEN excluded.channel_id='' THEN compilation_pool.channel_id ELSE excluded.channel_id END,
                    title=CASE WHEN excluded.title='' THEN compilation_pool.title ELSE excluded.title END,
                    category=CASE WHEN ? THEN excluded.category
                                  WHEN excluded.category='' THEN compilation_pool.category
                                  ELSE excluded.category END,
                    language=CASE WHEN ? THEN excluded.language
                                  WHEN excluded.language='' THEN compilation_pool.language
                                  ELSE excluded.language END,
                    duration=CASE WHEN excluded.duration=0 THEN compilation_pool.duration ELSE excluded.duration END,
                    cc_by=COALESCE(excluded.cc_by, compilation_pool.cc_by),
                    source=excluded.source,
                    description=CASE WHEN excluded.description='' THEN compilation_pool.description ELSE excluded.description END,
                    exclusion_reason=CASE WHEN ? THEN excluded.exclusion_reason
                                          WHEN excluded.exclusion_reason='' THEN compilation_pool.exclusion_reason
                                          ELSE excluded.exclusion_reason END
                """,
                (
                    get("video_id") or get("id"),
                    get("channel", "") or "",
                    get("channel_id", "") or "",
                    get("title", "") or "",
                    get("category", "") or "",
                    get("language", "") or get("detected_language", "") or "",
                    float(get("duration") or 0),
                    None if cc_by is None else int(bool(cc_by)),
                    get("source", "monitor") or "monitor",
                    get("description", "") or "",
                    get("exclusion_reason", "") or "",
                    int(force), int(force), int(force),
                ),
            )
        self._conn.commit()

    def license_cache(self) -> dict:
        rows = self._conn.execute("SELECT * FROM compilation_license_cache").fetchall()
        return {
            r["video_id"]: {
                "license": r["license"],
                "channel": r["channel"],
                "cc_by": bool(r["cc_by"]),
                "checked_at": r["checked_at"],
            }
            for r in rows
        }

    def save_license(self, video_id: str, info: dict) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO compilation_license_cache VALUES (?, ?, ?, ?, ?)",
            (
                video_id,
                info.get("license"),
                info.get("channel", ""),
                int(bool(info.get("cc_by"))),
                info.get("checked_at") or _now_iso(),
            ),
        )
        if not info.get("cc_by"):
            self._conn.execute(
                "INSERT OR REPLACE INTO compilation_permanent_skip VALUES (?, ?, ?, ?, ?)",
                (
                    video_id,
                    info.get("skip_reason", "not_cc_by"),
                    info.get("license"),
                    info.get("channel", ""),
                    _now_iso(),
                ),
            )
        self._conn.commit()

    def permanent_skip_ids(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT video_id FROM compilation_permanent_skip"
        ).fetchall()
        return {r["video_id"] for r in rows}

    # ---- legacy import ----
    def import_legacy_state(self, state: dict) -> dict:
        """导入旧脚本 state.json（license_cache / permanent_skip / episodes）。"""
        counts = {"license_cache": 0, "permanent_skip": 0, "episodes": 0}
        for vid, info in (state.get("license_cache") or {}).items():
            self._conn.execute(
                "INSERT OR REPLACE INTO compilation_license_cache VALUES (?, ?, ?, ?, ?)",
                (
                    vid,
                    info.get("license"),
                    info.get("channel", ""),
                    int(bool(info.get("cc_by"))),
                    info.get("checked_at", ""),
                ),
            )
            counts["license_cache"] += 1
        for vid, info in (state.get("permanent_skip") or {}).items():
            self._conn.execute(
                "INSERT OR REPLACE INTO compilation_permanent_skip VALUES (?, ?, ?, ?, ?)",
                (
                    vid,
                    info.get("reason", ""),
                    info.get("license"),
                    info.get("channel", ""),
                    info.get("at", ""),
                ),
            )
            counts["permanent_skip"] += 1
        self._conn.commit()
        for ep in (state.get("episodes") or {}).values():
            self.upsert_episode(ep)
            counts["episodes"] += 1
        return counts

    def import_legacy_state_file(self, path: str) -> dict:
        with open(path, encoding="utf-8") as f:
            return self.import_legacy_state(json.load(f))


    def update_pool_author(self, video_id: str, channel: str, channel_id: str = "") -> None:
        self._conn.execute(
            "UPDATE compilation_pool SET channel=?, "
            "channel_id=CASE WHEN ?='' THEN channel_id ELSE ? END WHERE video_id=?",
            (channel, channel_id, channel_id, video_id))
        self._conn.commit()

    def refresh_used_markers(self) -> None:
        """按已占用集的曲目回填 pool.used_by_episode（同步新入池的已用歌也标上）。"""
        placeholders = ",".join("?" * len(OCCUPYING_STATUSES))
        self._conn.execute(
            f"UPDATE compilation_pool SET used_by_episode = ("
            f"SELECT t.episode FROM compilation_tracks t "
            f"JOIN compilation_episodes e ON e.episode = t.episode "
            f"WHERE t.video_id = compilation_pool.video_id "
            f"AND e.status IN ({placeholders}) ORDER BY t.episode LIMIT 1)",
            OCCUPYING_STATUSES)
        self._conn.commit()

    # ---- 监控同步报告 ----
    def save_sync_report(self, report: dict) -> None:
        self._conn.execute(
            "INSERT INTO compilation_sync_meta VALUES ('monitor_sync', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(report, ensure_ascii=False),))
        self._conn.commit()

    def last_sync_report(self) -> dict:
        try:
            row = self._conn.execute(
                "SELECT value FROM compilation_sync_meta WHERE key='monitor_sync'"
            ).fetchone()
        except Exception:
            return {}
        if not row:
            return {}
        try:
            return json.loads(row["value"] or "{}")
        except Exception:
            return {}
