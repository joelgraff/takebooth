"""Videos made from a take: each with its own format, times and crop window."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tb import config, db, media, render, videos, web, worker


class VideoRowsTest(unittest.TestCase):
    def test_rows_from_before_read_as_youtube_then_reels(self):
        take = {"videos": None, "full_in": 1.0, "full_out": 58.0, "clip_in": 1.0, "clip_out": 46.0,
                "crop_x": 0.3}
        self.assertEqual([(v["format"], v["start"], v["end"], v["crop_x"]) for v in videos.of(take)],
                         [("youtube", 1.0, 58.0, 0.5), ("reel", 1.0, 46.0, 0.3)])
        clips = json.dumps([{"clip_in": 2, "clip_out": 9, "crop_x": 0.1, "file": "/out/v1.mp4"},
                            {"clip_in": 20, "clip_out": 30, "crop_x": 0.9, "file": "/out/v2.mp4"}])
        post = {"full_in": 1.0, "full_out": 58.0, "youtube_file": "/out/yt.mp4", "clips": clips}
        self.assertEqual([v.get("file") for v in videos.of(post)],
                         ["/out/yt.mp4", "/out/v1.mp4", "/out/v2.mp4"])

    def test_new_takes_start_with_a_youtube_copy(self):
        self.assertEqual(videos.master(0.5, 60.0),
                         [videos.video("youtube", 0.5, 60.0)])

    def test_page_sees_no_file_paths(self):
        row = {"videos": json.dumps([videos.video("reel", 0, 5, file="/x.mp4")])}
        self.assertEqual(videos.public(row)["videos"][0]["ready"], True)
        self.assertNotIn("file", videos.public(row)["videos"][0])

    def test_names(self):
        cut = [videos.video(f, 0, 5) for f in ("youtube", "reel", "instagram", "reel")]
        self.assertEqual([videos.name(cut, i) for i in range(4)],
                         ["YouTube", "Reel 1", "Instagram", "Reel 2"])

    def test_clean_checks_each_video(self):
        got = videos.clean([{"format": "instagram", "start": "2", "end": 9.999, "crop_x": 1.4,
                             "crop_y": -1, "zoom": 9, "caption": None, "ready": True}], 60)
        self.assertEqual(got, [videos.video("instagram", 2.0, 10.0, 1.0, 0.0, 4.0)])
        for bad in ([{"format": "tiktok", "start": 0, "end": 5}],
                    [{"format": "reel", "start": 9, "end": 2}],
                    [{"format": "reel", "start": 0, "end": 61}],
                    [{"format": "reel", "start": 0}],
                    [{"format": "reel", "start": float("nan"), "end": 5}],
                    [{"format": "reel", "start": 0, "end": 5, "caption": 7}],
                    [{"format": "reel", "start": 0, "end": 5}] * (videos.MAX_VIDEOS + 1),
                    "not a list"):
            with self.assertRaises(ValueError):
                videos.clean(bad, 60)


class CropBoxTest(unittest.TestCase):
    """The source rectangle for each format from a 2.7K (2704x1520) camera frame."""

    def test_youtube_uses_the_whole_frame(self):
        self.assertEqual(videos.crop_box(2704, 1520, 16 / 9), (2702, 1520, 0, 0))

    def test_reel_and_instagram_use_full_height(self):
        self.assertEqual(videos.crop_box(2704, 1520, 9 / 16, crop_x=0), (854, 1520, 0, 0))
        self.assertEqual(videos.crop_box(2704, 1520, 4 / 5, crop_x=1), (1216, 1520, 1488, 0))

    def test_zoom_shrinks_the_window_and_crop_y_places_it(self):
        self.assertEqual(videos.crop_box(2704, 1520, 16 / 9, crop_x=0.5, crop_y=1, zoom=2),
                         (1350, 760, 676, 760))


class VideoFlowTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.cfg = config.Config(config._merge(config.DEFAULTS, {"data_dir": str(d)}))
        self.cfg.out.mkdir(parents=True)
        db.init(d / "takebooth.db")
        aid = db.insert("audios", session_id=1, path="piano.wav", duration=100.0, channel="stereo")
        db.insert("videos", session_id=1, audio_id=aid, path="cam.mp4", duration=100.0, offset=0.0,
                  width=1920, height=1080, fps="30")
        # a 60 s take saved before videos: a full version and one clip in the old columns
        self.tid = db.insert("takes", session_id=1, audio_id=aid, idx=1, song="Nocturne", take_no=1,
                             a_start=10.0, a_end=70.0, full_in=1.0, full_out=58.0,
                             clip_in=1.0, clip_out=46.0, crop_x=0.5, caption="shared", coverage=1.0)
        self.client = web.create_app(self.cfg).test_client()

    def tearDown(self):
        self.dir.cleanup()

    def take(self):
        return self.client.get("/api/sessions/1/takes").get_json()[0]

    def temp_wav(self):
        fd, path = tempfile.mkstemp(dir=self.dir.name)
        os.close(fd)
        return path

    def test_an_old_take_lists_its_videos_and_frame_size(self):
        t = self.take()
        self.assertEqual([(v["format"], v["start"], v["end"]) for v in t["videos"]],
                         [("youtube", 1.0, 58.0), ("reel", 1.0, 46.0)])
        self.assertEqual((t["src_w"], t["src_h"]), (1920, 1080))

    def test_edit_videos(self):
        cut = [{"format": "youtube", "start": 0.5, "end": 59.0},
               {"format": "instagram", "start": 30.0, "end": 55.5, "crop_x": 0.8, "zoom": 1.5,
                "caption": "own"}]
        r = self.client.patch(f"/api/takes/{self.tid}", json={"videos": cut})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([v["format"] for v in self.take()["videos"]], ["youtube", "instagram"])
        row = db.row("SELECT * FROM takes WHERE id=?", self.tid)
        self.assertEqual((row["full_in"], row["full_out"]), (0.5, 59.0))   # Kdenlive span

        r = self.client.patch(f"/api/takes/{self.tid}",
                              json={"videos": [{"format": "reel", "start": 50, "end": 80}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("within the take", r.get_json()["error"])
        self.assertEqual(len(self.take()["videos"]), 2)          # unchanged

    def test_a_take_without_videos_cannot_be_queued(self):
        self.client.patch(f"/api/takes/{self.tid}", json={"videos": []})
        with mock.patch.object(worker, "add"):
            r = self.client.post(f"/api/takes/{self.tid}/queue")
        self.assertEqual(r.status_code, 400)

    def test_queue_renders_and_serves_every_video(self):
        cut = [{"format": "youtube", "start": 1.0, "end": 58.0},
               {"format": "reel", "start": 1.0, "end": 20.0, "crop_x": 0.0},
               {"format": "instagram", "start": 30.0, "end": 55.5, "crop_x": 1.0, "caption": "own"}]
        self.client.patch(f"/api/takes/{self.tid}", json={"videos": cut})
        with mock.patch.object(worker, "add") as add:
            post = self.client.post(f"/api/takes/{self.tid}/queue").get_json()
        add.assert_called_once_with("render", post["id"])
        self.assertEqual(len(post["videos"]), 3)

        rendered = []

        def fake_render(cams, audio, a0, a1, out, **kw):
            rendered.append((a0, a1, kw["vf_after"]))
            Path(out).write_bytes(b"mp4")

        with mock.patch.object(media, "loudnorm_audio"), \
                mock.patch.object(media, "render", side_effect=fake_render), \
                mock.patch.object(media, "temp_wav", side_effect=self.temp_wav):
            render.render_post(post["id"], self.cfg)

        # recording time (the take starts at 10 s), each with its own crop and output size
        self.assertEqual([(a0, a1) for a0, a1, _ in rendered], [(11.0, 68.0), (11.0, 30.0), (40.0, 65.5)])
        self.assertEqual([vf for _, _, vf in rendered],
                         ["crop=1920:1080:0:0,scale=1920:1080,setsar=1",
                          "crop=606:1080:0:0,scale=1080:1920,setsar=1",
                          "crop=864:1080:1056:0,scale=1080:1350,setsar=1"])

        row = db.row("SELECT * FROM posts WHERE id=?", post["id"])
        files = [v["file"] for v in videos.of(row)]
        self.assertEqual([os.path.basename(f) for f in files],
                         ["nocturne_youtube.mp4", "nocturne_reel.mp4", "nocturne_instagram.mp4"])
        folder = Path(files[0]).parent
        self.assertEqual((folder / "nocturne_instagram.txt").read_text(), "own")
        self.assertEqual((folder / "caption.txt").read_text(), "shared")
        for n, code in ((1, 200), (3, 200), (4, 404)):
            with self.client.get(f"/media/post/{post['id']}/{n}") as r:
                self.assertEqual(r.status_code, code, n)
        listed = self.client.get("/api/posts").get_json()[0]
        self.assertEqual([v["ready"] for v in listed["videos"]], [True, True, True])

        self.client.delete(f"/api/posts/{post['id']}")
        self.assertFalse(folder.exists())


if __name__ == "__main__":
    unittest.main()
