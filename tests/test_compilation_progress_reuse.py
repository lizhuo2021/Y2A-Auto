# -*- coding: utf-8 -*-
"""合集进度单调不减 + 下载复用 + 缓存命名单测。"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from modules.compilation.builder import (
    BuildDeps, BuildRequest, build_episode, cache_filename,
    default_downloader, find_reusable_download)
from modules.compilation.progress import DownloadStreamMapper, MonotonicProgress

VID = "abcDEF123_-"


def _write(path, data=b"x" * 64):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class MonotonicTest(unittest.TestCase):
    def test_stream_mapper_two_streams_no_reset(self):
        m = DownloadStreamMapper()
        seq = [m.feed(p) for p in (0, 50, 100, 0, 50, 100)]  # 视频流+音频流
        self.assertEqual(seq, [0, 25, 50, 50, 75, 99])
        self.assertEqual(seq, sorted(seq))

    def test_monotonic_progress_clamps(self):
        events = []
        cb = MonotonicProgress(lambda s, p, d="": events.append(p))
        for p in (5, 8, 5, 6, 8, 40, 39, 100):
            cb("download", p)
        self.assertEqual(events, [5, 8, 8, 8, 8, 40, 40, 100])

    def test_builder_progress_never_goes_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = _write(os.path.join(tmp, "v.mp4"))
            events = []

            def downloader(item, cb):
                for p in (20, 80, 100, 5, 60, 100):  # 两条流
                    cb(p)
                return {"video_path": video, "subtitles_paths": [],
                        "reused": item["video_id"] == "v2"}

            def merger(inputs, out, cb):
                cb(90)
                cb(10)  # ffmpeg 回跳也不退
                cb(100)
                _write(out)

            items = [{"video_id": f"v{i}", "name": f"歌{i}", "duration": 60,
                      "category": "Chinese single"} for i in (1, 2)]
            build_episode(
                BuildRequest(episode_no=9, language="中文", items=items,
                             output_root=tmp,
                             progress_callback=lambda s, p, d="": events.append((p, d))),
                deps=BuildDeps(downloader=downloader, merger=merger,
                               prober=lambda p: 60.0,
                               cover_maker=lambda v, h, vv: (_write(h), _write(vv))))
            percents = [p for p, _ in events]
            self.assertEqual(percents, sorted(percents))
            self.assertEqual(percents[-1], 100)
            self.assertTrue(any("复用已下载" in d for _, d in events))


class ReuseTest(unittest.TestCase):
    def test_reuse_new_and_old_cache_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            new = _write(os.path.join(
                tmp, f"compilation-{VID}", f"Bingo Song [{VID}].mp4"))
            hit = find_reusable_download(VID, prober=lambda p: 120.0,
                                         downloads_root=tmp,
                                         tasks_db_path=os.path.join(tmp, "no.db"))
            self.assertTrue(hit["reused"])
            self.assertEqual(hit["video_path"], new)

            os.remove(new)
            old = _write(os.path.join(tmp, f"compilation-{VID}", "video.mp4"))
            hit = find_reusable_download(VID, prober=lambda p: 120.0,
                                         downloads_root=tmp,
                                         tasks_db_path=os.path.join(tmp, "no.db"))
            self.assertEqual(hit["video_path"], old)

    def test_fragment_and_incomplete_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, f"compilation-{VID}", "video.f137.mp4"))
            self.assertIsNone(find_reusable_download(
                VID, prober=lambda p: 120.0, downloads_root=tmp,
                tasks_db_path=os.path.join(tmp, "no.db")))
            _write(os.path.join(tmp, f"compilation-{VID}", "video.mp4"))
            # ffprobe 时长 0 = 不完整；时长远小于编排时长 = 半截
            self.assertIsNone(find_reusable_download(
                VID, prober=lambda p: 0.0, downloads_root=tmp,
                tasks_db_path=os.path.join(tmp, "no.db")))
            self.assertIsNone(find_reusable_download(
                VID, expected_duration=180, prober=lambda p: 20.0,
                downloads_root=tmp, tasks_db_path=os.path.join(tmp, "no.db")))

    def test_reuse_single_task_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = _write(os.path.join(tmp, "task-uuid-1", "video.mp4"))
            db = os.path.join(tmp, "tasks.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE tasks (id TEXT, youtube_url TEXT,"
                         " video_path_local TEXT)")
            conn.execute("INSERT INTO tasks VALUES (?, ?, ?)",
                         ("task-uuid-1",
                          f"https://www.youtube.com/watch?v={VID}", video))
            conn.execute("INSERT INTO tasks VALUES (?, ?, ?)",
                         ("task-uuid-2",
                          "https://www.youtube.com/watch?v=other12345", video))
            conn.commit()
            conn.close()
            hit = find_reusable_download(VID, prober=lambda p: 90.0,
                                         downloads_root=tmp, tasks_db_path=db)
            self.assertEqual(hit["video_path"], video)

    def test_default_downloader_reuses_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, f"compilation-{VID}",
                                f"Bingo [{VID}].mp4"))
            with mock.patch.dict(os.environ,
                                 {"COMPILATION_DOWNLOADS_ROOT": tmp,
                                  "COMPILATION_TASKS_DB": os.path.join(tmp, "no.db")}), \
                    mock.patch("modules.compilation.builder.probe_duration",
                               return_value=120.0):
                result = default_downloader(
                    {"video_id": VID, "name": "Bingo", "duration": 120})
            self.assertTrue(result["reused"])


class CacheNameTest(unittest.TestCase):
    def test_sanitize_and_truncate(self):
        self.assertEqual(
            cache_filename('Bingo: Song / "Live" <HD>', VID, ".MP4"),
            f"Bingo Song Live HD [{VID}].mp4")
        long_name = cache_filename("歌" * 200, VID, "mp4")
        self.assertTrue(long_name.endswith(f"[{VID}].mp4"))
        self.assertLessEqual(len(long_name), 80 + len(VID) + 8)
        self.assertEqual(cache_filename("///", VID, ".mp4"),
                         f"{VID} [{VID}].mp4")
        self.assertEqual(cache_filename(f"Bingo [{VID}]", VID, ".mp4"),
                         f"Bingo [{VID}].mp4")


if __name__ == "__main__":
    unittest.main()
