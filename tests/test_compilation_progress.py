# -*- coding: utf-8 -*-
"""合集真实进度条单测：ffmpeg 解析/阶段上报/卡死判定/残留恢复。"""

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from flask import Flask

from modules.compilation.builder import BuildDeps, BuildRequest, build_episode
from modules.compilation.progress import (
    FfmpegProgressParser, STALL_THRESHOLD_S, annotate_stall, make_progress)
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState
from modules.compilation.subtitles import EnglishSubtitleProcessor
from modules.compilation.task_sync import progress_text, sync_episode_task

EN_SRT = "1\n00:00:01,000 --> 00:00:03,000\nHello duck\n"


class FfmpegProgressParserTest(unittest.TestCase):
    def test_out_time_us_and_end(self):
        parser = FfmpegProgressParser(total_duration=1800)
        self.assertIsNone(parser.feed("frame=100"))
        self.assertAlmostEqual(parser.feed("out_time_us=900000000"), 50.0)
        # 回跳不退
        self.assertAlmostEqual(parser.feed("out_time_us=1000000"), 50.0)
        self.assertEqual(parser.feed("progress=end"), 100.0)

    def test_out_time_string_and_ms_alias(self):
        parser = FfmpegProgressParser(total_duration=600)
        self.assertAlmostEqual(parser.feed("out_time=00:05:00.000000"), 50.0)
        parser2 = FfmpegProgressParser(total_duration=600)
        self.assertAlmostEqual(parser2.feed("out_time_ms=300000000"), 50.0)

    def test_no_total_only_end(self):
        parser = FfmpegProgressParser(0)
        self.assertIsNone(parser.feed("out_time_us=900000000"))
        self.assertEqual(parser.feed("progress=end"), 100.0)
        self.assertIsNone(parser.feed("garbage"))
        self.assertIsNone(parser.feed("out_time_us=abc"))


class StallTest(unittest.TestCase):
    def test_stalled_only_when_building_and_old(self):
        old = (datetime.now().astimezone()
               - timedelta(seconds=STALL_THRESHOLD_S + 60)).isoformat()
        prog = make_progress("merge", 60, "合并视频 50%", updated_at=old)
        self.assertTrue(annotate_stall(prog, "building")["stalled"])
        self.assertFalse(annotate_stall(prog, "built")["stalled"])
        fresh = make_progress("merge", 60, "合并视频 50%")
        self.assertFalse(annotate_stall(fresh, "building")["stalled"])


class BuilderProgressTest(unittest.TestCase):
    def test_stage_progress_monotonic_to_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            srt = os.path.join(tmp, "a.en.srt")
            open(srt, "w", encoding="utf-8").write(EN_SRT)
            video = os.path.join(tmp, "v.mp4")
            open(video, "wb").write(b"x")

            def downloader(item, cb):
                cb(50)
                cb(100)
                return {"video_path": video, "subtitles_paths": [srt]}

            def merger(inputs, out, cb):
                cb(25)
                cb(100)
                open(out, "wb").write(b"mp4")

            def translator(src, dst):
                text = open(src, encoding="utf-8").read()
                open(dst, "w", encoding="utf-8").write(
                    text.replace("Hello duck", "你好小鸭子"))
                return True

            deps = BuildDeps(
                downloader=downloader, merger=merger, prober=lambda p: 120.0,
                cover_maker=lambda v, h, vv: (open(h, "wb").write(b"j"),
                                              open(vv, "wb").write(b"j")),
                zh_subtitles=True,
                subtitle_processor=EnglishSubtitleProcessor(translator=translator),
                progress_callback=lambda stage, pct, detail: events.append(
                    (stage, pct, detail)),
            )
            items = [{"video_id": f"en{i}", "name": f"歌{i}", "duration": 120,
                      "category": "English single"} for i in range(2)]
            result = build_episode(BuildRequest(
                episode_no=2, language="英文", items=items, output_root=tmp),
                deps=deps)
            self.assertEqual(result.subtitle_status, "done")
            percents = [pct for _, pct, _ in events]
            self.assertEqual(percents, sorted(percents))  # 只进不退
            self.assertEqual(percents[-1], 100)
            stages = [stage for stage, _, _ in events]
            for expected in ("download", "subtitle", "merge_burn", "finalize", "done"):
                self.assertIn(expected, stages)
            details = " ".join(d for _, _, d in events)
            self.assertIn("下载第1/2首", details)
            self.assertIn("翻译字幕第1/2首", details)
            self.assertIn("烧录", details)


class StateProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "compilation.db")

    def _seed(self, ep_no, status):
        state = CompilationState(self.db)
        state.upsert_episode({
            "episode": ep_no, "language": "英文", "status": status,
            "title": f"第{ep_no}期",
            "items": [{"video_id": f"v{ep_no}", "title": "歌",
                       "category": "English single", "duration": 120}]})
        return state

    def test_set_progress_roundtrip(self):
        state = self._seed(2, "building")
        state.set_progress(2, "merge_burn", 72.34, "合并并烧录中文字幕 50%")
        ep = state.get_episode(2)
        self.assertEqual(ep["progress"]["stage"], "merge_burn")
        self.assertEqual(ep["progress"]["percent"], 72.3)
        self.assertTrue(ep["progress"]["updated_at"])
        state.close()

    def test_recover_stale_building(self):
        state = self._seed(2, "building")
        state.set_progress(2, "download", 20, "下载第3/12首")
        self._seed(3, "built").close()
        self._seed(4, "building").close()
        recovered = state.recover_stale_building(active_episodes={4})
        self.assertEqual(recovered, [2])  # 活跃的不碰，built 不碰
        ep = state.get_episode(2)
        self.assertEqual(ep["status"], "failed")
        self.assertIn("可重新合成", ep["error_message"])
        self.assertIn("下载第3/12首", ep["error_message"])
        self.assertEqual(ep["progress"]["stage"], "failed")
        self.assertEqual(state.get_episode(4)["status"], "building")
        state.close()


