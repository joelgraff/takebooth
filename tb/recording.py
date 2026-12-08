"""Browser-controlled ALSA audio capture and session staging."""
import json
import os
import re
import signal
import subprocess
import shutil
import threading
import time
from pathlib import Path

from werkzeug.utils import secure_filename

from . import media

_lock = threading.RLock()
_current = None


def _write_metadata(session):
    path = session["folder"] / "takebooth-recording.json"
    tmp = path.with_suffix(".json.part")
    tmp.write_text(json.dumps({
        "audio_file": "takebooth-audio.wav",
        "markers": session["markers"],
        "name": session["name"],
        "song": session.get("song", ""),
        "state": "stopped" if session["stopped"] else "recording",
        **session.get("clock", {}),
    }, indent=2))
    os.replace(tmp, path)


RATE = 48000


def capture_clock(log_text):
    """From the recording ffmpeg's log: the wall-clock time of the first captured sample, and
    how many seconds of wall-clock time the capture spanned. None if the log lacks them."""
    start = re.search(r"Input #0, alsa.*?start: ([\d.]+)", log_text, re.S)
    spans = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", log_text)
    if not start or not spans:
        return None
    h, m, sec = spans[-1]
    return float(start[1]), int(h) * 3600 + int(m) * 60 + float(sec)


def finish_audio(part, audio, log_text, markers):
    """Turn the captured .part into the session WAV on true wall-clock time.

    Some USB devices (the Roland piano among them) deliver ~0.7% fewer samples than their
    nominal rate, so the raw WAV runs fast against the camera and drifts out of sync during a
    take. ffmpeg timestamps the capture with the wall clock; the ratio of samples to that time
    is the device's real rate, and resampling from it makes WAV time equal real time. Marker
    times are then re-based on the wall clock of the first sample instead of when the
    recording was started. Returns the clock facts for the metadata ({} if unknown)."""
    clock = capture_clock(log_text)
    captured = media.probe(str(part))["duration"]
    ratio = captured / clock[1] if clock and clock[1] > 5 else None
    if ratio is None or not 0.95 < ratio < 1.05:
        os.replace(part, audio)
        return {}
    if abs(ratio - 1) > 2e-4:
        fixed = audio.with_name(audio.name + ".fixed.part")
        media.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(part), "-af",
                   f"asetrate={round(RATE * ratio)},aresample={RATE}:resampler=soxr:precision=28",
                   "-c:a", "pcm_s24le", "-f", "wav", str(fixed)])
        os.replace(fixed, audio)
        part.unlink()
    else:
        os.replace(part, audio)
    for m in markers:
        if "wall" in m:
            m["time"] = round(m["wall"] - clock[0], 4)
    return {"capture_start": clock[0], "device_rate": round(RATE * ratio, 1)}


def state():
    with _lock:
        if not _current:
            return {"recording": False, "stopped": False}
        session = _current
        proc = session["process"]
        alive = proc is not None and proc.poll() is None
        camera_files = sorted(p.name for p in session["folder"].iterdir()
                              if p.suffix.lower() in media.VIDEO_EXT)
        return {"recording": alive, "stopped": session["stopped"],
                "name": session["name"], "folder": str(session["folder"]),
                "duration": max(0, time.monotonic() - session["started_at"]) if alive else session["duration"],
                "song": session.get("song", ""), "markers": session["markers"],
                "camera_files": camera_files, "error": session["error"],
                "into": session.get("into")}


