import json
import tempfile
import unittest
from pathlib import Path

from pipeline.universe import build_universe

NOW = 1795310354


class UniverseTests(unittest.TestCase):
    def make_catalogs(self, tmp: Path):
        spa = tmp / "spa.m3u"
        eng = tmp / "eng.m3u"
        spa.write_text(
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="Alpha.us@SD" group-title="News",Alpha\n'
            "https://x/alpha\n"
            '#EXTINF:-1 tvg-id="Beta.es@SD" group-name="General",Beta\n'
            "https://x/beta\n"
            '#EXTINF:-1 group-title="Sin ID",NoId\n'
            "https://x/noid\n",
            encoding="utf-8",
        )
        eng.write_text(
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="Alpha.us@SD" group-title="English",Alpha English\n'
            "https://x/alpha\n"
            '#EXTINF:-1 tvg-id="Gamma.uk@SD" group-title="News",Gamma\n'
            "https://x/gamma\n",
            encoding="utf-8",
        )
        return [
            {"code": "spa", "name": "Español", "url": str(spa)},
            {"code": "eng", "name": "Inglés", "url": str(eng)},
        ]

    def test_deduplicates_shared_ids_and_preserves_languages_and_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            universe = build_universe(self.make_catalogs(Path(tmp)), Path(tmp), NOW)
        self.assertEqual(universe["stats"]["uniqueTvgIds"], 3)
        self.assertEqual(universe["stats"]["rows"], 5)
        self.assertEqual(universe["stats"]["emptyTvgIds"], 1)
        alpha = universe["channels"]["Alpha.us@SD"]
        self.assertEqual(alpha["languages"], ["spa", "eng"])
        self.assertEqual(len(alpha["sources"]), 2)
        self.assertEqual(alpha["country"], "us")
        self.assertNotIn("NoId", universe["channels"])
        self.assertEqual(universe["languages"]["spa"]["canonical"], 2)
        self.assertEqual(universe["languages"]["eng"]["canonical"], 2)

    def test_country_metadata_is_not_guessed(self):
        with tempfile.TemporaryDirectory() as tmp:
            universe = build_universe(self.make_catalogs(Path(tmp)), Path(tmp), NOW)
        self.assertEqual(universe["channels"]["Beta.es@SD"]["country"], "es")
        self.assertEqual(universe["channels"]["Gamma.uk@SD"]["country"], "uk")
        self.assertEqual(universe["countries"]["us"], 1)

    def test_generation_is_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalogs = self.make_catalogs(Path(tmp))
            one = build_universe(catalogs, Path(tmp), NOW)
            two = build_universe(catalogs, Path(tmp), NOW)
        self.assertEqual(one["channels"], two["channels"])
        self.assertEqual(one["stats"], two["stats"])


if __name__ == "__main__":
    unittest.main()