def _make_tasks_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE tasks (
            id TEXT PRIMARY KEY, youtube_url TEXT NOT NULL,
            upload_target TEXT DEFAULT 'acfun', status TEXT NOT NULL,
            video_title_original TEXT, video_title_translated TEXT,
            description_translated TEXT, tags_generated TEXT,
            selected_partition_id_bilibili TEXT, video_path_local TEXT,
            error_message TEXT, upload_progress TEXT,
            bilibili_upload_response TEXT, updated_at TEXT)""")
    conn.commit()
    conn.close()


class TaskProgressTextTest(unittest.TestCase):
    def test_building_percent_in_upload_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "tasks.db")
            _make_tasks_db(db)
            ep = {"episode": 2, "status": "building", "title": "英文儿歌合集 第2期",
                  "progress": make_progress("merge_burn", 72, "合并并烧录中文字幕 50%")}
            self.assertIn("72%", progress_text(ep))
            sync_episode_task(ep, db)
            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT upload_progress FROM tasks WHERE id='compilation-ep2'"
            ).fetchone()
            conn.close()
            self.assertIn("72%", row[0])
            self.assertIn("烧录", row[0])


class RoutesProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "compilation.db")
        self.tasks_db = os.path.join(self.tmp.name, "tasks.db")
        _make_tasks_db(self.tasks_db)

    def _app(self, build_runner=None):
        app = Flask(__name__, template_folder="../templates",
                    static_folder="../static")
        app.secret_key = "test"
        for name in ("index", "tasks", "manual_review", "youtube_monitor_index",
                     "settings", "logout"):
            app.add_url_rule(f"/{name}", endpoint=name, view_func=lambda: "")
        app.context_processor(lambda: {"csrf_token": "t",
                                       "now": datetime.now(),
                                       "app_settings": {},
                                       "show_logout_in_nav": False})
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(self.db),
            pool_loader=lambda state: [
                {"video_id": "zh1", "title": "小星星",
                 "category": "Chinese single", "duration": 120,
                 "channel": "wekiz song", "cc_by": True}],
            build_runner=build_runner,
            tasks_db_path=self.tasks_db,
            run_async=False,
        ))
        return app.test_client()

    def test_startup_recovers_building_residue(self):
        state = CompilationState(self.db)
        state.upsert_episode({
            "episode": 2, "language": "英文", "status": "building",
            "title": "英文儿歌合集 第2期",
            "items": [{"video_id": "en1", "title": "ABC",
                       "category": "English single", "duration": 120}]})
        state.set_progress(2, "merge_burn", 60, "合并并烧录中文字幕 20%")
        state.close()
        client = self._app()  # 模拟容器重启后注册 Blueprint
        eps = client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["status"], "failed")
        self.assertIn("可重新合成", eps[0]["error_message"])
        # failed 可载入编排重试（曲目不只读）
        detail = client.get("/compilation/api/episodes/2").get_json()
        self.assertTrue(detail["can_load_plan"])

    def test_stalled_flag_exposed(self):
        client = self._app()
        state = CompilationState(self.db)
        state.upsert_episode({
            "episode": 2, "language": "英文", "status": "building",
            "title": "英文儿歌合集 第2期",
            "items": [{"video_id": "en1", "title": "ABC",
                       "category": "English single", "duration": 120}]})
        old = (datetime.now().astimezone()
               - timedelta(seconds=STALL_THRESHOLD_S + 120)).isoformat()
        state.set_progress(2, "download", 20, "下载第3/12首")
        # 把 updated_at 改旧，模拟卡死
        import json as _json
        prog = state.get_episode(2)["progress"]
        prog["updated_at"] = old
        state.update_episode_fields(
            2, progress_json=_json.dumps(prog, ensure_ascii=False))
        state.close()
        eps = client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertTrue(eps[0]["progress"]["stalled"])
        self.assertGreater(eps[0]["progress"]["stall_seconds"],
                           STALL_THRESHOLD_S)

    def test_build_progress_reaches_done_and_task_list(self):
        from modules.compilation.builder import BuildResult

        def fake_build(request):
            request.progress_callback("download", 30, "下载第1/1首")
            request.progress_callback("merge", 80, "合并视频 80%")
            out = os.path.join(self.tmp.name, "ep1")
            os.makedirs(out, exist_ok=True)
            return BuildResult(
                episode_no=1, output_dir=out,
                video_path=os.path.join(out, "stem.mp4"),
                cover_path=os.path.join(out, "stem-横版封面.jpg"),
                cover_vertical_path=os.path.join(out, "stem-竖版封面.jpg"),
                metadata_path=os.path.join(out, "stem-metadata.json"),
                posting_info_path=os.path.join(out, "stem-投稿信息.txt"),
                total_duration=120, subtitle_status="not_needed")

        client = self._app(build_runner=fake_build)
        client.post("/compilation/api/plan", json={"video_ids": ["zh1"]})
        resp = client.post("/compilation/api/episodes/1/build", json={})
        self.assertTrue(resp.get_json()["success"])
        eps = client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["status"], "built")
        self.assertEqual(eps[0]["progress"]["percent"], 100)
        self.assertEqual(eps[0]["progress"]["stage"], "done")
        conn = sqlite3.connect(self.tasks_db)
        row = conn.execute(
            "SELECT upload_progress FROM tasks WHERE id='compilation-ep1'"
        ).fetchone()
        conn.close()
        self.assertIn("100%", row[0])

    def test_build_exception_marks_failed_not_building(self):
        def boom(request):
            request.progress_callback("download", 20, "下载第1/1首")
            raise RuntimeError("下载炸了")

        client = self._app(build_runner=boom)
        client.post("/compilation/api/plan", json={"video_ids": ["zh1"]})
        client.post("/compilation/api/episodes/1/build", json={})
        eps = client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["status"], "failed")
        self.assertIn("下载炸了", eps[0]["error_message"])
        self.assertEqual(eps[0]["progress"]["stage"], "failed")


if __name__ == "__main__":
    unittest.main()
