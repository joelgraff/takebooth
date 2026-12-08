"""Final renders for a queued post: every video of the take, in its own format and crop."""
import json
import os
import re
import shutil
from pathlib import Path

from . import db, media, videos


def slugify(s):
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:50] or "take"


def render_post(post_id, cfg, progress=lambda m: None):
    post = db.row("SELECT * FROM posts WHERE id=?", post_id)
    take = db.row("SELECT * FROM takes WHERE id=?", post["take_id"])
    audio = db.row("SELECT * FROM audios WHERE id=?", take["audio_id"])
    cams = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", take["audio_id"]), take)
    if not cams:
        raise RuntimeError("this take has no camera footage")
    W, H = cams[0]["width"], cams[0]["height"]
    fps = cams[0]["fps"]
    if media.fps_float(fps) > 60:
        fps = "30"
    v, a = cfg["video"], cfg["audio"]
    outdir = cfg.out / f"{post_id:04d}-{slugify(post['title'])}"
    outdir.mkdir(parents=True, exist_ok=True)
    slug = slugify(post["title"])
    base = take["a_start"]

    cut = [{k: x for k, x in vid.items() if k != "file"} for vid in videos.of(post)]
    if not cut:
        raise RuntimeError("this release has no videos")
    for n, vid in enumerate(cut):
        name = videos.name(cut, n)
        label = f"{name} ({n + 1} of {len(cut)})" if len(cut) > 1 else name
        out = outdir / f"{slug}_{slugify(name)}.mp4"
        a0, a1 = base + vid["start"], base + vid["end"]
        youtube = vid["format"] == "youtube"
        progress(f"Rendering {label}: levelling audio")
        wav = media.temp_wav()
        try:
            media.loudnorm_audio(audio["path"], audio["channel"], a0, a1, wav, a["lufs"],
                                 a["true_peak"], a.get("filters", ""))
            progress(f"Rendering {label}: video")
            media.render(cams, audio, a0, a1, str(out), canvas=(W, H), fps=fps,
                         vf_after=output_filter(W, H, vid, cfg),
                         fade_in=v["full_fade_in"] if youtube else v["clip_fade"],
                         fade_out=v["full_fade_out"] if youtube else v["clip_fade"],
                         crf=v["crf"] if youtube else v["crf"] + 2, preset=v["preset"],
                         audio_wav=wav)
        finally:
            os.unlink(wav)
        vid["file"] = str(out)
        if vid.get("caption") is not None:
            out.with_suffix(".txt").write_text(vid["caption"])

    (outdir / "caption.txt").write_text(post["caption"] or "")
    first = {f: next((x["file"] for x in cut if (x["format"] == "youtube") == (f == "youtube")), None)
             for f in ("youtube", "vertical")}
    db.update("posts", post_id, videos=json.dumps(cut), youtube_file=first["youtube"],
              vertical_file=first["vertical"], status="ready", error="")


def output_size(fmt, cfg):
    if fmt == "youtube":
        h = int(cfg["video"]["youtube_height"])
        return h * 16 // 9, h
    return (1080, 1920) if fmt == "reel" else (1080, 1350)


def output_filter(W, H, vid, cfg):
    """Crop the video's window out of the W x H camera frame and scale it to its format."""
    ow, oh = output_size(vid["format"], cfg)
    cw, ch, cx, cy = videos.crop_box(W, H, ow / oh, vid["crop_x"], vid["crop_y"], vid["zoom"])
    return f"crop={cw}:{ch}:{cx}:{cy},scale={ow}:{oh},setsar=1"


def out_dir(post):
    """The folder holding a post's rendered files, or None before it has rendered."""
    files = [x["file"] for x in videos.of(post) if x.get("file")]
    return Path(files[0]).parent if files else None


def delete_files(post):
    folder = out_dir(post)
    if folder and folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
