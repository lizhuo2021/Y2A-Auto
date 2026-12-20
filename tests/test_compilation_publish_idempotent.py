# -*- coding: utf-8 -*-
"""合集投稿幂等：重复点击/并发只投一次，失败回 built 可重试。"""

import json
import os
import pathlib
import tempfile
import threading
import time
import unittest

from flask import Flask

from modules.compilation.builder import BuildResult
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState

POOL = [
    {"video_id": "zh1", "title": "小星星", "category": "Chinese single",
     "duration": 120, "channel": "wekiz song", "cc_by": True},
]


class PublishIdempotentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "compilation.db")
        self.publish_calls = []
        self.publish_gate = None  # threading.Event：挡住上传模拟长耗时
        self.publish_error = None

    def tearDown(self):
        if self.publish_gate is not None:
            self.publish_gate.set()
        self.tmp.cleanup()

    def _fake_build(self, request):
        out = os.path.join(self.tmp.name, f"ep{request.episode_no}")
        os.makedirs(out, exist_ok=True)
        stem = f"stem{request.episode_no}"
        meta = {"episode": request.episode_no, "title": "t",
                "language": request.language,
                "subtitle_status": "not_needed",
                "source": "wekiz song（CC BY授权）"}
        with open(os.path.join(out, f"{stem}-metadata.json"), "w",
                  encoding="utf-8") as f:
            json.dump(meta, f)
        return BuildResult(
            episode_no=request.episode_no, output_dir=out,
            video_path=os.path.join(out, f"{stem}.mp4"),
            cover_path=os.path.join(out, f"{stem}-横版封面.jpg"),
            cover_vertical_path=os.path.join(out, f"{stem}-竖版封面.jpg"),
            metadata_path=os.path.join(out, f"{stem}-metadata.json"),
            posting_info_path=os.path.join(out, f"{stem}-投稿信息.txt"),
            total_duration=120, subtitle_status="not_needed")

    def _publish_runner(self, path, progress_callback=None):
        self.publish_calls.append(path)
        if progress_callback:
            progress_callback("42.0%")
        if self.publish_gate is not None:
            self.publish_gate.wait(timeout=10)
        if self.publish_error:
            raise RuntimeError(self.publish_error)
        return "BVidem123"

    def _client(self, run_async=True):
        app = Flask(__name__, template_folder="../templates",
                    static_folder="../static")
        app.secret_key = "test"
        for name in ("index", "tasks", "manual_review",
                     "youtube_monitor_index", "settings", "logout"):
            app.add_url_rule(f"/{name}", endpoint=name,
                             view_func=lambda: "")
        from datetime import datetime
        app.context_processor(lambda: {
            "csrf_token": "t", "now": datetime.now(),
            "app_settings": {}, "show_logout_in_nav": False})
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(self.db),
            pool_loader=lambda state: [dict(i) for i in POOL],
            build_runner=self._fake_build,
            publish_runner=self._publish_runner,
            run_async=run_async,
        ))
        return app.test_client()

    def _built_client(self, run_async=True):
        client = self._client(run_async=run_async)
        client.post("/compilation/api/plan", json={"video_ids": ["zh1"]})
        # build 同步完成（run_async 只影响投稿时用假 build 快速返回；
        # 这里直接把状态置 built 并写成品目录，避免等构建线程）
        self._fake_build(type("R", (), {"episode_no": 1,
                                        "language": "中文"})())
        state = CompilationState(self.db)
        state.update_episode_fields(
            1, status="built",
            output_dir=os.path.join(self.tmp.name, "ep1"))
        state.close()
        return client

    def _episode(self, client):
        eps = client.get("/compilation/api/episodes").get_json()["episodes"]
        return eps[0]

    def _wait_status(self, client, status, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            ep = self._episode(client)
            if ep["status"] == status:
                return ep
            time.sleep(0.05)
        self.fail(f"等不到状态 {status}，当前 {self._episode(client)['status']}")

    def test_async_publish_idempotent_and_progress(self):
        self.publish_gate = threading.Event()
        client = self._built_client(run_async=True)

        first = client.post("/compilation/api/episodes/1/publish", json={})
        self.assertEqual(first.status_code, 202, first.get_json())
        self.assertEqual(first.get_json()["status"], "uploading")
        ep = self._episode(client)
        self.assertEqual(ep["status"], "uploading")
        self.assertFalse(ep["can_publish"])
        self.assertEqual(ep["progress"]["stage"], "uploading")
        self.assertGreaterEqual(ep["progress"]["percent"], 42)

        # 重复点击/并发请求：409，上传器只调用一次
        for _ in range(3):
            again = client.post("/compilation/api/episodes/1/publish",
                                json={})
            self.assertEqual(again.status_code, 409)
            self.assertIn("正在投稿", again.get_json()["message"])
        self.assertEqual(len(self.publish_calls), 1)

        self.publish_gate.set()
        ep = self._wait_status(client, "published")
        self.assertEqual(ep["bvid"], "BVidem123")
        self.assertFalse(ep["can_publish"])

        # 已投稿再点：409，不重复投
        again = client.post("/compilation/api/episodes/1/publish", json={})
        self.assertEqual(again.status_code, 409)
        self.assertIn("已投稿", again.get_json()["message"])
        self.assertEqual(len(self.publish_calls), 1)

    def test_publish_failure_back_to_built_and_retry(self):
        self.publish_error = "网络抖动"
        client = self._built_client(run_async=True)
        resp = client.post("/compilation/api/episodes/1/publish", json={})
        self.assertEqual(resp.status_code, 202)
        ep = self._wait_status(client, "built")
        self.assertIn("网络抖动", ep["error_message"])
        self.assertTrue(ep["can_publish"])  # 可重试

        self.publish_error = None
        resp = client.post("/compilation/api/episodes/1/publish", json={})
        self.assertEqual(resp.status_code, 202)
        ep = self._wait_status(client, "published")
        self.assertEqual(ep["bvid"], "BVidem123")
        self.assertEqual(len(self.publish_calls), 2)

    def test_uploading_and_published_status_rejected(self):
        client = self._built_client(run_async=False)
        for status, needle in (("uploading", "正在投稿"),
                               ("published", "已投稿")):
            state = CompilationState(self.db)
            state.update_episode_fields(1, status=status)
            state.close()
            resp = client.post("/compilation/api/episodes/1/publish",
                               json={})
            self.assertEqual(resp.status_code, 409, status)
            self.assertIn(needle, resp.get_json()["message"])
        self.assertEqual(self.publish_calls, [])

    def test_claim_for_publish_atomic(self):
        self._built_client(run_async=False)
        state = CompilationState(self.db)
        try:
            self.assertTrue(state.claim_for_publish(1))
            self.assertFalse(state.claim_for_publish(1))  # 第二次抢占失败
            self.assertTrue(state.fail_publish(1, "x"))
            self.assertTrue(state.claim_for_publish(1))  # 失败后可重试
            self.assertTrue(state.complete_publish(1, "BVx"))
            self.assertFalse(state.claim_for_publish(1))  # published 不可再投
        finally:
            state.close()

    def test_frontend_publish_guard(self):
        js = pathlib.Path("static/compilation.js").read_text(
            encoding="utf-8")
        self.assertIn("const publishing = new Map()", js)
        self.assertIn("if (publishing.has(epNo)) return", js)
        self.assertIn("btn.textContent = '投稿中…'", js)
        self.assertIn("请勿重复点击", js)
        # 确认弹窗只在共享 publishEpisode 里弹一次
        self.assertEqual(js.count("确认投稿第"), 1)


if __name__ == "__main__":
    unittest.main()
