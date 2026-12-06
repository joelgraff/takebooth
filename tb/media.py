"""ffmpeg/ffprobe helpers: probing, decoding, and rendering ranges of a session."""
import json
import os
import re
import subprocess
import tempfile
from fractions import Fraction

import numpy as np

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
AUDIO_EXT = {".wav", ".flac", ".aif", ".aiff", ".mp3", ".m4a", ".ogg"}


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed:\n{r.stderr[-2000:]}")
    return r


def probe(path):
    r = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path])
    info = json.loads(r.stdout)
    out = {"duration": float(info["format"].get("duration", 0) or 0),
           "has_video": False, "has_audio": False, "channels": 0}
    for s in info["streams"]:
        if s["codec_type"] == "video" and not out["has_video"] and \
                s.get("disposition", {}).get("attached_pic", 0) == 0:
            w, h = s["width"], s["height"]
            rot = 0
            for sd in s.get("side_data_list", []) or []:
                if "rotation" in sd:
                    rot = int(sd["rotation"])
            rot = rot or int(s.get("tags", {}).get("rotate", 0) or 0)
            if abs(rot) % 180 == 90:
                w, h = h, w
            fps = s.get("avg_frame_rate") or s.get("r_frame_rate") or "30/1"
            if fps in ("0/0", ""):
                fps = s.get("r_frame_rate", "30/1")
            out.update(has_video=True, width=w, height=h, fps=fps)
        elif s["codec_type"] == "audio" and not out["has_audio"]:
            out.update(has_audio=True, channels=int(s.get("channels", 1)))
    return out


def fps_float(fps):
    try:
        return float(Fraction(fps))
    except (ValueError, ZeroDivisionError):
        return 30.0


