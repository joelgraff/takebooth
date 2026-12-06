"""Publish the vertical clip as a Reel to Instagram and to a Facebook Page (Graph API).

Uses Facebook Login for Business tokens:
  page_token  - long-lived Page access token (pages_manage_posts, pages_read_engagement,
                pages_show_list, instagram_basic, instagram_content_publish)
  ig_token    - optional separate token for Instagram calls (defaults to page_token)
"""
import os
import time

import requests

from . import db

GRAPH = "https://graph.facebook.com"
RUPLOAD = "https://rupload.facebook.com"


class MetaError(RuntimeError):
    pass


def _check(r):
    try:
        j = r.json()
    except ValueError:
        raise MetaError(f"HTTP {r.status_code}: {r.text[:300]}")
    if r.status_code >= 400 or "error" in j:
        e = j.get("error", {})
        raise MetaError(e.get("error_user_msg") or e.get("message") or str(j)[:300])
    return j


def _cfg(cfg):
    m = cfg["meta"]
    if not (m["enabled"] and m["page_token"]):
        raise MetaError("Instagram/Facebook posting is not set up in config.toml")
    return m, m["graph_version"], m["page_token"], (m["ig_token"] or m["page_token"])


def post_instagram(cfg, video_file, caption, log=print):
    m, ver, _, tok = _cfg(cfg)
    ig = m["ig_user_id"]
    r = requests.post(f"{GRAPH}/{ver}/{ig}/media", timeout=60, data={
        "media_type": "REELS", "upload_type": "resumable", "caption": caption,
        "share_to_feed": "true" if m["share_to_feed"] else "false", "access_token": tok})
    cont = _check(r)
    cid = cont["id"]
    uri = cont.get("uri") or f"{RUPLOAD}/ig-api-upload/{ver}/{cid}"
    log("Instagram: uploading")
    size = os.path.getsize(video_file)
    with open(video_file, "rb") as f:
        r = requests.post(uri, data=f, timeout=1800, headers={
            "Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)})
    _check(r)
    log("Instagram: processing")
    for _ in range(120):                       # up to ~10 minutes
        st = _check(requests.get(f"{GRAPH}/{ver}/{cid}", timeout=30, params={
            "fields": "status_code,status", "access_token": tok}))
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise MetaError(f"Instagram processing failed: {st.get('status')}")
        time.sleep(5)
    else:
        raise MetaError("Instagram processing timed out")
    pub = _check(requests.post(f"{GRAPH}/{ver}/{ig}/media_publish", timeout=60, data={
        "creation_id": cid, "access_token": tok}))
    return pub["id"]


def post_facebook(cfg, video_file, caption, log=print):
    m, ver, tok, _ = _cfg(cfg)
    page = m["page_id"]
    start = _check(requests.post(f"{GRAPH}/{ver}/{page}/video_reels", timeout=60, data={
        "upload_phase": "start", "access_token": tok}))
    vid = start["video_id"]
    url = start.get("upload_url") or f"{RUPLOAD}/video-upload/{ver}/{vid}"
    log("Facebook: uploading")
    size = os.path.getsize(video_file)
    with open(video_file, "rb") as f:
        _check(requests.post(url, data=f, timeout=1800, headers={
            "Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)}))
    _check(requests.post(f"{GRAPH}/{ver}/{page}/video_reels", timeout=60, data={
        "video_id": vid, "upload_phase": "finish", "video_state": "PUBLISHED",
        "description": caption, "access_token": tok}))
    return vid


def publish_post(post_id, cfg, log=print):
    """Post whatever hasn't been posted yet. Raises on failure (ids already saved stay saved)."""
    m = cfg["meta"]
    p = db.row("SELECT * FROM posts WHERE id=?", post_id)
    if m["post_instagram"] and not p["ig_media_id"]:
        mid = post_instagram(cfg, p["vertical_file"], p["caption"] or "", log)
        db.update("posts", post_id, ig_media_id=mid)
    if m["post_facebook"] and not p["fb_video_id"]:
        vid = post_facebook(cfg, p["vertical_file"], p["caption"] or "", log)
        db.update("posts", post_id, fb_video_id=vid)
    db.update("posts", post_id, status="published", error="", published_at=db.now())


def publish_due(cfg, log=print):
    """Publish every ready post whose slot has passed. Safe to call repeatedly."""
    from .schedule import is_due
    if not cfg["meta"]["enabled"]:
        return 0
    n = 0
    for p in db.rows("SELECT * FROM posts WHERE status='ready' ORDER BY slot"):
        if not is_due(p["slot"]):
            continue
        _, changed = db.execute(
            "UPDATE posts SET status='publishing' WHERE id=? AND status='ready'", p["id"])
        if not changed:
            continue
        try:
            publish_post(p["id"], cfg, log)
            n += 1
        except Exception as e:     # keep going; the page shows the error and a Retry button
            db.update("posts", p["id"], status="failed", error=str(e)[:500])
    return n


def check(cfg):
    m, ver, ptok, itok = _cfg(cfg)
    out = {}
    if m["post_facebook"]:
        out["facebook_page"] = _check(requests.get(f"{GRAPH}/{ver}/{m['page_id']}", timeout=30,
                                                   params={"fields": "name", "access_token": ptok}))["name"]
    if m["post_instagram"]:
        out["instagram"] = _check(requests.get(f"{GRAPH}/{ver}/{m['ig_user_id']}", timeout=30,
                                               params={"fields": "username", "access_token": itok}))["username"]
    return out
