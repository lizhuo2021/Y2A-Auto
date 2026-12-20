# -*- coding: utf-8 -*-
"""候选池与 YouTube 监控作者同步单测。"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask

from modules.compilation.catalog import (
    CC_BY_LICENSE, parse_duration_seconds, sync_monitor_pool)
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState


def make_monitor_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE monitor_configs (
            id INTEGER PRIMARY KEY, name TEXT, enabled BOOLEAN,
            channel_ids TEXT, exclude_channel_ids TEXT,
            last_run_time TEXT, created_time TEXT);
        CREATE TABLE monitor_history (
            id INTEGER PRIMARY KEY, config_id INTEGER, video_id TEXT,
            video_title TEXT, channel_title TEXT, duration TEXT,
            published_at TEXT, run_time TEXT);
    """)
    conn.executemany("INSERT INTO monitor_configs VALUES (?,?,?,?,?,?,?)", [
        (1, "wekiz song", 1, "UCwekiz", "", "2026-12-19", "2026-12-19"),
        (2, "Super Simple Songs", 1, "UCsss", "", "2026-11-15", "2026-11-15"),
        (3, "Baby Shark - Pinkfong", 1, "UCpink", "", "", "2026-11-14"),
        (4, "停用作者", 0, "UCoff", "", "", "2026-11-13"),
    ])
    conn.executemany("INSERT INTO monitor_history VALUES (?,?,?,?,?,?,?,?)", [
        (1, 1, "w1", "Twinkle Twinkle", "wekiz song", "PT2M3S", "", "2026-12-19"),
        (2, 1, "w1", "Twinkle Twinkle", "wekiz song", "PT2M3S", "", "2026-12-19"),
        (3, 1, "w2", "小星星中文版", "wekiz song", "PT1M40S", "", "2026-12-19"),
        (4, 1, "w3", "儿歌合集 60分钟", "wekiz song", "PT60M", "", "2026-12-19"),
        (5, 2, "s1", "Fruit Is Yummy", "Super Simple Songs", "PT2M", "", "2026-11-15"),
        (6, 3, "p1", "Baby Shark", "Pinkfong", "PT2M", "", "2026-11-15"),
        (7, 4, "o1", "Old Song", "停用作者", "PT2M", "", "2026-11-15"),
    ])
    conn.commit()
    conn.close()


class MonitorSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor_db = os.path.join(self.tmp.name, "youtube_monitor.db")
        make_monitor_db(self.monitor_db)
        self.state = CompilationState(os.path.join(self.tmp.name, "compilation.db"))

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_parse_iso_duration(self):
        self.assertEqual(parse_duration_seconds("PT2M3S"), 123)
        self.assertEqual(parse_duration_seconds("PT1H2M"), 3720)
        self.assertEqual(parse_duration_seconds(95), 95)
        self.assertEqual(parse_duration_seconds(""), 0)

    def test_sync_pool_blacklist_visible_and_dedupe(self):
        report = sync_monitor_pool(self.state, self.monitor_db)
        authors = {a["name"]: a for a in report["authors"]}
        self.assertEqual(authors["wekiz song"]["channel_ids"], ["UCwekiz"])
        self.assertEqual(authors["wekiz song"]["discovered"], 3)  # w1 去重
        self.assertEqual(authors["wekiz song"]["pooled"], 3)
        self.assertEqual(authors["wekiz song"]["unverified"], 3)
        self.assertEqual(authors["wekiz song"]["skipped_non_single"], 1)
        sss = authors["Super Simple Songs"]
        self.assertTrue(sss["blacklisted"])
        self.assertEqual(sss["excluded_reason"], "已排除：版权品牌")
        self.assertEqual(sss["blocked_blacklist"], 1)
        self.assertEqual(sss["pooled"], 0)
        self.assertEqual(authors["Baby Shark - Pinkfong"]["blocked_blacklist"], 1)
        self.assertEqual(authors["停用作者"]["excluded_reason"], "已停用")
        self.assertEqual(authors["停用作者"]["pooled"], 0)
        pool = {i["video_id"]: i for i in self.state.get_pool_items()}
        self.assertEqual(set(pool), {"w1", "w2", "w3"})  # 黑名单/停用不入池
        self.assertEqual(pool["w1"]["duration"], 123)
        self.assertEqual(pool["w1"]["category"], "English single")
        self.assertIsNone(pool["w1"]["cc_by"])  # unverified
        self.assertEqual(pool["w3"]["category"], "")  # 非单曲留痕不可选
        self.assertTrue(report["last_sync_at"])
        self.assertEqual(self.state.last_sync_report()["totals"]["pooled"], 3)

    def test_sync_preserves_used_and_license_and_catalog_category(self):
        # 存量 catalog 分类 + 已用 + 已核验，同步后不被降级覆盖
        self.state.upsert_pool_items([{
            "video_id": "w3", "title": "儿歌合集 60分钟", "category": "Chinese single",
            "language": "中文", "duration": 3600, "channel": "wekiz song",
            "channel_id": "UCwekiz", "source": "catalog", "cc_by": True}])
        self.state.save_license("w1", {"license": CC_BY_LICENSE,
                                       "channel": "wekiz song", "cc_by": True})
        self.state.upsert_episode({
            "episode": 1, "language": "英文", "status": "published",
            "items": [{"video_id": "w1", "title": "Twinkle Twinkle",
                       "category": "English single", "language": "英文",
                       "duration": 123}]})
        report = sync_monitor_pool(self.state, self.monitor_db)
        pool = {i["video_id"]: i for i in self.state.get_pool_items()}
        self.assertEqual(pool["w3"]["category"], "Chinese single")
        self.assertEqual(pool["w1"]["cc_by"], 1)
        self.assertEqual(pool["w1"]["used_by_episode"], 1)
        wekiz = [a for a in report["authors"] if a["name"] == "wekiz song"][0]
        self.assertEqual(wekiz["verified_cc_by"], 1)
        self.assertEqual(wekiz["unverified"], 2)

    def test_api_pool_sync_and_verify(self):
        def fetcher(vid):
            if vid == "w2":
                return {"license": CC_BY_LICENSE, "channel": "wekiz song"}
            return {"license": None, "channel": "wekiz song"}

        app = Flask(__name__, template_folder=os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"))
        app.secret_key = "test"
        state_path = os.path.join(self.tmp.name, "compilation.db")
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(state_path),
            monitor_db_path=self.monitor_db, license_fetcher=fetcher,
            tasks_db_path="/nonexistent/tasks.db", run_async=False))
        client = app.test_client()

        data = client.get("/compilation/api/pool").get_json()
        self.assertTrue(data["success"])
        sync = data["monitor_sync"]
        self.assertEqual(sync["totals"]["blocked_blacklist"], 2)
        names = {a["name"] for a in sync["authors"]}
        self.assertIn("Super Simple Songs", names)  # 黑名单可见不消失
        items = {i["video_id"]: i for i in data["items"]}
        self.assertEqual(items["w1"]["license_status"], "unverified")
        self.assertTrue(items["w1"]["selectable"])
        self.assertFalse(items["w3"]["selectable"])  # 非单曲不可选

        resp = client.post("/compilation/api/pool/sync", json={})
        self.assertTrue(resp.get_json()["success"])

        ok = client.post("/compilation/api/pool/w2/verify", json={}).get_json()
        self.assertTrue(ok["item"]["cc_by"])
        self.assertEqual(ok["item"]["license_status"], "cc_by")
        bad = client.post("/compilation/api/pool/w1/verify", json={}).get_json()
        self.assertFalse(bad["item"]["cc_by"])
        self.assertFalse(bad["item"]["selectable"])
        # 非 CC BY 后从候选池展示消失且永久跳过
        data = client.get("/compilation/api/pool").get_json()
        self.assertNotIn("w1", {i["video_id"] for i in data["items"]})
        self.assertIn("w1", self.state.permanent_skip_ids())


if __name__ == "__main__":
    unittest.main()
