"""SQLite state shared by the web server, worker and publisher."""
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
  caption TEXT, status TEXT DEFAULT 'new', proxy TEXT, coverage REAL);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY, take_id INTEGER, title TEXT, caption TEXT,
  full_in REAL, full_out REAL, clip_in REAL, clip_out REAL, crop_x REAL,
  slot TEXT, status TEXT DEFAULT 'rendering', error TEXT DEFAULT '',
  youtube_file TEXT, vertical_file TEXT, ig_media_id TEXT, fb_video_id TEXT,
  youtube_done INTEGER DEFAULT 0, tiktok_done INTEGER DEFAULT 0,
  created TEXT, published_at TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT, ref INTEGER, status TEXT DEFAULT 'queued',
  message TEXT DEFAULT '', created TEXT, updated TEXT);
"""

_path = None


def init(path):
    global _path
    _path = str(path)
    with conn() as c:
        c.executescript(SCHEMA)
        c.execute("PRAGMA journal_mode=WAL")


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
