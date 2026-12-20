# -*- coding: utf-8 -*-
"""阶段2 builder 单测：假下载/假合并，不触网、不投稿。"""

import json
import os
import tempfile
import unittest
import unittest.mock

from modules.compilation.builder import (
    BuildDeps,
    BuildError,
    BuildRequest,
    build_episode,
    merge_srt_with_offsets,
    publish_episode,
)
from modules.compilation.planner import MAX_S, MIN_S, TARGET_S, plan_episode
from modules.compilation.catalog import PoolItem


def _items(n=15, dur=120, category="Chinese single"):
    return [{"video_id": f"v{i}", "name": f"歌{i}", "title": f"歌{i}",
             "duration": dur, "category": category} for i in range(n)]


class FakeDeps:
    def __init__(self, tmp):
        self.tmp = tmp
        self.merged_inputs = None

    def downloader(self, item):
        p = os.path.join(self.tmp, item["video_id"] + ".mp4")
        open(p, "wb").write(b"fake")
        return {"video_path": p, "subtitles_paths": []}

    def merger(self, inputs, output):
        self.merged_inputs = list(inputs)
        open(output, "wb").write(b"merged")

    def cover(self, video, cover, cover_v):
        open(cover, "wb").write(b"jpg")
        open(cover_v, "wb").write(b"jpg")

    def deps(self, **kw):
        return BuildDeps(downloader=self.downloader, merger=self.merger,
                         prober=lambda p: 0, cover_maker=self.cover, **kw)


class TestPlannerTarget30(unittest.TestCase):
    def test_default_window_30min(self):
        self.assertEqual((TARGET_S, MIN_S, MAX_S), (30 * 60, 28 * 60, 33 * 60))

    def test_plan_about_15_songs_30min(self):
        pool = [PoolItem(video_id=f"v{i}", title=f"歌{i}", category="Chinese single",
                         duration=120, cc_by=True) for i in range(40)]
        plan = plan_episode(pool)
        self.assertEqual(len(plan["items"]), 15)
        self.assertEqual(plan["total_duration"], 1800)


class TestBuildEpisode(unittest.TestCase):
    def test_five_files_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeDeps(tmp)
            out = os.path.join(tmp, "out")
            result = build_episode(
                BuildRequest(episode_no=2, language="中文", items=_items(), output_root=out),
                deps=fake.deps(),
            )
            self.assertEqual(os.path.basename(result.output_dir),
                             "中文儿歌合集｜wekiz 经典启蒙儿歌30分钟超长版 第2期")
            for p in (result.video_path, result.cover_path, result.cover_vertical_path,
                      result.metadata_path, result.posting_info_path):
                self.assertTrue(os.path.exists(p), p)
            # 合并顺序=编排顺序
            self.assertEqual([os.path.basename(p) for p in fake.merged_inputs],
                             [f"v{i}.mp4" for i in range(15)])
            meta = json.load(open(result.metadata_path, encoding="utf-8"))
            self.assertEqual(meta["source"], "wekiz song（CC BY授权）")
            self.assertEqual(meta["partition_id"], 27)
            self.assertEqual(meta["chapters"][1]["timestamp"], "02:00")
            self.assertEqual(result.subtitle_status, "not_needed")

    def test_mixed_language_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeDeps(tmp)
            items = _items(2) + _items(1, category="English single")
            with self.assertRaises(Exception):
                build_episode(BuildRequest(episode_no=1, language="中文", items=items,
                                           output_root=tmp), deps=fake.deps())

    def test_english_subtitle_skipped_by_default(self):
        # 默认不处理中文字幕：skipped、标题/标签无「中文字幕」、可投稿
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeDeps(tmp)
            called = []
            result = build_episode(
                BuildRequest(episode_no=1, language="英文",
                             items=_items(3, category="English single"), output_root=tmp),
                deps=fake.deps(subtitle_processor=lambda *a: called.append(a)),
            )
            self.assertEqual(result.subtitle_status, "skipped")
            self.assertEqual(called, [])  # 处理器不被调用
            meta = json.load(open(result.metadata_path, encoding="utf-8"))
            self.assertNotIn("中文字幕", meta["title"])
            self.assertNotIn("中文字幕", meta["tags"])

            class FakeUploader:
                def upload_video(self, **kw):
                    return True, {"bvid": "BVskip"}
            self.assertEqual(
                publish_episode(result.metadata_path, uploader=FakeUploader()),
                "BVskip")

    def test_english_subtitle_pending_blocks_when_switch_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeDeps(tmp)
            result = build_episode(
                BuildRequest(episode_no=1, language="英文",
                             items=_items(3, category="English single"), output_root=tmp),
                deps=fake.deps(zh_subtitles=True),
            )
            self.assertEqual(result.subtitle_status, "pending")
            # 开关开且 pending 时拒绝投稿（env 同步开）
            with unittest.mock.patch.dict(os.environ,
                                          {"COMPILATION_ZH_SUBTITLES": "1"}):
                with self.assertRaises(BuildError):
                    publish_episode(result.metadata_path, uploader=object())

    def test_publish_explicit_with_fake_uploader(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeDeps(tmp)
            result = build_episode(
                BuildRequest(episode_no=2, language="中文", items=_items(3), output_root=tmp),
                deps=fake.deps(),
            )
            calls = {}

            class FakeUploader:
                def upload_video(self, **kw):
                    calls.update(kw)
                    return True, {"bvid": "BVtest"}

            bvid = publish_episode(result.metadata_path, uploader=FakeUploader())
            self.assertEqual(bvid, "BVtest")
            self.assertEqual(calls["youtube_url"], "wekiz song（CC BY授权）")  # 即转载 source
            self.assertEqual(calls["partition_id"], 27)


class TestSrtMerge(unittest.TestCase):
    def test_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a.srt")
            b = os.path.join(tmp, "b.srt")
            open(a, "w", encoding="utf-8").write("1\n00:00:01,000 --> 00:00:02,000\nhello\n")
            open(b, "w", encoding="utf-8").write("1\n00:00:00,500 --> 00:00:01,500\nworld\n")
            merged = merge_srt_with_offsets([(a, 0), (b, 120)])
            self.assertIn("00:00:01,000 --> 00:00:02,000\nhello", merged)
            self.assertIn("00:02:00,500 --> 00:02:01,500\nworld", merged)


if __name__ == "__main__":
    unittest.main()
