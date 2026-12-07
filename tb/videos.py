"""The videos made from a take.

The take is the master recording; each video is a cut of it, like a sub-mix: its own format,
start and end, and crop window. A queued take (a release) renders all of its videos.

Takes and posts keep them as a JSON list in a `videos` column. Each video is
  {"format": "youtube" | "reel" | "instagram", "start": s, "end": s,
   "crop_x": 0-1, "crop_y": 0-1, "zoom": 1-4, "caption": None or text[, "file": path]}
with start/end in seconds into the take, crop_x/crop_y placing the crop window (0 = left/top,
1 = right/bottom), and caption None meaning the release's shared caption. Rows from before
hold a full version in full_in/full_out and vertical clips in `clips` (or one in
clip_in/clip_out); they are read as a YouTube video followed by Reels."""
import json
import math

FORMATS = {   # label, output aspect ratio (width / height)
    "youtube": ("YouTube", 16 / 9),
    "reel": ("Reel", 9 / 16),
    "instagram": ("Instagram", 4 / 5),
}
MAX_VIDEOS = 12
MAX_ZOOM = 4.0
MAX_CAPTION = 5000


def video(fmt, start, end, crop_x=0.5, crop_y=0.5, zoom=1.0, caption=None, file=None):
    v = {"format": fmt, "start": start, "end": end, "crop_x": crop_x, "crop_y": crop_y,
         "zoom": zoom, "caption": caption}
    if file:
        v["file"] = file
    return v


def master(start, end):
    """What a newly analyzed take starts with: a YouTube copy of the whole take."""
    return [video("youtube", start, end)]


def _legacy_clips(row):
    if row.get("clips") is not None:
        return json.loads(row["clips"])
    if row.get("clip_in") is None or row.get("clip_out") is None:
        return []
    clip = {"clip_in": row["clip_in"], "clip_out": row["clip_out"], "crop_x": row.get("crop_x")}
    if row.get("vertical_file"):
        clip["file"] = row["vertical_file"]
    return [clip]


def of(row):
    """The videos of a take or post row."""
    if row.get("videos") is not None:
        return json.loads(row["videos"])
    out = []
    if row.get("full_in") is not None and row.get("full_out") is not None:
        out.append(video("youtube", row["full_in"], row["full_out"], file=row.get("youtube_file")))
    for c in _legacy_clips(row):
        out.append(video("reel", c["clip_in"], c["clip_out"],
                         crop_x=0.5 if c.get("crop_x") is None else c["crop_x"], file=c.get("file")))
    return out


def clean(videos, length):
    """Videos sent by the page, checked against the take's length; raises ValueError."""
    if not isinstance(videos, list):
        raise ValueError("Videos must be a list.")
    if len(videos) > MAX_VIDEOS:
        raise ValueError(f"A take can have at most {MAX_VIDEOS} videos.")
    out = []
    for n, v in enumerate(videos, 1):
        if not isinstance(v, dict) or v.get("format") not in FORMATS:
            raise ValueError(f"Video {n} needs a format: YouTube, Reel or Instagram.")
        try:
            start, end = float(v["start"]), float(v["end"])
            crop_x, crop_y = float(v.get("crop_x", 0.5)), float(v.get("crop_y", 0.5))
            zoom = float(v.get("zoom", 1.0))
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Video {n} needs a start and an end time.") from None
        if not all(math.isfinite(x) for x in (start, end, crop_x, crop_y, zoom)):
            raise ValueError(f"Video {n} has an invalid number.")
        if not 0 <= start < end <= length + 0.05:
            raise ValueError(f"Video {n} must end after it starts, within the take "
                             f"(0 to {length:.1f} s).")
        caption = v.get("caption")
        if caption is not None and (not isinstance(caption, str) or len(caption) > MAX_CAPTION):
            raise ValueError(f"Video {n}'s caption must be text of at most {MAX_CAPTION} characters.")
        out.append(video(v["format"], round(start, 2), round(min(end, length), 2),
                         crop_x=round(min(max(crop_x, 0.0), 1.0), 3),
                         crop_y=round(min(max(crop_y, 0.0), 1.0), 3),
                         zoom=round(min(max(zoom, 1.0), MAX_ZOOM), 2), caption=caption))
    return out


def public(row):
    """A take or post row for the page: videos listed, rendered file paths left out."""
    return {**row, "videos": [{k: x for k, x in v.items() if k != "file"} | {"ready": "file" in v}
                              for v in of(row)]}


def name(videos, i):
    """"YouTube", or "Reel 2" when there is more than one of that format."""
    fmt = videos[i]["format"]
    same = [j for j, v in enumerate(videos) if v["format"] == fmt]
    label = FORMATS[fmt][0]
    return label if len(same) == 1 else f"{label} {same.index(i) + 1}"


def span(videos):
    """(earliest start, latest end) over the videos, or None if there are none."""
    if not videos:
        return None
    return min(v["start"] for v in videos), max(v["end"] for v in videos)


def crop_box(W, H, ratio, crop_x=0.5, crop_y=0.5, zoom=1.0):
    """The source rectangle (w, h, x, y) for an output of the given aspect ratio: the largest
    one that fits the W x H frame, shrunk by zoom, placed by crop_x/crop_y. Even numbers."""
    if W / H > ratio:
        cw, ch = H * ratio, float(H)
    else:
        cw, ch = float(W), W / ratio
    zoom = max(zoom, 1.0)
    cw, ch = int(cw / zoom) // 2 * 2, int(ch / zoom) // 2 * 2
    cx = int((W - cw) * min(max(crop_x, 0.0), 1.0)) // 2 * 2
    cy = int((H - ch) * min(max(crop_y, 0.0), 1.0)) // 2 * 2
    return cw, ch, cx, cy
