# -*- coding: utf-8 -*-
"""合集任务同步到任务列表（方案A）单测。"""

import json
import os
import sqlite3
import tempfile
import unittest

from modules.compilation.task_sync import STATUS_MAP, sync_episode_task, task_id_for


def make_tasks_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE tasks (
            id TEXT PRIMARY KEY, youtube_url TEXT NOT NULL,
            upload_target TEXT DEFAULT 'acfun', status TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            video_title_original TEXT, video_title_translated TEXT,
            description_translated TEXT, tags_generated TEXT,
            selected_partition_id_bilibili TEXT, video_path_local TEXT,
            error_message TEXT, upload_progress TEXT,
            bilibili_upload_response TEXT)""")
    conn.commit()
    conn.close()


class TaskSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "tasks.db")
        make_tasks_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        out = [dict(r) for r in conn.execute("SELECT * FROM tasks")]
        conn.close()
        return out

    def test_build_lifecycle_single_row(self):
        ep = {"episode": 2, "status": "building", "title": "英文儿歌合集 第2集"}
        self.assertEqual(sync_episode_task(ep, self.db), "compilation-ep2")
        ep = {**ep, "status": "built", "video_path": "/tmp/ep2.mp4"}
        sync_episode_task(ep, self.db)
        sync_episode_task(ep, self.db)  # 重复合成不刷屏
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "compilation_built")
        self.assertEqual(rows[0]["upload_target"], "bilibili")
        self.assertEqual(rows[0]["youtube_url"], "compilation://episode/2")
        self.assertIn("待投稿", rows[0]["upload_progress"])

    def test_failed_and_published(self):
        sync_episode_task({"episode": 3, "status": "failed",
                           "error_message": "下载失败"}, self.db)
        row = self.rows()[0]
        self.assertEqual(row["status"], "compilation_failed")
        self.assertEqual(row["error_message"], "下载失败")
        sync_episode_task({"episode": 3, "status": "published",
                           "bvid": "BV1xx", "error_message": ""}, self.db,
                          metadata={"title": "t", "tags": ["儿歌"], "partition_id": 27})
        row = self.rows()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(json.loads(row["bilibili_upload_response"])["bvid"], "BV1xx")
        self.assertEqual(json.loads(row["tags_generated"]), ["儿歌"])

    def test_statuses_avoid_pipeline(self):
        # 自定义状态不进单曲管线：调度只拾 pending、重置只认 PROCESSING_STATES
        for mapped in STATUS_MAP.values():
            self.assertNotIn(mapped, ("pending", "failed", "downloading",
                                      "encoding_video", "uploading"))

    def test_unchanged_sync_keeps_updated_at(self):
        # 往集列表轮询反复 sync：无变化不刷 updated_at，
        # 否则任务列表时间永远「刚刚」
        ep = {"episode": 2, "status": "published", "title": "t", "bvid": "BV1"}
        sync_episode_task(ep, self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET updated_at='2026-12-20 10:00:00'")
        conn.commit()
        conn.close()
        sync_episode_task(ep, self.db)
        sync_episode_task(ep, self.db)
        self.assertEqual(self.rows()[0]["updated_at"], "2026-12-20 10:00:00")
        # 真有变化（进度推进）才更新
        sync_episode_task({**ep, "status": "building",
                           "progress": {"stage": "download", "percent": 10,
                                        "detail": "下载第1/12首"}}, self.db)
        self.assertNotEqual(self.rows()[0]["updated_at"], "2026-12-20 10:00:00")

    def test_missing_tasks_table_noop(self):
        empty = os.path.join(self.tmp.name, "empty.db")
        sqlite3.connect(empty).close()
        self.assertIsNone(sync_episode_task(
            {"episode": 1, "status": "built"}, empty))


if __name__ == "__main__":
    unittest.main()
