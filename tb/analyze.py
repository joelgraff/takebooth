"""Session analysis: sync camera files to the mic recording, find slates and claps,
split the recording into takes and make preview proxies."""
import difflib
import os
import re
from pathlib import Path

import numpy as np

from . import db, media

RATE = 16000
HOP = 160                 # 10 ms frames
WIN = 512
FPS = RATE / HOP          # 100 frames per second
T0 = WIN / 2 / RATE       # time of frame 0's center

# ------------------------------------------------------------------ features


def features(path):
    """Per-10ms-frame energies in dB: columns total, low (<1.5k), high (>3k)."""
    win = np.hanning(WIN).astype(np.float32)
    freqs = np.fft.rfftfreq(WIN, 1 / RATE)
    lf, hf = freqs < 1500, freqs >= 3000
    buf = np.zeros(0, np.float32)
    out = []
    for block in media.stream_decode(path, RATE):
        buf = np.concatenate([buf, block])
        n = (len(buf) - WIN) // HOP + 1
        if n <= 0:
            continue
        idx = np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]
        spec = np.abs(np.fft.rfft(buf[idx] * win, axis=1)) ** 2
        out.append(np.stack([spec.sum(1), spec[:, lf].sum(1), spec[:, hf].sum(1)], 1))
        buf = buf[n * HOP:]
    if not out:
        return np.full((1, 3), -100.0)
    return 10 * np.log10(np.concatenate(out) + 1e-10)


def onset_env(F):
    tot = F[:, 0]
    floor = np.percentile(tot, 10)
    e = np.maximum(0.0, np.diff(tot, prepend=tot[0]))
    e[tot < floor + 6] = 0
    return e


def frame_t(i):
    return i / FPS + T0

# ------------------------------------------------------------------ sync


