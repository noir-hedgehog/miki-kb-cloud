# -*- coding: utf-8 -*-
"""把本地文件版知识库导入云版数据库（首次全量用；后续增量用 sync_package.py）。

用法:
    python import_kb.py --kb ../knowledge-base
    python import_kb.py --kb ../knowledge-base --db data/kb.sqlite3 --prune
"""
import argparse
import json
from pathlib import Path

import db as dbmod
from importer import apply_bundle, load_bundle

HERE = Path(__file__).resolve().parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kb", default=str(HERE.parent / "knowledge-base"))
    ap.add_argument("--db", default=str(dbmod.DEFAULT_DB))
    ap.add_argument("--prune", action="store_true",
                    help="删掉数据库里已不在知识库中的数据（慎用）")
    args = ap.parse_args()

    kb = Path(args.kb)
    if not (kb / "dashboard.json").exists():
        raise SystemExit(f"找不到 {kb}/dashboard.json")

    bundle = load_bundle(kb)
    print(f"读取: {len(bundle['videos'])} 视频 / {len(bundle['segments'])} 条字幕 / "
          f"{len(bundle['speakers'])} 说话人 / {len(bundle['video_speakers'])} 条映射")

    c = dbmod.connect(args.db)
    dbmod.init_db(c)
    stats = apply_bundle(c, bundle, protect_edits=True)
    dbmod.set_meta(c, "last_import", dbmod.now_iso())
    if args.prune:
        ids = [v["id"] for v in bundle["videos"]]
        qmarks = ",".join("?" for _ in ids)
        n = c.execute(f"DELETE FROM videos WHERE id NOT IN ({qmarks})", ids).rowcount
        print(f"prune: 删除 {n} 个不在知识库里的视频")
    c.commit()

    cnt = {
        "videos": c.execute("SELECT COUNT(*) n FROM videos").fetchone()["n"],
        "segments": c.execute("SELECT COUNT(*) n FROM segments").fetchone()["n"],
        "speakers": c.execute("SELECT COUNT(*) n FROM speakers").fetchone()["n"],
        "summaries": c.execute(
            "SELECT COUNT(*) n FROM videos WHERE length(summary)>0").fetchone()["n"],
    }
    c.close()
    print("导入完成:", json.dumps(stats, ensure_ascii=False))
    print("数据库现有:", json.dumps(cnt, ensure_ascii=False), "->", args.db)


if __name__ == "__main__":
    main()