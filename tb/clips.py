"""Vertical clips cut from a take, each with its own start, end and framing.

Takes and posts keep their clips as a JSON list in a `clips` column. Rows from before
multiple clips hold a single clip in clip_in / clip_out / crop_x (and vertical_file)."""
import json
import math

MAX_CLIPS = 10


def of(row):
    """The clips of a take or post row: [{"clip_in", "clip_out", "crop_x"[, "file"]}]."""
    if row.get("clips") is not None:
        return json.loads(row["clips"])
    if row.get("clip_in") is None or row.get("clip_out") is None:
        return []
    clip = {"clip_in": row["clip_in"], "clip_out": row["clip_out"],
            "crop_x": 0.5 if row.get("crop_x") is None else row["crop_x"]}
    if row.get("vertical_file"):
        clip["file"] = row["vertical_file"]
    return [clip]


def clean(clips, length):
    """Clips sent by the page, checked against the take's length; raises ValueError."""
    if not isinstance(clips, list):
        raise ValueError("Clips must be a list.")
    if len(clips) > MAX_CLIPS:
        raise ValueError(f"A take can have at most {MAX_CLIPS} vertical clips.")
    out = []
    for n, c in enumerate(clips, 1):
        try:
            start, end, crop = (float(c[k]) for k in ("clip_in", "clip_out", "crop_x"))
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Clip {n} needs a start, an end and a framing.") from None
        if not all(math.isfinite(v) for v in (start, end, crop)):
            raise ValueError(f"Clip {n} has an invalid time.")
        if not 0 <= start < end <= length + 0.05:
            raise ValueError(f"Clip {n} must end after it starts, within the take "
                             f"(0 to {length:.1f} s).")
        out.append({"clip_in": round(start, 2), "clip_out": round(min(end, length), 2),
                    "crop_x": round(min(max(crop, 0.0), 1.0), 3)})
    return out


def public(row):
    """A take or post row for the page: clips listed, rendered file paths left out."""
    return {**row, "clips": [{k: v for k, v in c.items() if k != "file"} | {"ready": "file" in c}
                             for c in of(row)]}