def start(cfg, name, song="", into=None):
    """Start capturing audio. into: a session row to add this recording to, instead of
    making a new session."""
    global _current
    song = str(song or "").strip()[:200]
    if into:
        name = f"{into['name']}-more"
    name = re.sub(r"[^A-Za-z0-9._ -]+", "", str(name or "")).strip(" .-_")[:80]
    if not name:
        raise ValueError("Enter a song or session name.")
    with _lock:
        if _current:
            raise RuntimeError("Finish or import the current recording first.")
        base_name = name
        folder = cfg.data / "recordings" / name
        folder.parent.mkdir(parents=True, exist_ok=True)
        suffix = 2
        while folder.exists():
            name = f"{base_name[:76]}-{suffix}"
            folder = cfg.data / "recordings" / name
            suffix += 1
        folder.mkdir()
        log = (folder / "ffmpeg.log").open("wb")
        device = cfg.get("recording", {}).get("device", "default")
        part = folder / "takebooth-audio.wav.part"
        cmd = ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-y", "-f", "alsa",
               "-i", device, "-vn", "-ac", "2", "-ar", str(RATE), "-c:a", "pcm_s24le",
               "-f", "wav", str(part)]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=log)
            time.sleep(0.15)
            if proc.poll() is not None:
                log.close()
                message = (folder / "ffmpeg.log").read_text(errors="replace")[-1000:]
                raise RuntimeError(message or "FFmpeg could not open the configured audio input.")
        except Exception:
            log.close()
            shutil.rmtree(folder, ignore_errors=True)
            raise
        log.close()
        started_at = time.monotonic()
        _current = {"name": name, "folder": folder, "part": part,
                    "audio": folder / "takebooth-audio.wav", "process": proc,
                    "started_at": started_at, "duration": 0.0, "song": song,
                    "markers": [], "stopped": False, "error": "",
                    "into": {"id": into["id"], "name": into["name"], "folder": into["folder"]}
                    if into else None}
        _write_metadata(_current)
        return state()


def mark(song, kind="take"):
    with _lock:
        if not _current or not state()["recording"]:
            raise RuntimeError("Start audio recording before marking the sync note or take.")
        song = str(song or "").strip()
        if not song:
            raise ValueError("Enter the song title first.")
        if kind not in ("sync", "take"):
            raise ValueError("Unknown recording marker type.")
        marker = {"time": round(time.monotonic() - _current["started_at"], 3),
                  "wall": time.time(), "song": song[:200], "kind": kind}
        if kind in ("sync", "take"):
            marker["method"] = "chirp"
            media.play_sync_chirp()
        _current["song"] = marker["song"]
        _current["markers"].append(marker)
        _write_metadata(_current)
        return state()


def stop():
    with _lock:
        if not _current:
            raise RuntimeError("There is no active recording.")
        session = _current
        proc = session["process"]
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        session["duration"] = max(0, time.monotonic() - session["started_at"])
        session["process"] = None
        if not session["part"].is_file() or session["part"].stat().st_size <= 44:
            session["error"] = "FFmpeg did not produce a usable WAV. Check the audio input and service permissions."
            raise RuntimeError(session["error"])
        session["clock"] = finish_audio(session["part"], session["audio"],
                                        (session["folder"] / "ffmpeg.log").read_text(errors="replace"),
                                        session["markers"])
        session["stopped"] = True
        _write_metadata(session)
        return state()


def upload_camera(files):
    with _lock:
        if not _current or not _current["stopped"]:
            raise RuntimeError("Stop the recording before adding camera files.")
        saved = []
        for upload in files:
            filename = secure_filename(upload.filename or "")
            if not filename or Path(filename).suffix.lower() not in media.VIDEO_EXT:
                raise ValueError(f"Unsupported camera file: {upload.filename or 'unnamed file'}")
            dest = _current["folder"] / filename
            if dest.exists():
                raise FileExistsError(f"Camera file already added: {filename}")
            part = dest.with_suffix(dest.suffix + ".part")
            upload.save(part)
            os.replace(part, dest)
            saved.append(filename)
        return state() | {"files": saved}


def discard():
    global _current
    with _lock:
        if not _current:
            return state()
        session = _current
        proc = session["process"]
        if proc is not None and proc.poll() is None:
            raise RuntimeError("Stop the recording before discarding it.")
        shutil.rmtree(session["folder"], ignore_errors=True)
        _current = None
        return state()


def import_session(cfg):
    global _current
    with _lock:
        if not _current or not _current["stopped"]:
            raise RuntimeError("Stop the recording before importing the session.")
        session = _current
        if not any(p.suffix.lower() in media.VIDEO_EXT for p in session["folder"].iterdir()):
            raise RuntimeError("Add at least one camera video before importing.")
        into = session.get("into")
        if into:
            # into the session's own folder, as the next recording added to it
            target = Path(into["folder"])
            if not target.is_dir():
                raise RuntimeError(f"The folder of session {into['name']} is gone: {target}")
            n = 2
            while (target / f"takebooth-more-{n}").exists():
                n += 1
            dest = target / f"takebooth-more-{n}"
        else:
            dest = cfg.inbox / session["name"]
            n = 2
            while dest.exists():
                dest = cfg.inbox / f"{session['name']}-{n}"
                n += 1
        os.replace(session["folder"], dest)
        _current = None
        return {"folder": str(dest), "name": dest.name, "session": into["id"] if into else None}