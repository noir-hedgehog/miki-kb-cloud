-- 弥希Miki 云版知识库 · SQLite 结构
-- 只存云端需要的东西：B站链接 / 字幕（含说话人）/ 说话人 / 总结 / 编辑审计
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS speakers (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL UNIQUE,
  seed        TEXT,
  avatar      TEXT,                 -- data URL（自定义头像），空则前端用像素头像
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
  id            TEXT PRIMARY KEY,   -- 如 av587166440_p7
  av            TEXT,               -- 数字 av 号
  bvid          TEXT,               -- BV 号
  page          INTEGER DEFAULT 1,
  title         TEXT NOT NULL,
  date          TEXT,               -- YYYY-MM
  duration_sec  REAL,
  chars         INTEGER DEFAULT 0,
  status        TEXT,
  summary       TEXT,
  bili_embed    TEXT,               -- player.bilibili.com/player.html?bvid=...&page=...
  bili_page_url TEXT,               -- https://www.bilibili.com/video/BV.../?p=n
  src_mtime     TEXT,               -- 源 transcript.json 的修改时间，增量同步用
  created_at    TEXT,
  updated_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_date ON videos(date);
CREATE INDEX IF NOT EXISTS idx_videos_bvid ON videos(bvid);

CREATE TABLE IF NOT EXISTS segments (
  video_id    TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  seq         INTEGER NOT NULL,
  start_sec   REAL NOT NULL,
  end_sec     REAL NOT NULL,
  text        TEXT NOT NULL,
  raw         TEXT,
  spk         TEXT,                 -- 分离模型给的说话人标签（0/1/?…），可为空
  edited      INTEGER NOT NULL DEFAULT 0,   -- 云端用户改过就置 1，同步时不再覆盖
  updated_at  TEXT,
  PRIMARY KEY (video_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_segments_video ON segments(video_id, start_sec);

CREATE TABLE IF NOT EXISTS video_speakers (
  video_id    TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  spk         TEXT NOT NULL,        -- 视频内的说话人标签
  speaker_id  INTEGER NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
  edited      INTEGER NOT NULL DEFAULT 0,
  updated_at  TEXT,
  PRIMARY KEY (video_id, spk)
);

CREATE TABLE IF NOT EXISTS edits (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          TEXT NOT NULL,
  video_id    TEXT,
  seq         INTEGER,
  field       TEXT,
  old_value   TEXT,
  new_value   TEXT,
  client      TEXT
);

CREATE INDEX IF NOT EXISTS idx_edits_at ON edits(at);

CREATE TABLE IF NOT EXISTS meta (
  key    TEXT PRIMARY KEY,
  value  TEXT
);