# -*- coding: utf-8 -*-
"""阶段3合成页面/API 单测：Flask test_client + 假数据，不联网不投稿。"""

import io
import json
import os
import pathlib
import tempfile
import unittest

from flask import Flask
from PIL import Image

from modules.compilation.builder import BuildResult
from modules.compilation.routes import create_compilation_blueprint
from modules.compilation.state import CompilationState

POOL = [
    {"video_id": "zh1", "title": "小星星", "category": "Chinese single",
     "duration": 120, "channel": "wekiz song", "cc_by": True},
    {"video_id": "zh2", "title": "两只老虎", "category": "Chinese single",
     "duration": 130, "channel": "wekiz song", "cc_by": None},
    {"video_id": "en1", "title": "Twinkle Twinkle", "category": "English single",
     "duration": 120, "channel": "wekiz song", "cc_by": True},
    {"video_id": "bi1", "title": "BINGO l English & Chinese l Wekiz Songs",
     "category": "English single",  # 存量误归，页面应按双语展示/筛选
     "duration": 246, "channel": "wekiz song", "cc_by": True},
    {"video_id": "bad1", "title": "Not CC", "category": "English single",
     "duration": 100, "channel": "other", "cc_by": False},
]


class CompilationRoutesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "compilation.db")
        self.built = []
        app = Flask(__name__, template_folder="../templates", static_folder="../static")
        app.secret_key = "test"
        # base.html 导航依赖的端点与上下文（真实 app 里都有）
        for name in ("index", "tasks", "manual_review", "youtube_monitor_index",
                     "settings", "logout"):
            app.add_url_rule(f"/{name}", endpoint=name, view_func=lambda: "")
        from datetime import datetime
        app.context_processor(lambda: {"csrf_token": "t", "now": datetime.now(),
                                       "app_settings": {}, "show_logout_in_nav": False})
        app.register_blueprint(create_compilation_blueprint(
            state_factory=lambda: CompilationState(self.db),
            pool_loader=lambda state: [dict(i) for i in POOL],
            build_runner=self._fake_build,
            publish_runner=lambda path: "BVtest123",
            run_async=False,
        ))
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_build(self, request):
        self.built.append(request)
        out = os.path.join(self.tmp.name, f"ep{request.episode_no}")
        os.makedirs(out, exist_ok=True)
        stem = f"stem{request.episode_no}"
        meta = {
            "episode": request.episode_no, "title": "t", "language": request.language,
            "subtitle_status": "pending" if request.language == "英文" else "not_needed",
            "source": "wekiz song（CC BY授权）",
        }
        with open(os.path.join(out, f"{stem}-metadata.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        for suffix in ("-横版封面.jpg", "-竖版封面.jpg"):
            Image.new("RGB", (1600, 1200) if "横" in suffix else (1200, 1600)).save(
                os.path.join(out, stem + suffix))
        return BuildResult(
            episode_no=request.episode_no, output_dir=out,
            video_path=os.path.join(out, f"{stem}.mp4"),
            cover_path=os.path.join(out, f"{stem}-横版封面.jpg"),
            cover_vertical_path=os.path.join(out, f"{stem}-竖版封面.jpg"),
            metadata_path=os.path.join(out, f"{stem}-metadata.json"),
            posting_info_path=os.path.join(out, f"{stem}-投稿信息.txt"),
            total_duration=sum(i["duration"] for i in request.items),
            subtitle_status=meta["subtitle_status"],
        )

    def test_page_reachable(self):
        resp = self.client.get("/compilation/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("视频合成", html)
        self.assertIn("候选池", html)
        self.assertIn("compilation.js", html)
        # 布局重做：工具栏 + 折叠同步详情 + sticky 编排区；不展示每集时长目标字眼
        self.assertIn("monitorDetails", html)
        self.assertIn("comp-plan-sticky", html)
        self.assertNotIn("每集约30分钟", html)
        self.assertNotIn("目标约30分钟", html)
        js = pathlib.Path("static/compilation.js").read_text(encoding="utf-8")
        self.assertIn("youtube.com/watch?v=", js)  # 候选池/编排区 YouTube 直达
        self.assertIn("pool:", js)  # 候选池拖入编排区
        # 状态徽标按进度阶段显示：下载阶段「下载中」，不一律「合成中」
        self.assertIn("BUILD_STAGE_LABELS", js)
        self.assertIn("download: '下载中'", js)
        # 开始合成成功后清空本集编排
        self.assertIn("编排已清空", js)
        self.assertIn("中英双语", html)  # 语言筛选含双语
        # 全局通知统一 macOS 横幅：main.js 全局入口 + style.css 样式，
        # flash 不再顶部占位，合成页不再自带一套
        main_js = pathlib.Path("static/js/main.js").read_text(encoding="utf-8")
        self.assertIn("window.showToast", main_js)
        self.assertIn("window.showAlert", main_js)
        self.assertIn("y2aFlashMessages", main_js)
        css = pathlib.Path("static/css/style.css").read_text(encoding="utf-8")
        self.assertIn(".y2a-toasts", css)
        base = pathlib.Path("templates/base.html").read_text(encoding="utf-8")
        self.assertIn("y2aFlashMessages", base)
        self.assertNotIn("flash-messages", base)
        self.assertNotIn("comp-toast", html)
        for name in ("youtube_monitor.html", "youtube_monitor_history.html"):
            tpl = pathlib.Path("templates", name).read_text(encoding="utf-8")
            self.assertNotIn("function showAlert", tpl, name)
        self.assertNotIn("目标约30分钟", js)

    def test_pool_filter_and_hide_non_cc(self):
        data = self.client.get("/compilation/api/pool").get_json()
        ids = [i["video_id"] for i in data["items"]]
        self.assertNotIn("bad1", ids)  # 非 CC BY 不进候选池展示
        self.assertEqual(data["next_episode"], 1)
        zh = self.client.get("/compilation/api/pool?language=中文").get_json()
        self.assertEqual({i["video_id"] for i in zh["items"]}, {"zh1", "zh2"})
        q = self.client.get("/compilation/api/pool?q=twinkle").get_json()
        self.assertEqual([i["video_id"] for i in q["items"]], ["en1"])
        # 中英双语单独识别/筛选：英文筛选只看纯英文
        bi = self.client.get(
            "/compilation/api/pool?language=中英双语").get_json()
        self.assertEqual([i["video_id"] for i in bi["items"]], ["bi1"])
        self.assertEqual(bi["items"][0]["category"], "EN+ZH bilingual single")
        self.assertEqual(bi["items"][0]["language_label"], "中英双语")
        self.assertEqual(bi["items"][0]["language"], "中英双语")  # 双语独立成集
        en = self.client.get("/compilation/api/pool?language=英文").get_json()
        self.assertEqual([i["video_id"] for i in en["items"]], ["en1"])

    def test_save_plan_mixed_language_rejected(self):
        resp = self.client.post("/compilation/api/plan",
                                json={"video_ids": ["zh1", "en1"]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("混排", resp.get_json()["message"])

    def test_save_plan_and_posting_info(self):
        resp = self.client.post("/compilation/api/plan",
                                json={"video_ids": ["zh2", "zh1"]})
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertIn("中文儿歌合集", data["title"])
        info = self.client.get("/compilation/api/episodes/1/posting-info").get_json()
        self.assertIn("转载来源：wekiz song（CC BY授权）", info["posting_info"])
        self.assertIn("#中文儿歌 ", info["metadata"]["douyin_caption"])
        # 顺序即编排顺序
        self.assertEqual([c["video_id"] for c in info["metadata"]["chapters"]],
                         ["zh2", "zh1"])

    def test_save_plan_with_trims(self):
        # 手动修剪（含预设填的 7.7/0）存入 tracks，预览时长按裁后估算
        resp = self.client.post("/compilation/api/plan", json={
            "video_ids": ["zh1", "zh2"],
            "trims": {"zh1": {"trim_start": 7.7, "trim_end": 7.7},
                      "zh2": {"trim_start": 0, "trim_end": 0}},
        })
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertAlmostEqual(data["total_duration"], 120 - 15.4 + 130)
        state = CompilationState(self.db)
        ep = state.get_episode(1)
        state.close()
        self.assertEqual([(t["trim_start"], t["trim_end"]) for t in ep["items"]],
                         [(7.7, 7.7), (0, 0)])
        # 载入编排区带回修剪设置
        loaded = self.client.post(
            "/compilation/api/episodes/1/load-plan", json={}).get_json()
        self.assertEqual([(i["trim_start"], i["trim_end"]) for i in loaded["items"]],
                         [(7.7, 7.7), (0, 0)])
        # 未设置=自动：非末首预览按去品牌片尾估算
        resp = self.client.post("/compilation/api/plan",
                                json={"video_ids": ["zh1", "zh2"]})
        self.assertAlmostEqual(resp.get_json()["total_duration"], 120 - 7.7 + 130)
        # 修剪太多/负数拒绝
        resp = self.client.post("/compilation/api/plan", json={
            "video_ids": ["zh1"],
            "trims": {"zh1": {"trim_start": 100, "trim_end": 30}}})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/compilation/api/plan", json={
            "video_ids": ["zh1"],
            "trims": {"zh1": {"trim_start": -1, "trim_end": None}}})
        self.assertEqual(resp.status_code, 400)

    def test_auto_plan(self):
        data = self.client.post("/compilation/api/auto-plan", json={}).get_json()
        self.assertTrue(data["success"])
        self.assertTrue(data["items"])

    def test_build_then_publish_zh(self):
        self.client.post("/compilation/api/plan", json={"video_ids": ["zh1", "zh2"]})
        data = self.client.post("/compilation/api/episodes/1/build", json={}).get_json()
        self.assertTrue(data["success"], data)
        eps = self.client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["status"], "built")
        self.assertTrue(eps[0]["can_publish"])
        pub = self.client.post("/compilation/api/episodes/1/publish", json={}).get_json()
        self.assertEqual(pub["bvid"], "BVtest123")
        eps = self.client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["status"], "published")

    def test_english_subtitle_skipped_can_publish(self):
        # 默认不处理中文字幕：skipped，不拦截投稿；标题无「中文字幕」
        plan = self.client.post("/compilation/api/plan",
                                json={"video_ids": ["en1"]}).get_json()
        self.assertNotIn("中文字幕", plan["title"])
        self.client.post("/compilation/api/episodes/1/build", json={})
        eps = self.client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["subtitle_status"], "skipped")
        self.assertTrue(eps[0]["can_publish"])
        resp = self.client.post("/compilation/api/episodes/1/publish", json={})
        self.assertTrue(resp.get_json()["success"], resp.get_json())
        # 重新翻译已禁用
        resp = self.client.post("/compilation/api/episodes/1/retranslate", json={})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不处理", resp.get_json()["message"])
        d = self.client.get("/compilation/api/episodes/1").get_json()
        self.assertFalse(d["subtitle"]["enabled"])
        self.assertIn("B站AI字幕", d["subtitle"]["note"])

    def test_cover_replace_size_validation(self):
        self.client.post("/compilation/api/plan", json={"video_ids": ["zh1"]})
        self.client.post("/compilation/api/episodes/1/build", json={})
        # 尺寸不对：拒绝
        buf = io.BytesIO()
        Image.new("RGB", (800, 600)).save(buf, "JPEG")
        buf.seek(0)
        resp = self.client.post(
            "/compilation/api/episodes/1/cover/horizontal",
            data={"cover": (buf, "c.jpg")}, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("1600x1200", resp.get_json()["message"])
        # 尺寸对：接受；预览可达
        buf = io.BytesIO()
        Image.new("RGB", (1600, 1200)).save(buf, "JPEG")
        buf.seek(0)
        resp = self.client.post(
            "/compilation/api/episodes/1/cover/horizontal",
            data={"cover": (buf, "c.jpg")}, content_type="multipart/form-data")
        self.assertTrue(resp.get_json()["success"])
        preview = self.client.get("/compilation/api/episodes/1/cover/horizontal")
        self.assertEqual(preview.status_code, 200)

    def test_rebuild_button_and_statuses(self):
        # 往集行「重新合成」直达按钮：failed/planned/built 显示，
        # building/published 不显示；确认弹窗后直调 build 接口
        js = pathlib.Path("static/compilation.js").read_text(encoding="utf-8")
        self.assertIn("['failed', 'planned', 'built'].includes(ep.status)", js)
        self.assertIn("mkBtn('重新合成'", js)
        self.assertIn("确认按原曲目重新合成第${ep.episode}集？", js)
        self.assertIn("`/compilation/api/episodes/${ep.episode}/build`", js)
        # 后端：planned/built/failed 可直接重跑（不用载入编排），曲目不变
        self.client.post("/compilation/api/plan", json={"video_ids": ["zh1", "zh2"]})
        for status in ("planned", "built", "failed"):
            state = CompilationState(self.db)
            state.update_episode_fields(1, status=status)
            state.close()
            before = len(self.built)
            data = self.client.post(
                "/compilation/api/episodes/1/build", json={}).get_json()
            self.assertTrue(data["success"], (status, data))
            self.assertEqual(len(self.built), before + 1)
            self.assertEqual([i["video_id"] for i in self.built[-1].items],
                             ["zh1", "zh2"])
        # building/uploading/published 拒绝重新合成
        for status in ("building", "uploading", "published"):
            state = CompilationState(self.db)
            state.update_episode_fields(1, status=status)
            state.close()
            resp = self.client.post("/compilation/api/episodes/1/build", json={})
            self.assertEqual(resp.status_code, 400, status)
            self.assertIn("不能重新合成" if status != "building" else "正在合成",
                          resp.get_json()["message"])

    def test_mark_published(self):
        self.client.post("/compilation/api/plan", json={"video_ids": ["zh1"]})
        resp = self.client.post("/compilation/api/episodes/1/mark-published",
                                json={"bvid": "BVmanual"})
        self.assertTrue(resp.get_json()["success"])
        eps = self.client.get("/compilation/api/episodes").get_json()["episodes"]
        self.assertEqual(eps[0]["bvid"], "BVmanual")


if __name__ == "__main__":
    unittest.main()
