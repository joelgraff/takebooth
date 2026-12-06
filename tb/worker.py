"""Background work: ingest sessions, render posts, publish on schedule."""
import shutil
import threading
import time
import traceback
from pathlib import Path

from . import analyze, db, media, meta, render

_wake = threading.Event()


def scan_inbox(cfg):
    """Register new session folders in the inbox. Loose files get their own dated folder."""
    inbox = cfg.inbox
    loose = [p for p in inbox.iterdir() if p.is_file() and not p.name.startswith(".")
             and p.suffix.lower() in media.VIDEO_EXT | media.AUDIO_EXT]
    if loose:
        d = inbox / time.strftime("%Y-%m-%d %H%M")
        d.mkdir(exist_ok=True)
        for p in loose:
            shutil.move(str(p), d / p.name)
    known = {r["folder"] for r in db.rows("SELECT folder FROM sessions")}
    added = 0
    for d in sorted(p for p in inbox.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if str(d) in known:
            continue
        sid = db.insert("sessions", name=d.name, folder=str(d), status="queued", created=db.now())
        db.add_job("ingest", sid)
        added += 1
    if added:
        _wake.set()
    return added


def add(kind, ref):
    jid = db.add_job(kind, ref)
    _wake.set()
    return jid


def _run_job(job, cfg):
    jid = job["id"]

    def progress(msg):
        db.job_msg(jid, msg)
        if job["kind"] == "ingest":
            db.update("sessions", job["ref"], message=msg)

    if job["kind"] == "ingest":
        db.update("sessions", job["ref"], status="analyzing")
        try:
            n = analyze.ingest(job["ref"], cfg, progress)
            db.update("sessions", job["ref"], status="ready", message=f"{n} takes")
        except Exception as e:
            db.update("sessions", job["ref"], status="failed", message=str(e)[:300])
            raise
    elif job["kind"] == "render":
        db.update("posts", job["ref"], status="rendering", error="")
        try:
            render.render_post(job["ref"], cfg, progress)
        except Exception as e:
            db.update("posts", job["ref"], status="render_failed", error=str(e)[-500:])
            raise
    elif job["kind"] == "publish":
        _, changed = db.execute(
            "UPDATE posts SET status='publishing' WHERE id=? AND status IN ('ready','failed')",
            job["ref"])
        if changed:
            try:
                meta.publish_post(job["ref"], cfg, progress)
            except Exception as e:
                db.update("posts", job["ref"], status="failed", error=str(e)[:500])
                raise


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


def schedule_loop(cfg):
    while True:
        try:
            scan_inbox(cfg)
            meta.publish_due(cfg)
        except Exception:
            traceback.print_exc()
        time.sleep(60)


def recover():
    """After a restart: requeue interrupted jobs; flag interrupted publishes for a manual look."""
    db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
    db.execute("UPDATE posts SET status='failed', error='Interrupted while publishing - check "
               "Instagram/Facebook before retrying' WHERE status='publishing'")


def start(cfg):
    recover()
    threading.Thread(target=job_loop, args=(cfg,), daemon=True).start()
    threading.Thread(target=schedule_loop, args=(cfg,), daemon=True).start()
