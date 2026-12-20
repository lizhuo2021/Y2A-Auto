# -*- coding: utf-8 -*-
"""合集命令行入口：python -m modules.compilation --dry-run/--build-only/--publish

- --dry-run：从监控作者池+候选池规划下一集，只打印不下载不合成
- --build-only：规划并合成成品五件套，不投稿（默认行为）
- --publish：合成后显式投稿（或对已 built 的 metadata 投稿）
- --import-legacy PATH：导入旧 state.json
- --catalog PATH：导入 catalog 快照 JSON（存量池兜底）
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .builder import BuildDeps, BuildRequest, build_episode, make_license_fetcher, publish_episode
from .subtitles import EnglishSubtitleProcessor
from .catalog import build_pool, get_author_pool, get_monitor_videos, verify_license
from .metadata import build_title, zh_subtitles_enabled
from .planner import estimate_remaining, next_episode_number, plan_episode
from .state import CompilationState


def _load_pool(state: CompilationState, catalog_path: str = "") -> list:
    videos = []
    if catalog_path:
        with open(catalog_path, encoding="utf-8") as f:
            data = json.load(f)
        videos += data if isinstance(data, list) else data.get("videos", [])
    videos += get_monitor_videos()
    pool = build_pool(videos, skip_ids=state.permanent_skip_ids())
    cache = state.license_cache()
    for item in pool:
        if item.video_id in cache:
            item.cc_by = bool(cache[item.video_id].get("cc_by"))
    state.upsert_pool_items(pool)
    return pool


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m modules.compilation")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只规划打印")
    mode.add_argument("--build-only", action="store_true", help="合成不投稿（默认）")
    mode.add_argument("--publish", action="store_true", help="合成后显式投稿")
    ap.add_argument("--episode", type=int, default=0, help="集号，0=自动下一集")
    ap.add_argument("--output-root", default="", help="成品根目录")
    ap.add_argument("--catalog", default="", help="catalog 快照 JSON 路径")
    ap.add_argument("--import-legacy", default="", help="旧 state.json 路径")
    ap.add_argument("--metadata", default="", help="已 built 的 metadata.json（配合 --publish 直接投稿）")
    ap.add_argument("--no-verify", action="store_true", help="跳过 CC BY 在线核验（仅 dry-run）")
    args = ap.parse_args(argv)

    state = CompilationState()
    try:
        if args.import_legacy:
            print("导入旧 state:", state.import_legacy_state_file(args.import_legacy))
            return 0
        if args.publish and args.metadata:
            bvid = publish_episode(args.metadata)
            print("投稿成功:", bvid)
            return 0

        authors = get_author_pool()
        print(f"作者池（YouTube 监控配置）: {[a.channel_id for a in authors] or '空'}")
        pool = _load_pool(state, args.catalog)
        used = state.used_video_ids()
        skip = state.permanent_skip_ids()
        ep_no = args.episode or next_episode_number(state.get_episodes())
        plan = plan_episode(pool, used_ids=used, skip_ids=skip, episode_no=ep_no)
        print("剩余估算:", json.dumps(estimate_remaining(pool, used_ids=used, skip_ids=skip), ensure_ascii=False))
        if not plan:
            print("无可用歌曲，无法规划")
            return 1
        title = build_title(plan["language"], plan["total_duration"], ep_no)
        print(f"第{ep_no}集 {plan['language']} {len(plan['items'])}首 "
              f"{plan['total_duration']/60:.1f}分钟 标题: {title}")
        for i in plan["items"]:
            print(f"  {i.video_id} [{i.category}] {i.title} cc_by={i.cc_by}")
        if args.dry_run:
            return 0

        # 构建前逐条核 CC BY（未核验的在线核，非 CC BY 永久跳过并报错停下）
        if not args.no_verify and plan["unverified"]:
            fetcher = make_license_fetcher()
            cache = state.license_cache()
            for item in plan["items"]:
                if item.cc_by is None:
                    info = verify_license(item.video_id, fetcher, cache,
                                          expected_channel=item.channel or None)
                    state.save_license(item.video_id, info)
                    item.cc_by = bool(info["cc_by"])
            bad = [i.video_id for i in plan["items"] if not i.cc_by]
            if bad:
                print(f"以下歌曲非 CC BY，已永久跳过，本次停下请重新规划: {bad}")
                return 2

        items = [{"video_id": i.video_id, "name": i.title, "title": i.title,
                  "duration": i.duration, "category": i.category} for i in plan["items"]]
        state.upsert_episode({"episode": ep_no, "language": plan["language"],
                              "status": "building", "items": items})
        state.set_progress(ep_no, "queued", 0, "排队等待合成")

        def _progress(stage, percent, detail=""):
            state.set_progress(ep_no, stage, percent, detail)
            print(f"[{percent:5.1f}%] {detail}", flush=True)

        try:
            result = build_episode(BuildRequest(
                episode_no=ep_no, language=plan["language"], items=items,
                output_root=args.output_root, progress_callback=_progress,
            ), deps=BuildDeps(
                zh_subtitles=zh_subtitles_enabled(),
                subtitle_processor=EnglishSubtitleProcessor(
                    task_id=f"compilation-ep{ep_no}")
                if zh_subtitles_enabled() else None))
        except Exception as e:
            state.update_episode_fields(ep_no, status="failed",
                                        error_message=str(e))
            state.set_progress(ep_no, "failed", 0, f"合成失败：{e}")
            raise
        state.upsert_episode({"episode": ep_no, "language": plan["language"],
                              "status": "built", "title": title,
                              "total_duration": result.total_duration,
                              "output_dir": result.output_dir,
                              "video_path": result.video_path,
                              "subtitle_status": result.subtitle_status,
                              "items": items})
        print(f"合成完成: {result.output_dir} 字幕状态={result.subtitle_status}")
        if args.publish:
            bvid = publish_episode(result.metadata_path)
            state.mark_published(ep_no, bvid)
            print("投稿成功:", bvid)
        return 0
    finally:
        state.close()


if __name__ == "__main__":
    sys.exit(main())
