# -*- coding: utf-8 -*-
import os
import sqlite3
import tempfile
import unittest

from modules.compilation import (
    CompilationState,
    MixedLanguageError,
    build_metadata,
    build_title,
    classify_single,
    douyin_caption,
    estimate_remaining,
    get_author_pool,
    next_episode_number,
    plan_episode,
    posting_info_text,
    validate_plan_language,
)
from modules.compilation.catalog import PoolItem, build_pool, verify_license
from modules.compilation.cover import CoverSizeError, validate_cover_size
from modules.compilation.metadata import bili_source, tags_for


def item(vid, category, duration=120.0, cc_by=True):
    return PoolItem(video_id=vid, title=vid, category=category, duration=duration, cc_by=cc_by)


class PlannerTests(unittest.TestCase):
    def test_mixed_language_rejected(self):
        items = [item("a", "Chinese single"), item("b", "English single")]
        with self.assertRaises(MixedLanguageError):
            validate_plan_language(items)

    def test_bilingual_is_own_episode_language(self):
        # 双语单独成集（zhuo 2026-12-20 定），不与纯英文/纯中文混编
        items = [item("a", "EN+ZH bilingual single"),
                 item("b", "EN+ZH bilingual single")]
        self.assertEqual(validate_plan_language(items), "中英双语")
        with self.assertRaises(MixedLanguageError):
            validate_plan_language(
                [item("a", "English single"),
                 item("b", "EN+ZH bilingual single")])
        with self.assertRaises(MixedLanguageError):
            validate_plan_language(
                [item("a", "Chinese single"),
                 item("b", "EN+ZH bilingual single")])

    def test_plan_first_song_decides_language_and_skips_other(self):
        pool = [
            item("zh1", "Chinese single", 600),
            item("en1", "English single", 600),
            item("zh2", "Chinese single", 600),
            item("zh3", "Chinese single", 600),
            item("zh4", "Chinese single", 600),
        ]
        plan = plan_episode(pool, episode_no=2)
        self.assertEqual(plan["language"], "中文")
        self.assertNotIn("en1", plan["video_ids"])

    def test_plan_excludes_used_skip_and_non_cc(self):
        pool = [
            item("used", "Chinese single", 600),
            item("skip", "Chinese single", 600),
            item("bad", "Chinese single", 600, cc_by=False),
            item("ok1", "Chinese single", 1200),
            item("ok2", "Chinese single", 1200),
        ]
        plan = plan_episode(pool, used_ids={"used"}, skip_ids={"skip"})
        self.assertEqual(plan["video_ids"], ["ok1", "ok2"])

    def test_estimate_remaining_by_language(self):
        pool = [item(f"zh{i}", "Chinese single", 600) for i in range(8)] + [
            item(f"en{i}", "English single", 600) for i in range(4)
        ]
        est = estimate_remaining(pool, used_ids={"zh0"})
        self.assertEqual(est["by_language"]["中文"]["videos"], 7)
        self.assertEqual(est["by_language"]["英文"]["videos"], 4)
        # 30分钟窗口：中文 7*10min -> 3 集（3+3+1）；英文 4*10min -> 2 集（3+1）
        self.assertEqual(est["by_language"]["中文"]["estimated_episodes"], 3)
        self.assertEqual(est["by_language"]["英文"]["estimated_episodes"], 2)
        self.assertEqual(est["estimated_remaining_episodes"], 5)

    def test_next_episode_number(self):
        self.assertEqual(next_episode_number([]), 1)
        self.assertEqual(
            next_episode_number([{"episode": 1, "status": "published"}]), 2
        )
        self.assertEqual(
            next_episode_number(
                [
                    {"episode": 1, "status": "published"},
                    {"episode": 2, "status": "built"},
                ]
            ),
            2,
        )


