# -*- coding: utf-8 -*-
"""往期全可编辑 + 单条投稿同步标记单测。"""

import json
import os
import sqlite3
import tempfile
import unittest

from flask import Flask
from PIL import Image

from modules.compilation.builder import BuildResult
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState

POOL = [
    {"video_id": "zh1", "title": "小星星", "category": "Chinese single",
     "duration": 120, "channel": "wekiz song", "cc_by": True},
    {"video_id": "zh2", "title": "两只老虎", "category": "Chinese single",
     "duration": 130, "channel": "wekiz song", "cc_by": True},
    {"video_id": "en1", "title": "Twinkle", "category": "English single",
     "duration": 120, "channel": "wekiz song", "cc_by": True},
    {"video_id": "single1", "title": "已单发", "category": "Chinese single",
     "duration": 100, "channel": "wekiz song", "cc_by": True},
]


class EpisodeEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "compilation.db")
        # 假任务库：single1 已投稿，zh2 仅下载未投稿
        self.tasks_db = os.path.join(self.tmp.name, "tasks.db")
        conn = sqlite3.connect(self.tasks_db)
        conn.execute("CREATE TABLE tasks (id TEXT, youtube_url TEXT, status TEXT,"
                     " bilibili_upload_response TEXT, acfun_upload_response TEXT)")
        conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?)", [
            ("t1", "https://www.youtube.com/watch?v=single1", "completed", "{}", ""),
            ("t2", "https://youtu.be/zh2", "downloaded", "", ""),
            ("t3", "https://www.youtube.com/shorts/en1", "failed", "{}", ""),
        ])
        conn.commit(); conn.close()
        self.restored = []
        app = Flask(__name__, template_folder="../templates", static_folder="../static")
        app.secret_key = "test"
        for name in ("index", "tasks", "manual_review", "youtube_monitor_index",
                     "settings", "logout"):
            app.add_url_rule(f"/{name}", endpoint=name, view_func=lambda: "")
        from datetime import datetime
        app.context_processor(lambda: {"csrf_token": "t", "now": datetime.now(),
                                       "app_settings": {}, "show_logout_in_nav": False})
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(self.db),
            pool_loader=lambda state: [dict(i) for i in POOL],
            build_runner=self._fake_build,
            publish_runner=lambda path: "BVpub",
            tasks_db_path=self.tasks_db,
            cover_restorer=lambda v, h, vert: self.restored.append((v, h, vert)),
            run_async=False,
        ))
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_build(self, request):
        out = os.path.join(self.tmp.name, f"ep{request.episode_no}")
        os.makedirs(out, exist_ok=True)
        stem = f"stem{request.episode_no}"
        from modules.compilation.metadata import build_metadata, posting_info_text
        items = [{"video_id": i["video_id"], "name": i["title"],
                  "duration": i["duration"]} for i in request.items]
        meta = build_metadata(episode_no=request.episode_no,
                              language=request.language, items=items,
                              video_path=os.path.join(out, f"{stem}.mp4"))
        meta["subtitle_status"] = "done" if request.language == "英文" else "not_needed"
        meta["subtitle_report"] = {"missing": ["enX"], "with_subtitle": 1,
                                   "total_tracks": 1}
        with open(os.path.join(out, f"{stem}-metadata.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        with open(os.path.join(out, f"{stem}-投稿信息.txt"), "w", encoding="utf-8") as f:
            f.write(posting_info_text(meta))
        open(os.path.join(out, f"{stem}.mp4"), "wb").write(b"x")
        with open(os.path.join(out, f"{stem}-中文字幕.srt"), "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\n一闪一闪\n")
        for suffix, size in (("-横版封面.jpg", (1600, 1200)),
                             ("-竖版封面.jpg", (1200, 1600))):
            Image.new("RGB", size).save(os.path.join(out, stem + suffix))
        return BuildResult(
            episode_no=request.episode_no, output_dir=out,
            video_path=os.path.join(out, f"{stem}.mp4"),
            cover_path=os.path.join(out, f"{stem}-横版封面.jpg"),
            cover_vertical_path=os.path.join(out, f"{stem}-竖版封面.jpg"),
            metadata_path=os.path.join(out, f"{stem}-metadata.json"),
            posting_info_path=os.path.join(out, f"{stem}-投稿信息.txt"),
            total_duration=sum(i["duration"] for i in request.items),
            subtitle_status=meta["subtitle_status"],
            subtitle_report=meta["subtitle_report"])

    def _build_zh(self):
        self.client.post("/compilation/api/plan", json={"video_ids": ["zh1", "zh2"]})
        self.client.post("/compilation/api/episodes/1/build", json={})

    def test_single_posted_sync_excludes_pool(self):
        data = self.client.get("/compilation/api/pool").get_json()
        self.assertEqual(data["synced_single_count"], 2)  # single1 + en1(有响应)
        used = {i["video_id"]: i["used"] for i in data["items"]}
        self.assertTrue(used["single1"])
        self.assertFalse(used["zh2"])  # 仅下载未投稿不标
        # 单发过的不能再入期
        resp = self.client.post("/compilation/api/plan",
                                json={"video_ids": ["single1"]})
        self.assertEqual(resp.status_code, 400)

    def test_detail_and_metadata_edit_saved_to_files(self):
        self._build_zh()
        d = self.client.get("/compilation/api/episodes/1").get_json()
        self.assertTrue(d["can_load_plan"])
        self.assertTrue(d["covers"]["horizontal"])
        self.assertTrue(d["covers"]["vertical"])
        r = self.client.post("/compilation/api/episodes/1/metadata", json={
            "title": "自定义标题", "partition_id": 27, "tags": "中文儿歌, 早教",
            "source": "wekiz song（CC BY授权）", "description": "新简介",
            "douyin_caption": "自定义标题\n#中文儿歌 #早教 "}).get_json()
        self.assertTrue(r["success"], r)
        self.assertTrue(any("标题未以" in w for w in r["warnings"]))
        meta_file = [f for f in r["written_files"] if f.endswith("-metadata.json")][0]
        saved = json.load(open(meta_file, encoding="utf-8"))
        self.assertEqual(saved["title"], "自定义标题")
        self.assertEqual(saved["tags"], ["中文儿歌", "早教"])
        info = open([f for f in r["written_files"]
                     if f.endswith("-投稿信息.txt")][0], encoding="utf-8").read()
        self.assertIn("自定义标题", info)
        # 校验红线
        bad = self.client.post("/compilation/api/episodes/1/metadata",
                               json={"source": ""})
        self.assertEqual(bad.status_code, 400)
        bad2 = self.client.post("/compilation/api/episodes/1/metadata", json={
            "douyin_caption": "t\n#a #b #c #d #e #f "})
        self.assertEqual(bad2.status_code, 400)

    def test_load_plan_and_published_readonly(self):
        self._build_zh()
        r = self.client.post("/compilation/api/episodes/1/load-plan",
                             json={}).get_json()
        self.assertEqual([i["video_id"] for i in r["items"]], ["zh1", "zh2"])
        # 改顺序保存
        resp = self.client.post("/compilation/api/plan",
                                json={"episode": 1, "video_ids": ["zh2", "zh1"]})
        self.assertTrue(resp.get_json()["success"])
        self.client.post("/compilation/api/episodes/1/build", json={})
        self.client.post("/compilation/api/episodes/1/publication",
                         json={"mark_published": True, "bvid": "BVmanual1"})
        d = self.client.get("/compilation/api/episodes/1").get_json()
        self.assertTrue(d["tracks_readonly"])
        self.assertFalse(d["can_load_plan"])
        resp = self.client.post("/compilation/api/episodes/1/load-plan", json={})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/compilation/api/plan",
                                json={"episode": 1, "video_ids": ["zh1"]})
        self.assertEqual(resp.status_code, 400)
        # 已投稿元数据仍可编辑、BV 可改、取消标记
        r = self.client.post("/compilation/api/episodes/1/metadata",
                             json={"title": "已投稿改标题"}).get_json()
        self.assertTrue(r["success"])
        r = self.client.post("/compilation/api/episodes/1/publication",
                             json={"bvid": "BVmanual2"}).get_json()
        self.assertEqual(r["bvid"], "BVmanual2")
        r = self.client.post("/compilation/api/episodes/1/publication",
                             json={"unmark": True}).get_json()
        self.assertEqual(r["status"], "built")

    def test_subtitle_detail_retranslate_and_cover_restore(self):
        self.client.post("/compilation/api/plan", json={"video_ids": ["en1"]})
        # en1 被单条同步标记占用时计划会失败；先清同步表模拟未单发
        state = CompilationState(self.db)
        state._conn.execute("DELETE FROM compilation_single_posted")
        state._conn.commit(); state.close()
        os.remove(self.tasks_db)
        self.client.post("/compilation/api/plan", json={"video_ids": ["en1"]})
        self.client.post("/compilation/api/episodes/1/build", json={})
        d = self.client.get("/compilation/api/episodes/1").get_json()
        self.assertEqual(d["subtitle"]["status"], "done")
        self.assertEqual(d["subtitle"]["missing"], ["enX"])
        self.assertIn("一闪一闪", d["subtitle"]["zh_text"])
        r = self.client.post("/compilation/api/episodes/1/retranslate",
                             json={}).get_json()
        self.assertTrue(r["success"], r)
        r = self.client.post(
            "/compilation/api/episodes/1/cover/horizontal/restore",
            json={}).get_json()
        self.assertTrue(r["success"], r)
        self.assertEqual(len(self.restored), 1)


if __name__ == "__main__":
    unittest.main()