def _xcorr(a, b):
    """Lag k maximizing sum_t a[t] * b[t+k]; returns (k, confidence)."""
    a = (a - a.mean()) / (a.std() + 1e-9)
    b = (b - b.mean()) / (b.std() + 1e-9)
    n = 1 << int(np.ceil(np.log2(len(a) + len(b))))
    c = np.fft.irfft(np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n), n)
    valid = np.r_[0:len(b), n - len(a) + 1:n]
    k = valid[np.argmax(c[valid])]
    conf = (c[k] - c[valid].mean()) / (c[valid].std() + 1e-9)
    return (k - n if k > n // 2 else k), conf


def _gcc_phat_shift(v, a, max_shift):
    """Shift d (samples, 0..max_shift) where a[t+d] best matches v[t]."""
    n = 1 << int(np.ceil(np.log2(len(v) + len(a))))
    X = np.conj(np.fft.rfft(v - v.mean(), n)) * np.fft.rfft(a - a.mean(), n)
    X /= np.abs(X) + 1e-12
    c = np.fft.irfft(X, n)[: max_shift + 1]
    return int(np.argmax(c))


def sync_video(video_path, vid_dur, F_audio, audio_path, audio_channel):
    """Offset such that audio_time = video_time + offset, and a confidence score."""
    Fv = features(video_path)
    k, conf = _xcorr(onset_env(Fv), onset_env(F_audio))
    coarse = k / FPS
    # refine to the sample with GCC-PHAT on a 20 s window
    L = min(20.0, vid_dur)
    s = max(0.0, vid_dur / 2 - L / 2)
    r = 8000
    v = media.decode(video_path, r, s, L)
    a_start = s + coarse - 0.5
    pad = 0.0
    if a_start < 0:
        pad, a_start = -a_start, 0.0
    a = media.decode(audio_path, r, a_start, L + 1.0 - pad, audio_channel)
    if pad:
        a = np.concatenate([np.zeros(int(pad * r), np.float32), a])
    if len(v) > r and len(a) > r:
        d = _gcc_phat_shift(v, a, r)
        return coarse - 0.5 + d / r, conf
    return coarse, conf

# ------------------------------------------------------------------ claps


def detect_claps(F, cfg):
    tot, lf, hf = F[:, 0], F[:, 1], F[:, 2]
    n = len(hf)
    if n < 200:
        return []
    hl = 10 ** (hf / 10)
    cs = np.concatenate([[0.0], np.cumsum(hl)])
    i = np.arange(n)
    lo, hi = np.clip(i - 45, 0, None), np.clip(i - 3, 0, None)
    prev = 10 * np.log10((cs[hi] - cs[lo]) / np.maximum(hi - lo, 1) + 1e-10)
    rise = hf - prev
    later = np.concatenate([hf[15:], np.full(15, hf[-1])])
    floor = np.percentile(hf, 10)
    s = cfg["slate"]
    cand = ((rise > s["rise_db"]) & (hf > floor + s["above_floor_db"]) &
            (hf - lf > s["hf_lf_db"]) & (hf - later > s["decay_db"]))
    idx = np.flatnonzero(cand)
    peaks = []
    for j in idx:                      # strongest frame per 0.3 s cluster
        if peaks and j - peaks[-1] < 30:
            if hf[j] > hf[peaks[-1]]:
                peaks[-1] = j
            continue
        peaks.append(j)
    out = []
    loud = np.percentile(tot, 90)
    for j in peaks:                    # at least 2 s apart
        if out and j - out[-1]["frame"] < 200:
            continue
        before = tot[max(0, j - 150): max(1, j - 10)]
        quiet = bool(len(before) and np.median(before) < loud - 15)
        out.append({"frame": j, "t": frame_t(j), "quiet_before": quiet})
    return out

# ------------------------------------------------------------------ slates

NUMS = {"one": 1, "won": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4,
        "for": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "ate": 8, "nine": 9,
        "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
        "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
        "nineteen": 19, "twenty": 20}

_whisper = None


def whisper_model(name):
    global _whisper
    if _whisper is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            _whisper = False
            return None
        _whisper = WhisperModel(name, device="cpu", compute_type="int8")
    return _whisper or None


def transcribe_slate(audio_path, channel, t_end, window, model, songs):
    start = max(0.0, t_end - window)
    x = media.decode(audio_path, RATE, start, t_end - start, channel)
    if len(x) < RATE // 2:
        return "", None
    prompt = "A musician says the song title and take number, like: Autumn Leaves, take two."
    if songs:
        prompt += " Songs: " + ", ".join(songs[:60]) + "."
    segs, _ = model.transcribe(x, language="en", beam_size=5, vad_filter=True,
                               initial_prompt=prompt, condition_on_previous_text=False)
    segs = list(segs)
    text = " ".join(s.text.strip() for s in segs).strip()
    speech_start = start + segs[0].start if segs else None
    return text, speech_start


def parse_slate(text, songs):
    t = text.lower()
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    song, take = t.strip(), None
    m = re.search(r"^(.*?)\b(?:take|tick|tape|tik)\s+(?:number\s+)?(\w+)", t)
    if m:
        song = m.group(1).strip()
        w = m.group(2)
        take = int(w) if w.isdigit() else NUMS.get(w)
    song = re.sub(r"\b(okay|ok|um|uh|so|alright|all right|this is)\b", " ", song)
    song = re.sub(r"\s+", " ", song).strip()
    if songs and song:
        low = {s.lower(): s for s in songs}
        best = difflib.get_close_matches(song, list(low), n=1, cutoff=0.55)
        if best:
            return low[best[0]], take, bool(m)
    return (song.title() if song else ""), take, bool(m)

# ------------------------------------------------------------------ takes


def build_takes(F, claps, audio_dur):
    tot = F[:, 0]
    floor = np.percentile(tot, 10)
    active = tot > floor + 15
    takes = []
    for n, c in enumerate(claps):
        start = c["t"]
        if n + 1 < len(claps):
            nxt = claps[n + 1]
            end_max = (nxt.get("speech_start") or nxt["t"] - 1.0) - 0.2
        else:
            end_max = audio_dur
        end_max = max(end_max, start + 1.0)
        i0, i1 = int((start + 0.5) * FPS), int(end_max * FPS)
        seg = np.flatnonzero(active[i0:i1])
        if len(seg):
            first = frame_t(i0 + seg[0])
            last = frame_t(i0 + seg[-1])
        else:
            first, last = start + 0.5, end_max
        end = min(end_max, last + 2.0)
        full_in = max(0.5, first - start - 0.4)
        takes.append({"a_start": start, "a_end": end,
                      "full_in": round(full_in, 2), "full_out": round(end - start, 2)})
    return takes


def ingest(session_id, cfg, progress=lambda m: None):
    """Analyze a session folder and create its takes and proxies."""
    sess = db.row("SELECT * FROM sessions WHERE id=?", session_id)
    folder = Path(sess["folder"])
    files = sorted(p for p in folder.rglob("*") if p.is_file() and not p.name.startswith("."))
    vids = [p for p in files if p.suffix.lower() in media.VIDEO_EXT]
    auds = [p for p in files if p.suffix.lower() in media.AUDIO_EXT]
    if not vids and not auds:
        raise RuntimeError("no video or audio files found")

    for t in db.rows("SELECT proxy FROM takes WHERE session_id=?", session_id):
        if t["proxy"] and os.path.exists(t["proxy"]):
            os.unlink(t["proxy"])
    db.execute("DELETE FROM takes WHERE session_id=?", session_id)
    db.execute("DELETE FROM videos WHERE session_id=?", session_id)
    db.execute("DELETE FROM audios WHERE session_id=?", session_id)

    audios = []
    for p in auds:
        progress(f"Reading {p.name}")
        info = media.probe(str(p))
        ch = media.channel_mode(str(p), info["duration"])
        aid = db.insert("audios", session_id=session_id, path=str(p),
                        duration=info["duration"], channel=ch)
        audios.append({"id": aid, "path": str(p), "duration": info["duration"],
                       "channel": ch, "F": features(str(p))})

    video_rows = []
    for p in vids:
        info = media.probe(str(p))
        if not info["has_video"]:
            continue
        if audios:
            best = None
            for a in audios:
                progress(f"Syncing {p.name} to {Path(a['path']).name}")
                off, conf = sync_video(str(p), info["duration"], a["F"], a["path"], a["channel"])
                if best is None or conf > best[2]:
                    best = (a, off, conf)
            a, off, conf = best
            progress(f"{p.name}: starts {off:+.2f}s into {Path(a['path']).name} "
                     f"(sync confidence {conf:.0f}{', LOW - check it' if conf < 8 else ''})")
        else:
            # no separate recorder: the camera's own audio is the mic (e.g. phone + interface)
            ch = media.channel_mode(str(p), info["duration"])
            aid = db.insert("audios", session_id=session_id, path=str(p),
                            duration=info["duration"], channel=ch)
            a = {"id": aid, "path": str(p), "duration": info["duration"], "channel": ch,
                 "F": features(str(p))}
            audios.append(a)
            off, conf = 0.0, 99.0
        vid = db.insert("videos", session_id=session_id, audio_id=a["id"], path=str(p),
                        duration=info["duration"], offset=float(off), confidence=float(conf),
                        width=info["width"], height=info["height"], fps=info["fps"])
        video_rows.append(vid)

    model = None
    songs = cfg.songs()
    idx = 0
    for a in audios:
        progress(f"Finding claps in {Path(a['path']).name}")
        claps = detect_claps(a["F"], cfg)
        if claps and model is None:
            progress("Loading speech recognition (first run downloads the model)")
            model = whisper_model(cfg["slate"]["whisper_model"]) or False
        kept = []
        counts = {}
        for c in claps:
            text, speech = ("", None)
            if model:
                progress(f"Reading slate at {fmt(c['t'])}")
                text, speech = transcribe_slate(a["path"], a["channel"], c["t"] - 0.05,
                                                cfg["slate"]["window"], model, songs)
            song, take_no, has_take = parse_slate(text, songs) if text else ("", None, False)
            if not (has_take or c["quiet_before"]):
                continue
            c.update(slate=text, song=song, take_no=take_no, speech_start=speech, has_take=has_take)
            kept.append(c)
        # a "clap" a few seconds before a real slated clap is a consonant in the slate itself
        kept = [c for i, c in enumerate(kept) if c["has_take"] or i + 1 >= len(kept)
                or kept[i + 1]["t"] - c["t"] >= 6]
        if not kept:   # no claps: treat the whole recording as one take
            kept = [{"t": 0.0, "slate": "", "song": "", "take_no": None, "speech_start": None}]
        vids_a = db.rows("SELECT * FROM videos WHERE audio_id=?", a["id"])
        for c, t in zip(kept, build_takes(a["F"], kept, a["duration"])):
            song = c["song"] or "Untitled"
            counts[song] = counts.get(song, 0) + 1
            take_no = c["take_no"] or counts[song]
            clip_in = t["full_in"]
            clip_out = min(t["full_out"], clip_in + cfg["video"]["default_clip_seconds"])
            idx += 1
            db.insert("takes", session_id=session_id, audio_id=a["id"], idx=idx,
                      song=song, take_no=take_no, slate=c["slate"],
                      a_start=t["a_start"], a_end=t["a_end"],
                      full_in=t["full_in"], full_out=t["full_out"],
                      clip_in=clip_in, clip_out=clip_out,
                      crop_x=cfg["video"]["default_crop_x"],
                      caption=cfg["caption"]["template"].format(song=song),
                      coverage=media.coverage(vids_a, t["a_start"], t["a_end"]))

    takes = db.rows("SELECT * FROM takes WHERE session_id=? ORDER BY idx", session_id)
    for n, t in enumerate(takes, 1):
        progress(f"Making preview {n} of {len(takes)}")
        make_proxy(t, cfg)
    return len(takes)


def make_proxy(take, cfg):
    audio = db.row("SELECT * FROM audios WHERE id=?", take["audio_id"])
    videos = db.rows("SELECT * FROM videos WHERE audio_id=?", take["audio_id"])
    if videos:
        w, h = videos[0]["width"], videos[0]["height"]
        fps = media.fps_float(videos[0]["fps"])
    else:
        w, h, fps = 1920, 1080, 30
    scale = 960 / max(w, h)
    canvas = (int(w * scale) // 2 * 2, int(h * scale) // 2 * 2)
    x = media.decode(audio["path"], 8000, take["a_start"], take["a_end"] - take["a_start"],
                     audio["channel"])
    rms = 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9) if len(x) else -40
    gain = float(np.clip(-20 - rms, -10, 30))
    out = cfg.work / f"s{take['session_id']}" / f"take{take['id']}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    media.render(videos, audio, take["a_start"], take["a_end"], str(out),
                 canvas=canvas, fps=min(fps, 30), crf=30, preset="veryfast",
                 audio_gain_db=gain, abitrate="128k")
    db.update("takes", take["id"], proxy=str(out))


def fmt(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"
