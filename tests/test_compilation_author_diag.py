# -*- coding: utf-8 -*-
"""作者归一化筛选 + 监控诊断报告单测。"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask

from modules.compilation.catalog import normalize_author, sync_monitor_pool
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState

AUTHORS = [{"name": "wekiz song", "channel_ids": ["UCwekiz"]},
           {"name": "Super Simple Songs", "channel_ids": ["UCsss"]}]


def make_monitor_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE monitor_configs (
            id INTEGER PRIMARY KEY, name TEXT, enabled BOOLEAN,
            channel_ids TEXT, exclude_channel_ids TEXT,
            last_run_time TEXT, created_time TEXT, channel_mode TEXT,
            start_date TEXT, end_date TEXT, historical_offset INTEGER,
            historical_progress_date TEXT, max_results INTEGER);
        CREATE TABLE monitor_history (
            id INTEGER PRIMARY KEY, config_id INTEGER, video_id TEXT,
            video_title TEXT, channel_title TEXT, duration TEXT,
            published_at TEXT, run_time TEXT);
    """)
    conn.execute("INSERT INTO monitor_configs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (1, "wekiz song", 1, "UCwekiz", "", "2026-12-20 13:40:00",
                  "2026-12-19", "historical", "2016-10-28", "", 20, "", 10))
    conn.executemany("INSERT INTO monitor_history VALUES (?,?,?,?,?,?,?,?)", [
        (1, 1, "n1", "New Song", "Wekiz Nursery Rhymes & Songs For Children",
         "PT2M", "", "2026-12-19 03:23:52"),
        (2, 1, "n2", "Another Song", "Wekiz Nursery Rhymes & Songs For Children",
         "PT2M", "", "2026-12-19 03:23:52"),
    ])
    conn.commit()
    conn.close()


class AuthorDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor_db = os.path.join(self.tmp.name, "youtube_monitor.db")
        make_monitor_db(self.monitor_db)
        self.state = CompilationState(os.path.join(self.tmp.name, "compilation.db"))
        # catalog 存量：channel 为频道全称 / 空（靠核验记录归属）/ channel_id
        self.state.upsert_pool_items([
            {"video_id": "c1", "title": "Old Song One", "category": "English single",
             "language": "英文", "duration": 120, "source": "catalog", "cc_by": True,
             "channel": "Wekiz Nursery Rhymes & Songs For Children"},
            {"video_id": "c2", "title": "Old Song Two", "category": "English single",
             "language": "英文", "duration": 120, "source": "catalog", "cc_by": True,
             "channel": ""},
            {"video_id": "c3", "title": "Old Song Three", "category": "Chinese single",
             "language": "中文", "duration": 120, "source": "catalog", "cc_by": True,
             "channel": "whatever", "channel_id": "UCwekiz"},
        ])
        self.state.save_license("c2", {"license": "L", "channel": "wekiz song",
                                       "cc_by": True})

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_normalize_author_variants(self):
        self.assertEqual(normalize_author(
            "Wekiz Nursery Rhymes & Songs For Children", "", AUTHORS), "wekiz song")
        self.assertEqual(normalize_author("wekizsong", "", AUTHORS), "wekiz song")
        self.assertEqual(normalize_author("anything", "UCwekiz", AUTHORS), "wekiz song")
        self.assertEqual(normalize_author("Unknown Channel", "", AUTHORS),
                         "Unknown Channel")

    def test_sync_backfills_stock_author_and_diagnostics(self):
        report = sync_monitor_pool(self.state, self.monitor_db)
        pool = {i["video_id"]: i for i in self.state.get_pool_items()}
        # 存量+监控新入池全部归一到 wekiz song
        self.assertEqual({pool[v]["channel"] for v in ("c1", "c2", "c3", "n1", "n2")},
                         {"wekiz song"})
        self.assertEqual(pool["c1"]["channel_id"], "UCwekiz")
        diag = report["authors"][0]["diagnostics"]
        self.assertEqual(diag["channel_mode"], "historical")
        self.assertEqual(diag["start_date"], "2016-10-28")
        self.assertEqual(diag["end_date"], "")
        self.assertEqual(diag["historical_offset"], 20)
        self.assertEqual(diag["max_results"], 10)
        self.assertEqual(diag["history_total"], 2)
        self.assertEqual(diag["last_run_discovered"], 2)
        self.assertEqual(diag["last_run_time"], "2026-12-20 21:40:00")  # UTC+8 显示

    def test_api_author_filter_keeps_stock(self):
        app = Flask(__name__, template_folder=os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"))
        app.secret_key = "test"
        state_path = os.path.join(self.tmp.name, "compilation.db")
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(state_path),
            monitor_db_path=self.monitor_db,
            tasks_db_path="/nonexistent/tasks.db", run_async=False))
        client = app.test_client()
        all_items = client.get("/compilation/api/pool").get_json()
        filtered = client.get(
            "/compilation/api/pool?author=wekiz%20song").get_json()
        self.assertEqual({i["video_id"] for i in filtered["items"]},
                         {"c1", "c2", "c3", "n1", "n2"})
        self.assertEqual(len(filtered["items"]), len(all_items["items"]))
        # 下拉只列归一化作者，不出现频道全称
        self.assertEqual(filtered["authors"], ["wekiz song"])
        diag = filtered["monitor_sync"]["authors"][0]["diagnostics"]
        self.assertEqual(diag["history_total"], 2)


if __name__ == "__main__":
    unittest.main()
