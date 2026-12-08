"""Captions per platform: the release's shared description plus that platform's tag line.

The tag lines are set once on the release-queue page (stored in the settings table; the
defaults come from [caption.tags] in the config). Composing leaves out any hashtag the
description already has, so older captions with hashtags in them don't double up."""
import json
import re

from . import db

PLATFORMS = {"youtube": "YouTube", "instagram": "Instagram", "facebook": "Facebook",
             "tiktok": "TikTok"}
# Instagram allows 5 hashtags per post or reel since December 2025 (comments count too).
# YouTube ignores every hashtag on a video when there are too many; guides say keep under 15.
LIMITS = {"instagram": 5, "youtube": 15}
MAX_LINE = 500
HASHTAG = re.compile(r"#\w+")


def count(text):
    return len(HASHTAG.findall(text or ""))


def tags(cfg):
    """The tag line for each platform."""
    lines = {p: cfg["caption"]["tags"].get(p, "") for p in PLATFORMS}
    row = db.row("SELECT value FROM settings WHERE key='tags'")
    if row:
        lines.update({p: v for p, v in json.loads(row["value"]).items() if p in PLATFORMS})
    return lines


def save_tags(cfg, new):
    """Change some platforms' tag lines; raises ValueError for anything that isn't one."""
    if not isinstance(new, dict) or not new:
        raise ValueError("Send the tag lines to change, by platform.")
    for p, line in new.items():
        if p not in PLATFORMS:
            raise ValueError(f"Unknown platform: {p}.")
        if not isinstance(line, str) or len(line) > MAX_LINE:
            raise ValueError(f"{PLATFORMS[p]} tags must be text of at most {MAX_LINE} characters.")
    lines = tags(cfg) | {p: " ".join(line.split()) for p, line in new.items()}
    db.execute("INSERT INTO settings (key, value) VALUES ('tags', ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", json.dumps(lines))
    return lines


def compose(description, tag_line):
    """The description, then the tag line without hashtags the description already has."""
    have = {t.lower() for t in HASHTAG.findall(description or "")}
    extra = [w for w in (tag_line or "").split()
             if not (HASHTAG.fullmatch(w) and w.lower() in have)]
    text = (description or "").rstrip()
    return f"{text}\n\n{' '.join(extra)}" if extra and text else text or " ".join(extra)


def for_post(description, lines):
    """{platform: {"text", "tags", "limit"}} for a release's description."""
    out = {}
    for p in PLATFORMS:
        text = compose(description, lines.get(p, ""))
        out[p] = {"text": text, "tags": count(text), "limit": LIMITS.get(p)}
    return out
