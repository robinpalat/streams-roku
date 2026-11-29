#!/usr/bin/env python3
"""Build a canonical channel universe from the six iptv-org language catalogs."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .m3u import validate_m3u

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "pipeline" / "config" / "language_catalogs.json"
DEFAULT_OUT = ROOT / "pipeline" / "out" / "epg_universe.json"


def load_text(value: str, base_dir: Path) -> str:
    if value.startswith(("http://", "https://")):
        request = urllib.request.Request(value, headers={"User-Agent": "StreamsRoku/1.0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8", errors="replace")
    path = Path(value)
    if not path.is_absolute():
        path = base_dir / path
    return path.read_text(encoding="utf-8", errors="replace")


def sha(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def build_universe(catalogs: list[dict], base_dir: Path, now: int | None = None) -> dict:
    now = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    channels: dict[str, dict] = {}
    catalog_stats = {}
    empty_ids = 0
    rows = 0
    invalid_items = 0

    for catalog in catalogs:
        code = str(catalog.get("code") or "").strip()
        name = str(catalog.get("name") or code)
        url = str(catalog.get("url") or "").strip()
        if not code or not url:
            raise ValueError("catalog requires code and url")
        text = load_text(url, base_dir)
        validation = validate_m3u(text)
        if not validation.ok:
            raise ValueError(f"catalog {code}: invalid M3U: {validation.reason}")
        catalog_stats[code] = {
            "name": name,
            "url": url,
            "bytes": len(text.encode("utf-8")),
            "sha256": sha(text),
            "rows": len(validation.items),
            "uniqueTvgIds": 0,
            "countries": 0,
        }
        seen_in_catalog = set()
        for item in validation.items:
            rows += 1
            tvg_id = (item.tvg_id or "").strip()
            if not tvg_id:
                empty_ids += 1
                continue
            if not item.url or not item.name:
                invalid_items += 1
            seen_in_catalog.add(tvg_id)
            if tvg_id not in channels:
                channels[tvg_id] = {
                    "tvgId": tvg_id,
                    "name": item.name,
                    "names": [item.name] if item.name else [],
                    "country": item.country or "",
                    "countries": [item.country] if item.country else [],
                    "groups": [item.group] if item.group else [],
                    "languages": [],
                    "sources": [],
                    "logo": item.logo_url or "",
                    "urls": [item.url] if item.url else [],
                }
            ch = channels[tvg_id]
            if item.name and item.name not in ch["names"]:
                ch["names"].append(item.name)
            if item.country and item.country not in ch["countries"]:
                ch["countries"].append(item.country)
                if not ch["country"]:
                    ch["country"] = item.country
            if item.group and item.group not in ch["groups"]:
                ch["groups"].append(item.group)
            if code not in ch["languages"]:
                ch["languages"].append(code)
            if item.url and item.url not in ch["urls"]:
                ch["urls"].append(item.url)
            ch["sources"].append({
                "language": code,
                "languageName": name,
                "name": item.name,
                "url": item.url,
                "group": item.group,
                "logo": item.logo_url,
            })
        catalog_stats[code]["uniqueTvgIds"] = len(seen_in_catalog)
        catalog_stats[code]["countries"] = len({channels[i]["country"] for i in seen_in_catalog if i in channels and channels[i]["country"]})

    by_language = {}
    for code, info in catalog_stats.items():
        values = [ch for ch in channels.values() if code in ch["languages"]]
        by_language[code] = {
            "name": info["name"],
            "rows": info["rows"],
            "uniqueTvgIds": info["uniqueTvgIds"],
            "canonical": len(values),
            "countries": len({ch["country"] for ch in values if ch["country"]}),
        }
    by_country = {}
    for ch in channels.values():
        country = ch["country"] or "unknown"
        by_country[country] = by_country.get(country, 0) + 1

    return {
        "schema": 1,
        "generatedAt": now,
        "catalogs": catalog_stats,
        "languages": by_language,
        "countries": dict(sorted(by_country.items())),
        "stats": {
            "rows": rows,
            "uniqueTvgIds": len(channels),
            "duplicateRows": rows - len(channels) - empty_ids,
            "emptyTvgIds": empty_ids,
            "invalidItems": invalid_items,
            "countries": len(by_country),
        },
        "channels": dict(sorted(channels.items())),
    }


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build canonical iptv-org channel universe")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--base-dir", default=str(ROOT))
    parser.add_argument("--now", default=None, help="ISO-8601 timestamp")
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    catalogs = config.get("catalogs") or []
    if not catalogs:
        print("no catalogs configured", file=sys.stderr)
        return 2
    now = int(datetime.fromisoformat(args.now.replace("Z", "+00:00")).timestamp()) if args.now else None
    universe = build_universe(catalogs, Path(args.base_dir), now)
    write_json(Path(args.out), universe)
    print(f"canonical channels: {universe['stats']['uniqueTvgIds']}")
    print(f"rows: {universe['stats']['rows']} languages: {len(universe['languages'])} countries: {universe['stats']['countries']}")
    print(f"written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
