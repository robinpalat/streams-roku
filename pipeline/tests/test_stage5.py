import json
import tempfile
import unittest
from pathlib import Path

from pipeline.experimental.stage5 import build, split_epg, validate_epg_freshness

NOW = 1795989889


class Stage5Tests(unittest.TestCase):
    def test_freshness_rejects_expired_and_stale_snapshots(self):
        epg = {"generatedAt": NOW - 7 * 3600, "windowStart": NOW - 8 * 3600, "windowEnd": NOW + 1}
        with self.assertRaisesRegex(ValueError, "stale"):
            validate_epg_freshness(epg, NOW)
        expired = {"generatedAt": NOW - 30 * 3600, "windowStart": NOW - 31 * 3600, "windowEnd": NOW - 1}
        with self.assertRaisesRegex(ValueError, "expired"):
            validate_epg_freshness(expired, NOW)

    def test_freshness_accepts_fresh_window(self):
        validate_epg_freshness(
            {"generatedAt": NOW - 3600, "windowStart": NOW - 7 * 3600, "windowEnd": NOW + 23 * 3600},
            NOW,
        )

    def test_build_rejects_stale_snapshot_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "epg.json").write_text(json.dumps({
                "schema": 1, "generatedAt": NOW - 7 * 3600,
                "windowStart": NOW - 8 * 3600, "windowEnd": NOW + 1,
                "channels": {},
            }))
            (root / "universe.json").write_text("{}")
            (root / "catalog.json").write_text('{"channels": {}}')
            (root / "coverage.json").write_text('{"channels": {}}')
            with self.assertRaisesRegex(ValueError, "stale"):
                build(root / "epg.json", root / "universe.json", root / "catalog.json",
                      root / "coverage.json", None, root / "out", None, 400_000, NOW)

    def test_split_epg_preserves_all_channels_and_limits_size(self):
        epg = {
            "schema": 1,
            "version": "v",
            "generatedAt": NOW,
            "windowStart": NOW - 10,
            "windowEnd": NOW + 10,
            "channels": {
                f"C{i}": {"programs": [{"s": NOW, "t": "Title " * 20}]}
                for i in range(12)
            },
        }
        parts = split_epg(epg, 900)
        ids = [cid for _, part in parts for cid in part["channels"]]
        self.assertEqual(sorted(ids), sorted(epg["channels"]))
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(json.dumps(part, separators=(",", ":")).encode()) <= 900 or len(part["channels"]) == 1
                            for _, part in parts))

    def test_catalog_only_staging_strips_stream_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            epg = {
                "schema": 1,
                "version": "v",
                "generatedAt": NOW,
                "windowStart": NOW - 10,
                "windowEnd": NOW + 10,
                "channels": {
                    "A": {"name": "A", "programCount": 1, "programs": [{"s": NOW, "t": "A", "e": NOW + 10, "src": "x"}]},
                    "B": {"name": "B", "programCount": 1, "programs": [{"s": NOW, "t": "B", "e": NOW + 10, "src": "x"}]},
                    "C": {"name": "C", "programCount": 1, "programs": [{"s": NOW, "t": "C", "e": NOW + 10, "src": "x"}]},
                },
            }
            universe = {
                "channels": {
                    "A": {"country": "us", "languages": ["eng"]},
                    "B": {"country": "us", "languages": ["eng"]},
                    "C": {"country": "us", "languages": ["eng"]},
                },
                "languages": {"eng": {}},
            }
            catalog = {
                "schema": 1,
                "sourceId": "real",
                "generatedAt": NOW,
                "logoBase": "",
                "placeholder": "",
                "channels": {
                    "A": {"channel": "A", "feed": "", "name": "A", "logo": "", "epgId": "A"},
                    "B": {"channel": "B", "feed": "", "name": "B", "logo": "", "epgId": "B"},
                },
                "streamMap": {"https://private/A": "A"},
            }
            coverage = {"schema": 1, "sourceId": "real", "generatedAt": NOW,
                        "totals": {"withPrograms": 0}, "coverage": {"effective": 0},
                        "sourceErrors": [], "channels": {}}
            (root / "epg.json").write_text(json.dumps(epg))
            (root / "universe.json").write_text(json.dumps(universe))
            (root / "catalog.json").write_text(json.dumps(catalog))
            (root / "coverage.json").write_text(json.dumps(coverage))
            (root / "streams.m3u").write_text(
                '#EXTM3U\n#EXTINF:-1 tvg-id="A",A\nhttps://private/A\n'
                '#EXTINF:-1 tvg-id="B",B\nhttps://private/B\n'
            )
            result = build(
                root / "epg.json", root / "universe.json", root / "catalog.json",
                root / "coverage.json", root / "streams.m3u", root / "out", root / "public",
                400_000, NOW, True,
            )
            self.assertEqual(result["channels"], 2)
            self.assertEqual(result["shards"], 1)
            public_catalog = json.loads((root / "public" / "real" / "catalog.json").read_text())
            public_epg = json.loads((root / "public" / "real" / "epg.json").read_text())
            self.assertNotIn("streamMap", public_catalog)
            self.assertEqual(sorted(public_epg["channels"]), ["A", "B"])
            self.assertTrue((root / "public" / "index.html").exists())

    def test_strict_validations_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Invalid program timestamp
            epg = {
                "schema": 1,
                "version": "v",
                "generatedAt": NOW,
                "windowStart": NOW - 10,
                "windowEnd": NOW + 10,
                "channels": {
                    "A": {"name": "A", "programCount": 1, "programs": [{"s": -1, "t": "A"}]}
                },
            }
            (root / "epg.json").write_text(json.dumps(epg))
            (root / "universe.json").write_text("{}")
            (root / "catalog.json").write_text('{"channels": {"A": {"channel": "A", "name": "A"}}}')
            (root / "coverage.json").write_text('{"channels": {}}')
            with self.assertRaises(ValueError):
                build(root / "epg.json", root / "universe.json", root / "catalog.json",
                      root / "coverage.json", None, root / "out", None, 400_000, NOW, True)


if __name__ == "__main__":
    unittest.main()
