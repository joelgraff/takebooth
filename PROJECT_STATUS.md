# Project Status

## Current State

Takebooth is installed as a `systemd --user` service and runs the browser UI on port 8765. Browser-controlled piano recording, marker-driven take splitting, camera-file upload, preview rendering, release scheduling, and Kdenlive export are implemented.

## Current Synchronization Workflow

1. Start Takebooth audio recording and camera recording.
2. Click **Play sync chirp**. The laptop plays a generated 0.42 s sweep through PulseAudio/PipeWire.
3. Begin take 1.
4. Click **Start another take** before each later take. The button plays another chirp and records a take marker.
5. Stop recording, select the camera files in the browser, and import.

The marker metadata stores `kind`, `time`, and `method: "chirp"`. The camera file is matched against the known chirp waveform. The initial sync chirp is disambiguated using all later marker intervals. Each later take marker is matched in a narrow window near the initial global offset, and its local offset is stored on the take.

## Critical Regression Fixed in Session 9

The first per-take chirp implementation searched the full camera file independently for each marker. Because every chirp has the same waveform, it selected the strongest chirp repeatedly.

Session `testsplit-2026-12-07` previously mapped all later takes to the camera chirp near 22.52 s, producing local offsets around -5.76 and +6.30 seconds.

The fix in `sync_chirp_offset()` now:

- matches the complete marker sequence for the initial global offset;
- matches later markers only near their predicted camera time;
- stores a per-take correction (`takes.sync_video_id`, `takes.sync_delta`) on later takes, measured in the camera file that covers the marker;
- applies per-take offsets to proxies, final renders, Kdenlive projects, and coverage calculations.

Validated values for session 9 after repair:

- global offset: -5.805375 s;
- take 1 camera start: 11.651375 s;
- take 2 local offset: -5.7575 s, camera start: 22.5175 s;
- take 3 local offset: -5.763625 s, camera start: 34.579625 s.

The generated take 2 and take 3 proxies are not the same file. Frame MD5s differ at 0, 2, 4, 6, and 8 seconds, and the proxy responses have distinct content lengths and ETags. Contact sheets also show distinct body/hand positions. The editor now appends a render-time cache key to `/media/proxy/<id>` to force a fresh browser fetch after navigation or proxy regeneration.

## Known Risks / Review Targets

- Chirp matching currently assumes the camera microphone clearly records the laptop chirp. Low speaker volume, automatic gain, clipping, or a noisy room can reduce confidence.
- Chirp peaks below `MIN_CHIRP_SCORE` (0.2) are ignored; real chirps score about 0.37-0.41. The analysis log flags a chirp match below 0.3, a music match below 8, and any music fallback in a chirp session ("no sync chirp found - check it"), using `LOW_CONFIDENCE` in `tb/analyze.py`.
- A take without a correction uses its camera files' own offsets. The correction is relative to one file's offset, so the session sync slider moves corrected takes too. Older `takes.sync_offset` values are converted to corrections on startup (`db.CONVERT_SYNC_OFFSET`).
- Multiple camera files (`chirp_session_offsets`): every file's chirp hypotheses are scored only on markers inside that file, then all files are placed together using the cameras' start times (`media.camera_clocks`: drop-frame-aware timecode, frame-accurate, used when it agrees with `creation_time`; otherwise `creation_time`, 1 s). A file holding a single chirp is placed by the others; a file with no chirp gets its timecode position. Validated on `test-split-multi-clip-2026-12-07` (timecode gap 43.844 s vs chirps 43.851 s) and `testsplit-2026-12-07-3` (46.480 s vs 46.473 s).
- Music matching (`_music_offset`) proved unreliable on these sessions (0.6 s and ~30 s errors); it's only a last resort for a single camera file without a clear chirp hypothesis.
- The Roland's USB audio (`plughw:1,0`) delivers ~0.72% fewer samples than 48 kHz (all 11 recordings: 0.70-0.73%). The raw WAV therefore ran fast against the camera (piano-onset drift ~-7 ms per second of camera time) and marker times drifted against WAV time. `recording.finish_audio` now resamples the capture to wall-clock time at stop (rate from ffmpeg's ALSA timestamps vs sample count; stored as `device_rate`) and re-bases marker times on the wall clock of the first captured sample (`capture_start`). Verified on `testsplit-2026-12-07-3`: after correction the camera-vs-WAV error is constant across camera file 2. Sessions recorded before this change have no marker wall times and should be re-recorded.
- The chirp marker timestamp is still taken just before `paplay`, so output latency (likely tens of ms) remains as a small bias. The current take-level marker window is 0.75 s.
- A4 and general onset matching remain as legacy fallbacks for old sessions without chirp markers. They are not deterministic and should not be used for new browser-recorded sessions.
- `mark(song, kind="take")` plays a chirp for every take. Verify on a real three-take session that the UI button, timestamp, microphone capture, and local offsets all remain aligned.
- Preview progress reaches 100% at FFmpeg output time and can remain there while 4K HEVC is finalized. The status is active and CPU is in use during this interval.
- Flask remains a local-home-network development server by design.

## Verification Commands

```bash
python3 -m py_compile tb/*.py
~/takebooth-venv/bin/python -m unittest discover tests
node -e "const fs=require('fs'),h=fs.readFileSync('tb/static/index.html','utf8'),s=h.match(/<script>([\s\S]*)<\/script>/)[1]; new Function(s)"
git --no-pager diff --check
systemctl --user is-active takebooth.service
curl -s http://127.0.0.1:8765/api/status
```

Focused latest-session validation:

```python
from tb import analyze
folder = "/home/user/takebooth/projects/testsplit-2026-12-07"
video = folder + "/DJI_20261206192127_0038_D.MP4"
initial = analyze.sync_chirp_offset(video, 1.224, (16.76, 28.816))
second = analyze.sync_chirp_offset(video, 16.76, expected_offset=initial[0])
third = analyze.sync_chirp_offset(video, 28.816, expected_offset=initial[0])
assert abs(initial[0] + 5.805375) < 0.1
assert abs(second[0] + 5.7575) < 0.1
assert abs(third[0] + 5.763625) < 0.1
```

## Deployment Note

The workspace code is copied to `~/takebooth-app` and the service is restarted with:

```bash
bash install.sh
# or, for focused development updates:
cp tb/*.py ~/takebooth-app/tb/
cp tb/static/index.html ~/takebooth-app/tb/static/
systemctl --user restart takebooth.service
```
