"""Takes made by hand, and recordings added to a session later."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tb import analyze, config, db, recording, takes, videos, web


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.d = Path(self.dir.name)
        self.cfg = config.Config(config._merge(config.DEFAULTS, {"data_dir": str(self.d)}))
        db.init(self.d / "takebooth.db")
        self.folder = self.d / "projects" / "Nocturne"
        self.folder.mkdir(parents=True)
        self.sid = db.insert("sessions", name="Nocturne", folder=str(self.folder), status="ready")
        self.aid = db.insert("audios", session_id=self.sid, path=str(self.folder / "a.wav"),
                             duration=100.0, channel="L")
        db.insert("videos", session_id=self.sid, audio_id=self.aid, path=str(self.folder / "c.mp4"),
                  duration=90.0, offset=0.0, confidence=1.0, width=1920, height=1080, fps="30/1")

    def tearDown(self):
        self.dir.cleanup()

    def take(self, a0, a1, song="Nocturne", n=1, vids=None, **kw):
        return db.insert("takes", session_id=self.sid, audio_id=self.aid, idx=0, song=song,
                         take_no=n, a_start=a0, a_end=a1, full_in=0, full_out=a1 - a0,
                         videos=json.dumps(vids or videos.master(0, a1 - a0)), coverage=1.0,
                         status="new", **kw)


class GapsTest(Base):
    def test_stretches_between_takes(self):
        self.take(25, 40)
        self.take(42, 60, n=2)
        got = takes.gaps(self.sid)
        # the 2 s pause between the takes is too short to be a missed take
        self.assertEqual([(g["start"], g["end"]) for g in got], [(0, 25), (60, 100)])
        self.assertAlmostEqual(got[1]["coverage"], 0.75)   # the camera stopped at 90 s

    def test_a_recording_with_no_takes_has_no_gaps(self):
        self.assertEqual(takes.gaps(self.sid), [])


class AddTest(Base):
    def test_take_from_a_gap(self):
        self.take(10, 30, sync_video_id=1, sync_delta=0.2)
        tid = takes.add(self.sid, self.aid, 40, 70, self.cfg)
        t = db.row("SELECT * FROM takes WHERE id=?", tid)
        self.assertEqual((t["song"], t["take_no"], t["idx"]), ("Nocturne", 2, 2))
        self.assertEqual(videos.of(t)[0]["end"], 30)
        self.assertEqual(t["sync_delta"], 0.2)       # the nearest take's camera correction

    def test_overlaps_and_bad_spans_are_refused(self):
        self.take(10, 30)
        for a0, a1 in ((25, 40), (5, 15), (0, 100), (50, 50.5), ("x", 3)):
            with self.assertRaises(ValueError, msg=(a0, a1)):
                takes.add(self.sid, self.aid, a0, a1, self.cfg)
        with self.assertRaises(LookupError):
            takes.add(self.sid, 999, 40, 50, self.cfg)

    def test_takes_are_numbered_in_recording_order(self):
        late = self.take(50, 80)
        tid = takes.add(self.sid, self.aid, 5, 40, self.cfg)
        got = {t["id"]: (t["idx"], t["take_no"]) for t in db.rows("SELECT * FROM takes")}
        self.assertEqual((got[tid], got[late]), ((1, 1), (2, 2)))

    def test_slated_take_numbers_are_kept(self):
        late = self.take(50, 80, n=3, slate="Nocturne take three")
        tid = takes.add(self.sid, self.aid, 5, 40, self.cfg)
        got = {t["id"]: (t["idx"], t["take_no"]) for t in db.rows("SELECT * FROM takes")}
        self.assertEqual((got[tid], got[late]), ((1, 4), (2, 3)))


class SplitTest(Base):
    def test_videos_go_with_the_part_they_start_in(self):
        tid = self.take(10, 70, vids=[videos.video("youtube", 2, 55),
                                      videos.video("reel", 40, 50, caption="hi")])
        new = takes.split(tid, 30)
        a, b = (db.row("SELECT * FROM takes WHERE id=?", i) for i in (tid, new))
        self.assertEqual((a["a_start"], a["a_end"], b["a_start"], b["a_end"]), (10, 40, 40, 70))
        self.assertEqual([(v["format"], v["start"], v["end"]) for v in videos.of(a)],
                         [("youtube", 2, 30)])
        self.assertEqual([(v["format"], v["start"], v["end"], v["caption"]) for v in videos.of(b)],
                         [("reel", 10, 20, "hi")])
        self.assertEqual((a["full_in"], a["full_out"], b["take_no"], b["idx"]), (2, 30, 2, 2))

    def test_a_part_left_with_no_video_gets_a_youtube_one(self):
        tid = self.take(0, 40, vids=[videos.video("youtube", 1, 10)])
        new = takes.split(tid, 20)
        self.assertEqual([(v["format"], v["start"], v["end"])
                          for v in videos.of(db.row("SELECT * FROM takes WHERE id=?", new))],
                         [("youtube", 0, 20)])

    def test_refused_near_the_ends_or_while_queued(self):
        tid = self.take(0, 40)
        for at in (0.5, 39.5, None):
            with self.assertRaises(ValueError):
                takes.split(tid, at)
        db.insert("posts", take_id=tid, status="ready")
        with self.assertRaisesRegex(ValueError, "queue"):
            takes.split(tid, 20)


class RemoveTest(Base):
    def test_delete_frees_the_stretch(self):
        tid = self.take(10, 30)
        self.take(40, 100, n=2)
        takes.remove(tid)
        self.assertEqual([(g["start"], g["end"]) for g in takes.gaps(self.sid)], [(0, 40)])

    def test_posted_takes_stay(self):
        tid = self.take(10, 30)
        db.insert("posts", take_id=tid, status="published")
        with self.assertRaises(ValueError):
            takes.remove(tid)


class RoutesTest(Base):
    def test_routes_queue_previews(self):
        client = web.create_app(self.cfg).test_client()
        tid = self.take(10, 60)
        with mock.patch("tb.worker.add") as add:
            r = client.post(f"/api/sessions/{self.sid}/takes", json={"audio_id": self.aid,
                                                                     "start": 70, "end": 90})
            self.assertEqual(r.status_code, 200)
            r = client.post(f"/api/takes/{tid}/split", json={"at": 20})
            self.assertEqual(r.status_code, 200)
            self.assertEqual([c.args[0] for c in add.call_args_list], ["proxy"] * 3)
        self.assertEqual(client.post(f"/api/sessions/{self.sid}/takes",
                                     json={"audio_id": self.aid, "start": 15, "end": 25}).status_code, 400)
        self.assertEqual(client.delete(f"/api/takes/{tid}").status_code, 200)
        self.assertEqual(client.delete(f"/api/takes/{tid}").status_code, 404)
        self.assertEqual([(g["start"], g["end"]) for g in client.get(f"/api/sessions/{self.sid}/gaps").get_json()],
                         [(0, 30)])


class AddedRecordingTest(Base):
    def more(self, n, *names):
        d = self.folder / f"takebooth-more-{n}"
        d.mkdir()
        for name in names:
            (d / name).write_bytes(b"x")
        return d

    def test_recordings_in_the_order_added(self):
        (self.folder / "a.wav").write_bytes(b"x")
        (self.folder / "c.mp4").write_bytes(b"x")
        (self.folder / "ffmpeg.log").write_bytes(b"x")
        self.more(10, "takebooth-audio.wav")
        self.more(2, "takebooth-audio.wav", "cam.mov")
        units = analyze.recordings(self.folder)
        self.assertEqual([d.name for d, _ in units], ["Nocturne", "takebooth-more-2", "takebooth-more-10"])
        self.assertEqual([p.name for p in units[0][1]], ["a.wav", "c.mp4"])
        self.assertEqual([p.name for p in units[1][1]], ["cam.mov", "takebooth-audio.wav"])

    def test_only_new_recordings_are_analyzed_after_the_takes_there(self):
        (self.folder / "a.wav").write_bytes(b"x")
        old = self.take(10, 30, n=3)
        db.update("takes", old, idx=1, caption="my edit")
        new = self.more(2, "takebooth-audio.wav", "cam.mov")
        seen = []

        def fake(session_id, cfg, folder, files, idx, counts, shared, progress):
            seen.append((folder.name, idx, dict(counts)))
            return idx

        with mock.patch.object(analyze, "_ingest_recording", side_effect=fake), \
                mock.patch.object(analyze, "make_proxy"):
            analyze.ingest(self.sid, self.cfg, only_new=True)
            self.assertEqual(seen, [("takebooth-more-2", 1, {"Nocturne": 3})])
            # once analyzed, it isn't again
            db.insert("audios", session_id=self.sid, path=str(new / "takebooth-audio.wav"),
                      duration=5.0, channel="L")
            seen.clear()
            analyze.ingest(self.sid, self.cfg, only_new=True)
            self.assertEqual(seen, [])
        self.assertEqual(db.row("SELECT caption FROM takes WHERE id=?", old)["caption"], "my edit")

    def test_a_failed_recording_leaves_nothing_behind(self):
        new = self.more(2, "takebooth-audio.wav")

        def fail(session_id, cfg, folder, files, *rest):
            db.insert("audios", session_id=session_id, path=str(files[0]), duration=5.0)
            raise RuntimeError("bad file")

        with mock.patch.object(analyze, "_ingest_recording", side_effect=fail):
            with self.assertRaises(RuntimeError):
                analyze.ingest(self.sid, self.cfg, only_new=True)
        self.assertIsNone(db.row("SELECT 1 FROM audios WHERE path=?", str(new / "takebooth-audio.wav")))

    def test_start_into_a_session(self):
        sess = db.row("SELECT * FROM sessions WHERE id=?", self.sid)
        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch("tb.recording.subprocess.Popen", return_value=proc), \
                mock.patch("tb.recording.time.sleep"):
            try:
                got = recording.start(self.cfg, "typed-name", "Nocturne", sess)
            finally:
                recording._current = None
        self.assertEqual((got["name"], got["into"]["id"]), ("Nocturne-more", self.sid))

    def test_import_into_a_session(self):
        staged = self.d / "recordings" / "Nocturne-more"
        staged.mkdir(parents=True)
        (staged / "cam.mov").write_bytes(b"x")
        self.more(2)
        sess = db.row("SELECT * FROM sessions WHERE id=?", self.sid)
        recording._current = {"stopped": True, "folder": staged, "name": "Nocturne-more",
                              "into": {k: sess[k] for k in ("id", "name", "folder")}}
        try:
            got = recording.import_session(self.cfg)
        finally:
            recording._current = None
        self.assertEqual(got["session"], self.sid)
        self.assertTrue((self.folder / "takebooth-more-3" / "cam.mov").is_file())


if __name__ == "__main__":
    unittest.main()
