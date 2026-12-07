"""SQLite state shared by the web server and worker."""
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY, name TEXT, folder TEXT UNIQUE,
  status TEXT DEFAULT 'queued', message TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS audios (
  id INTEGER PRIMARY KEY, session_id INTEGER, path TEXT, duration REAL,
  channel TEXT DEFAULT 'stereo');
CREATE TABLE IF NOT EXISTS videos (
  id INTEGER PRIMARY KEY, session_id INTEGER, audio_id INTEGER, path TEXT,
  duration REAL, offset REAL, confidence REAL, width INTEGER, height INTEGER, fps TEXT);
CREATE TABLE IF NOT EXISTS takes (
  id INTEGER PRIMARY KEY, session_id INTEGER, audio_id INTEGER, idx INTEGER,
  song TEXT, take_no INTEGER, slate TEXT, a_start REAL, a_end REAL,
  full_in REAL, full_out REAL, clip_in REAL, clip_out REAL, crop_x REAL,
  caption TEXT, status TEXT DEFAULT 'new', proxy TEXT, coverage REAL, kdenlive TEXT);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY, take_id INTEGER, title TEXT, caption TEXT,
  full_in REAL, full_out REAL, clip_in REAL, clip_out REAL, crop_x REAL,
  slot TEXT, status TEXT DEFAULT 'rendering', error TEXT DEFAULT '',
  youtube_file TEXT, vertical_file TEXT,
  youtube_done INTEGER DEFAULT 0, ig_done INTEGER DEFAULT 0, fb_done INTEGER DEFAULT 0,
  tiktok_done INTEGER DEFAULT 0, created TEXT, published_at TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT, ref INTEGER, status TEXT DEFAULT 'queued',
  message TEXT DEFAULT '', created TEXT, updated TEXT);
"""

# columns added after the first release: (table, column, type)
MIGRATIONS = [("takes", "kdenlive", "TEXT"),
              ("takes", "sync_offset", "REAL"),      # legacy, replaced by the two below
              ("posts", "ig_done", "INTEGER DEFAULT 0"),
              ("posts", "fb_done", "INTEGER DEFAULT 0"),
              ("takes", "sync_video_id", "INTEGER"),
              ("takes", "sync_delta", "REAL"),
              ("takes", "clips", "TEXT"),            # legacy, read by tb/videos.py
              ("posts", "clips", "TEXT"),
              ("takes", "videos", "TEXT"),           # JSON list; see tb/videos.py
              ("posts", "videos", "TEXT")]

# takes.sync_offset was an absolute offset applied to every camera file. Convert it to a
# correction of the first camera file (the one it was measured in), so the take renders
# exactly as before but follows later session sync adjustments.
CONVERT_SYNC_OFFSET = """
UPDATE takes SET
  sync_video_id = (SELECT MIN(v.id) FROM videos v WHERE v.audio_id = takes.audio_id),
  sync_delta = sync_offset - (SELECT v.offset FROM videos v WHERE v.audio_id = takes.audio_id
                              ORDER BY v.id LIMIT 1)
WHERE sync_offset IS NOT NULL AND sync_video_id IS NULL"""

_path = None


def init(path):
    global _path
    _path = str(path)
    with conn() as c:
        c.executescript(SCHEMA)
        c.execute("PRAGMA journal_mode=WAL")
        for table, col, typ in MIGRATIONS:
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        c.execute(CONVERT_SYNC_OFFSET)


def conn():
    c = sqlite3.connect(_path, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def rows(sql, *args):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def row(sql, *args):
    r = rows(sql, *args)
    return r[0] if r else None


def execute(sql, *args):
    with conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid, cur.rowcount


def insert(table, **vals):
    keys = ",".join(vals)
    qs = ",".join("?" * len(vals))
    return execute(f"INSERT INTO {table} ({keys}) VALUES ({qs})", *vals.values())[0]


def update(table, id_, **vals):
    if not vals:
        return
    sets = ",".join(f"{k}=?" for k in vals)
    execute(f"UPDATE {table} SET {sets} WHERE id=?", *vals.values(), id_)


def add_job(kind, ref):
    return insert("jobs", kind=kind, ref=ref, created=now(), updated=now())


def job_msg(job_id, message):
    execute("UPDATE jobs SET message=?, updated=? WHERE id=?", message, now(), job_id)
