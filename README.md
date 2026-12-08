# Takebooth

A weekly recording pipeline for piano videos. It runs on a Linux laptop:

1. **Record** a session: the DJI camera for video, the piano's audio recorded on the laptop.
2. **Copy** the files into a new folder in `~/takebooth/inbox/`. Once copying has finished, the
   folder is moved to `~/takebooth/projects/` and processed there. The inbox only ever holds
   things that haven't been processed yet.
3. Takebooth **syncs** each camera file to the audio recording, **finds each take** from the
   spoken slate and clap, and makes small preview videos.
4. On a phone, **review** the takes and pick one of two paths for each:
   - **Queue for release:** a take is the master recording, and you make videos from it, each
     with its own format (YouTube 16:9, Reel 9:16, Instagram 4:5), start and end, and crop
     window. A new take starts with a YouTube copy of the whole take; add more with
     **+ New video**. Set a time by typing it (1:23.5) or by scrubbing and pressing **Start** /
     **End** (keys I and O); drag the crop window on the preview and zoom it. Videos share the
     take's caption unless you give one its own. Queueing renders every video with EQ'd,
     loudness-matched audio into the next weekly release slot, to post together.
   - **Make Kdenlive project:** writes a ready-to-edit Kdenlive project into the session's
     `edit/` folder with the camera footage and untouched piano audio already lined up.
5. The **release queue** holds the finished files and captions. **Copy caption for** YouTube,
   Instagram, Facebook or TikTok gives the take's caption plus that platform's tag line (set
   under **Platform tags** at the bottom of the queue; Instagram allows 5 hashtags). Upload on
   the release day (or schedule them ahead in each app), tick where each one went, and it moves
   to Posted.

## Recording routine

Audio from the Roland: plug its USB port into the laptop and check `arecord -l`. If the piano
shows up as a capture device, record from it directly (on some Roland models set the USB
driver mode to *Generic* first). If it doesn't show up, run the piano's Line Out L/R into the
audio interface instead (phantom power off). Record in Audacity (or any recorder) as a WAV,
starting before the first take and stopping after the last.

For every take:

