"""Configuration: ~/.config/takebooth/config.toml (or $TAKEBOOTH_CONFIG)."""
import copy
import os
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:          # Python < 3.11
    import tomli as tomllib

DEFAULTS = {
    "data_dir": "~/takebooth",
    "server": {"host": "0.0.0.0", "port": 8765},
    "recording": {"device": "default"},
    "schedule": {"weekday": "Tue", "time": "18:00"},
    "audio": {"lufs": -14.0, "true_peak": -1.0, "filters": ""},
    "video": {
        "youtube_height": 1080,
        "crf": 18,
        "preset": "veryfast",
        "default_crop_x": 0.5,
        "full_fade_in": 0.3,
        "full_fade_out": 1.0,
        "clip_fade": 0.5,
        "default_clip_seconds": 45,
    },
    "slate": {
        "whisper_model": "small.en",
        "window": 7.0,
        "songs_file": "~/takebooth/songs.txt",
        "rise_db": 18.0,
        "above_floor_db": 25.0,
        "hf_lf_db": -12.0,
        "decay_db": 12.0,
    },
    # template: each take's description. tags: the starting tag line per platform, added when a
    # caption is copied from the release queue (and editable there).
    "caption": {
        "template": "{song}",
        "tags": {
            "youtube": "#jazzpiano #piano #livemusic",
            "instagram": "#jazzpiano #jazz #piano #livemusic",
            "facebook": "#jazzpiano",
            "tiktok": "jazz piano #jazzpiano #piano",
        },
    },
}


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config(dict):
    __getattr__ = dict.__getitem__

    @property
    def data(self):
        return Path(os.path.expanduser(self["data_dir"]))

    @property
    def inbox(self):
        return self.data / "inbox"

    @property
    def projects(self):
        return self.data / "projects"

    @property
    def work(self):
        return self.data / "work"

    @property
    def out(self):
        return self.data / "out"

    @property
    def db_path(self):
        return self.data / "takebooth.db"

    def songs(self):
        p = Path(os.path.expanduser(self["slate"]["songs_file"]))
        if not p.exists():
            return []
        return [l.strip() for l in p.read_text().splitlines()
                if l.strip() and not l.strip().startswith("#")]


def config_path():
    return Path(os.environ.get("TAKEBOOTH_CONFIG",
                               os.path.expanduser("~/.config/takebooth/config.toml")))


def load():
    p = config_path()
    user = {}
    if p.exists():
        with open(p, "rb") as f:
            user = tomllib.load(f)
    cfg = Config(_merge(DEFAULTS, user))
    for d in (cfg.data, cfg.inbox, cfg.projects, cfg.work, cfg.out):
        d.mkdir(parents=True, exist_ok=True)
    return cfg
