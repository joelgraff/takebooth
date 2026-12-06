"""Review page and JSON API."""
import os
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file

from . import db, render, schedule, worker

STATIC = Path(__file__).parent / "static"

TAKE_FIELDS = {"song", "caption", "full_in", "full_out", "clip_in", "clip_out", "crop_x", "status"}
POST_FIELDS = {"slot", "caption", "title", "youtube_done", "ig_done", "fb_done", "tiktok_done"}


def create_app(cfg):
    app = Flask(__name__, static_folder=None)

    @app.get("/")
    def index():
        return send_file(STATIC / "index.html")

    @app.get("/api/status")
    def status():
        jobs = db.rows("SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY id")
        failed = db.rows("SELECT * FROM jobs WHERE status='failed' ORDER BY id DESC LIMIT 1")
        return jsonify(jobs=jobs, last_failed=failed[0] if failed else None,
                       schedule=f"{cfg['schedule']['weekday']} {cfg['schedule']['time']}",
                       inbox=str(cfg.inbox), waiting=worker.pending_inbox(cfg))

    @app.post("/api/scan")
    def scan():
        return jsonify(added=worker.scan_inbox(cfg))

    @app.get("/api/sessions")
    def sessions():
        return jsonify(db.rows("""SELECT s.*, (SELECT COUNT(*) FROM takes t WHERE t.session_id=s.id) AS takes,
            (SELECT COUNT(*) FROM takes t WHERE t.session_id=s.id AND t.status='keeper') AS keepers
            FROM sessions s WHERE s.status!='hidden' ORDER BY s.id DESC"""))

    @app.post("/api/sessions/<int:sid>/reanalyze")
    def reanalyze(sid):
        if db.row("SELECT 1 FROM posts p JOIN takes t ON p.take_id=t.id WHERE t.session_id=? "
                  "AND p.status NOT IN ('published')", sid):
            abort(409, "Takes from this session are in the release queue. Remove them first.")
        db.update("sessions", sid, status="queued", message="")
        worker.add("ingest", sid)
        return jsonify(ok=True)

    @app.delete("/api/sessions/<int:sid>")
    def forget_session(sid):
        """Forget a session (files in the inbox are left alone)."""
        if db.row("SELECT 1 FROM posts p JOIN takes t ON p.take_id=t.id WHERE t.session_id=? "
                  "AND p.status!='published'", sid):
            abort(409, "This session has queued posts. Remove them first.")
        for t in db.rows("SELECT proxy FROM takes WHERE session_id=?", sid):
            if t["proxy"] and os.path.exists(t["proxy"]):
                os.unlink(t["proxy"])
        for tbl in ("takes", "videos", "audios"):
            db.execute(f"DELETE FROM {tbl} WHERE session_id=?", sid)
        # keep the row (hidden) so the inbox scan doesn't pick the folder up again
        db.update("sessions", sid, status="hidden", message="")
        return jsonify(ok=True)

    @app.get("/api/sessions/<int:sid>/takes")
    def takes(sid):
        return jsonify(db.rows("SELECT * FROM takes WHERE session_id=? ORDER BY idx", sid))

    @app.patch("/api/takes/<int:tid>")
    def edit_take(tid):
        vals = {k: v for k, v in (request.json or {}).items() if k in TAKE_FIELDS}
        db.update("takes", tid, **vals)
        return jsonify(db.row("SELECT * FROM takes WHERE id=?", tid))

    @app.post("/api/takes/<int:tid>/queue")
    def queue(tid):
        t = db.row("SELECT * FROM takes WHERE id=?", tid)
        if not t:
            abort(404)
        if (t["coverage"] or 0) < 0.01:
            abort(400, "No camera footage for this take.")
        slot = schedule.next_free_slot(cfg)
        pid = db.insert("posts", take_id=tid, title=t["song"], caption=t["caption"],
                        full_in=t["full_in"], full_out=t["full_out"], clip_in=t["clip_in"],
                        clip_out=t["clip_out"], crop_x=t["crop_x"], slot=slot,
                        status="rendering", created=db.now())
        db.update("takes", tid, status="keeper")
        worker.add("render", pid)
        return jsonify(db.row("SELECT * FROM posts WHERE id=?", pid))

    @app.get("/api/posts")
    def posts():
        return jsonify(db.rows("""SELECT p.*, t.song, t.take_no, t.session_id FROM posts p
            LEFT JOIN takes t ON t.id=p.take_id ORDER BY p.slot"""))

    @app.patch("/api/posts/<int:pid>")
    def edit_post(pid):
        vals = {k: v for k, v in (request.json or {}).items() if k in POST_FIELDS}
        if "slot" in vals:
            vals["slot"] = vals["slot"][:16]
        db.update("posts", pid, **vals)
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        if "caption" in vals and p["youtube_file"]:
            Path(p["youtube_file"]).with_name("caption.txt").write_text(p["caption"] or "")
        return jsonify(p)

    @app.post("/api/posts/<int:pid>/swap/<int:other>")
    def swap(pid, other):
        a = db.row("SELECT * FROM posts WHERE id=?", pid)
        b = db.row("SELECT * FROM posts WHERE id=?", other)
        if not a or not b or "published" in (a["status"], b["status"]):
            abort(400, "Can't move a published post.")
        db.update("posts", pid, slot=b["slot"])
        db.update("posts", other, slot=a["slot"])
        return jsonify(ok=True)

    @app.post("/api/posts/<int:pid>/posted")
    def mark_posted(pid):
        posted = bool((request.json or {}).get("posted", True))
        if posted:
            db.update("posts", pid, status="published", published_at=db.now())
        else:
            db.update("posts", pid, status="ready", published_at=None)
        return jsonify(ok=True)

    @app.post("/api/takes/<int:tid>/kdenlive")
    def make_kdenlive(tid):
        t = db.row("SELECT * FROM takes WHERE id=?", tid)
        if not t:
            abort(404)
        if (t["coverage"] or 0) < 0.01:
            abort(400, "No camera footage for this take.")
        worker.add("kdenlive", tid)
        return jsonify(ok=True)

    @app.post("/api/posts/<int:pid>/retry")
    def retry(pid):
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        if p["status"] == "render_failed":
            worker.add("render", pid)
        return jsonify(ok=True)

    @app.delete("/api/posts/<int:pid>")
    def remove_post(pid):
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        if not p:
            abort(404)
        if p["status"] == "published":
            abort(400, "Already posted.")
        render.delete_files(p)
        db.execute("DELETE FROM posts WHERE id=?", pid)
        return jsonify(ok=True)

    @app.get("/media/proxy/<int:tid>")
    def proxy(tid):
        t = db.row("SELECT proxy FROM takes WHERE id=?", tid)
        if not t or not t["proxy"] or not os.path.exists(t["proxy"]):
            abort(404)
        return send_file(t["proxy"], mimetype="video/mp4", conditional=True)

    @app.get("/media/post/<int:pid>/<kind>")
    def post_file(pid, kind):
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        f = p and p.get({"youtube": "youtube_file", "vertical": "vertical_file"}.get(kind, ""))
        if not f or not os.path.exists(f):
            abort(404)
        return send_file(f, mimetype="video/mp4", conditional=True,
                         as_attachment=bool(request.args.get("dl")))

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(409)
    def err(e):
        return jsonify(error=e.description), e.code

    return app
