#!/usr/bin/env python3
"""Create exact-match channel XML files for the experimental sources."""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = ROOT / "pipeline" / "experimental" / "sources.json"
DEFAULT_UNIVERSE = ROOT / "pipeline" / "out" / "epg_universe.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE))
    parser.add_argument("--epg-repo", required=True)
    parser.add_argument("--out", default=str(ROOT / "pipeline" / "experimental" / "channels"))
    args = parser.parse_args(argv)
    universe = json.loads(Path(args.universe).read_text(encoding="utf-8"))
    canonical = set((universe.get("channels") or {}).keys())
    sources = json.loads(Path(args.sources).read_text(encoding="utf-8"))["sources"]
    epg_repo = Path(args.epg_repo)
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)
    summary = []
    for source in sources:
        site = source["site"]
        entries = []
        seen = set()
        site_dir = epg_repo / "sites" / site
        for path in sorted(site_dir.glob("*.channels.xml")):
            try:
                root = ET.parse(path).getroot()
            except Exception:
                continue
            for node in root.findall("channel"):
                xid = (node.attrib.get("xmltv_id") or "").strip()
                sid = (node.attrib.get("site_id") or "").strip()
                if xid not in canonical or not sid:
                    continue
                key = (sid, xid)
                if key in seen:
                    continue
                seen.add(key)
                entries.append(node)
        out = ET.Element("channels")
        for node in entries:
            out.append(node)
        out_path = out_root / f"{source['id']}.xml"
        out_path.write_bytes(ET.tostring(out, encoding="utf-8", xml_declaration=True))
        language_counts = {}
        for node in entries:
            lang = (node.attrib.get("lang") or "").strip()
            language_counts[lang] = language_counts.get(lang, 0) + 1
        source["channelCount"] = len(entries)
        source["languageCounts"] = language_counts
        summary.append({"id": source["id"], "site": site, "channels": len(entries), "languages": language_counts, "file": str(out_path)})
        print(f"{source['id']:10} {len(entries):5} {language_counts}")
    Path(args.sources).write_text(json.dumps({"schema": 1, "sources": sources}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
