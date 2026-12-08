"""Chirp sync with more than one camera file.  Run: python -m unittest discover tests"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import numpy as np

from tb import analyze, db, media

RATE = 8000


def camera(seconds, chirps_at, seed=0):
    """Fake camera audio: low noise with the sync chirp at the given camera times."""
    x = np.random.default_rng(seed).normal(0, 0.01, int(seconds * RATE)).astype(np.float32)
    chirp = media.sync_chirp_samples(RATE)
    for t in chirps_at:
        i = int(t * RATE)
        x[i:i + len(chirp)] += chirp
    return x


def chirp_offset(audio, *args, **kwargs):
    with mock.patch.object(media, "decode", return_value=audio):
        return analyze.sync_chirp_offset("camera.mp4", *args, **kwargs)


# Markers in audio time: the sync chirp, then two "another take" chirps.
SYNC, TAKE2, TAKE3 = 5.0, 100.0, 200.0


class ChirpOffsetTest(unittest.TestCase):
    def test_one_file_with_every_chirp(self):
        cam = camera(260, [SYNC - 3, TAKE2 - 3, TAKE3 - 3])     # audio = camera + 3
        off, conf = chirp_offset(cam, SYNC, (TAKE2, TAKE3))
        self.assertAlmostEqual(off, 3.0, places=2)
        self.assertGreater(conf, 0.9)

    def test_file_that_misses_the_sync_chirp(self):
        # camera started after the sync chirp: it holds only the take 2 and 3 chirps
        cam = camera(150, [10.0, 110.0])                        # audio = camera + 90
        off, _ = chirp_offset(cam, SYNC, (TAKE2, TAKE3))
        self.assertAlmostEqual(off, 90.0, places=2)

    def test_file_with_a_single_chirp_is_not_guessed(self):
        # camera stopped before take 2: only the sync chirp, which fits any marker
        self.assertIsNone(chirp_offset(camera(60, [2.0]), SYNC, (TAKE2, TAKE3)))

    def test_no_chirp_at_all(self):
        self.assertIsNone(chirp_offset(camera(60, []), SYNC, (TAKE2,)))


class SingleChirpFileTest(unittest.TestCase):
    """A file with one chirp: music matching says roughly where, the chirp says exactly."""

    def sync(self, audio, music):
        with mock.patch.object(media, "decode", return_value=audio), \
                mock.patch.object(analyze, "features", return_value=None), \
                mock.patch.object(analyze, "_music_offset", return_value=music):
            return analyze.sync_video("camera.mp4", len(audio) / RATE, None, "audio.wav", None,
                                      SYNC, (TAKE2, TAKE3), "chirp")

    def test_snaps_a_rough_music_match_to_the_chirp(self):
        off, _, how = self.sync(camera(60, [2.0]), music=(3.6, 8.0))   # true offset 3.0
        self.assertAlmostEqual(off, 3.0, places=2)
        self.assertEqual(how, "chirp")

    def test_keeps_the_music_match_when_no_chirp_is_near(self):
        self.assertEqual(self.sync(camera(60, []), music=(3.6, 8.0)), (3.6, 8.0, "music"))


class SyncWarningTest(unittest.TestCase):
    """Each sync method scores on its own scale, so each gets its own 'check it' threshold."""

    def test_a_typical_chirp_match_is_not_flagged(self):
        self.assertEqual(analyze.sync_note("chirp", 0.38, "chirp"),
                         "sync chirp, confidence 0.38")

    def test_a_weak_chirp_match_is_flagged(self):
        self.assertIn("LOW - check it", analyze.sync_note("chirp", 0.22, "chirp"))

    def test_music_keeps_its_threshold(self):
        self.assertEqual(analyze.sync_note("music", 12.4), "music match, confidence 12")
        self.assertIn("LOW - check it", analyze.sync_note("music", 6.0))

    def test_music_fallback_in_a_chirp_session_is_flagged_however_strong(self):
        self.assertEqual(analyze.sync_note("music", 30.0, "chirp"),
                         "music match, confidence 30, no sync chirp found - check it")

    def test_a_chirp_outranks_a_higher_music_score(self):
        ranked = sorted([("music", 14.0), ("chirp", 0.38)],
                        key=lambda r: analyze.sync_rank(*r), reverse=True)
        self.assertEqual(ranked[0][0], "chirp")


class SessionPlacementTest(unittest.TestCase):
    """Several camera files placed together, using the cameras' own start times."""

    # audio = camera + offset.  a.mp4 holds only the sync chirp, b.mp4 the two take chirps,
    # c.mp4 (a take without a chirp) none.  Clocks are camera start times, slightly off.
    files = {"a.mp4": (3.0, camera(60, [2.0], seed=1), 1000.0),
             "b.mp4": (90.0, camera(150, [10.0, 110.0], seed=2), 1087.02),
             "c.mp4": (250.0, camera(30, [], seed=3), 1247.0)}

    def place(self, names):
        audio = {n: self.files[n][1] for n in names}
        with mock.patch.object(media, "decode", side_effect=lambda path, *a, **k: audio[path]):
            return analyze.chirp_session_offsets(
                [{"path": n, "clock": self.files[n][2]} for n in names], (SYNC, TAKE2, TAKE3))

    def test_single_chirp_file_is_placed_by_the_other_files(self):
        placed = self.place(["a.mp4", "b.mp4"])
        self.assertAlmostEqual(placed["a.mp4"][0], 3.0, places=2)
        self.assertAlmostEqual(placed["b.mp4"][0], 90.0, places=2)

    def test_file_without_a_chirp_follows_the_camera_clock(self):
        placed = self.place(["a.mp4", "b.mp4", "c.mp4"])
        self.assertAlmostEqual(placed["c.mp4"][0], 249.98, places=2)
        self.assertEqual(placed["c.mp4"][1], 0.0)

    def test_needs_two_files_with_clocks(self):
        self.assertEqual(self.place(["a.mp4"]), {})