1. Start the camera (if it isn't already rolling).
2. Say the slate clearly: **"Autumn Leaves, take two."**
3. **Clap once**, sharply, then play.

The clap marks the start of the take and the words before it name it. The camera can run
the whole time or be stopped between takes. If the camera was off during part of a take,
that part shows black.

Put the repertoire in `~/takebooth/songs.txt` (one title per line) so slates are matched
to the exact titles.

You can also record the piano audio from the Takebooth page. In the **Recording sessions**
view, enter the song title once and start recording. After both the camera and audio are running,
tap **Play sync chirp**. The laptop plays a short rising chirp captured by the camera microphone,
and its click time becomes the synchronization anchor. The first take is automatic, so this marker
does not split it. If recording continues
into another take, tap **Mark another take** immediately before its key or clap and change the
title only for a different song. The leading setup time before the sync note is trimmed. Stop the
recording when finished, then select the camera's `.MP4`
files from the page and Takebooth copies them from the camera/SD card into the staged session
automatically. Then choose **Import and analyze**. Staging keeps the session out of the analyzer
until the camera files are ready. Manual song markers replace spoken-title recognition.

To add takes to a session you've already recorded (another evening, or after a break), tap
**Record more takes** on its takes page, or pick it under **Record into** before starting.
It's recorded the same way, chirp included, and **Add to the session and analyze** puts the
new recording and its camera files in the session's folder (`takebooth-more-2/`, `-3/`, …).
Only the new recording is analyzed: its takes come after the ones already there, which keep
your edits. **Re-analyze session** starts over from all its recordings and loses edits.

Audio capture uses the laptop's ALSA input. The default device is `default`; if needed, find a
device with `arecord -l` and set it in `~/.config/takebooth/config.toml`:

```toml
[recording]
device = "hw:1,0"
```

Restart the service after changing the device: `systemctl --user restart takebooth`. The service
user must have permission to access the audio device.

Afterwards copy the camera's `.MP4` files (skip the `.LRF` files) and the WAV into one new
folder, e.g. `~/takebooth/inbox/2026-12-12/`. Takebooth waits until nothing in the folder has
changed for about 15 seconds, then moves it to `projects/` and starts. The first session
downloads the speech-recognition model.

## Editing in Kdenlive

**Make Kdenlive project** (on any take's page) writes into `projects/<session>/edit/`:

- `NN-song-takeN.kdenlive`: V1 has the camera footage, A1 has the piano audio, both trimmed to
  the take's start/end marks plus 2 seconds of handle on each side. The camera's own audio is
  muted.
- `NN-song-takeN_audio.wav`: the untouched piano audio for that range. It starts exactly on a
  camera frame, so picture and sound are in sync.

The project points at the camera files with relative paths (`../DJI_...MP4`), so the whole
session folder can be copied to the desktop, or opened over a network share, and it still
works. It's written in Kdenlive 23.08's format; newer versions convert it when they open it.

From the command line: `takebooth.py kdenlive ~/takebooth/projects/2026-12-12` makes one
for every take in a session.

## Sound of the automatic renders

`[audio] filters` in the config is an ffmpeg filter chain applied before levelling, so the
automatic renders can match the EQ he likes in Audacity. For example:

```toml
filters = "highpass=f=35,equalizer=f=300:t=q:w=1.2:g=-2,equalizer=f=8000:t=h:w=2000:g=1.5"
```

`equalizer=f=<Hz>:t=q:w=<Q>:g=<dB>` is one bell band; add as many as needed, separated by
commas. Kdenlive projects always get the untouched audio.

## Install

```bash
git clone https://github.com/joelgraff/takebooth
cd takebooth && bash install.sh
```

This installs ffmpeg, a Python environment in `~/takebooth-venv`, the app in
`~/takebooth-app`, a config file at `~/.config/takebooth/config.toml`, and a background
service that starts with the laptop. Open `http://<laptop-ip>:8765` on a phone on the same
Wi-Fi. If a firewall is on: `sudo ufw allow 8765/tcp`.

To update: `git pull && bash install.sh` (your config and recordings are left alone).
After changing the config: `systemctl --user restart takebooth`.

```bash
journalctl --user -u takebooth -f                      # live log
~/takebooth-venv/bin/python ~/takebooth-app/takebooth.py ingest ~/takebooth/projects/2026-12-12
                                                        # analyze in the terminal, prints the takes
```

## Releases

One slot per week (`[schedule]` in the config, default Tuesday 18:00). Each queued take gets
the next open slot; change a date on the page, or use the arrows to swap the order. When a
slot passes, the post shows **due now**. Tick YouTube / Instagram / Facebook / TikTok as you
post it; when all four are ticked (or you tap **Mark as posted**) it moves to Posted.

Uploading is manual on purpose: YouTube and TikTok lock videos uploaded by personal
(unaudited) API apps to private, so only Meta could be automated.

## If something's off

- **Two takes were run together:** open the take, put the playhead where the second one
  starts and tap **Split at the playhead**. Videos that start after that point go with the
  new take.
- **A take was missed:** the takes page lists stretches of 20 seconds or more that no take
  covers under **Not in any take**. **Make a take** turns one into a take (its preview takes
  a minute); trim it with its video's Start and End.
- **A take starts or ends in the wrong place:** **Delete take** frees its stretch of the
  recording, which then shows under **Not in any take** with the gaps around it, to make
  again. Takes without a spoken slate are renumbered in recording order.
- **A false take:** tap **Skip this take**, or **Delete take**.
- **Sync looks wrong:** run the `ingest` command above and look at each camera file's sync
  confidence. A clap at the start of each camera file makes sync certain.
- **Clap detection too sensitive or not sensitive enough:** adjust the thresholds in `[slate]`
  (`rise_db`, `above_floor_db`, `hf_lf_db`, `decay_db`), then **Re-analyze session**.