class MetadataTests(unittest.TestCase):
    def test_title_zh_no_subtitle_suffix(self):
        self.assertEqual(
            build_title("中文", 30 * 60 + 37, 1),
            "中文儿歌合集｜wekiz 经典启蒙儿歌31分钟超长版 第1集",
        )

    def test_title_en_no_subtitle_suffix_by_default_and_rounds_minutes(self):
        # 中文字幕默认不处理：标题/标签不带「中文字幕」；39分29秒->39，39分31秒->40
        self.assertIn("39分钟", build_title("英文", 39 * 60 + 29, 2))
        title = build_title("英文", 39 * 60 + 31, 2)
        self.assertEqual(title, "英文儿歌合集｜wekiz 经典启蒙儿歌40分钟超长版 第2集")
        self.assertNotIn("中文字幕", tags_for("英文"))
        # 开关开时恢复旧格式
        self.assertEqual(
            build_title("英文", 39 * 60 + 31, 2, zh_subtitles=True),
            "英文儿歌合集｜wekiz 经典启蒙儿歌40分钟超长版 第2集 中文字幕")
        self.assertIn("中文字幕", tags_for("英文", zh_subtitles=True))

    def test_title_bilingual_episode(self):
        self.assertEqual(
            build_title("中英双语", 30 * 60, 3),
            "中英双语儿歌合集｜wekiz 经典启蒙儿歌30分钟超长版 第3集")
        self.assertIn("中英双语", tags_for("中英双语"))
        self.assertIn("#中英双语 ", douyin_caption("标题", "中英双语"))

    def test_douyin_caption_five_topics_each_trailing_space(self):
        caption = douyin_caption("标题", "中文")
        topics = caption.split("\n")[1]
        self.assertEqual(topics, "#中文儿歌 #儿歌合集 #童谣 #早教 #磨耳朵 ")
        self.assertEqual(topics.count("#"), 5)
        en = douyin_caption("t", "英文").split("\n")[1]
        self.assertEqual(en, "#英文儿歌 #英语启蒙 #儿歌合集 #早教 #磨耳朵 ")

    def test_bili_source_nonempty(self):
        self.assertEqual(bili_source(), "wekiz song（CC BY授权）")
        with self.assertRaises(ValueError):
            bili_source("")
        with self.assertRaises(ValueError):
            bili_source("   ")

    def test_build_metadata_and_posting_info(self):
        meta = build_metadata(
            episode_no=1,
            language="中文",
            items=[
                {"name": "六只小鸭子", "duration": 126, "video_id": "a"},
                {"name": "三只小猫", "duration": 120, "video_id": "b"},
            ],
            video_path="/x/视频.mp4",
            cover_path="/x/横.jpg",
            cover_vertical_path="/x/竖.jpg",
        )
        self.assertEqual(meta["partition_id"], 27)
        self.assertEqual(meta["chapters"][1]["timestamp"], "02:06")
        self.assertIn("原视频：wekiz song，依 CC BY 授权转载。", meta["description"])
        self.assertNotIn("youtube.com", meta["description"])
        text = posting_info_text(meta)
        self.assertIn("转载来源：wekiz song（CC BY授权）", text)
        self.assertIn("分类：动画-综合（分区ID 27）", text)


class CatalogTests(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(classify_single("x", 120, "Chinese single"), "Chinese single")
        self.assertIsNone(classify_single("x", 120, "EN+KO bilingual"))
        self.assertIsNone(classify_single("儿歌合集 60分钟", 3600))
        self.assertIsNone(classify_single("동요 English Song", 120))
        self.assertEqual(classify_single("小星星中文版", 120), "Chinese single")
        self.assertEqual(classify_single("Twinkle Twinkle", 120), "English single")
        self.assertIsNone(classify_single("六只小鸭子 | Six Little Ducks", 126))

    def test_build_pool_filters_blacklist_and_duplicates(self):
        pool = build_pool(
            [
                {"id": "1", "title": "a", "category": "Chinese single", "duration": 100, "channel": "wekiz song"},
                {"id": "1", "title": "dup", "category": "Chinese single", "duration": 100},
                {"id": "2", "title": "b", "category": "English single", "duration": 100, "channel": "Super Simple Songs"},
                {"id": "3", "title": "c", "category": "English single", "duration": 100, "published_single_on_bilibili": True},
            ]
        )
        self.assertEqual([p.video_id for p in pool], ["1"])

    def test_author_pool_from_monitor_db(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "youtube_monitor.db")
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE monitor_configs (id INTEGER PRIMARY KEY, name TEXT, "
                "enabled BOOLEAN, channel_ids TEXT, exclude_channel_ids TEXT, "
                "created_time TEXT)"
            )
            conn.executemany(
                "INSERT INTO monitor_configs VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (1, "wekiz监控", 1, "UCaaa, UCbbb", "UCbbb", "2026-12-20"),
                    (2, "停用", 0, "UCccc", "", "2026-12-19"),
                    (3, "关键词监控", 1, "", "", "2026-12-18"),
                ],
            )
            conn.commit()
            conn.close()
            authors = get_author_pool(path)
            self.assertEqual([a.channel_id for a in authors], ["UCaaa"])
            self.assertEqual(authors[0].config_name, "wekiz监控")
        self.assertEqual(get_author_pool("/nonexistent/monitor.db"), [])

    def test_verify_license_cache_and_channel_mismatch(self):
        cache = {}
        calls = []

        def fetcher(vid):
            calls.append(vid)
            return {
                "license": "Creative Commons Attribution license (reuse allowed)",
                "channel": "wekiz song",
            }

        info = verify_license("v1", fetcher, cache, expected_channel="wekiz song")
        self.assertTrue(info["cc_by"])
        verify_license("v1", fetcher, cache, expected_channel="wekiz song")
        self.assertEqual(len(calls), 1)  # 命中缓存
        bad = verify_license(
            "v2",
            lambda vid: {"license": info["license"], "channel": "冒充频道"},
            cache,
            expected_channel="wekiz song",
        )
        self.assertFalse(bad["cc_by"])