class CameraClockTest(unittest.TestCase):
    def test_drop_frame_timecode(self):
        # the two camera files of a real session; their chirps put them 43.851 s apart
        a = media.timecode_seconds("03:34:22;28", "30000/1001")
        b = media.timecode_seconds("03:35:06;24", "30000/1001")
        self.assertAlmostEqual(b - a, 43.844, places=3)
        self.assertAlmostEqual(media.timecode_seconds("00:01:00:00", "25/1"), 60.0)
        self.assertIsNone(media.timecode_seconds("garbage", "30/1"))

    def test_timecode_used_only_when_it_agrees_with_creation_times(self):
        agree = [{"timecode_seconds": 10.0, "created_seconds": 500.0},
                 {"timecode_seconds": 56.48, "created_seconds": 546.0}]
        self.assertEqual(media.camera_clocks(agree), [10.0, 56.48])
        restarted = [{"timecode_seconds": 900.0, "created_seconds": 500.0},
                     {"timecode_seconds": 3.0, "created_seconds": 546.0}]
        self.assertEqual(media.camera_clocks(restarted), [500.0, 546.0])


class TakeCorrectionTest(unittest.TestCase):
    videos = [{"id": 1, "path": "a.mp4", "offset": 3.0, "duration": 60.0},
              {"id": 2, "path": "b.mp4", "offset": 90.0, "duration": 150.0}]

    def test_correction_is_measured_in_the_file_covering_the_marker(self):
        cam_b = camera(150, [10.03, 110.0])         # take 2 chirp lands 30 ms late in b.mp4
        with mock.patch.object(media, "decode", return_value=cam_b) as decode:
            fix = analyze.take_chirp_correction(self.videos, TAKE2)
        self.assertEqual(decode.call_args[0][0], "b.mp4")
        self.assertEqual(fix["sync_video_id"], 2)
        self.assertAlmostEqual(fix["sync_delta"], -0.03, places=3)

    def test_overlapping_files_use_the_one_with_the_chirp(self):
        videos = [{"id": 1, "path": "a.mp4", "offset": 60.0, "duration": 60.0},   # misplaced
                  {"id": 2, "path": "b.mp4", "offset": 90.0, "duration": 150.0}]
        audio = {"a.mp4": camera(60, [], seed=4), "b.mp4": camera(150, [10.03, 110.0])}
        with mock.patch.object(media, "decode", side_effect=lambda path, *a, **k: audio[path]):
            fix = analyze.take_chirp_correction(videos, TAKE2)
        self.assertEqual(fix["sync_video_id"], 2)

    def test_marker_outside_every_file(self):
        self.assertEqual(analyze.take_chirp_correction(self.videos, 70.0), {})

    def test_for_take_shifts_only_the_corrected_file(self):
        take = {"sync_video_id": 2, "sync_delta": -0.03}
        offsets = [v["offset"] for v in media.for_take(self.videos, take)]
        self.assertEqual(offsets, [3.0, 89.97])
        self.assertIs(media.for_take(self.videos, {"sync_video_id": None}), self.videos)

    def test_session_sync_adjustment_reaches_corrected_takes(self):
        take = {"sync_video_id": 2, "sync_delta": -0.03}
        adjusted = [{**v, "offset": v["offset"] + 0.5} for v in self.videos]
        self.assertAlmostEqual(media.for_take(adjusted, take)[1]["offset"], 90.47)


