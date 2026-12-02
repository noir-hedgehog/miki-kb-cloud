# -*- coding: utf-8 -*-
"""把本地知识库的新增/变更内容打成同步包，可选直接推送到云端服务。

用法:
    # 看会打包哪些（不写文件）
    python sync_package.py --kb ../knowledge-base --dry

    # 打增量包到 outbox/（只含上次同步后变化的视频）
    python sync_package.py --kb ../knowledge-base

    # 打完直接推到云端
    python sync_package.py --kb ../knowledge-base \
        --push https://kb.example.com --token <KB_SYNC_TOKEN>

    # 首次全量
    python sync_package.py --kb ../knowledge-base --all
"""
import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

from importer import load_bundle

HERE = Path(__file__).resolve().parent
STATE = HERE / "data" / "sync_state.json"
OUTBOX = HERE / "data" / "outbox"
# 可选配置：部署好云端后把地址和 token 写进 data/sync_target.json，之后的巡检就不用手工传参
TARGET_CONF = HERE / "data" / "sync_target.json"


def video_fingerprint(kb, vid):
    """用一个视频的所有相关文件的 mtime+size 当指纹，能发现任何内容变化。"""
    kb = Path(kb)
    base = kb / vid
    parts = []
    for name in ("transcript.json", "transcript_spk.json", "summary.md"):
        p = base / name
        if p.exists():
            st = p.stat()
            parts.append(f"{name}:{int(st.st_mtime)}:{st.st_size}")
    return "|".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kb", default=str(HERE.parent / "knowledge-base"))
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--all", action="store_true", help="全量打包（忽略上次同步状态）")
    ap.add_argument("--push", metavar="BASE_URL", help="打包后 POST 到云端 /api/sync/apply")
    ap.add_argument("--token", default="")
    args = ap.parse_args()

    # 没显式传 --push 时，读 data/sync_target.json（部署后写一次，之后巡检自动推送）
    if not args.push and TARGET_CONF.exists():
        try:
            conf = json.loads(TARGET_CONF.read_text(encoding="utf-8"))
            args.push = (conf.get("push") or "").strip() or None
            args.token = args.token or conf.get("token") or ""
            if args.push:
                print(f"同步目标（来自 sync_target.json）: {args.push}")
        except Exception as e:
            print(f"[warn] 读取 {TARGET_CONF} 失败: {e}")

    kb = Path(args.kb)
    state = {}
    if STATE.exists() and not args.all:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    seen = state.get("videos") or {}

    dash = json.loads((kb / "dashboard.json").read_text(encoding="utf-8"))
    all_ids = [v["id"] for v in dash.get("videos", [])]

    changed = []
    for vid in all_ids:
        fp = video_fingerprint(kb, vid)
        if not fp:
            continue
        if seen.get(vid) != fp:
            changed.append(vid)

    print(f"知识库 {len(all_ids)} 个视频；需要同步 {len(changed)} 个"
          + ("（全量）" if args.all else "（增量）"))
    if not changed:
        print("没有新内容，跳过。")
        return
    if args.dry:
        for vid in changed:
            print("  ", vid)
        return

    bundle = load_bundle(kb, vids=changed)
    n_seg = len(bundle["segments"])
    print(f"打包: {len(bundle['videos'])} 视频 / {n_seg} 条字幕 / "
          f"{len(bundle['speakers'])} 说话人 / {len(bundle['video_speakers'])} 条映射")

    OUTBOX.mkdir(parents=True, exist_ok=True)
    out = OUTBOX / f"sync_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    print(f"已写入 {out}  ({out.stat().st_size/1024/1024:.1f} MB)")

    if args.push:
        url = args.push.rstrip("/") + "/api/sync/apply"
        body = json.dumps(bundle, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {args.token}"})
        with urllib.request.urlopen(req, timeout=300) as r:
            print("云端返回:", r.status, r.read().decode("utf-8")[:500])

    for vid in changed:
        seen[vid] = video_fingerprint(kb, vid)
    state["videos"] = seen
    state["last_sync_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"同步状态已更新: {STATE}")


if __name__ == "__main__":
    main()