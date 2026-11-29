import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pipeline.experimental.consolidate import (
    Recorder,
    Resolver,
    merge_channel,
    possible_unknown_overlap,
)


def program(start, stop, title, source, priority, **extra):
    item = {"s": start, "t": title, "src": source, "priority": priority, **extra}
    if stop is not None:
        item["e"] = stop
    return item


def merge(items, policy="priority", limit=100):
    conflicts = Recorder(limit)
    duplicates = Recorder(limit)
    unknown = Recorder(limit)
    programs, stats = merge_channel("A.us@SD", items, policy, conflicts, duplicates, unknown)
    return programs, stats, conflicts, duplicates, unknown


class ExperimentalConsolidationTests(unittest.TestCase):
    def test_duplicate_keeps_higher_priority_source(self):
        programs, stats, _, duplicates, _ = merge([
            program(100, 200, "News", "low", 20),
            program(100, 200, "News", "high", 10),
        ])
        self.assertEqual(len(programs), 1)
        self.assertEqual(programs[0]["src"], "high")
        self.assertEqual(duplicates.total, 1)
        self.assertEqual(stats["inputPrograms"], 2)

    def test_complementary_programs_are_preserved(self):
        programs, stats, conflicts, duplicates, _ = merge([
            program(100, 200, "One", "a", 10),
            program(200, 300, "Two", "b", 10),
        ])
        self.assertEqual(len(programs), 2)
        self.assertEqual(conflicts.total, 0)
        self.assertEqual(duplicates.total, 0)
        self.assertEqual(stats["sources"], 2)

    def test_overlap_uses_source_priority(self):
        programs, _, conflicts, _, _ = merge([
            program(100, 200, "Old", "low", 20),
            program(150, 250, "New", "high", 10),
        ])
        self.assertEqual([p["t"] for p in programs], ["New"])
        self.assertEqual(conflicts.total, 1)
        self.assertEqual(conflicts.samples[0]["kept"], "high")

    def test_no_stop_program_is_not_silently_discarded(self):
        programs, stats, _, _, unknown = merge([
            program(100, None, "Open", "a", 10),
            program(150, 250, "Next", "b", 20),
        ])
        self.assertEqual([p["t"] for p in programs], ["Open", "Next"])
        self.assertEqual(stats["unknownDurationCount"], 1)
        self.assertEqual(unknown.total, 1)

    def test_keep_policy_preserves_overlaps(self):
        programs, _, conflicts, _, _ = merge([
            program(100, 200, "One", "a", 10),
            program(150, 250, "Two", "b", 20),
        ], policy="keep")
        self.assertEqual(len(programs), 2)
        self.assertEqual(conflicts.total, 1)
        self.assertEqual(conflicts.samples[0]["reason"], "policy_keep")

    def test_unknown_overlap_detection(self):
        self.assertTrue(possible_unknown_overlap(
            {"s": 100, "t": "Open", "src": "a"},
            {"s": 150, "e": 250, "t": "Next", "src": "b"},
        ))
        self.assertFalse(possible_unknown_overlap(
            {"s": 100, "e": 150, "t": "One", "src": "a"},
            {"s": 150, "e": 250, "t": "Two", "src": "b"},
        ))

    def test_resolver_exact_alias_and_ambiguous(self):
        universe = {"channels": {"A": {}, "B": {}, "C": {}}}
        registry = {"mappings": [
            {"canonical_tvg_id": "A", "xmltv_channel_id": "a", "source": "x", "verified": True},
            {"canonical_tvg_id": "B", "xmltv_channel_id": "same", "source": "x", "verified": True},
            {"canonical_tvg_id": "C", "xmltv_channel_id": "same", "source": "y", "verified": True},
        ]}
        resolver = Resolver(universe, registry)
        self.assertEqual(resolver.resolve("x", "A"), ("A", "exact"))
        self.assertEqual(resolver.resolve("x", "a"), ("A", "alias"))
        self.assertEqual(resolver.resolve("x", "same"), ("B", "alias"))
        self.assertEqual(resolver.resolve("z", "same"), (None, "ambiguous"))

    def test_cli_writes_experimental_outputs_without_touching_baseline(self):
        from pipeline.experimental.consolidate import main
        now = 1795240800
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            universe = {"channels": {
                "A": {"name": "A", "logo": "", "country": "us", "languages": ["eng"]},
                "B": {"name": "B", "logo": "", "country": "us", "languages": ["eng"]},
            }, "languages": {"eng": {}}}
            sources = {"sources": [{"id": "x", "priority": 10, "channelCount": 2}]}
            xml = """<?xml version="1.0"?><tv>
            <channel id="A"><display-name>A</display-name></channel>
            <channel id="B"><display-name>B</display-name></channel>
            <programme start="20261121050000 +0000" stop="20261121060000 +0000" channel="A"><title>One</title></programme>
            <programme start="20261121050000 +0000" stop="20261121060000 +0000" channel="B"><title>Two</title></programme>
            </tv>"""
            (root / "universe.json").write_text(json.dumps(universe))
            (root / "registry.json").write_text(json.dumps({"mappings": []}))
            (root / "sources.json").write_text(json.dumps(sources))
            (root / "xmltv").mkdir()
            (root / "xmltv" / "x.xml").write_text(xml)
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps({"channels": {"A": {"programCount": 1}}}))
            baseline_before = baseline.read_text()
            with redirect_stdout(io.StringIO()):
                code = main([
                    "--universe", str(root / "universe.json"),
                    "--registry", str(root / "registry.json"),
                    "--sources", str(root / "sources.json"),
                    "--xmltv-dir", str(root / "xmltv"),
                    "--out-dir", str(root / "out"),
                    "--baseline", str(baseline),
                    "--now", "2026-11-21T06:00:00Z",
                ])
            self.assertEqual(code, 0)
            epg = json.loads((root / "out" / "epg.json").read_text())
            report = json.loads((root / "out" / "coverage.json").read_text())
            self.assertEqual(set(epg["channels"]), {"A", "B"})
            self.assertEqual(report["totals"]["withPrograms"], 2)
            self.assertEqual(report["baseline"]["newIds"], 1)
            self.assertEqual(report["scope"]["mode"], "full")
            self.assertFalse(report["scope"]["sample"])
            self.assertEqual(baseline.read_text(), baseline_before)


if __name__ == "__main__":
    unittest.main()
