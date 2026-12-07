"""Write a Kdenlive project for one take, for hand editing.

The project lives in <session folder>/edit/ and points at the original camera files with
relative paths, so the whole session folder can be copied or shared to another computer and
opened there. The board/mic audio for the take is cut to a WAV whose first sample lines up
exactly with a camera frame, so picture and sound stay in sync on the timeline.

Layout (Kdenlive 23.08+ document format; newer Kdenlive versions upgrade it on open):
  V1  camera footage (camera audio muted)
  A1  board/mic audio, unprocessed
"""
import math
import os
import re
import subprocess
import uuid
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from . import db, media

HANDLES = 2.0     # seconds kept before the start mark and after the end mark


def _slug(s):
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower() or "take"


def _prop(el, name, value):
    p = ET.SubElement(el, "property", name=name)
    if value is not None:
        p.text = str(value)
    return p


def _chain(parent, cid, resource, length, kid, test_audio=None, test_image=None):
    c = ET.SubElement(parent, "chain", id=cid, out=str(length - 1))
    _prop(c, "length", length)
    _prop(c, "eof", "pause")
    _prop(c, "resource", resource)
    _prop(c, "mlt_service", "avformat-novalidate")
    _prop(c, "seekable", 1)
    _prop(c, "kdenlive:id", kid)
    if test_audio is not None:
        _prop(c, "set.test_audio", test_audio)
        _prop(c, "set.test_image", test_image)
    return c


def _track_tractor(root, tid, playlist_ids, audio):
    t = ET.SubElement(root, "tractor", id=tid)
    t.set("in", "0")
    if audio:
        _prop(t, "kdenlive:audio_track", 1)
    _prop(t, "kdenlive:trackheight", 67)
    _prop(t, "kdenlive:timeline_active", 1)
    _prop(t, "kdenlive:collapsed", 0)
    for pid in playlist_ids:
        ET.SubElement(t, "track", hide="video" if audio else "audio", producer=pid)
    return t


def cut_audio(audio, a0, dur, out_wav):
    """Sample-accurate raw cut of the recording (no EQ, no levelling)."""
    ch = audio.get("channel")
    af = []
    if ch == "left":
        af = ["-af", "pan=stereo|c0=c0|c1=c0"]
    elif ch == "right":
        af = ["-af", "pan=stereo|c0=c1|c1=c1"]
    media.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", f"{a0:.6f}", "-i", audio["path"],
               "-t", f"{dur:.6f}", "-vn", *af, "-c:a", "pcm_s24le", str(out_wav)])


