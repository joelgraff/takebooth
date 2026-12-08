"""Session analysis: sync camera files to the mic recording, find slates and claps,
split the recording into takes and make preview proxies."""
import difflib
import json
import os
import re
from pathlib import Path

import numpy as np

from . import db, media, videos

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


def _a4_attacks(path, channel=None):
    """Return isolated A4 (440 Hz) attack times and spectral strength."""
    rate, width, hop = 8000, 1024, 80
    samples = media.decode(path, rate, channel=channel)
    window = np.hanning(width)
    freqs = np.fft.rfftfreq(width, 1 / rate)
    a4_band = (freqs >= 425) & (freqs <= 455)
    body_band = (freqs >= 100) & (freqs <= 2500)
    ratios, energies = [], []
    for start in range(0, len(samples) - width, hop):
        power = np.abs(np.fft.rfft(samples[start:start + width] * window)) ** 2
        a4 = power[a4_band].sum()
        total = power[body_band].sum() + 1e-12
        ratios.append(10 * np.log10(a4 / total + 1e-12))
        energies.append(a4)
    ratios, energies = np.asarray(ratios), np.asarray(energies)
    strength = ratios - np.percentile(ratios, 50)
    energy_floor = np.percentile(energies, 50)
    attacks, last = [], -100
    armed = True
    for i in range(1, len(strength)):
        if strength[i] > 6 and energies[i] > energy_floor and armed and i - last > 10:
            attacks.append((i * hop / rate, float(strength[i])))
            armed, last = False, i
        elif strength[i] < 2:
            armed = True
    return attacks


