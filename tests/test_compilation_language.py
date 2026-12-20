# -*- coding: utf-8 -*-
"""语言提前识别单测：韩语误归英文的修复。"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules.compilation.catalog import (
    CC_BY_LICENSE, build_pool, classify_single, classify_with_reason,
    sync_monitor_pool)
from modules.compilation.planner import plan_episode
from modules.compilation.state import CompilationState


class LanguageDetectTests(unittest.TestCase):
    def test_korean_title_excluded(self):
        cat, lang, reason = classify_with_reason("동요 모음", 120)
        self.assertIsNone(cat)
        self.assertEqual(lang, "韩语")
        self.assertEqual(reason, "含韩语标题已排除")
        # 谚文字母（U+1100 区/兼容字母）也判韩语
        self.assertEqual(classify_with_reason("ᄀᄂᄃ 노래", 120)[1], "韩语")
        self.assertEqual(classify_with_reason("ㄱㄴㄷ", 120)[1], "韩语")

    def test_english_korean_mixed_excluded_even_with_hint(self):
        # catalog 误标 English single 也拦下（含简介韩语）
        self.assertIsNone(classify_single(
            "English Song 동요", 120, "English single"))
        cat, lang, reason = classify_with_reason(
            "Twinkle Twinkle", 120, "English single", "한국어 동요입니다")
        self.assertIsNone(cat)
        self.assertEqual((lang, reason), ("韩语", "含韩语简介已排除"))
        # 中韩混排同样优先判韩语
        self.assertEqual(classify_with_reason("小星星 동요", 120)[1], "韩语")

    def test_bilingual_and_pure_english_not_killed(self):
        self.assertEqual(
            classify_single("小星星 | Twinkle 双语", 120),
            "EN+ZH bilingual single")
        self.assertEqual(classify_single("Twinkle Twinkle", 120),
                         "English single")
        self.assertEqual(classify_single("小星星中文版", 120),
                         "Chinese single")
        # 中英混排无双语标记仍待确认（不误杀、不误归英文）
        self.assertIsNone(classify_single("六只小鸭子 | Six Little Ducks", 126))

    def test_wekiz_bilingual_title_patterns(self):
        # wekiz 双语单曲标题固定「English & Chinese」，全英文标题
        # 以前误归纯英文（catalog 实测 13 首）
        for title in (
                "Head Shoulders Knees and Toes l English & Chinese l Wekiz Songs for Children",
                "BINGO l English & Chinese l Wekiz Songs for Children",
                "Wekiz Eng Chi 27",
                "Twinkle Twinkle 中英双语版"):
            self.assertEqual(classify_single(title, 200),
                             "EN+ZH bilingual single", title)
        # catalog 误标英文单曲时双语标记优先
        self.assertEqual(classify_single(
            "BINGO l English & Chinese", 246, "English single"),
            "EN+ZH bilingual single")
        # 英韩双语仍排除，不误判中英双语
        self.assertEqual(classify_with_reason(
            "Five Little Ducks | Korean & English", 286)[1], "韩语")
        # and more 是 wekiz 合集命名，不是单曲
        self.assertIsNone(classify_single(
            "ABC Song and more｜Best Songs of Wekiz", 416, "English single"))

    def test_japanese_and_cyrillic_excluded(self):
        self.assertEqual(classify_with_reason("こどものうた", 120)[1], "日语")
        cat, lang, reason = classify_with_reason("Песенка для детей", 120)
        self.assertIsNone(cat)
        self.assertEqual(lang, "其他语言")
        self.assertIn("西里尔", reason)

    def test_language_metadata_priority_and_conflict(self):
        # 元数据韩语 + 英文标题 -> 排除
        cat, lang, reason = classify_with_reason(
            "Twinkle Twinkle", 120, None, "", "ko-KR")
        self.assertIsNone(cat)
        self.assertEqual(lang, "韩语")
        # 元数据英文 + 韩语标题 -> 文字检测更保守，仍排除
        self.assertEqual(classify_with_reason(
            "동요", 120, None, "", "en-US")[1], "韩语")
        # 元数据与分类提示冲突 -> 排除
        self.assertIsNone(classify_single(
            "Twinkle", 120, "English single", "", "zh-Hans"))
        # 元数据英文 + 纯英文标题正常
        self.assertEqual(classify_single(
            "Twinkle", 120, None, "", "en-US"), "English single")
        # 元数据中英双语
        self.assertEqual(classify_single(
            "Twinkle 小星星", 120, None, "", ["en", "zh"]),
            "EN+ZH bilingual single")

    def test_build_pool_keeps_excluded_unselectable(self):
        pool = build_pool([
            {"id": "k1", "title": "동요", "category": "English single",
             "duration": 100, "channel": "wekiz song"},
            {"id": "e1", "title": "Twinkle", "duration": 100,
             "channel": "wekiz song"},
        ])
        by_id = {p.video_id: p for p in pool}
        self.assertEqual(by_id["k1"].category, "")
        self.assertEqual(by_id["k1"].language, "韩语")
        self.assertFalse(by_id["k1"].selectable)
        self.assertIn("韩语", by_id["k1"].exclusion_reason)
        self.assertTrue(by_id["e1"].selectable)
        # 规划自动跳过排除项
        plan = plan_episode(pool, target_s=100, min_s=90, max_s=200)
        self.assertEqual(plan["video_ids"], ["e1"])


class StockCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor_db = os.path.join(self.tmp.name, "youtube_monitor.db")
        conn = sqlite3.connect(self.monitor_db)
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
        conn.execute("INSERT INTO monitor_configs VALUES "
                     "(1,'wekiz song',1,'UCwekiz','','','2026-12-20')")
        conn.executemany("INSERT INTO monitor_history VALUES (?,?,?,?,?,?,?,?)", [
            (1, 1, "k1", "동요 English Song", "wekiz song", "PT2M", "", "2026-12-20"),
            (2, 1, "e1", "Twinkle Twinkle", "wekiz song", "PT2M", "", "2026-12-20"),
        ])
        conn.commit()
        conn.close()
        self.state = CompilationState(os.path.join(self.tmp.name, "compilation.db"))

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_sync_excludes_korean_and_corrects_stock(self):
        # 存量：k1 误归英文且已核验，k2 不在监控历史里也误归英文且已用
        self.state.upsert_pool_items([
            {"video_id": "k1", "title": "동요 English Song",
             "category": "English single", "language": "英文", "duration": 120,
             "channel": "wekiz song", "source": "catalog", "cc_by": True},
            {"video_id": "k2", "title": "자장가", "category": "English single",
             "language": "英文", "duration": 120, "channel": "wekiz song",
             "source": "catalog", "cc_by": True},
        ])
        self.state.save_license("k1", {"license": CC_BY_LICENSE,
                                       "channel": "wekiz song", "cc_by": True})
        self.state.upsert_episode({
            "episode": 1, "language": "英文", "status": "published",
            "items": [{"video_id": "k2", "title": "자장가",
                       "category": "English single", "language": "英文",
                       "duration": 120}]})

        report = sync_monitor_pool(self.state, self.monitor_db)
        self.assertEqual(report["totals"]["excluded_korean"], 1)
        self.assertEqual(report["totals"]["corrected_stock"], 1)  # k2
        wekiz = report["authors"][0]
        self.assertEqual(wekiz["excluded_korean"], 1)

        pool = {i["video_id"]: i for i in self.state.get_pool_items()}
        for vid in ("k1", "k2"):
            self.assertEqual(pool[vid]["category"], "")
            self.assertEqual(pool[vid]["language"], "韩语")
            self.assertIn("韩语", pool[vid]["exclusion_reason"])
            self.assertEqual(pool[vid]["cc_by"], 1)  # 核验状态保留
        self.assertEqual(pool["k2"]["used_by_episode"], 1)  # 已用保留
        self.assertEqual(pool["e1"]["category"], "English single")

        # 再同步不重复计数修正
        report2 = sync_monitor_pool(self.state, self.monitor_db)
        self.assertEqual(report2["totals"]["corrected_stock"], 0)

    def test_api_pool_shows_korean_exclusion(self):
        try:
            from flask import Flask
        except ImportError:
            self.skipTest("无 flask")
        from modules.compilation.routes import create_compilation_blueprint
        sync_monitor_pool(self.state, self.monitor_db)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        app = Flask(__name__, template_folder=os.path.join(root, "templates"))
        app.secret_key = "test"
        state_path = os.path.join(self.tmp.name, "compilation.db")
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(state_path),
            monitor_db_path=self.monitor_db,
            tasks_db_path="/nonexistent/tasks.db", run_async=False))
        data = app.test_client().get("/compilation/api/pool").get_json()
        self.assertEqual(data["monitor_sync"]["totals"]["excluded_korean"], 1)
        items = {i["video_id"]: i for i in data["items"]}
        self.assertEqual(items["k1"]["language"], "韩语")
        self.assertFalse(items["k1"]["selectable"])
        self.assertIn("韩语", items["k1"]["exclusion_reason"])


if __name__ == "__main__":
    unittest.main()
