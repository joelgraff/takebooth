"""Weekly release slots (laptop's local time)."""
from datetime import datetime, timedelta

from . import db

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
FMT = "%Y-%m-%dT%H:%M"


def slot_times(cfg, start):
    wd = DAYS.index(cfg["schedule"]["weekday"].strip().lower()[:3])
    hh, mm = (int(x) for x in cfg["schedule"]["time"].split(":"))
    d = start.replace(hour=hh, minute=mm, second=0, microsecond=0)
    d += timedelta(days=(wd - d.weekday()) % 7)
    if d <= start:
        d += timedelta(days=7)
    while True:
        yield d
        d += timedelta(days=7)


def next_free_slot(cfg, after=None):
    taken = {r["slot"] for r in db.rows(
        "SELECT slot FROM posts WHERE status NOT IN ('published')")}
    last_pub = db.row("SELECT MAX(slot) AS s FROM posts WHERE status='published'")["s"]
    start = datetime.now() + timedelta(hours=1)
    if last_pub:
        start = max(start, datetime.strptime(last_pub, FMT))
    for d in slot_times(cfg, start):
        s = d.strftime(FMT)
        if s not in taken:
            return s


def is_due(slot):
    return datetime.strptime(slot, FMT) <= datetime.now()
