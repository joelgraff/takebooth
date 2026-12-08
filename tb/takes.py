"""Takes made by hand: from a stretch of a recording no take covers, or by splitting one.

Times here are seconds into the take's audio file (a_start / a_end), except a split point and
a take's videos, which count from the take's own start."""
import json
import os

from . import db, media, videos

MIN_GAP = 20.0      # shorter stretches between takes are slates and pauses, not missed takes
MIN_TAKE = 1.0


def renumber(session_id):
    """Number the session's takes in recording order, and each song's takes too, unless a
    take of that song was numbered from its spoken slate."""
    takes = db.rows("SELECT id, song, slate FROM takes WHERE session_id=? ORDER BY audio_id, a_start",
                    session_id)
    slated = {t["song"] for t in takes if t["slate"]}
    counts = {}
    for n, t in enumerate(takes, 1):
        vals = {"idx": n}
        if t["song"] not in slated:
            counts[t["song"]] = vals["take_no"] = counts.get(t["song"], 0) + 1
        db.update("takes", t["id"], **vals)


def _occupied(audio_id, skip=None):
    return sorted((t["a_start"], t["a_end"]) for t in db.rows(
        "SELECT id, a_start, a_end FROM takes WHERE audio_id=?", audio_id) if t["id"] != skip)


def gaps(session_id, min_len=MIN_GAP):
    """Stretches of the session's recordings that no take covers:
    [{"audio_id", "recording" (1-based), "start", "end", "coverage"}]."""
    out = []
    audios = db.rows("SELECT * FROM audios WHERE session_id=? ORDER BY id", session_id)
    for n, a in enumerate(audios, 1):
        taken = _occupied(a["id"])
        if not taken:
            continue        # a camera file nobody split into takes is not a recording to mark
        cams = db.rows("SELECT * FROM videos WHERE audio_id=?", a["id"])
        edge = 0.0
        for s, e in taken + [(a["duration"], a["duration"])]:
            if s - edge >= min_len:
                out.append({"audio_id": a["id"], "recording": n, "start": round(edge, 2),
                            "end": round(s, 2),
                            "coverage": round(media.coverage(cams, edge, s), 3)})
            edge = max(edge, e)
    return out


def _next_take_no(session_id, song):
    r = db.row("SELECT MAX(take_no) AS n FROM takes WHERE session_id=? AND song=?",
               session_id, song)
    return (r["n"] or 0) + 1


def _blocked(tid):
    return db.row("SELECT 1 FROM posts WHERE take_id=? AND status!='published'", tid)


def add(session_id, audio_id, a_start, a_end, cfg, song=None):
    """A new take over a stretch no take covers. Returns its id; raises ValueError."""
    audio = db.row("SELECT * FROM audios WHERE id=? AND session_id=?", audio_id, session_id)
    if not audio:
        raise LookupError("No such recording in this session.")
    try:
        a_start, a_end = float(a_start), float(a_end)
    except (TypeError, ValueError):
        raise ValueError("Start and end must be numbers.") from None
    a_start, a_end = max(0.0, a_start), min(audio["duration"], a_end)
    if not a_end - a_start >= MIN_TAKE:
        raise ValueError(f"A take must be at least {MIN_TAKE:g} second long.")
    if any(s < a_end - 0.01 and a_start < e - 0.01 for s, e in _occupied(audio_id)):
        raise ValueError("That overlaps a take already there.")
    before = db.row("SELECT * FROM takes WHERE audio_id=? AND a_end<=? ORDER BY a_end DESC",
                    audio_id, a_start + 0.01)
    after = db.row("SELECT * FROM takes WHERE audio_id=? AND a_start>=? ORDER BY a_start",
                   audio_id, a_end - 0.01)
    song = str(song or "").strip()[:200] or (before or after or {}).get("song") or "Untitled"
    near = before or after or {}
    length = round(a_end - a_start, 2)
    cams = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", audio_id), near)
    tid = db.insert("takes", session_id=session_id, audio_id=audio_id, idx=0, song=song,
                    take_no=_next_take_no(session_id, song), slate="",
                    a_start=round(a_start, 2), a_end=round(a_end, 2), full_in=0, full_out=length,
                    videos=json.dumps(videos.master(0, length)),
                    caption=cfg["caption"]["template"].format(song=song),
                    coverage=media.coverage(cams, a_start, a_end),
                    # the camera correction found from the nearest take's chirp still applies
                    sync_video_id=near.get("sync_video_id"), sync_delta=near.get("sync_delta"))
    renumber(session_id)
    return tid


def _drop_proxy(take):
    if take["proxy"] and os.path.exists(take["proxy"]):
        os.unlink(take["proxy"])
    db.update("takes", take["id"], proxy=None)


def split(tid, at):
    """Split a take at `at` seconds into it; the second part becomes a new take, with the
    videos that start after the split. Returns the new take's id; raises ValueError."""
    t = db.row("SELECT * FROM takes WHERE id=?", tid)
    if not t:
        raise LookupError("No such take.")
    if _blocked(tid):
        raise ValueError("This take is in the release queue. Remove it from the queue first.")
    length = t["a_end"] - t["a_start"]
    try:
        at = round(float(at), 2)
    except (TypeError, ValueError):
        raise ValueError("The split point must be a number of seconds.") from None
    if not MIN_TAKE <= at <= length - MIN_TAKE:
        raise ValueError(f"Split at least {MIN_TAKE:g} second from either end of the take.")
    first, second = [], []
    for v in videos.of(t):
        if v["start"] < at:
            if min(v["end"], at) - v["start"] >= 0.5:
                first.append({**v, "end": min(v["end"], at)})
        else:
            second.append({**v, "start": v["start"] - at, "end": v["end"] - at})
    first = [{k: x for k, x in v.items() if k != "file"} for v in first] or videos.master(0, at)
    second = ([{k: x for k, x in v.items() if k != "file"} for v in second]
              or videos.master(0, round(length - at, 2)))
    cams = media.for_take(db.rows("SELECT * FROM videos WHERE audio_id=?", t["audio_id"]), t)
    mid = t["a_start"] + at
    _drop_proxy(t)
    db.update("takes", tid, a_end=mid, videos=json.dumps(first),
              full_in=videos.span(first)[0], full_out=videos.span(first)[1],
              coverage=media.coverage(cams, t["a_start"], mid))
    new = db.insert("takes", session_id=t["session_id"], audio_id=t["audio_id"], idx=0,
                    song=t["song"], take_no=_next_take_no(t["session_id"], t["song"]), slate="",
                    a_start=mid, a_end=t["a_end"], videos=json.dumps(second),
                    full_in=videos.span(second)[0], full_out=videos.span(second)[1],
                    caption=t["caption"], coverage=media.coverage(cams, mid, t["a_end"]),
                    sync_video_id=t["sync_video_id"], sync_delta=t["sync_delta"],
                    status="rejected" if t["status"] == "rejected" else "new")
    renumber(t["session_id"])
    return new


def remove(tid):
    """Delete a take, leaving its stretch of the recording free to mark again."""
    t = db.row("SELECT * FROM takes WHERE id=?", tid)
    if not t:
        raise LookupError("No such take.")
    if db.row("SELECT 1 FROM posts WHERE take_id=?", tid):
        raise ValueError("This take has been queued or posted, so it can't be deleted.")
    _drop_proxy(t)
    db.execute("DELETE FROM takes WHERE id=?", tid)
    renumber(t["session_id"])
