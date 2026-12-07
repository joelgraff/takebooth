"""Captions per platform: the shared description plus each platform's tag line."""
import tempfile
import unittest
from pathlib import Path

from tb import captions, config, db, web


class ComposeTest(unittest.TestCase):
    def test_description_then_tags(self):
        self.assertEqual(captions.compose("Autumn Leaves", "jazz piano #jazzpiano"),
                         "Autumn Leaves\n\njazz piano #jazzpiano")

    def test_hashtags_already_in_the_description_are_not_repeated(self):
        old = "Autumn Leaves\n\n#jazzpiano #jazz #piano #livemusic"
        self.assertEqual(captions.compose(old, "#JazzPiano #jazz #piano #livemusic"), old)
        self.assertEqual(captions.compose(old, "#jazzpiano #standards"), old + "\n\n#standards")

    def test_empty_parts(self):
        self.assertEqual(captions.compose("Autumn Leaves", ""), "Autumn Leaves")
        self.assertEqual(captions.compose("", "#jazzpiano"), "#jazzpiano")
        self.assertEqual(captions.compose(None, None), "")

    def test_for_post_counts_hashtags_against_limits(self):
        got = captions.for_post("Autumn Leaves #standards", {"instagram": "#a #b #c #d #e",
                                                              "tiktok": "jazz piano #a"})
        self.assertEqual((got["instagram"]["tags"], got["instagram"]["limit"]), (6, 5))
        self.assertEqual((got["tiktok"]["tags"], got["tiktok"]["limit"]), (2, None))
        self.assertEqual(got["facebook"]["text"], "Autumn Leaves #standards")


class TagSettingsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.cfg = config.Config(config._merge(config.DEFAULTS, {"data_dir": str(d)}))
        db.init(d / "takebooth.db")
        self.client = web.create_app(self.cfg).test_client()

    def tearDown(self):
        self.dir.cleanup()

    def test_defaults_come_from_the_config(self):
        got = self.client.get("/api/settings/tags").get_json()
        self.assertEqual(got["tags"], config.DEFAULTS["caption"]["tags"])
        self.assertEqual(got["limits"]["instagram"], 5)

    def test_change_one_platform(self):
        r = self.client.patch("/api/settings/tags", json={"tags": {"tiktok": "  jazz   piano #keys "}})
        self.assertEqual(r.status_code, 200)
        tags = self.client.get("/api/settings/tags").get_json()["tags"]
        self.assertEqual(tags["tiktok"], "jazz piano #keys")
        self.assertEqual(tags["instagram"], config.DEFAULTS["caption"]["tags"]["instagram"])

    def test_bad_changes_are_refused(self):
        for body in ({"tags": {"myspace": "#x"}}, {"tags": {"youtube": 5}},
                     {"tags": {"youtube": "#x" * 300}}, {"tags": {}}, {}):
            self.assertEqual(self.client.patch("/api/settings/tags", json=body).status_code, 400, body)

    def test_posts_list_each_platforms_caption(self):
        tid = db.insert("takes", session_id=1, audio_id=1, idx=1, song="Nocturne", a_start=0,
                        a_end=60, full_in=1, full_out=50, coverage=1.0)
        db.insert("posts", take_id=tid, title="Nocturne", caption="Nocturne\n\n#jazzpiano",
                  full_in=1, full_out=50, slot="2026-12-08T18:00", status="ready")
        self.client.patch("/api/settings/tags", json={"tags": {"youtube": "#jazzpiano #piano"}})
        caps = self.client.get("/api/posts").get_json()[0]["captions"]
        self.assertEqual(caps["youtube"]["text"], "Nocturne\n\n#jazzpiano\n\n#piano")
        self.assertEqual(set(caps), {"youtube", "instagram", "facebook", "tiktok"})


if __name__ == "__main__":
    unittest.main()
