"""Background work: pick up new sessions from the inbox, analyze them, render, make
Kdenlive projects."""
import shutil
import threading
import time
import traceback
from pathlib import Path

from . import analyze, db, kdenlive, media, render

_wake = threading.Event()
_seen = {}            # inbox path -> (signature, first time seen with that signature)
SETTLE = 15           # seconds a new folder must sit unchanged before it's picked up


def _signature(p):
    files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
    st = [f.stat() for f in files]
    return (len(st), sum(s.st_size for s in st), max((s.st_mtime for s in st), default=0))


def _settled(p):
    """True once a path has stopped changing (so we never grab a half-copied folder)."""
    sig = _signature(p)
    now = time.time()
    prev = _seen.get(str(p))
    if not prev or prev[0] != sig:
        _seen[str(p)] = (sig, now)
        return False
    return sig[0] > 0 and now - prev[1] >= SETTLE


def _unique(dest):
    if not dest.exists():
        return dest
    n = 2
    while dest.with_name(f"{dest.name}-{n}").exists():
        n += 1
    return dest.with_name(f"{dest.name}-{n}")


def scan_inbox(cfg):
    """Move settled session folders out of the inbox into projects/ and queue them.
    Loose media files dropped straight into the inbox become a dated session folder."""
    inbox = cfg.inbox
    added = 0
    loose = [p for p in inbox.iterdir() if p.is_file() and not p.name.startswith(".")
             and p.suffix.lower() in media.VIDEO_EXT | media.AUDIO_EXT]
    if loose and all([_settled(p) for p in loose]):
        d = _unique(cfg.projects / time.strftime("%Y-%m-%d"))
        d.mkdir(parents=True)
        for p in loose:
            shutil.move(str(p), d / p.name)
            _seen.pop(str(p), None)
        _register(d)
        added += 1
    for d in sorted(p for p in inbox.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if not _settled(d):
            continue
        dest = _unique(cfg.projects / d.name)
        shutil.move(str(d), dest)
        _seen.pop(str(d), None)
        _register(dest)
        added += 1
    return added


def _register(folder):
    sid = db.insert("sessions", name=folder.name, folder=str(folder), status="queued",
                    created=db.now())
    add("ingest", sid)


def pending_inbox(cfg):
    """Names of things in the inbox that are still being copied / waiting to settle."""
    return sorted(p.name for p in cfg.inbox.iterdir() if not p.name.startswith("."))


def add(kind, ref):
    jid = db.add_job(kind, ref)
    _wake.set()
    return jid


def _run_job(job, cfg):
    jid = job["id"]

    def progress(msg):
        db.job_msg(jid, msg)
        if job["kind"] in ("ingest", "append"):
            db.update("sessions", job["ref"], message=msg)

    if job["kind"] == "ingest":
        db.update("sessions", job["ref"], status="analyzing")
        try:
            n = analyze.ingest(job["ref"], cfg, progress)
            db.update("sessions", job["ref"], status="ready", message=f"{n} takes")
        except Exception as e:
            db.update("sessions", job["ref"], status="failed", message=str(e)[:300])
            raise
    elif job["kind"] == "append":
        # a recording added to a session: its takes join the ones already there, which keep
        # their edits; if this fails, those takes are still usable
        db.update("sessions", job["ref"], status="analyzing")
        try:
            n = analyze.ingest(job["ref"], cfg, progress, only_new=True)
            db.update("sessions", job["ref"], status="ready", message=f"{n} takes")
        except Exception as e:
            n = db.row("SELECT COUNT(*) AS n FROM takes WHERE session_id=?", job["ref"])["n"]
            db.update("sessions", job["ref"], status="ready",
                      message=f"{n} takes · adding a recording failed: {str(e)[:200]}")
            raise
    elif job["kind"] == "proxy":
        take = db.row("SELECT * FROM takes WHERE id=?", job["ref"])
        if take:
            progress("Making preview")
            analyze.make_proxy(take, cfg, lambda percent: progress(f"Making preview · {percent}%"))
    elif job["kind"] == "render":
        db.update("posts", job["ref"], status="rendering", error="")
        try:
            render.render_post(job["ref"], cfg, progress)
        except Exception as e:
            db.update("posts", job["ref"], status="render_failed", error=str(e)[-500:])
            raise
    elif job["kind"] == "kdenlive":
        progress("Making Kdenlive project")
        db.update("takes", job["ref"], kdenlive="pending")
        try:
            kdenlive.write_project(job["ref"], cfg)
        except Exception:
            db.update("takes", job["ref"], kdenlive=None)
            raise
    elif job["kind"] == "sync":
        videos = db.rows("SELECT * FROM videos WHERE session_id=?", job["ref"])
        takes = db.rows("SELECT * FROM takes WHERE session_id=? ORDER BY idx", job["ref"])
        for n, take in enumerate(takes, 1):
            prefix = f"Rebuilding preview {n} of {len(takes)}"
            progress(prefix)
            take_videos = media.for_take(
                [v for v in videos if v["audio_id"] == take["audio_id"]], take)
            coverage = media.coverage(take_videos, take["a_start"], take["a_end"])
            db.update("takes", take["id"], coverage=coverage)
            analyze.make_proxy(db.row("SELECT * FROM takes WHERE id=?", take["id"]), cfg,
                               lambda percent: progress(f"{prefix} · {percent}%"))


def job_loop(cfg):
    while True:
        job = db.row("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1")
        if not job:
            _wake.wait(5)
            _wake.clear()
            continue
        _, ok = db.execute("UPDATE jobs SET status='running', updated=? WHERE id=? AND status='queued'",
                           db.now(), job["id"])
        if not ok:
            continue
        try:
            _run_job(job, cfg)
            db.execute("UPDATE jobs SET status='done', updated=? WHERE id=?", db.now(), job["id"])
        except Exception as e:
            traceback.print_exc()
            db.execute("UPDATE jobs SET status='failed', message=?, updated=? WHERE id=?",
                       str(e)[-500:], db.now(), job["id"])


def inbox_loop(cfg):
    while True:
        try:
            scan_inbox(cfg)
        except Exception:
            traceback.print_exc()
        time.sleep(10)


def recover():
    """After a restart, requeue anything that was interrupted."""
    db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
    db.execute("UPDATE takes SET kdenlive=NULL WHERE kdenlive='pending'")


def start(cfg):
    recover()
    threading.Thread(target=job_loop, args=(cfg,), daemon=True).start()
    threading.Thread(target=inbox_loop, args=(cfg,), daemon=True).start()