def decode(path, rate, start=0.0, dur=None, channel=None):
    """Mono float32 samples. channel: None (mix), 'left' or 'right'."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start > 0:
        cmd += ["-ss", f"{start:.4f}"]
    cmd += ["-i", path]
    if dur is not None:
        cmd += ["-t", f"{dur:.4f}"]
    cmd += ["-vn"]
    if channel in ("left", "right"):
        cmd += ["-af", f"pan=mono|c0=c{0 if channel == 'left' else 1}"]
    cmd += ["-ac", "1", "-ar", str(rate), "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode(errors="replace")[-1500:])
    return np.frombuffer(r.stdout, dtype=np.float32)


def stream_decode(path, rate, block_seconds=60):
    """Yield mono float32 blocks so hour-long recordings don't sit in memory."""
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
                          "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    nbytes = rate * block_seconds * 4
    try:
        while True:
            buf = p.stdout.read(nbytes)
            if not buf:
                break
            yield np.frombuffer(buf[: len(buf) // 4 * 4], dtype=np.float32)
    finally:
        p.stdout.close()
        p.wait()


def channel_mode(path, duration):
    """Detect a stereo file with the mic on only one side (common with 2-input interfaces)."""
    info = probe(path)
    if info["channels"] < 2:
        return "stereo"
    start = max(0.0, duration / 2 - 60)
    left = decode(path, 8000, start, 120, "left")
    right = decode(path, 8000, start, 120, "right")
    l = 20 * np.log10(np.sqrt(np.mean(left ** 2)) + 1e-9)
    r = 20 * np.log10(np.sqrt(np.mean(right ** 2)) + 1e-9)
    if l - r > 20:
        return "left"
    if r - l > 20:
        return "right"
    return "stereo"


def channel_filter(channel):
    if channel == "left":
        return "pan=mono|c0=c0,"
    if channel == "right":
        return "pan=mono|c0=c1,"
    return ""


# ---------------------------------------------------------------- rendering

def pieces_for(videos, a0, a1):
    """Split audio-time range [a0,a1] into ('video', s, e, v) and ('black', s, e, None)."""
    covered = []
    for v in sorted(videos, key=lambda v: v["offset"]):
        s = max(a0, v["offset"])
        e = min(a1, v["offset"] + v["duration"])
        if e - s > 0.04:
            covered.append((s, e, v))
    t, out = a0, []
    for s, e, v in covered:
        if e <= t + 0.04:
            continue
        s = max(s, t)
        if s - t > 0.04:
            out.append(("black", t, s, None))
        out.append(("video", s, e, v))
        t = e
    if a1 - t > 0.04:
        out.append(("black", t, a1, None))
    return out


def coverage(videos, a0, a1):
    p = pieces_for(videos, a0, a1)
    vid = sum(e - s for k, s, e, _ in p if k == "video")
    return vid / max(a1 - a0, 1e-6)


def video_inputs(pieces, W, H, fps):
    """ffmpeg input args + filter that yields [cat] at W x H, constant fps."""
    args, filt = [], []
    for j, (kind, s, e, v) in enumerate(pieces):
        d = e - s
        if kind == "video":
            args += ["-ss", f"{s - v['offset']:.4f}", "-t", f"{d:.4f}", "-i", v["path"]]
        else:
            args += ["-f", "lavfi", "-t", f"{d:.4f}", "-i",
                     f"color=c=black:s={W}x{H}:r={fps}"]
        filt.append(f"[{j}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,"
                    f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,fps={fps},setsar=1,format=yuv420p[p{j}]")
    cat = "".join(f"[p{j}]" for j in range(len(pieces)))
    filt.append(f"{cat}concat=n={len(pieces)}:v=1:a=0[cat]")
    return args, ";".join(filt)


def loudnorm_audio(audio_path, channel, a0, a1, out_wav, lufs, tp, filters=""):
    """Optional EQ/filters, then two-pass EBU R128 normalization of audio-time [a0,a1]
    into a 48k stereo wav."""
    dur = a1 - a0
    src = ["-ss", f"{max(a0, 0):.4f}", "-i", audio_path, "-t", f"{dur:.4f}", "-vn"]
    pre = channel_filter(channel)
    if a0 < 0:
        pre += f"adelay={int(-a0 * 1000)}:all=1,"
    pre += "apad,"
    if filters.strip():
        pre += filters.strip().strip(",") + ","
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-nostdin", *src, "-af",
                        f"{pre}loudnorm=I={lufs}:TP={tp}:LRA=11:print_format=json",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr, re.S)
    if r.returncode != 0 or not m:
        raise RuntimeError("loudness analysis failed:\n" + r.stderr[-1500:])
    p = json.loads(m.group(0))
    if p["input_i"] in ("-inf", "inf"):
        af = f"{pre}anull"
    else:
        af = (f"{pre}loudnorm=I={lufs}:TP={tp}:LRA=11:measured_I={p['input_i']}:"
              f"measured_TP={p['input_tp']}:measured_LRA={p['input_lra']}:"
              f"measured_thresh={p['input_thresh']}:offset={p['target_offset']}:linear=true")
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", *src, "-af", af + ",aresample=48000",
         "-t", f"{dur:.4f}", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", out_wav])


def render(videos, audio, a0, a1, out, *, canvas, fps, vf_after="", af="anull",
           fade_in=0.0, fade_out=0.0, crf=18, preset="veryfast", audio_wav=None,
           audio_gain_db=0.0, abitrate="256k"):
    """Render audio-time [a0,a1]: video from the session's camera files, audio from
    the mic recording (or a prepared wav that already covers exactly [a0,a1])."""
    W, H = canvas
    pieces = pieces_for(videos, a0, a1)
    vargs, vfilt = video_inputs(pieces, W, H, fps)
    dur = a1 - a0
    k = len(pieces)
    if audio_wav:
        aargs = ["-i", audio_wav]
        apre = ""
    else:
        aargs = ["-ss", f"{max(a0, 0):.4f}", "-t", f"{dur:.4f}", "-i", audio["path"]]
        apre = channel_filter(audio.get("channel"))
        if audio_gain_db:
            apre += f"volume={audio_gain_db:.1f}dB,"
    chain = "[cat]" + (vf_after or "null")
    achain = f"[{k}:a]{apre}{af}"
    if fade_in > 0:
        chain += f",fade=t=in:d={fade_in}"
        achain += f",afade=t=in:d={fade_in}"
    if fade_out > 0 and dur > fade_out + fade_in:
        st = dur - fade_out
        chain += f",fade=t=out:st={st:.3f}:d={fade_out}"
        achain += f",afade=t=out:st={st:.3f}:d={fade_out}"
    filt = f"{vfilt};{chain}[vout];{achain},apad[aout]"
    tmp = out + ".part.mp4"
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", *vargs, *aargs,
         "-filter_complex", filt, "-map", "[vout]", "-map", "[aout]", "-t", f"{dur:.4f}",
         "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", abitrate, "-movflags", "+faststart", tmp])
    os.replace(tmp, out)


def temp_wav():
    fd, p = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    return p
