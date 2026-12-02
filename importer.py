# -*- coding: utf-8 -*-
"""把本地知识库（manifest + transcript + summary + speakers）打包成「同步包」，
并按包写入 SQLite。导入（首次全量）和增量同步（只推新内容）共用这套逻辑。

同步包结构:
{
  "version": 1,
  "generated_at": "...",
  "videos": [ {id, av, bvid, page, title, date, duration_sec, chars, status,
               summary, bili_embed, bili_page_url, src_mtime} ],
  "segments": [ {video_id, seq, start_sec, end_sec, text, raw, spk} ],
  "speakers": [ {name, seed, avatar} ],
  "video_speakers": [ {video_id, spk, speaker_name} ]
}
"""
import json
import re
from datetime import datetime
from pathlib import Path

from db import now_iso, upsert_speaker, init_db

SEG_RE = re.compile(r"^\[(\d{1,3}:\d{2}) - (\d{1,3}:\d{2})\]\s*(.*)$")
ID_RE = re.compile(r"^av(\d+)_p(\d+)$")


def _mmss(s):
    m, sec = s.split(":")
    return int(m) * 60 + int(sec)


def _mtime(path):
    p = Path(path)
    if not p.exists():
        return None
    return datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat(timespec="seconds")


def load_bundle(kb_dir, vids=None, with_summary=True):
    """从本地知识库读数据。vids=None 表示全部；否则只读这些 id。"""
    kb = Path(kb_dir)
    dash = json.loads((kb / "dashboard.json").read_text(encoding="utf-8"))
    rows = {v["id"]: v for v in dash.get("videos", [])}
    if vids is not None:
        rows = {k: v for k, v in rows.items() if k in set(vids)}

    speakers = {}
    sp_file = kb / "speakers.json"
    if sp_file.exists():
        for name, info in json.loads(sp_file.read_text(encoding="utf-8")).items():
            speakers[name] = {"name": name,
                              "seed": (info or {}).get("seed") or name,
                              "avatar": (info or {}).get("avatar")}
    sp_map_file = kb / "speaker_map.json"
    sp_map = json.loads(sp_map_file.read_text(encoding="utf-8")) if sp_map_file.exists() else {}

    bundle = {"version": 1, "generated_at": now_iso(),
              "videos": [], "segments": [], "speakers": [], "video_speakers": []}

    for vid, v in rows.items():
        d = kb / vid
        tj = d / "transcript.json"
        spk_j = d / "transcript_spk.json"
        src = spk_j if spk_j.exists() else tj
        segs = []
        if src.exists():
            try:
                segs = json.loads(src.read_text(encoding="utf-8")).get("segments") or []
            except Exception:
                segs = []
        elif not (d / "summary.md").exists():
            pass  # 还没转写的视频也入库：目录完整，字幕条数为 0，前端显示「待补」
        summary = ""
        sm = d / "summary.md"
        if with_summary and sm.exists():
            summary = sm.read_text(encoding="utf-8")
        m = ID_RE.match(vid)
        bundle["videos"].append({
            "id": vid,
            "av": m.group(1) if m else None,
            "bvid": v.get("bvid") or "",
            "page": v.get("page") or 1,
            "title": v.get("title", ""),
            "date": v.get("date", ""),
            "duration_sec": (v.get("duration_min") or 0) * 60 or None,
            "chars": v.get("chars") or 0,
            "status": v.get("status"),
            "summary": summary,
            "bili_embed": v.get("bili_embed") or "",
            "bili_page_url": v.get("bili_page_url") or "",
            "src_mtime": _mtime(src),
        })
        bundle["segments"].extend({
            "video_id": vid,
            "seq": i,
            "start_sec": float(s.get("start") or 0),
            "end_sec": float(s.get("end") or 0),
            "text": s.get("text") or "",
            "raw": s.get("raw"),
            "spk": str(s.get("spk")) if s.get("spk") is not None else None,
        } for i, s in enumerate(segs))
        has_spk = any(s.get("spk") is not None for s in segs)
        for spk, name in (sp_map.get(vid) or {}).items():
            key = str(spk)
            # "?" 是本地约定：没有分离数据时「整场一个说话人」的默认映射键，
            # 云端这类视频的字幕 spk 是 NULL，对应映射键用空串。
            # 但如果视频本身有分离结果，? 可能是分离器给出的真实标签，保留原样。
            if key in ("?", "", "None") and not has_spk:
                key = ""
            bundle["video_speakers"].append(
                {"video_id": vid, "spk": key, "speaker_name": name})
            speakers.setdefault(name, {"name": name, "seed": name, "avatar": None})

    bundle["speakers"] = list(speakers.values())
    return bundle