class MigrationTest(unittest.TestCase):
    def test_legacy_sync_offset_becomes_a_first_file_correction(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            c = sqlite3.connect(path)
            c.executescript(db.SCHEMA)
            c.execute("ALTER TABLE takes ADD COLUMN sync_offset REAL")
            c.executemany("INSERT INTO videos (id, audio_id, offset) VALUES (?, 1, ?)",
                          [(7, -5.9), (8, 40.0)])   # -5.9: session slider moved it by -0.1
            c.executemany("INSERT INTO takes (id, audio_id, sync_offset) VALUES (?, 1, ?)",
                          [(1, None), (2, -5.7575)])
            c.commit()
            c.close()
            db.init(path)
            db.init(path)                           # running again changes nothing
            t1, t2 = db.rows("SELECT * FROM takes ORDER BY id")
            self.assertIsNone(t1["sync_video_id"])
            self.assertEqual(t2["sync_video_id"], 7)
            self.assertAlmostEqual(t2["sync_delta"], 0.1425)
            videos = db.rows("SELECT * FROM videos ORDER BY id")
            # renders exactly where the old code put it
            self.assertAlmostEqual(media.for_take(videos, t2)[0]["offset"], -5.7575)


class RecordingClockTest(unittest.TestCase):
    """The piano's USB audio delivers ~0.7% fewer samples than 48 kHz; fix it at stop."""

    LOG = ("Input #0, alsa, from 'plughw:1,0':\n  Duration: N/A, start: 1000.250000, bitrate: x\n"
           "size=   1kB time=00:00:10.07 bitrate=2287.2kbits/s speed=   1x    \n")

    def test_capture_clock_from_ffmpeg_log(self):
        from tb import recording
        self.assertEqual(recording.capture_clock(self.LOG), (1000.25, 10.07))
        self.assertIsNone(recording.capture_clock("no alsa here"))

    def test_finish_audio_stretches_to_wall_clock_and_rebases_markers(self):
        from pathlib import Path
        from tb import recording
        with tempfile.TemporaryDirectory() as d:
            part, audio = Path(d, "a.wav.part"), Path(d, "a.wav")
            media.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=10",
                       "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", "-f", "wav", str(part)])
            markers = [{"time": 4.9, "wall": 1005.25}, {"time": 2.0}]
            info = recording.finish_audio(part, audio, self.LOG, markers)
            self.assertFalse(part.exists())
            self.assertAlmostEqual(media.probe(str(audio))["duration"], 10.07, places=2)
            self.assertAlmostEqual(info["device_rate"], 48000 * 10 / 10.07, delta=1)
            self.assertEqual(markers[0]["time"], 5.0)       # wall clock - first sample
            self.assertEqual(markers[1]["time"], 2.0)       # no wall time: left alone


if __name__ == "__main__":
    unittest.main()
