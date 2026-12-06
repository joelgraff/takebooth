#!/usr/bin/env python3
"""Takebooth - weekly piano recording pipeline.

  takebooth.py serve          run the review page (and the background worker/scheduler)
  takebooth.py scan           register new session folders in the inbox
  takebooth.py ingest DIR     analyze one folder now, in the foreground
  takebooth.py kdenlive DIR   (re)make Kdenlive projects for every take in an analyzed folder
"""
import argparse
import socket
import sys

from tb import analyze, config, db, kdenlive, worker


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "localhost"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="serve",
                    choices=["serve", "scan", "ingest", "kdenlive"])
    ap.add_argument("path", nargs="?")
    a = ap.parse_args()

    cfg = config.load()
    db.init(cfg.db_path)

    if a.cmd == "serve":
        from tb.web import create_app
        worker.start(cfg)
        host, port = cfg["server"]["host"], int(cfg["server"]["port"])
        print(f"Takebooth: open http://{lan_ip()}:{port} on a phone on this network")
        print(f"Inbox: {cfg.inbox}")
        create_app(cfg).run(host=host, port=port, threaded=True)
    elif a.cmd == "scan":
        print(f"{worker.scan_inbox(cfg)} new session(s) moved to {cfg.projects}; "
              "the server analyzes them (run scan again if a folder was still settling).")
    elif a.cmd == "ingest":
        if not a.path:
            sys.exit("usage: takebooth.py ingest FOLDER")
        from pathlib import Path
        folder = str(Path(a.path).resolve())
        row = db.row("SELECT id FROM sessions WHERE folder=?", folder)
        sid = row["id"] if row else db.insert("sessions", name=Path(folder).name, folder=folder,
                                                  status="analyzing", created=db.now())
        n = analyze.ingest(sid, cfg, progress=print)
        db.update("sessions", sid, status="ready", message=f"{n} takes")
        for t in db.rows("SELECT * FROM takes WHERE session_id=? ORDER BY idx", sid):
            print(f"  {analyze.fmt(t['a_start'])}  {t['song']} - take {t['take_no']}"
                  f"  ({t['full_out'] - t['full_in']:.0f}s)  \"{t['slate']}\"")
    elif a.cmd == "kdenlive":
        from pathlib import Path
        row = db.row("SELECT id FROM sessions WHERE folder=?", str(Path(a.path or ".").resolve()))
        if not row:
            sys.exit("That folder hasn't been analyzed yet (run: takebooth.py ingest FOLDER)")
        for t in db.rows("SELECT id FROM takes WHERE session_id=? ORDER BY idx", row["id"]):
            print(kdenlive.write_project(t["id"], cfg))

if __name__ == "__main__":
    main()
