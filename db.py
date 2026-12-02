# -*- coding: utf-8 -*-
"""云版数据库的公共工具（SQLite，标准库，无第三方依赖）。"""
import sqlite3
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA = HERE / "schema.sql"
DEFAULT_DB = HERE / "data" / "kb.sqlite3"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(db_path=None):
    path = Path(db_path or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    conn.commit()


def upsert_speaker(conn, name, seed=None, avatar=None):
    """按名字取/建说话人，返回 id。"""
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute("SELECT id FROM speakers WHERE name = ?", (name,)).fetchone()
    ts = now_iso()
    if row:
        if seed or avatar:
            conn.execute(
                "UPDATE speakers SET seed=COALESCE(?, seed), avatar=COALESCE(?, avatar),"
                " updated_at=? WHERE id=?",
                (seed, avatar, ts, row["id"]))
        return row["id"]
    cur = conn.execute(
        "INSERT INTO speakers(name, seed, avatar, created_at, updated_at)"
        " VALUES(?,?,?,?,?)",
        (name, seed or name, avatar, ts, ts))
    return cur.lastrowid


def log_edit(conn, video_id, seq, field, old, new, client=None):
    conn.execute(
        "INSERT INTO edits(at, video_id, seq, field, old_value, new_value, client)"
        " VALUES(?,?,?,?,?,?,?)",
        (now_iso(), video_id, seq, field, old, new, client))


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))