# -*- coding: utf-8 -*-
"""合集合成任务同步到 Y2A 任务列表（方案 A）。

在现有任务库 db/tasks.db 建一条确定性 ID 的任务记录
（compilation-ep<集号>），状态随合成进度同步，任务列表自然展示。

安全边界（不污染单曲管线）：
- 状态用 compilation_* 自定义值，不用 pending/failed 等管线状态，
  任务调度器只拾取 pending、卡住重置只认 PROCESSING_STATES，
  合集任务不会被单曲管线误启动/重置/重试；
- youtube_url 存 compilation://episode/<集号> 占位（NOT NULL 约束），
  单条投稿同步按 YouTube ID 正则提取，不会误标；
- 重复合成 upsert 同一条，不刷屏。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Optional

# 合集状态 -> 任务状态（自定义，不进单曲管线状态机）
STATUS_MAP = {
    "planned": "compilation_planned",
    "building": "compilation_building",
    "built": "compilation_built",
    "uploading": "compilation_building",
    "failed": "compilation_failed",
    "published": "completed",
}

PROGRESS_MAP = {
    "planned": "合集已计划，待合成",
    "building": "合集视频合成中",
    "built": "合集已合成，待投稿",
    "uploading": "合集投稿中",
    "failed": "合集合成失败",
    "published": "合集已投稿",
}


def progress_text(ep: dict) -> str:
    """任务列表 upload_progress：building 时带真实百分比与阶段详情。"""
    status = ep.get("status") or "planned"
    prog = ep.get("progress") or {}
    if status in ("building", "uploading") and prog:
        detail = prog.get("detail") or prog.get("stage_label") or (
            "投稿上传中" if status == "uploading" else "合成中")
        percent = prog.get("percent")
        suffix = f" {float(percent):.0f}%" if percent is not None else ""
        return f"合集{detail}{suffix}"
    if status == "built":
        return "合集已合成 100%，待投稿"
    return PROGRESS_MAP.get(status, "")


def task_id_for(episode_no: int) -> str:
    return f"compilation-ep{int(episode_no)}"


def resolve_tasks_db_path(tasks_db_path: Optional[str] = None) -> str:
    if tasks_db_path:
        return tasks_db_path
    try:
        from ..utils import get_app_subdir

        return os.path.join(get_app_subdir("db"), "tasks.db")
    except Exception:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, "db", "tasks.db")


def sync_episode_task(ep: dict, tasks_db_path: Optional[str] = None,
                      title: str = "", metadata: Optional[dict] = None) -> Optional[str]:
    """把一集 upsert 进任务库。失败返回 None，不阻断合成主流程。"""
    if not ep:
        return None
    ep_no = int(ep["episode"])
    status = STATUS_MAP.get(ep.get("status") or "planned", "compilation_planned")
    meta = metadata or {}
    display_title = (title or meta.get("title") or ep.get("title")
                     or f"儿歌合集 第{ep_no}集")
    bvid = ep.get("bvid") or ""
    bili_resp = json.dumps({"bvid": bvid}, ensure_ascii=False) if bvid else None
    tags = meta.get("tags")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    path = resolve_tasks_db_path(tasks_db_path)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        conn = sqlite3.connect(path, timeout=5)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            if not cols:
                return None  # 任务库尚未初始化，不抢先建表
            values = {
                "id": task_id_for(ep_no),
                "youtube_url": f"compilation://episode/{ep_no}",
                "upload_target": "bilibili",
                "status": status,
                "video_title_original": display_title,
                "video_title_translated": display_title,
                "description_translated": meta.get("description") or "",
                "tags_generated": json.dumps(tags, ensure_ascii=False) if tags else None,
                "selected_partition_id_bilibili": str(meta.get("partition_id") or 27),
                "video_path_local": ep.get("video_path") or "",
                "error_message": ep.get("error_message") or None,
                "upload_progress": progress_text(ep),
                "bilibili_upload_response": bili_resp,
                "updated_at": now,
            }
            values = {k: v for k, v in values.items() if k in cols}
            # 无变化不写：往集列表轮询会反复 sync，若每次都刷 updated_at，
            # 任务列表时间永远显示「刚刚」。只有状态/进度/标题等真变了才更新。
            existing = conn.execute(
                f"SELECT {', '.join(values)} FROM tasks WHERE id = ?",
                (values["id"],)).fetchone()
            if existing is not None and all(
                    (existing[i] or None) == (values[k] or None)
                    or str(existing[i]) == str(values[k])
                    for i, k in enumerate(values) if k != "updated_at"):
                return task_id_for(ep_no)
            names = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            updates = ", ".join(f"{k}=excluded.{k}" for k in values if k != "id")
            conn.execute(
                f"INSERT INTO tasks ({names}) VALUES ({marks}) "
                f"ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(values.values()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return None
    return task_id_for(ep_no)
