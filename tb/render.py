"""Final renders for a queued post: full take for YouTube, 9:16 clip for Reels/Shorts/TikTok."""
import os
import re
import shutil

from . import db, media


def slugify(s):
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:50] or "take"


def render_post(post_id, cfg, progress=lambda m: None):
    post = db.row("SELECT * FROM posts WHERE id=?", post_id)
    take = db.row("SELECT * FROM takes WHERE id=?", post["take_id"])
    audio = db.row("SELECT * FROM audios WHERE id=?", take["audio_id"])
    videos = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", take["audio_id"]), take)
    if not videos:
        raise RuntimeError("this take has no camera footage")
    W, H = videos[0]["width"], videos[0]["height"]
    fps = videos[0]["fps"]
    if media.fps_float(fps) > 60:
        fps = "30"
    v, a = cfg["video"], cfg["audio"]
    outdir = cfg.out / f"{post_id:04d}-{slugify(post['title'])}"
    outdir.mkdir(parents=True, exist_ok=True)
    slug = slugify(post["title"])
    base = take["a_start"]

    # --- full take, 16:9
    yt = outdir / f"{slug}_youtube.mp4"
    a0, a1 = base + post["full_in"], base + post["full_out"]
    progress("Rendering full version: levelling audio")
    wav = media.temp_wav()
    try:
        media.loudnorm_audio(audio["path"], audio["channel"], a0, a1, wav, a["lufs"], a["true_peak"],
                             a.get("filters", ""))
        yh = int(v["youtube_height"])
        yw = yh * 16 // 9
        vf = (f"scale={yw}:{yh}:force_original_aspect_ratio=decrease,"
              f"pad={yw}:{yh}:(ow-iw)/2:(oh-ih)/2,setsar=1")
        progress("Rendering full version: video")
        media.render(videos, audio, a0, a1, str(yt), canvas=(W, H), fps=fps, vf_after=vf,
                     fade_in=v["full_fade_in"], fade_out=v["full_fade_out"],
                     crf=v["crf"], preset=v["preset"], audio_wav=wav)
    finally:
        os.unlink(wav)

    # --- vertical clip, 9:16
    vert = outdir / f"{slug}_vertical.mp4"
    a0, a1 = base + post["clip_in"], base + post["clip_out"]
    progress("Rendering vertical clip: levelling audio")
    wav = media.temp_wav()
    try:
        media.loudnorm_audio(audio["path"], audio["channel"], a0, a1, wav, a["lufs"], a["true_peak"],
                             a.get("filters", ""))
        if W * 16 > H * 9:
            cw = int(H * 9 / 16) // 2 * 2
            cx = int((W - cw) * min(max(post["crop_x"], 0.0), 1.0)) // 2 * 2
            vf = f"crop={cw}:{H}:{cx}:0,scale=1080:1920,setsar=1"
        else:
            vf = ("scale=1080:1920:force_original_aspect_ratio=decrease,"
                  "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1")
        progress("Rendering vertical clip: video")
        media.render(videos, audio, a0, a1, str(vert), canvas=(W, H), fps=fps, vf_after=vf,
                     fade_in=v["clip_fade"], fade_out=v["clip_fade"],
                     crf=v["crf"] + 2, preset=v["preset"], audio_wav=wav)
    finally:
        os.unlink(wav)

    (outdir / "caption.txt").write_text(post["caption"] or "")
    db.update("posts", post_id, youtube_file=str(yt), vertical_file=str(vert),
              status="ready", error="")


def delete_files(post):
    for k in ("youtube_file", "vertical_file"):
        if post.get(k) and os.path.exists(post[k]):
            d = os.path.dirname(post[k])
            shutil.rmtree(d, ignore_errors=True)
            return
