"""Several vertical clips per take: editing, queueing, rendering and downloading them."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tb import clips, config, db, media, render, web, worker


class ClipRowsTest(unittest.TestCase):
    def test_rows_from_before_multiple_clips_hold_one(self):
        row = {"clips": None, "clip_in": 1.0, "clip_out": 46.0, "crop_x": 0.3,
               "vertical_file": "/out/v.mp4"}
        self.assertEqual(clips.of(row), [{"clip_in": 1.0, "clip_out": 46.0, "crop_x": 0.3,
                                          "file": "/out/v.mp4"}])
        self.assertEqual(clips.of({"clips": "[]", "clip_in": 1.0, "clip_out": 46.0}), [])

    def test_page_sees_clips_without_file_paths(self):
        row = {"clips": json.dumps([{"clip_in": 0, "clip_out": 5, "crop_x": 0.5, "file": "/x.mp4"}])}
        self.assertEqual(clips.public(row)["clips"],
                         [{"clip_in": 0, "clip_out": 5, "crop_x": 0.5, "ready": True}])

    def test_clean_checks_each_clip(self):
        self.assertEqual(clips.clean([{"clip_in": "2", "clip_out": 9.999, "crop_x": 1.4, "ready": 0}], 60),
                         [{"clip_in": 2.0, "clip_out": 10.0, "crop_x": 1.0}])
        for bad in ([{"clip_in": 9, "clip_out": 2, "crop_x": 0.5}],
                    [{"clip_in": 0, "clip_out": 61, "crop_x": 0.5}],
                    [{"clip_in": 0, "crop_x": 0.5}],
                    [{"clip_in": float("nan"), "clip_out": 5, "crop_x": 0.5}],
                    [{"clip_in": 0, "clip_out": 5, "crop_x": 0.5}] * (clips.MAX_CLIPS + 1),
                    "not a list"):
            with self.assertRaises(ValueError):
                clips.clean(bad, 60)


class ClipFlowTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.cfg = config.Config(config._merge(config.DEFAULTS, {"data_dir": str(d)}))
        self.cfg.out.mkdir(parents=True)
        db.init(d / "takebooth.db")
        aid = db.insert("audios", session_id=1, path="piano.wav", duration=100.0, channel="stereo")
        db.insert("videos", session_id=1, audio_id=aid, path="cam.mp4", duration=100.0, offset=0.0,
                  width=1920, height=1080, fps="30")
        # a 60 s take saved before multiple clips: one clip in the old columns
        self.tid = db.insert("takes", session_id=1, audio_id=aid, idx=1, song="Nocturne", take_no=1,
                             a_start=10.0, a_end=70.0, full_in=1.0, full_out=58.0,
                             clip_in=1.0, clip_out=46.0, crop_x=0.5, caption="c", coverage=1.0)
        self.client = web.create_app(self.cfg).test_client()

    def tearDown(self):
        self.dir.cleanup()

    def temp_wav(self):
        fd, path = tempfile.mkstemp(dir=self.dir.name)
        os.close(fd)
        return path

    def take(self):
        return self.client.get("/api/sessions/1/takes").get_json()[0]

    def test_an_old_take_shows_its_one_clip(self):
        self.assertEqual(self.take()["clips"],
                         [{"clip_in": 1.0, "clip_out": 46.0, "crop_x": 0.5, "ready": False}])

    def test_edit_clips(self):
        two = [{"clip_in": 1.0, "clip_out": 20.0, "crop_x": 0.2},
               {"clip_in": 30.0, "clip_out": 55.5, "crop_x": 0.8}]
        r = self.client.patch(f"/api/takes/{self.tid}", json={"clips": two})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c["clip_out"] for c in self.take()["clips"]], [20.0, 55.5])

        r = self.client.patch(f"/api/takes/{self.tid}",
                              json={"clips": [{"clip_in": 50, "clip_out": 80, "crop_x": 0.5}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("within the take", r.get_json()["error"])
        self.assertEqual(len(self.take()["clips"]), 2)          # unchanged

        self.client.patch(f"/api/takes/{self.tid}", json={"clips": []})
        self.assertEqual(self.take()["clips"], [])

    def test_queue_renders_and_serves_every_clip(self):
        two = [{"clip_in": 1.0, "clip_out": 20.0, "crop_x": 0.0},
               {"clip_in": 30.0, "clip_out": 55.5, "crop_x": 1.0}]
        self.client.patch(f"/api/takes/{self.tid}", json={"clips": two})
        with mock.patch.object(worker, "add") as add:
            post = self.client.post(f"/api/takes/{self.tid}/queue").get_json()
        add.assert_called_once_with("render", post["id"])
        self.assertEqual(len(post["clips"]), 2)

        rendered = []

        def fake_render(videos, audio, a0, a1, out, **kw):
            rendered.append((a0, a1, kw["vf_after"]))
            Path(out).write_bytes(b"mp4")

        with mock.patch.object(media, "loudnorm_audio"), \
                mock.patch.object(media, "render", side_effect=fake_render), \
                mock.patch.object(media, "temp_wav", side_effect=self.temp_wav):
            render.render_post(post["id"], self.cfg)

        # full version, then each clip in recording time (take starts at 10 s) with its own framing
        self.assertEqual([(a0, a1) for a0, a1, _ in rendered], [(11.0, 68.0), (11.0, 30.0), (40.0, 65.5)])
        self.assertIn("crop=606:1080:0:0", rendered[1][2])
        self.assertIn("crop=606:1080:1314:0", rendered[2][2])

        row = db.row("SELECT * FROM posts WHERE id=?", post["id"])
        files = [c["file"] for c in clips.of(row)]
        self.assertEqual([os.path.basename(f) for f in files],
                         ["nocturne_vertical-1.mp4", "nocturne_vertical-2.mp4"])
        self.assertEqual(row["vertical_file"], files[0])
        for url, code in (("vertical/2", 200), ("vertical", 200), ("vertical/3", 404)):
            with self.client.get(f"/media/post/{post['id']}/{url}") as r:
                self.assertEqual(r.status_code, code, url)
        listed = self.client.get("/api/posts").get_json()[0]
        self.assertEqual([c["ready"] for c in listed["clips"]], [True, True])


if __name__ == "__main__":
    unittest.main()