def _note_fingerprint(path, at, channel=None):
    rate, width = 8000, 4096
    samples = media.decode(path, rate, max(0.0, at - 0.02), 0.8, channel)
    samples = samples[:len(samples) // width * width]
    if len(samples) < width:
        return None
    chunks = samples.reshape(-1, width)
    power = np.mean(np.abs(np.fft.rfft(chunks * np.hanning(width), axis=1)) ** 2, axis=0)
    freqs = np.fft.rfftfreq(width, 1 / rate)
    power = power[(freqs >= 150) & (freqs <= 3500)]
    fingerprint = np.log1p(power / (power.mean() + 1e-12))
    fingerprint -= fingerprint.mean()
    norm = np.linalg.norm(fingerprint)
    return fingerprint / (norm + 1e-12) if norm else None


CHIRP_RATE = 8000
MIN_CHIRP_SCORE = 0.2     # real chirps score ~0.4; room noise and piano stay under ~0.13

# Each sync method scores on its own scale; below these an offset is worth checking by eye.
LOW_CONFIDENCE = {"chirp": 0.3, "marker": 8.0, "music": 8.0}
METHOD_NAMES = {"chirp": "sync chirp", "marker": "sync note", "music": "music match"}


def sync_note(method, conf, expected=None):
    """Progress text for how a camera file was placed, flagging results to check."""
    text = f"{METHOD_NAMES[method]}, confidence {conf:.2f}" if method == "chirp" else \
        f"{METHOD_NAMES[method]}, confidence {conf:.0f}"
    if expected and method != expected:
        return f"{text}, no {METHOD_NAMES[expected]} found - check it"
    return f"{text}, LOW - check it" if conf < LOW_CONFIDENCE[method] else text


def sync_rank(method, conf):
    """Sort key across methods: a confident result first, then marker over music, then score."""
    return conf >= LOW_CONFIDENCE[method], method != "music", conf


def chirp_scores(video_path):
    """Normalized match of the sync chirp at every sample of the camera audio (CHIRP_RATE)."""
    rate = CHIRP_RATE
    camera = media.decode(video_path, rate).astype(np.float64)
    reference = media.sync_chirp_samples(rate).astype(np.float64)
    reference -= reference.mean()
    if len(camera) < len(reference):
        return np.zeros(0)
    nfft = 1 << int(np.ceil(np.log2(len(camera) + len(reference))))
    correlation = np.fft.irfft(
        np.fft.rfft(camera, nfft) * np.conj(np.fft.rfft(reference, nfft)), nfft)
    width = len(reference)
    totals = np.concatenate([[0.0], np.cumsum(camera)])
    squares = np.concatenate([[0.0], np.cumsum(camera ** 2)])
    sums = totals[width:] - totals[:-width]
    centered_energy = np.maximum(squares[width:] - squares[:-width] - sums ** 2 / width, 0.0)
    correlation = correlation[:len(camera) - width + 1]
    return correlation / (np.linalg.norm(reference) * (np.sqrt(centered_energy) + 1e-9))


def chirp_hypotheses(score, marker_times):
    """Every way this camera file could line up with the markers, best first.

    Every chirp sounds the same, and a camera file may hold only some of them (the camera can
    be stopped between takes). So each clear camera chirp is tried as each marker, and the
    hypothesis is scored on the markers that fall inside this file.
    Returns [(total score, offset, markers inside the file)], offsets at least 0.35 s apart."""
    rate = CHIRP_RATE
    if not len(score):
        return []
    candidates = np.argpartition(score, -min(300, len(score)))[-min(300, len(score)):]
    candidates = [int(i) for i in candidates if score[i] >= MIN_CHIRP_SCORE
                  and score[i] > np.median(score) + 4 * np.std(score)]
    candidates = sorted(candidates, key=lambda i: score[i], reverse=True)
    distinct = []
    for candidate in candidates:
        if all(abs(candidate - other) > int(0.35 * rate) for other in distinct):
            distinct.append(candidate)

    window = int(0.75 * rate)

    def peaks_for(offset):
        """(marker time, camera sample) for each marker whose chirp falls inside this file."""
        found = []
        for t in marker_times:
            expected = int(round((t - offset) * rate))
            if not 0 <= expected < len(score):
                continue
            lo, hi = max(0, expected - window), min(len(score), expected + window + 1)
            found.append((t, lo + int(np.argmax(score[lo:hi]))))
        return found

    hypotheses = []
    for peak in distinct:
        for anchor in marker_times:
            found = peaks_for(anchor - peak / rate)
            total = sum(max(float(score[p]), 0.0) for _, p in found)
            first_t, first_p = found[0]
            hypotheses.append((total, first_t - first_p / rate, len(found)))
    hypotheses.sort(reverse=True)
    kept = []
    for h in hypotheses:
        if all(abs(h[1] - k[1]) > 0.35 for k in kept):
            kept.append(h)
    return kept


def sync_chirp_offset(video_path, marker_time, validation_times=(), expected_offset=None,
                      window_seconds=0.75):
    """Match a chirp near the predicted camera time, or across all marker times."""
    rate = CHIRP_RATE
    score = chirp_scores(video_path)
    if not len(score):
        return None

    if expected_offset is not None:
        expected = marker_time - expected_offset
        window = max(1, int(window_seconds * rate))
        lo = max(0, int(expected * rate) - window)
        hi = min(len(score), int(expected * rate) + window + 1)
        if lo >= hi:
            return None
        best = lo + int(np.argmax(score[lo:hi]))
        return marker_time - best / rate, float(score[best])

    hypotheses = chirp_hypotheses(score, (marker_time, *validation_times))
    if not hypotheses:
        return None
    best_total, best_offset, n_found = hypotheses[0]
    # A file holding a single chirp fits several markers equally well: don't guess.
    if len(hypotheses) > 1 and hypotheses[1][0] >= 0.9 * best_total:
        return None
    return best_offset, best_total / max(1, n_found)


def chirp_session_offsets(videos, marker_times, tolerance=1.5):
    """Place several camera files at once from their chirps and their own start times.

    videos: [{"path", "clock"}], clock = camera start time in seconds on any shared clock
    (see media.camera_clocks). One shift D maps camera clock to recording time; each file's
    offset is then the chirp hypothesis near D + clock, so a file holding a single chirp is
    no longer ambiguous. A file with no chirp near there gets D + clock itself.
    Returns {path: (offset, confidence)}, or {} if this can't decide."""
    clocked = [v for v in videos if v.get("clock") is not None]
    if len(clocked) < 2:
        return {}
    hyps = {v["path"]: chirp_hypotheses(chirp_scores(v["path"]), marker_times) for v in clocked}

    def picks_for(shift):
        picks = {}
        for v in clocked:
            near = [h for h in hyps[v["path"]] if abs(h[1] - v["clock"] - shift) < tolerance]
            if near:
                picks[v["path"]] = max(near)
        return picks

    ranked = []
    for v in clocked:
        for h in hyps[v["path"]]:
            shift = h[1] - v["clock"]
            picks = picks_for(shift)
            ranked.append((sum(p[0] for p in picks.values()), shift, picks))
    if not ranked:
        return {}
    ranked.sort(key=lambda r: r[0], reverse=True)
    support, shift, picks = ranked[0]
    rival = next((r for r in ranked if abs(r[1] - shift) >= tolerance), None)
    if rival and rival[0] >= 0.9 * support:
        return {}
    # the strongest file's own chirp fixes the shift most precisely
    anchor = max(clocked, key=lambda v: picks.get(v["path"], (-1,))[0])
    shift = picks[anchor["path"]][1] - anchor["clock"]
    out = {}
    for v in clocked:
        p = picks.get(v["path"])
        out[v["path"]] = ((p[1], p[0] / max(1, p[2])) if p else (shift + v["clock"], 0.0))
    return out


def take_chirp_correction(videos, marker_time):
    """Refine sync at a take marker from its chirp, in the camera file that holds it.

    Returned as a correction to that one file's offset ({} if no file has a clear chirp there),
    so later session-wide sync adjustments still apply and other camera files are untouched."""
    best = None
    for v in videos:
        if 0 <= marker_time - v["offset"] <= v["duration"]:
            chirped = sync_chirp_offset(v["path"], marker_time, expected_offset=v["offset"])
            if chirped and chirped[1] >= MIN_CHIRP_SCORE and (best is None or chirped[1] > best[2]):
                best = (v, chirped[0], chirped[1])
    if not best:
        return {}
    v, offset, _ = best
    return {"sync_video_id": v["id"], "sync_delta": offset - v["offset"]}


def marked_sync_offset(F_video, F_audio, marker_time, validation_times=(),
                       video_path=None, audio_path=None, audio_channel=None):
    """Align the isolated A4 selected by the browser sync marker."""
    if video_path and audio_path:
        audio_attacks = [a for a in _a4_attacks(audio_path, audio_channel)
                         if marker_time <= a[0] <= marker_time + 5]
        video_attacks = _a4_attacks(video_path)
        if audio_attacks and video_attacks:
            audio_time, _ = min(audio_attacks, key=lambda item: item[0])
            reference = _note_fingerprint(audio_path, audio_time, audio_channel)
            if reference is not None:
                ranked = []
                for video_time, _ in video_attacks:
                    candidate = _note_fingerprint(video_path, video_time)
                    if candidate is not None:
                        ranked.append((float(np.dot(reference, candidate)), video_time))
                if ranked:
                    _, video_time = max(ranked)
                    return audio_time - video_time, max(ranked)[0] * 10
    audio_onset = onset_env(F_audio)

    def event_template(time):
        marker_frame = max(0, int(time * FPS))
        search_end = min(len(audio_onset), marker_frame + int(5 * FPS))
        if search_end - marker_frame < 10:
            return None
        event = marker_frame + int(np.argmax(audio_onset[marker_frame:search_end]))
        left = max(0, event - 20)
        right = min(len(audio_onset), event + 100)
        template = audio_onset[left:right].astype(float)
        template -= template.mean()
        if np.linalg.norm(template) < 1e-9:
            return None
        return event, left, template

    anchors = [event_template(t) for t in (marker_time, *validation_times)]
    anchors = [anchor for anchor in anchors if anchor]
    if not anchors:
        return None
    video_onset = onset_env(F_video)
    candidates = []
    anchor_scores = []
    for event, left, template in anchors:
        width = len(template)
        if len(video_onset) < width:
            return None
        scores = np.correlate(video_onset, template, mode="valid")
        totals = np.concatenate([[0.0], np.cumsum(video_onset)])
        squares = np.concatenate([[0.0], np.cumsum(video_onset ** 2)])
        sums = totals[width:] - totals[:-width]
        energy = np.maximum(squares[width:] - squares[:-width] - sums ** 2 / width, 0.0)
        scores /= np.linalg.norm(template) * (np.sqrt(energy) + 1e-9)
        anchor_scores.append(scores)
        event_in_template = event - left
        for start in np.argsort(scores)[-100:]:
            camera_event = int(start) + event_in_template
            candidates.append((event - camera_event) / FPS)

    combined = []
    for offset in set(round(value, 4) for value in candidates):
        values = []
        for (event, left, template), scores in zip(anchors, anchor_scores):
            start = round(event - offset * FPS - (event - left))
            if start < 0 or start >= len(scores):
                values.append(-1.0)
            else:
                values.append(float(scores[start]))
        combined.append((sum(max(value, 0.0) for value in values), offset))
    score, offset = max(combined)
    conf = score / len(anchors) * 10
    return offset, conf


def sync_video(video_path, vid_dur, F_audio, audio_path, audio_channel, marker_time=None,
               validation_times=(), marker_method=None):
    """(offset, confidence, method) such that audio_time = video_time + offset.

    method is "chirp", "marker" or "music"; each scores confidence on its own scale
    (see LOW_CONFIDENCE)."""
    Fv = features(video_path)
    if marker_time is not None:
        marked = (sync_chirp_offset(video_path, marker_time, validation_times)
                  if marker_method == "chirp" else
                  marked_sync_offset(Fv, F_audio, marker_time, validation_times,
                                     video_path, audio_path, audio_channel))
        if marked:
            return (*marked, "chirp" if marker_method == "chirp" else "marker")
    music = _music_offset(Fv, F_audio, video_path, vid_dur, audio_path, audio_channel)
    if marker_time is not None and marker_method == "chirp":
        # the chirps couldn't place this file on their own (e.g. it holds only one chirp):
        # use the music match to tell which marker's chirp it is, then lock onto that chirp
        snapped = chirp_near(video_path, vid_dur, music[0], (marker_time, *validation_times))
        if snapped:
            return (*snapped, "chirp")
    return (*music, "music")


def chirp_near(video_path, vid_dur, offset, marker_times, window_seconds=1.5):
    """The strongest marker chirp within window_seconds of where a rough offset puts it."""
    best = None
    for t in marker_times:
        if -window_seconds <= t - offset <= vid_dur + window_seconds:
            found = sync_chirp_offset(video_path, t, expected_offset=offset,
                                      window_seconds=window_seconds)
            if found and found[1] >= MIN_CHIRP_SCORE and (best is None or found[1] > best[1]):
                best = found
    return best


def _music_offset(Fv, F_audio, video_path, vid_dur, audio_path, audio_channel):
    """Offset from matching the piano heard by the camera to the recording."""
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


def single_take_start(F, videos, audio_duration):
    """Keep a short handle before the first clear piano onset in camera coverage."""
    if not videos or len(F) < 20:
        return 0.0
    coverage_starts = [max(0.0, v["offset"]) for v in videos]
    coverage_ends = [min(audio_duration, v["offset"] + v["duration"]) for v in videos]
    start = min(coverage_starts) if coverage_starts else 0.0
    floor = np.percentile(F[:, 0], 10)
    active = F[:, 0] > floor + 15
    for i in range(max(0, int(start * FPS)), len(active) - 9):
        t = frame_t(i)
        if any(s <= t <= e for s, e in zip(coverage_starts, coverage_ends)) and active[i:i + 10].sum() >= 6:
            return max(start, min(t - 0.75, audio_duration))
    return start


MORE_PREFIX = "takebooth-more-"   # a recording added to a session later, in its own folder


def recordings(folder):
    """The session's recordings as (folder, media files): the session folder itself, then
    each recording added to it later, in the order they were added."""
    folder = Path(folder)
    files = sorted(p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")
                   and p.suffix.lower() in media.VIDEO_EXT | media.AUDIO_EXT)
    more = sorted((d for d in folder.iterdir() if d.is_dir() and d.name.startswith(MORE_PREFIX)
                   and d.name[len(MORE_PREFIX):].isdigit()),
                  key=lambda d: int(d.name[len(MORE_PREFIX):]))
    own = [p for p in files if not any(d in p.parents for d in more)]
    return [(folder, own)] + [(d, [p for p in files if d in p.parents]) for d in more]


def ingest(session_id, cfg, progress=lambda m: None, only_new=False):
    """Analyze a session folder and create its takes and proxies. With only_new, analyze just
    the recordings added since, after the takes already there (which are left as they are).
    Returns how many takes the session has."""
    sess = db.row("SELECT * FROM sessions WHERE id=?", session_id)
    units = recordings(sess["folder"])
    if only_new:
        known = {r["path"] for r in db.rows(
            "SELECT path FROM audios WHERE session_id=? UNION SELECT path FROM videos "
            "WHERE session_id=?", session_id, session_id)}
        units = [(d, fs) for d, fs in units[1:] if fs and not any(str(p) in known for p in fs)]
        idx = (db.row("SELECT MAX(idx) AS n FROM takes WHERE session_id=?", session_id)["n"]
               or 0)
    else:
        if not any(fs for _, fs in units):
            raise RuntimeError("no video or audio files found")
        for t in db.rows("SELECT proxy FROM takes WHERE session_id=?", session_id):
            if t["proxy"] and os.path.exists(t["proxy"]):
                os.unlink(t["proxy"])
        db.execute("DELETE FROM takes WHERE session_id=?", session_id)
        db.execute("DELETE FROM videos WHERE session_id=?", session_id)
        db.execute("DELETE FROM audios WHERE session_id=?", session_id)
        idx = 0
    first = idx
    counts = {}       # song -> takes so far, so a recording added later continues the numbering
    for t in db.rows("SELECT song, MAX(take_no) AS n FROM takes WHERE session_id=? GROUP BY song",
                     session_id):
        counts[t["song"]] = t["n"] or 0
    shared = {"model": None}
    for folder, files in units:
        if not files:
            continue
        try:
            idx = _ingest_recording(session_id, cfg, folder, files, idx, counts, shared, progress)
        except Exception:
            if only_new:   # leave no half-analyzed recording behind, so it can be tried again
                forget_recording(session_id, files)
            raise

    takes = db.rows("SELECT * FROM takes WHERE session_id=? AND idx>? ORDER BY idx",
                    session_id, first)
    for n, t in enumerate(takes, 1):
        prefix = f"Making preview {n} of {len(takes)}"
        progress(prefix)
        make_proxy(t, cfg, lambda percent: progress(f"{prefix} · {percent}%"))
    return db.row("SELECT COUNT(*) AS n FROM takes WHERE session_id=?", session_id)["n"]


def forget_recording(session_id, files):
    """Remove one recording's rows (audio, camera files, takes) from a session."""
    paths = [str(p) for p in files]
    marks = ",".join("?" * len(paths))
    aids = [r["id"] for r in db.rows(
        f"SELECT id FROM audios WHERE session_id=? AND path IN ({marks})", session_id, *paths)]
    for aid in aids:
        for t in db.rows("SELECT proxy FROM takes WHERE audio_id=?", aid):
            if t["proxy"] and os.path.exists(t["proxy"]):
                os.unlink(t["proxy"])
        db.execute("DELETE FROM takes WHERE audio_id=?", aid)
        db.execute("DELETE FROM videos WHERE audio_id=?", aid)
    db.execute(f"DELETE FROM videos WHERE session_id=? AND path IN ({marks})", session_id, *paths)
    db.execute(f"DELETE FROM audios WHERE session_id=? AND path IN ({marks})", session_id, *paths)


def _ingest_recording(session_id, cfg, folder, files, idx, counts, shared, progress):
    """Sync one recording's camera files and split it into takes, numbered after idx.
    Returns the last take's idx."""
    vids = [p for p in files if p.suffix.lower() in media.VIDEO_EXT]
    auds = [p for p in files if p.suffix.lower() in media.AUDIO_EXT]
    audios = []
    for p in auds:
        progress(f"Reading {p.name}")
        info = media.probe(str(p))
        ch = media.channel_mode(str(p), info["duration"])
        aid = db.insert("audios", session_id=session_id, path=str(p),
                        duration=info["duration"], channel=ch)
        audios.append({"id": aid, "path": str(p), "duration": info["duration"],
                       "channel": ch, "F": features(str(p))})

    recording_file = folder / "takebooth-recording.json"
    recording_data = json.loads(recording_file.read_text()) if recording_file.exists() else {}
    recording_markers = recording_data.get("markers", [])
    sync_markers = [m for m in recording_markers if m.get("kind") == "sync"]
    sync_time = float(sync_markers[0]["time"]) if sync_markers else None
    sync_method = sync_markers[0].get("method") if sync_markers else None
    validation_times = [float(m["time"]) for m in recording_markers
                        if m.get("kind") == "take"]

    probed = [(p, info) for p in vids for info in [media.probe(str(p))] if info["has_video"]]
    recorded = next((a for a in audios
                     if Path(a["path"]).name == recording_data.get("audio_file")), None)
    placed = {}
    if recorded and sync_time is not None and sync_method == "chirp" and len(probed) > 1:
        progress("Placing camera files from their sync chirps")
        clocks = media.camera_clocks([info for _, info in probed])
        placed = chirp_session_offsets(
            [{"path": str(p), "clock": c} for (p, _), c in zip(probed, clocks)],
            (sync_time, *validation_times))

    video_rows = []
    for p, info in probed:
        if str(p) in placed:
            a = recorded
            off, conf = placed[str(p)]
            progress(f"{p.name}: starts {off:+.2f}s into {Path(a['path']).name} "
                     f"({'sync chirp' if conf else 'camera timecode, no chirp found'})")
        elif audios:
            best = None
            for a in audios:
                progress(f"Syncing {p.name} to {Path(a['path']).name}")
                matches_recording = Path(a["path"]).name == recording_data.get("audio_file")
                marker = sync_time if matches_recording else None
                off, conf, how = sync_video(str(p), info["duration"], a["F"], a["path"],
                                            a["channel"], marker,
                                            validation_times if matches_recording else (),
                                            sync_method if matches_recording else None)
                expected = (None if marker is None
                            else "chirp" if sync_method == "chirp" else "marker")
                if best is None or sync_rank(how, conf) > sync_rank(best[3], best[2]):
                    best = (a, off, conf, how, expected)
            a, off, conf, how, expected = best
            progress(f"{p.name}: starts {off:+.2f}s into {Path(a['path']).name} "
                     f"({sync_note(how, conf, expected)})")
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

    songs = cfg.songs()
    for a in audios:
        progress(f"Finding claps in {Path(a['path']).name}")
        claps = detect_claps(a["F"], cfg)
        recording_matches = Path(a["path"]).name == recording_data.get("audio_file")
        manual = [m for m in recording_data.get("markers", [])
                  if m.get("kind", "take") == "take"] if recording_matches else []
        default_song = recording_data.get("song", "") if recording_matches else ""
        vids_a = db.rows("SELECT * FROM videos WHERE audio_id=?", a["id"])
        if manual:
            kept = []
            if default_song:
                kept.append({"t": single_take_start(a["F"], vids_a, a["duration"]),
                             "slate": "", "song": default_song, "take_no": None,
                             "speech_start": None})
            used = set()
            for marker in manual:
                marker_time = float(marker["time"])
                nearby = sorted(((abs(c["t"] - marker_time), n, c)
                                 for n, c in enumerate(claps) if n not in used), key=lambda x: x[0])
                clap = nearby[0] if nearby and nearby[0][0] <= 5 else None
                if clap:
                    used.add(clap[1])
                kept.append({"t": clap[2]["t"] if clap else marker_time,
                             "slate": "", "song": str(marker.get("song", "")).strip() or "Untitled",
                             "take_no": None, "speech_start": None,
                             **(take_chirp_correction(vids_a, marker_time)
                                if marker.get("method") == "chirp" else {})})
        else:
            if claps and shared["model"] is None:
                progress("Loading speech recognition (first run downloads the model)")
                shared["model"] = whisper_model(cfg["slate"]["whisper_model"]) or False
            model = shared["model"]
            kept = []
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
        if not kept:   # one take: trim the pre-roll after the sync event
            kept = [{"t": single_take_start(a["F"], vids_a, a["duration"]),
                     "slate": "", "song": default_song, "take_no": None,
                     "speech_start": None}]
        for c, t in zip(kept, build_takes(a["F"], kept, a["duration"])):
            song = c["song"] or "Untitled"
            counts[song] = counts.get(song, 0) + 1
            take_no = c["take_no"] or counts[song]
            idx += 1
            take_videos = media.for_take(vids_a, c)
            db.insert("takes", session_id=session_id, audio_id=a["id"], idx=idx,
                      song=song, take_no=take_no, slate=c["slate"],
                      a_start=t["a_start"], a_end=t["a_end"],
                      full_in=t["full_in"], full_out=t["full_out"],
                      videos=json.dumps(videos.master(t["full_in"], t["full_out"])),
                      caption=cfg["caption"]["template"].format(song=song),
                      coverage=media.coverage(take_videos, t["a_start"], t["a_end"]),
                      sync_video_id=c.get("sync_video_id"), sync_delta=c.get("sync_delta"))

    return idx


def make_proxy(take, cfg, progress=None):
    audio = db.row("SELECT * FROM audios WHERE id=?", take["audio_id"])
    videos = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", take["audio_id"]), take)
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
                 audio_gain_db=gain, abitrate="128k", progress=progress)
    db.update("takes", take["id"], proxy=str(out))


def fmt(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"