def apply_bundle(conn, bundle, protect_edits=True):
    """把同步包写进数据库。protect_edits=True 时，云端用户改过的字幕/映射不会被覆盖。"""
    init_db(conn)
    ts = now_iso()
    stats = {"videos": 0, "segments": 0, "segments_kept": 0,
             "speakers": 0, "video_speakers": 0, "video_speakers_kept": 0}

    for sp in bundle.get("speakers") or []:
        upsert_speaker(conn, sp["name"], sp.get("seed"), sp.get("avatar"))
        stats["speakers"] += 1

    for v in bundle.get("videos") or []:
        conn.execute(
            "INSERT INTO videos(id, av, bvid, page, title, date, duration_sec, chars,"
            " status, summary, bili_embed, bili_page_url, src_mtime, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET av=excluded.av, bvid=excluded.bvid,"
            " page=excluded.page, title=excluded.title, date=excluded.date,"
            " duration_sec=excluded.duration_sec, chars=excluded.chars,"
            " status=excluded.status, summary=excluded.summary,"
            " bili_embed=excluded.bili_embed, bili_page_url=excluded.bili_page_url,"
            " src_mtime=excluded.src_mtime, updated_at=excluded.updated_at",
            (v["id"], v.get("av"), v.get("bvid"), v.get("page") or 1, v.get("title", ""),
             v.get("date"), v.get("duration_sec"), v.get("chars") or 0, v.get("status"),
             v.get("summary") or "", v.get("bili_embed") or "", v.get("bili_page_url") or "",
             v.get("src_mtime"), ts, ts))
        stats["videos"] += 1

    segs = {}
    for s in bundle.get("segments") or []:
        segs.setdefault(s["video_id"], []).append(s)

    for vid, rows in segs.items():
        existing = {}
        for r in conn.execute(
                "SELECT seq, text, edited FROM segments WHERE video_id=?", (vid,)):
            existing[r["seq"]] = r
        for s in rows:
            seq = s["seq"]
            old = existing.get(seq)
            if old and protect_edits and old["edited"]:
                stats["segments_kept"] += 1
                continue
            conn.execute(
                "INSERT INTO segments(video_id, seq, start_sec, end_sec, text, raw, spk,"
                " edited, updated_at) VALUES(?,?,?,?,?,?,?,0,?)"
                " ON CONFLICT(video_id, seq) DO UPDATE SET start_sec=excluded.start_sec,"
                " end_sec=excluded.end_sec, text=excluded.text, raw=excluded.raw,"
                " spk=excluded.spk, updated_at=excluded.updated_at",
                (vid, seq, s["start_sec"], s["end_sec"], s["text"], s.get("raw"),
                 s.get("spk"), ts))
            stats["segments"] += 1

    for m in bundle.get("video_speakers") or []:
        sid = upsert_speaker(conn, m["speaker_name"])
        if not sid:
            continue
        row = conn.execute(
            "SELECT edited FROM video_speakers WHERE video_id=? AND spk=?",
            (m["video_id"], m["spk"])).fetchone()
        if row and protect_edits and row["edited"]:
            stats["video_speakers_kept"] += 1
            continue
        conn.execute(
            "INSERT INTO video_speakers(video_id, spk, speaker_id, edited, updated_at)"
            " VALUES(?,?,?,0,?) ON CONFLICT(video_id, spk) DO UPDATE SET"
            " speaker_id=excluded.speaker_id, updated_at=excluded.updated_at",
            (m["video_id"], m["spk"], sid, ts))
        stats["video_speakers"] += 1

    # 清掉本地已删除的映射（例如把「整场都标成弥希Miki」改成「只标主导者」后，
    # 其余标签不再出现在同步包里）。只删自动生成的行，云上人工改过的保留。
    keep = {}
    for m in bundle.get("video_speakers") or []:
        keep.setdefault(m["video_id"], set()).add(m["spk"])
    for vid, keys in keep.items():
        q = ("DELETE FROM video_speakers WHERE video_id=? AND edited=0"
             " AND spk NOT IN (%s)" % ",".join("?" * len(keys)))
        cur = conn.execute(q, (vid, *sorted(keys)))
        stats["video_speakers_deleted"] = stats.get("video_speakers_deleted", 0) + cur.rowcount

    conn.commit()
    return stats