class StateTests(unittest.TestCase):
    def test_import_legacy_and_used_ids(self):
        with CompilationState(":memory:") as st:
            counts = st.import_legacy_state(
                {
                    "license_cache": {
                        "a": {"license": "L", "channel": "wekiz song", "cc_by": True, "checked_at": "2026-12-19"}
                    },
                    "permanent_skip": {"x": {"reason": "not_cc_by"}},
                    "episodes": {
                        "1": {
                            "episode": 1,
                            "status": "published",
                            "language": "中文",
                            "items": [
                                {"id": "a", "title": "歌", "category": "Chinese single", "duration": 126}
                            ],
                        }
                    },
                }
            )
            self.assertEqual(counts["episodes"], 1)
            self.assertEqual(st.used_video_ids(), {"a"})
            self.assertEqual(st.permanent_skip_ids(), {"x"})
            self.assertTrue(st.license_cache()["a"]["cc_by"])
            eps = st.get_episodes()
            self.assertEqual(eps[0]["video_ids"], ["a"])

    def test_legacy_pending_migrated_to_skipped(self):
        # 存量英文集 pending（如第2集）开关关时启动迁移为 skipped
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "compilation.db")
            with CompilationState(db) as st:
                st.upsert_episode({
                    "episode": 2, "language": "英文", "status": "built",
                    "title": "英文儿歌合集｜wekiz 经典启蒙儿歌31分钟超长版 第2集 中文字幕",
                    "subtitle_status": "pending", "items": []})
            with CompilationState(db) as st:
                ep = st.get_episode(2)
                self.assertEqual(ep["subtitle_status"], "skipped")
                self.assertIn("中文字幕", ep["title"])

    def test_legacy_qi_naming_migrated_to_ji(self):
        # 存量「第N期」标题/成品目录/文件名/投稿信息启动时统一改「第N集」
        with tempfile.TemporaryDirectory() as tmp:
            stem = "英文儿歌合集｜wekiz 经典启蒙儿歌30分钟超长版 第2期"
            out_dir = os.path.join(tmp, stem)
            os.makedirs(out_dir)
            for name in (f"{stem}.mp4", f"{stem}-横版封面.jpg"):
                open(os.path.join(out_dir, name), "w").close()
            with open(os.path.join(out_dir, f"{stem}-投稿信息.txt"),
                      "w", encoding="utf-8") as f:
                f.write(f"标题：{stem}\n")
            db = os.path.join(tmp, "compilation.db")
            with CompilationState(db) as st:
                st.upsert_episode({
                    "episode": 2, "language": "英文", "status": "published",
                    "title": stem, "output_dir": out_dir,
                    "video_path": os.path.join(out_dir, f"{stem}.mp4"),
                    "items": []})
                st.update_episode_fields(
                    2, metadata_json='{"title": "' + stem + '"}')
            with CompilationState(db) as st:
                ep = st.get_episode(2)
            new_stem = stem.replace("第2期", "第2集")
            self.assertEqual(ep["title"], new_stem)
            self.assertEqual(ep["output_dir"], os.path.join(tmp, new_stem))
            self.assertTrue(os.path.exists(
                os.path.join(tmp, new_stem, f"{new_stem}.mp4")))
            self.assertTrue(os.path.exists(
                os.path.join(tmp, new_stem, f"{new_stem}-横版封面.jpg")))
            with open(os.path.join(tmp, new_stem, f"{new_stem}-投稿信息.txt"),
                      encoding="utf-8") as f:
                self.assertIn("第2集", f.read())
            self.assertIn("第2集", ep["metadata_json"])


class CoverTests(unittest.TestCase):
    def test_cover_sizes(self):
        self.assertTrue(validate_cover_size(1600, 1200, "horizontal"))
        self.assertTrue(validate_cover_size(1200, 1600, "vertical"))
        with self.assertRaises(CoverSizeError):
            validate_cover_size(1920, 1080, "horizontal")
        with self.assertRaises(ValueError):
            validate_cover_size(1600, 1200, "square")


if __name__ == "__main__":
    unittest.main()
