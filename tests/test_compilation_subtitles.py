# -*- coding: utf-8 -*-
"""阶段4：英文集中文字幕链路单测（假翻译器，不联网）。"""
import json
import os
import tempfile
import unittest

from modules.compilation.builder import BuildDeps, BuildError, BuildRequest, build_episode
from modules.compilation.subtitles import EnglishSubtitleProcessor, pick_english_srt

EN_SRT = "1\n00:00:01,000 --> 00:00:03,000\nHello duck\n"


def fake_translator(src, dst):
    text = open(src, encoding="utf-8").read()
    with open(dst, "w", encoding="utf-8") as f:
        f.write(text.replace("Hello duck", "你好小鸭子").replace("Second song", "第二首歌"))
    return True


class SubtitleProcessorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def _srt(self, name, body=EN_SRT):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    def test_pick_english_prefers_manual(self):
        auto = self._srt("video.en-orig.srt")
        manual = self._srt("video.en.srt")
        zh = self._srt("video.zh-Hans.srt")
        self.assertEqual(pick_english_srt([auto, zh, manual]), manual)
        self.assertEqual(pick_english_srt([zh]), None)
        self.assertEqual(pick_english_srt([]), None)

    def test_merge_offset_translate_and_missing_recorded(self):
        s1 = self._srt("a.en.srt")
        s2 = self._srt("b.en.srt", "1\n00:00:02,000 --> 00:00:04,000\nSecond song\n")
        items = [{"video_id": "a", "duration": 120},
                 {"video_id": "b", "duration": 100},
                 {"video_id": "c", "duration": 90}]
        downloads = [{"subtitles_paths": [s1]}, {"subtitles_paths": [s2]},
                     {"subtitles_paths": []}]
        proc = EnglishSubtitleProcessor(translator=fake_translator)
        zh = proc(items, downloads, os.path.join(self.dir, "work"))
        text = open(zh, encoding="utf-8").read()
        self.assertIn("你好小鸭子", text)
        self.assertIn("第二首歌", text)
        self.assertIn("00:02:02,000", text)  # 第二首偏移120s
        self.assertEqual(proc.last_report["missing"], ["c"])
        self.assertEqual(proc.last_report["with_subtitle"], 2)

    def test_all_missing_raises(self):
        proc = EnglishSubtitleProcessor(translator=fake_translator)
        with self.assertRaises(BuildError):
            proc([{"video_id": "a", "duration": 60}],
                 [{"subtitles_paths": []}], self.dir)

    def test_translation_failure_raises(self):
        s1 = self._srt("a.en.srt")
        proc = EnglishSubtitleProcessor(translator=lambda s, d: False)
        with self.assertRaises(BuildError):
            proc([{"video_id": "a", "duration": 60}],
                 [{"subtitles_paths": [s1]}], self.dir)

    def test_no_chinese_in_output_raises(self):
        s1 = self._srt("a.en.srt")
        proc = EnglishSubtitleProcessor(
            translator=lambda s, d: open(d, "w").write(EN_SRT) or True)
        with self.assertRaises(BuildError):
            proc([{"video_id": "a", "duration": 60}],
                 [{"subtitles_paths": [s1]}], self.dir)

    def test_english_episode_done_and_metadata_report(self):
        s1 = self._srt("video.en.srt")
        video = os.path.join(self.dir, "v.mp4")
        open(video, "wb").write(b"x")
        deps = BuildDeps(
            downloader=lambda item: {"video_path": video, "subtitles_paths": [s1]},
            merger=lambda inputs, out: open(out, "wb").write(b"mp4"),
            prober=lambda p: 120.0,
            cover_maker=lambda v, h, vv: (open(h, "wb").write(b"j"),
                                          open(vv, "wb").write(b"j")),
            zh_subtitles=True,
            subtitle_processor=EnglishSubtitleProcessor(translator=fake_translator),
        )
        result = build_episode(BuildRequest(
            episode_no=2, language="英文", output_root=self.dir,
            items=[{"video_id": "a", "name": "Duck", "duration": 120,
                    "category": "English single"}]), deps=deps)
        self.assertEqual(result.subtitle_status, "done")
        self.assertEqual(result.subtitle_report["with_subtitle"], 1)
        meta = json.load(open(result.metadata_path, encoding="utf-8"))
        self.assertEqual(meta["subtitle_status"], "done")
        self.assertEqual(meta["subtitle_report"]["missing"], [])


if __name__ == "__main__":
    unittest.main()
