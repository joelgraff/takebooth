"""Review page and JSON API."""
import math
import os
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file

import json

from . import captions, db, recording, render, schedule, videos, worker
from . import takes as take_ops

STATIC = Path(__file__).parent / "static"

TAKE_FIELDS = {"song", "caption", "status"}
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
                       inbox=str(cfg.inbox), waiting=worker.pending_inbox(cfg),
                       recording=recording.state(),
                       clip_seconds=cfg["video"]["default_clip_seconds"],
                       youtube_height=cfg["video"]["youtube_height"])

    @app.get("/api/recording")
    def recording_status():
        return jsonify(recording.state())

    @app.post("/api/recording/start")
    def recording_start():
        try:
            body = request.json or {}
            into = None
            if body.get("session") is not None:
                into = db.row("SELECT * FROM sessions WHERE id=? AND status!='hidden'",
                              body["session"])
                if not into:
                    abort(404, "That session is gone.")
            return jsonify(recording.start(cfg, body.get("name"), body.get("song"), into))
        except (OSError, RuntimeError, ValueError) as e:
            abort(400, str(e))

    @app.post("/api/recording/upload")
    def recording_upload():
        try:
            return jsonify(recording.upload_camera(request.files.getlist("camera")))
        except (OSError, RuntimeError, ValueError) as e:
            abort(400, str(e))

    @app.post("/api/recording/discard")
    def recording_discard():
        try:
            return jsonify(recording.discard())
        except (OSError, RuntimeError) as e:
            abort(400, str(e))

    @app.post("/api/recording/mark")
    def recording_mark():
        try:
            body = request.json or {}
            return jsonify(recording.mark(body.get("song"), body.get("kind", "take")))
        except (RuntimeError, ValueError) as e:
            abort(400, str(e))

    @app.post("/api/recording/stop")
    def recording_stop():
        try:
            return jsonify(recording.stop())
        except (RuntimeError, OSError) as e:
            abort(400, str(e))

    @app.post("/api/recording/import")
    def recording_import():
        try:
            result = recording.import_session(cfg)
        except (RuntimeError, OSError) as e:
            abort(400, str(e))
        if result["session"]:
            db.update("sessions", result["session"], message="Adding a recording")
            worker.add("append", result["session"])
        return jsonify(result)

    @app.post("/api/scan")
    def scan():
        return jsonify(added=worker.scan_inbox(cfg))

    @app.get("/api/sessions")
    def sessions():
        return jsonify(db.rows("""SELECT s.*, (SELECT COUNT(*) FROM takes t WHERE t.session_id=s.id) AS takes,
            (SELECT COUNT(*) FROM takes t WHERE t.session_id=s.id AND t.status='keeper') AS keepers
            FROM sessions s WHERE s.status!='hidden' ORDER BY s.id DESC"""))

    @app.post("/api/sessions/<int:sid>/sync")
    def adjust_sync(sid):
        delta = (request.json or {}).get("delta")
        if not isinstance(delta, (int, float)) or not math.isfinite(delta) or not -5 <= delta <= 5:
            abort(400, "Sync adjustment must be between -5 and 5 seconds.")
        if not db.row("SELECT 1 FROM sessions WHERE id=?", sid):
            abort(404)
        if db.row("SELECT 1 FROM jobs WHERE kind='sync' AND ref=? "
                  "AND status IN ('queued','running')", sid):
            abort(409, "A sync adjustment is already in progress.")
        db.execute("UPDATE videos SET offset=offset+? WHERE session_id=?", delta, sid)
        worker.add("sync", sid)
        return jsonify(ok=True)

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
        # the camera's own frame size, so the page can tell how much a crop gets enlarged
        frames = {v["audio_id"]: (v["width"], v["height"]) for v in db.rows(
            "SELECT audio_id, width, height FROM videos WHERE session_id=? ORDER BY id DESC", sid)}
        return jsonify([videos.public(t) | dict(zip(("src_w", "src_h"),
                                                    frames.get(t["audio_id"], (None, None))))
                        for t in db.rows("SELECT * FROM takes WHERE session_id=? ORDER BY idx", sid)])

    @app.get("/api/sessions/<int:sid>/gaps")
    def gaps(sid):
        return jsonify(take_ops.gaps(sid))

    @app.post("/api/sessions/<int:sid>/takes")
    def add_take(sid):
        body = request.json or {}
        try:
            tid = take_ops.add(sid, body.get("audio_id"), body.get("start"), body.get("end"), cfg,
                               body.get("song"))
        except LookupError as e:
            abort(404, str(e))
        except ValueError as e:
            abort(400, str(e))
        worker.add("proxy", tid)
        return jsonify(id=tid)

    @app.post("/api/takes/<int:tid>/split")
    def split_take(tid):
        try:
            new = take_ops.split(tid, (request.json or {}).get("at"))
        except LookupError as e:
            abort(404, str(e))
        except ValueError as e:
            abort(409 if "queue" in str(e) else 400, str(e))
        worker.add("proxy", tid)
        worker.add("proxy", new)
        return jsonify(id=new)

    @app.delete("/api/takes/<int:tid>")
    def delete_take(tid):
        try:
            take_ops.remove(tid)
        except LookupError as e:
            abort(404, str(e))
        except ValueError as e:
            abort(409, str(e))
        return jsonify(ok=True)

    @app.patch("/api/takes/<int:tid>")
    def edit_take(tid):
        t = db.row("SELECT * FROM takes WHERE id=?", tid)
        if not t:
            abort(404)
        body = request.json or {}
        vals = {k: v for k, v in body.items() if k in TAKE_FIELDS}
        if "videos" in body:
            try:
                cut = videos.clean(body["videos"], t["a_end"] - t["a_start"])
            except ValueError as e:
                abort(400, str(e))
            vals["videos"] = json.dumps(cut)
            if cut:   # the span of all videos, used for the Kdenlive project
                vals["full_in"], vals["full_out"] = videos.span(cut)
        db.update("takes", tid, **vals)
        return jsonify(videos.public(db.row("SELECT * FROM takes WHERE id=?", tid)))

    @app.post("/api/takes/<int:tid>/queue")
    def queue(tid):
        t = db.row("SELECT * FROM takes WHERE id=?", tid)
        if not t:
            abort(404)
        if (t["coverage"] or 0) < 0.01:
            abort(400, "No camera footage for this take.")
        cut = videos.of(t)
        if not cut:
            abort(400, "Add a video to this take first.")
        slot = schedule.next_free_slot(cfg)
        start, end = videos.span(cut)
        pid = db.insert("posts", take_id=tid, title=t["song"], caption=t["caption"],
                        full_in=start, full_out=end, videos=json.dumps(cut),
                        slot=slot, status="rendering", created=db.now())
        db.update("takes", tid, status="keeper")
        worker.add("render", pid)
        return jsonify(videos.public(db.row("SELECT * FROM posts WHERE id=?", pid)))

    @app.get("/api/posts")
    def posts():
        lines = captions.tags(cfg)
        return jsonify([videos.public(p) | {"captions": captions.for_post(p["caption"], lines)}
                        for p in db.rows("""SELECT p.*, t.song, t.take_no, t.session_id FROM posts p
                                            LEFT JOIN takes t ON t.id=p.take_id ORDER BY p.slot""")])

    @app.get("/api/settings/tags")
    def get_tags():
        return jsonify(tags=captions.tags(cfg), platforms=captions.PLATFORMS, limits=captions.LIMITS)

    @app.patch("/api/settings/tags")
    def set_tags():
        try:
            lines = captions.save_tags(cfg, (request.json or {}).get("tags"))
        except ValueError as e:
            abort(400, str(e))
        return jsonify(tags=lines, platforms=captions.PLATFORMS, limits=captions.LIMITS)

    @app.patch("/api/posts/<int:pid>")
    def edit_post(pid):
        vals = {k: v for k, v in (request.json or {}).items() if k in POST_FIELDS}
        if "slot" in vals:
            vals["slot"] = vals["slot"][:16]
        db.update("posts", pid, **vals)
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        folder = render.out_dir(p)
        if "caption" in vals and folder:
            (folder / "caption.txt").write_text(p["caption"] or "")
        return jsonify(videos.public(p))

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

    @app.get("/media/post/<int:pid>/<int:n>")
    def post_file(pid, n):
        p = db.row("SELECT * FROM posts WHERE id=?", pid)
        if not p:
            abort(404)
        cut = videos.of(p)
        f = cut[n - 1].get("file") if 1 <= n <= len(cut) else None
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