def write_project(take_id, cfg):
    take = db.row("SELECT * FROM takes WHERE id=?", take_id)
    audio = db.row("SELECT * FROM audios WHERE id=?", take["audio_id"])
    videos = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", take["audio_id"]), take)
    sess = db.row("SELECT * FROM sessions WHERE id=?", take["session_id"])
    if not videos:
        raise RuntimeError("no camera footage for this take")

    edit_dir = Path(sess["folder"]) / "edit"
    edit_dir.mkdir(exist_ok=True)
    name = f"{take['idx']:02d}-{_slug(take['song'])}-take{take['take_no']}"
    wav = edit_dir / f"{name}_audio.wav"
    proj = edit_dir / f"{name}.kdenlive"

    v0 = videos[0]
    fps = Fraction(v0["fps"]).limit_denominator(1001) if v0["fps"] else Fraction(30)
    W, H = v0["width"], v0["height"]

    rel = take["a_start"]
    A0 = rel + max(0.0, take["full_in"] - HANDLES)
    A1 = rel + min(take["a_end"] - rel, take["full_out"] + HANDLES)
    pieces = media.pieces_for(videos, A0, A1)
    # start the timeline exactly on a camera frame so the audio cut can match it
    if pieces and pieces[0][0] == "video":
        v = pieces[0][3]
        f0 = math.ceil((A0 - v["offset"]) * fps - 1e-6)
        A0 = v["offset"] + f0 / fps
        pieces = media.pieces_for(videos, A0, A1)
    total = int(round((A1 - A0) * fps))
    if total < 2:
        raise RuntimeError("take is too short")
    A1 = A0 + total / fps
    cut_audio(audio, A0, A1 - A0, wav)

    # ---------------------------------------------------------------- document
    seq_uuid = "{" + str(uuid.uuid4()) + "}"
    root = ET.Element("mlt", LC_NUMERIC="C", producer="main_bin", version="7.22.0")
    ET.SubElement(root, "profile", description=f"Takebooth {W}x{H} {float(fps):.2f} fps",
                  width=str(W), height=str(H), progressive="1",
                  sample_aspect_num="1", sample_aspect_den="1",
                  display_aspect_num=str(W // math.gcd(W, H)),
                  display_aspect_den=str(H // math.gcd(W, H)),
                  frame_rate_num=str(fps.numerator), frame_rate_den=str(fps.denominator),
                  colorspace="709")

    black = ET.SubElement(root, "producer", id="producer0")
    black.set("in", "0")
    black.set("out", str(total - 1))
    _prop(black, "length", 2147483647)
    _prop(black, "eof", "continue")
    _prop(black, "resource", "black")
    _prop(black, "aspect_ratio", 1)
    _prop(black, "mlt_service", "color")
    _prop(black, "kdenlive:playlistid", "black_track")
    _prop(black, "mlt_image_format", "rgba")
    _prop(black, "set.test_audio", 0)

    # bin ids: 2.. ; the sequence gets id 1
    used = sorted({p[3]["id"]: p[3] for p in pieces if p[0] == "video"}.values(),
                  key=lambda v: v["offset"])
    bin_clips = []           # (chain id, resource, length, kdenlive id)
    kid = 2
    vid_kid = {}
    for v in used:
        length = int(math.floor(v["duration"] * fps))
        resource = os.path.relpath(v["path"], edit_dir)
        bin_clips.append((f"chain{len(bin_clips)}", resource, length, kid))
        vid_kid[v["id"]] = (kid, resource, length)
        kid += 1
    wav_kid = kid
    bin_clips.append((f"chain{len(bin_clips)}", wav.name, total, wav_kid))
    n_chain = len(bin_clips)

    def next_chain():
        nonlocal n_chain
        n_chain += 1
        return f"chain{n_chain - 1}"

    # --- audio tracks: A2 (empty) then A1 (board audio)
    for name_ in ("playlist0", "playlist1"):
        ET.SubElement(root, "playlist", id=name_)
    _track_tractor(root, "tractor0", ["playlist0", "playlist1"], audio=True)
    cid = next_chain()
    _chain(root, cid, wav.name, total, wav_kid, test_audio=0, test_image=1)
    pl = ET.SubElement(root, "playlist", id="playlist2")
    e = ET.SubElement(pl, "entry", producer=cid)
    e.set("in", "0")
    e.set("out", str(total - 1))
    _prop(e, "kdenlive:id", wav_kid)
    ET.SubElement(root, "playlist", id="playlist3")
    _track_tractor(root, "tractor1", ["playlist2", "playlist3"], audio=True)

    # --- video tracks: V1 (camera) then V2 (empty)
    entries = []
    pos = 0
    for kind, s, e_, v in pieces:
        start = int(round((s - A0) * fps))
        length = int(round((e_ - s) * fps))
        if kind != "video" or length <= 0:
            continue
        k, resource, vlen = vid_kid[v["id"]]
        vin = int(round((s - v["offset"]) * fps))
        vin = max(0, min(vin, vlen - 1))
        length = min(length, vlen - vin, total - start)
        if length <= 0:
            continue
        cid = next_chain()
        _chain(root, cid, resource, vlen, k, test_audio=1, test_image=0)
        entries.append((start, cid, vin, length, k))
    pl = ET.SubElement(root, "playlist", id="playlist4")
    for start, cid, vin, length, k in entries:
        if start > pos:
            ET.SubElement(pl, "blank", length=str(start - pos))
        e = ET.SubElement(pl, "entry", producer=cid)
        e.set("in", str(vin))
        e.set("out", str(vin + length - 1))
        _prop(e, "kdenlive:id", k)
        pos = start + length
    ET.SubElement(root, "playlist", id="playlist5")
    _track_tractor(root, "tractor2", ["playlist4", "playlist5"], audio=False)
    ET.SubElement(root, "playlist", id="playlist6")
    ET.SubElement(root, "playlist", id="playlist7")
    _track_tractor(root, "tractor3", ["playlist6", "playlist7"], audio=False)

    # --- the sequence
    seq = ET.SubElement(root, "tractor", id="tractor4")
    seq.set("in", "0")
    seq.set("out", str(total - 1))
    for k_, v_ in [("kdenlive:duration", total), ("kdenlive:maxduration", total),
                   ("kdenlive:clipname", f"{take['song']} take {take['take_no']}"),
                   ("kdenlive:uuid", seq_uuid), ("kdenlive:producer_type", 17),
                   ("kdenlive:id", 1), ("kdenlive:folderid", 2),
                   ("kdenlive:sequenceproperties.activeTrack", 2),
                   ("kdenlive:sequenceproperties.audioChannels", 2),
                   ("kdenlive:sequenceproperties.audioTarget", 1),
                   ("kdenlive:sequenceproperties.documentuuid", seq_uuid),
                   ("kdenlive:sequenceproperties.hasAudio", 1),
                   ("kdenlive:sequenceproperties.hasVideo", 1),
                   ("kdenlive:sequenceproperties.position", 0),
                   ("kdenlive:sequenceproperties.tracks", 4),
                   ("kdenlive:sequenceproperties.tracksCount", 4),
                   ("kdenlive:sequenceproperties.videoTarget", 2),
                   ("kdenlive:sequenceproperties.zonein", 0),
                   ("kdenlive:sequenceproperties.zoneout", total),
                   ("kdenlive:sequenceproperties.groups", "[\n]\n"),
                   ("kdenlive:sequenceproperties.guides", "[\n]\n")]:
        _prop(seq, k_, v_)
    for p in ("producer0", "tractor0", "tractor1", "tractor2", "tractor3"):
        ET.SubElement(seq, "track", producer=p)
    for i, svc in ((1, "mix"), (2, "mix")):
        t = ET.SubElement(seq, "transition", id=f"transition{i - 1}")
        for k_, v_ in [("a_track", 0), ("b_track", i), ("mlt_service", svc), ("kdenlive_id", svc),
                       ("internal_added", 237), ("always_active", 1), ("accepts_blanks", 1),
                       ("sum", 1)]:
            _prop(t, k_, v_)
    for i in (3, 4):
        t = ET.SubElement(seq, "transition", id=f"transition{i - 1}")
        for k_, v_ in [("a_track", 0), ("b_track", i), ("compositing", 0), ("distort", 0),
                       ("rotate_center", 0), ("mlt_service", "qtblend"), ("always_active", 1),
                       ("internal_added", 237)]:
            _prop(t, k_, v_)

    # --- the project bin
    for cid, resource, length, k in bin_clips:
        _chain(root, cid, resource, length, k)
    mb = ET.SubElement(root, "playlist", id="main_bin")
    doc = {
        "kdenlive:folder.-1.2": "Sequences",
        "kdenlive:docproperties.activetimeline": seq_uuid,
        "kdenlive:docproperties.opensequences": seq_uuid,
        "kdenlive:docproperties.uuid": seq_uuid,
        "kdenlive:docproperties.compositing": 1,
        "kdenlive:docproperties.documentid": int(uuid.uuid4().int % 10 ** 13),
        "kdenlive:docproperties.enableproxy": 0,
        "kdenlive:docproperties.generateproxy": 0,
        "kdenlive:docproperties.kdenliveversion": "23.08.5",
        "kdenlive:docproperties.seekOffset": 30000,
        "kdenlive:docproperties.version": "1.1",
        "kdenlive:documentnotes": f"Made by Takebooth from {Path(sess['folder']).name}. "
                                  f"Slate: {take['slate'] or '-'}",
        "xml_retain": 1,
    }
    for k_, v_ in doc.items():
        _prop(mb, k_, v_)
    for cid, resource, length, k in bin_clips:
        e = ET.SubElement(mb, "entry", producer=cid)
        e.set("in", "0")
        e.set("out", str(length - 1))
    e = ET.SubElement(mb, "entry", producer="tractor4")
    e.set("in", "0")
    e.set("out", str(total - 1))

    top = ET.SubElement(root, "tractor", id="tractor5")
    top.set("in", "0")
    top.set("out", str(total - 1))
    _prop(top, "kdenlive:projectTractor", 1)
    t = ET.SubElement(top, "track", producer="tractor4")
    t.set("in", "0")
    t.set("out", str(total - 1))

    ET.indent(root, " ")
    tmp = proj.with_suffix(".kdenlive.part")
    ET.ElementTree(root).write(tmp, encoding="utf-8", xml_declaration=True)
    os.replace(tmp, proj)
    db.update("takes", take_id, kdenlive=str(proj))
    return proj
