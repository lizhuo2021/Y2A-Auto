# -*- coding: utf-8 -*-
"""yt-dlp 下载大小解析 + 合集进度详情显示已下载/总大小单测。"""

import os
import tempfile
import unittest

from modules.compilation.builder import BuildDeps, BuildRequest, build_episode
from modules.compilation.progress import DownloadProgressTracker
from modules.compilation.task_sync import progress_text
from modules.download_progress import (
    format_bytes, parse_size_str, parse_ytdlp_progress_line)

MB = 1024 * 1024


def _write(path, data=b"x" * 64):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class ParseTest(unittest.TestCase):
    def test_structured_line(self):
        info = parse_ytdlp_progress_line(
            "[y2a-progress] downloaded_bytes=12897484 total_bytes=47815065 "
            "total_bytes_estimate=NA speed=1234567.8 eta=29")
        self.assertEqual(info["downloaded_bytes"], 12897484)
        self.assertEqual(info["total_bytes"], 47815065)
        self.assertIsNone(info["total_bytes_estimate"])
        self.assertAlmostEqual(info["percent"], 27.0, places=0)
        self.assertEqual(info["file_size"], "45.6MB")
        self.assertEqual(info["speed"], "1.2MB/s")
        self.assertEqual(info["eta"], "00:29")

    def test_structured_estimate_only(self):
        info = parse_ytdlp_progress_line(
            "[y2a-progress] downloaded_bytes=1048576 total_bytes=NA "
            "total_bytes_estimate=10485760 speed=NA eta=NA")
        self.assertIsNone(info["total_bytes"])
        self.assertEqual(info["total_bytes_estimate"], 10485760)
        self.assertAlmostEqual(info["percent"], 10.0)
        self.assertEqual(info["speed"], "")

    def test_legacy_line_and_estimate(self):
        info = parse_ytdlp_progress_line(
            "[download]  45.2% of 123.45MiB at 1.23MiB/s ETA 00:30")
        self.assertAlmostEqual(info["percent"], 45.2)
        self.assertEqual(info["total_bytes"], int(123.45 * MB))
        self.assertEqual(info["downloaded_bytes"],
                         int(123.45 * MB * 0.452))
        self.assertEqual(info["speed"], "1.23MiB/s")
        est = parse_ytdlp_progress_line("[download] 10.0% of ~50.00MiB")
        self.assertIsNone(est["total_bytes"])
        self.assertEqual(est["total_bytes_estimate"], 50 * MB)

    def test_non_progress_lines(self):
        self.assertIsNone(parse_ytdlp_progress_line("[youtube] abc: Downloading"))
        self.assertIsNone(parse_ytdlp_progress_line(""))
        self.assertIsNone(parse_ytdlp_progress_line(
            "[y2a-progress] downloaded_bytes=NA total_bytes=NA "
            "total_bytes_estimate=NA speed=NA eta=NA"))

    def test_format_and_parse_size(self):
        self.assertEqual(format_bytes(512), "512B")
        self.assertEqual(format_bytes(int(12.3 * MB)), "12.3MB")
        self.assertEqual(format_bytes(45 * MB), "45MB")
        self.assertEqual(format_bytes(int(1.2 * 1024 * MB)), "1.2GB")
        self.assertEqual(format_bytes(None), "")
        self.assertEqual(parse_size_str("123.45MiB"), int(123.45 * MB))
        self.assertEqual(parse_size_str("~1.2GiB"), int(1.2 * 1024 * MB))
        self.assertIsNone(parse_size_str("Unknown"))


class TrackerTest(unittest.TestCase):
    def test_video_then_audio_stream_labels(self):
        t = DownloadProgressTracker()
        pct, text = t.feed({"percent": 27, "downloaded_bytes": int(12.3 * MB),
                            "total_bytes": int(45.6 * MB)})
        self.assertEqual(text, "视频流 12.3MB/45.6MB (27%)")
        pct, text = t.feed({"percent": 100, "downloaded_bytes": int(45.6 * MB),
                            "total_bytes": int(45.6 * MB)})
        self.assertEqual(text, "视频流 45.6MB/45.6MB (100%)")
        self.assertEqual(pct, 50)
        pct, text = t.feed({"percent": 35, "downloaded_bytes": int(1.2 * MB),
                            "total_bytes": int(3.4 * MB)})
        self.assertEqual(text, "音频流 1.2MB/3.4MB (35%)")
        self.assertGreater(pct, 50)

    def test_estimate_and_unknown_total(self):
        t = DownloadProgressTracker()
        _, text = t.feed({"downloaded_bytes": 5 * MB,
                          "total_bytes_estimate": 50 * MB})
        self.assertEqual(text, "视频流 5MB/~50MB (10%)")
        _, text = t.feed({"percent": 20, "downloaded_bytes": 6 * MB})
        self.assertEqual(text, "视频流 已下载 6MB")

    def test_downloaded_never_goes_back_within_stream(self):
        t = DownloadProgressTracker()
        t.feed({"percent": 50, "downloaded_bytes": 25 * MB,
                "total_bytes": 50 * MB})
        _, text = t.feed({"percent": 52, "downloaded_bytes": 10 * MB,
                          "total_bytes": 50 * MB})  # 重试字节回落
        self.assertIn("25MB/50MB", text)

    def test_plain_percent_compat(self):
        t = DownloadProgressTracker()
        pct, text = t.feed(80)
        self.assertEqual((pct, text), (40, ""))


class BuilderDetailTest(unittest.TestCase):
    def test_detail_shows_sizes_and_reuse_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = _write(os.path.join(tmp, "v.mp4"),
                           b"x" * int(3.4 * MB))
            events = []

            def downloader(item, cb):
                if item["video_id"] == "v1":
                    cb({"percent": 27, "downloaded_bytes": int(12.3 * MB),
                        "total_bytes": int(45.6 * MB)})
                    cb({"percent": 100, "downloaded_bytes": int(45.6 * MB),
                        "total_bytes": int(45.6 * MB)})
                    cb({"percent": 35, "downloaded_bytes": int(1.2 * MB),
                        "total_bytes": int(3.4 * MB)})
                    return {"video_path": video, "subtitles_paths": []}
                return {"video_path": video, "subtitles_paths": [],
                        "reused": True, "file_size": int(3.4 * MB)}

            def merger(inputs, out, cb):
                cb(100)
                _write(out)

            items = [{"video_id": f"v{i}", "name": f"歌{i}", "duration": 60,
                      "category": "Chinese single"} for i in (1, 2)]
            build_episode(
                BuildRequest(episode_no=9, language="中文", items=items,
                             output_root=tmp,
                             progress_callback=lambda s, p, d="": events.append(d)),
                deps=BuildDeps(downloader=downloader, merger=merger,
                               prober=lambda p: 60.0,
                               cover_maker=lambda v, h, vv: (_write(h), _write(vv))))
            details = " | ".join(events)
            self.assertIn("下载第1/2首 歌1 视频流 12.3MB/45.6MB (27%)", details)
            self.assertIn("音频流 1.2MB/3.4MB (35%)", details)
            self.assertIn("已下载 1/2 首 歌1（3.4MB）", details)
            self.assertIn("复用已下载 2/2 首 歌2（3.4MB）", details)

    def test_task_list_progress_carries_size_detail(self):
        ep = {"status": "building",
              "progress": {"percent": 20,
                           "detail": "下载第1/12首 Bingo 视频流 12.3MB/45.6MB (27%)"}}
        self.assertIn("12.3MB/45.6MB", progress_text(ep))


if __name__ == "__main__":
    unittest.main()
