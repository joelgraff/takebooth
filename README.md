# Takebooth

A weekly recording pipeline for solo/trio piano videos. It runs on a Linux laptop:

1. **Record** a session: DJI camera for video, the condenser mic recorded on the laptop.
2. **Drop** the files into a new folder in `~/takebooth/inbox/`.
3. Takebooth **syncs** each camera file to the mic recording, **finds each take** from the
   spoken slate + clap, and makes small preview videos.
4. On his phone, he **reviews** the takes, sets the start/end of the full version and of the
   short clip, picks the vertical framing, edits the caption and taps **Queue for release**.
5. Each queued take is **rendered** twice: a 16:9 full version (YouTube) and a 9:16 clip
   (Reels / Shorts / TikTok), both with clean, loudness-matched mic audio.
6. One post per week goes out on schedule. Instagram and the Facebook Page are posted
   **automatically** (once set up); YouTube and TikTok files and captions are ready on the
   page to upload and schedule by hand.

## Recording routine

For every take:

1. Start the laptop recording (once, at the beginning) and the camera.
2. Say the slate clearly: **"Autumn Leaves, take two."**
3. **Clap once**, sharply, then play.

The clap marks the exact start of the take; the words before it name it. Keep the mic
recording running for the whole session. The camera can run continuously or be stopped and
started between takes; both work. Camera off for part of a take = black in that part.

Add his repertoire to `~/takebooth/songs.txt` (one title per line) so slates like
"Stella by Starlight" are matched exactly.

Afterwards copy the camera's `.MP4` files (the `.LRF` files can be skipped) and the audio
recording into one new folder, e.g. `~/takebooth/inbox/2026-12-12/`. The page picks it up within
a minute (or tap **Check for new**). The first session downloads the speech-recognition model.

If the audio is recorded straight into the camera or phone (no separate recorder), just copy
the video files; the camera's own audio is used.

## Install

```bash
unzip takebooth.zip && cd takebooth
bash install.sh
```

This installs ffmpeg, a Python environment in `~/takebooth-venv`, the app in
`~/takebooth-app`, a config file at `~/.config/takebooth/config.toml`, and a background
service that starts with the laptop. Then open `http://<laptop-ip>:8765` on a phone on the
same Wi-Fi. If a firewall is on: `sudo ufw allow 8765/tcp`.

The laptop must be awake at release time for the automatic Instagram/Facebook post. If it was
asleep, the post goes out as soon as it wakes.

Change the release day/time in the config, then `systemctl --user restart takebooth`.
Individual release times can also be changed on the page.

Useful commands:

```bash
journalctl --user -u takebooth -f                     # live log
~/takebooth-venv/bin/python ~/takebooth-app/takebooth.py ingest ~/takebooth/inbox/2026-12-12
                                                        # analyze in the terminal, prints the takes
```

## Automatic Instagram + Facebook posting (one-time setup)

YouTube and TikTok lock videos uploaded by personal (unaudited) API apps to private, so those
two stay manual. Meta's API works for your own accounts.

1. His Instagram must be a **Professional (Creator) account linked to his Facebook Page**
   (Instagram → Settings → Account type; link the Page in Accounts Center or Page settings).
   You need to be an admin on the Page.
2. At developers.facebook.com create an app (Business type). Add Facebook Login for Business,
   plus the Instagram API with Facebook Login and Page management use cases. Your own
   accounts can use the app in development mode; it doesn't need App Review.
3. In **Graph API Explorer**, pick the app and generate a User token with:
   `pages_show_list, pages_read_engagement, pages_manage_posts, instagram_basic,
   instagram_content_publish, business_management`.
4. Make it long-lived (Access Token Debugger → **Extend Access Token**), then in the explorer
   with that token run `me/accounts` and copy the Page's `id` and `access_token`. A Page token
   from a long-lived user token doesn't expire.
5. Run `<page-id>?fields=instagram_business_account` and copy that `id` (the ig_user_id).
6. Put `page_id`, `ig_user_id`, `page_token` in the config, then test:
   ```bash
   ~/takebooth-venv/bin/python ~/takebooth-app/takebooth.py meta-check
   ```
   When it prints the Page name and Instagram username, set `enabled = true` and
   `systemctl --user restart takebooth`.

Facebook reels must be 3 to 90 seconds; the page warns when a clip is longer.
If Instagram calls fail with the Page token, put a long-lived user token in `ig_token`.

## YouTube and TikTok (manual)

Once a post shows **ready**, the files are on the page and also in `~/takebooth/out/`. Upload
the full version and the vertical clip (as a Short) in YouTube Studio, and schedule them for the
same release time; TikTok's website can schedule too. Tick **On YouTube / On TikTok** to keep
track.

## If something's off

- **A take is missing or two songs were merged:** the clap or slate wasn't picked up. Open the
  take and set the start/end marks around the part you want. You can queue the same take
  more than once with different marks.
- **A false take:** tap **Skip this take**.
- **Sync looks wrong:** run the `ingest` command above and check the confidence values in the
  log; a clap at the start of each camera file makes sync certain.
- **Clap detection too sensitive or deaf:** the thresholds are in `[slate]` (`rise_db`,
  `above_floor_db`, `hf_lf_db`, `decay_db`), then **Re-analyze session**.
