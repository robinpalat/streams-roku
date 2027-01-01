#!/usr/bin/env python3
"""Prepare a local Roku staging bundle from the consolidated experimental EPG."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from pipeline.coverage import build_coverage
from pipeline.m3u import parse_m3u
from pipeline.publish import prepare as prepare_public

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EPG = ROOT / "pipeline" / "experimental" / "out" / "epg.json"
DEFAULT_UNIVERSE = ROOT / "pipeline" / "out" / "epg_universe.json"
DEFAULT_CATALOG = ROOT / "pipeline" / "out" / "real" / "catalog.json"
DEFAULT_COVERAGE = ROOT / "pipeline" / "out" / "real" / "coverage.json"
DEFAULT_M3U = ROOT / "pipeline" / "real" / "streams.m3u"
DEFAULT_OUT = ROOT / "pipeline" / "experimental" / "staging" / "real"
DEFAULT_PUBLIC = ROOT / "pipeline" / "experimental" / "staging" / "public"
DEFAULT_MAX_SHARD = 400_000


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")


def write_json(path: Path, value) -> bytes:
    data = json_bytes(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_epg_freshness(epg: dict, now: int, max_age: int = 6 * 3600) -> None:
    window_start = int(epg.get("windowStart") or 0)
    window_end = int(epg.get("windowEnd") or 0)
    generated = int(epg.get("generatedAt") or 0)
    if not window_start or not window_end or not generated:
        raise ValueError("EPG is missing generatedAt/windowStart/windowEnd")
    if now < window_start:
        raise ValueError("EPG window starts in the future")
    if now >= window_end:
        raise ValueError("EPG window has expired")
    age = now - generated
    if age < -300:
        raise ValueError("EPG generatedAt is in the future")
    if age > max_age:
        raise ValueError(f"EPG snapshot is stale: {age}s > {max_age}s")


def validate_epg_contract_and_programs(epg: dict, catalog: dict | None = None, catalog_only: bool = False) -> None:
    if epg.get("schema") != 1:
        raise ValueError("EPG schema != 1")
    channels = epg.get("channels")
    if not isinstance(channels, dict):
        raise ValueError("EPG channels missing or not a dict")
    if catalog_only and catalog is not None:
        wanted = set((catalog.get("channels") or {}).keys())
        extra = set(channels.keys()) - wanted
        if extra:
            raise ValueError(f"Limited EPG contains channels outside active catalog: {extra}")
    for cid, channel in channels.items():
        if not isinstance(channel, dict):
            raise ValueError(f"Channel {cid} is not a dict")
        programs = channel.get("programs", [])
        if not isinstance(programs, list):
            raise ValueError(f"Channel {cid} programs is not a list")
        for prog in programs:
            if not isinstance(prog, dict):
                raise ValueError(f"Channel {cid}: program is not a dict")
            s = prog.get("s")
            if s is None or not isinstance(s, int) or s <= 0:
                raise ValueError(f"Channel {cid}: program missing or invalid start timestamp {s}")
            e = prog.get("e")
            if e is not None and (not isinstance(e, int) or e <= s):
                raise ValueError(f"Channel {cid}: program invalid end timestamp {e} <= start {s}")


def epg_version(epg: dict, recompute: bool = False) -> str:
    version = str(epg.get("version") or "")
    if version and not recompute:
        return version if version.startswith("e-") else f"e-{version}"
    body = {key: value for key, value in epg.items() if key != "version"}
    return "e-" + sha(json_bytes(body))[:16]


def split_epg(epg: dict, max_bytes: int) -> list[tuple[str, dict]]:
    base = {key: value for key, value in epg.items() if key != "channels"}
    channels = epg.get("channels") or {}
    full = {**base, "channels": channels}
    if len(json_bytes(full)) <= max_bytes:
        return [("epg.json", full)]
    items = sorted(channels.items())
    shards: list[dict] = []
    current: dict = {}
    for cid, channel in items:
        trial = {**base, "channels": {**current, cid: channel}}
        if current and len(json_bytes(trial)) > max_bytes:
            shards.append(current)
            current = {cid: channel}
        else:
            current[cid] = channel
    if current:
        shards.append(current)
    return [(f"epg_{index:03d}.json", {**base, "channels": chunk})
            for index, chunk in enumerate(shards, 1)]


def bucket(ids: set[str], with_programs: set[str]) -> dict:
    total = len(ids)
    return {
        "total": total,
        "withPrograms": len(ids & with_programs),
        "coverage": round(len(ids & with_programs) / total, 6) if total else 0.0,
    }


def global_coverage(universe: dict, epg: dict) -> dict:
    canonical = universe.get("channels") or {}
    with_programs = set((epg.get("channels") or {}).keys())
    languages = {}
    for code in universe.get("languages") or {}:
        ids = {cid for cid, ch in canonical.items() if code in (ch.get("languages") or [])}
        languages[code] = bucket(ids, with_programs)
    countries: dict[str, set[str]] = {}
    for cid, ch in canonical.items():
        countries.setdefault(ch.get("country") or "unknown", set()).add(cid)
    return {
        "totals": bucket(set(canonical), with_programs),
        "byLanguage": languages,
        "byCountry": {key: bucket(ids, with_programs) for key, ids in sorted(countries.items())},
    }


def update_catalog(catalog: dict, epg: dict, now: int) -> dict:
    result = dict(catalog)
    result["generatedAt"] = now
    channels = {}
    epg_channels = epg.get("channels") or {}
    for cid, channel in (catalog.get("channels") or {}).items():
        item = dict(channel)
        item["hasEpg"] = bool(epg_channels.get(cid, {}).get("programs"))
        channels[cid] = item
    result["channels"] = channels
    return result


def coverage_from_catalog(old_coverage: dict, catalog: dict, epg: dict, now: int) -> dict:
    coverage = copy.deepcopy(old_coverage)
    channels = dict(coverage.get("channels") or {})
    epg_channels = epg.get("channels") or {}
    with_programs = 0
    without_programs = 0
    for cid, catalog_channel in (catalog.get("channels") or {}).items():
        item = dict(channels.get(cid) or {"tvgId": cid, "name": catalog_channel.get("name", "")})
        channel = epg_channels.get(cid) or {}
        programs = channel.get("programs") or []
        if programs:
            with_programs += 1
            item["status"] = "with_programs"
        else:
            without_programs += 1
            item["status"] = "without_programs"
        item["programCount"] = len(programs)
        item["unknownDurationCount"] = int(channel.get("unknownDurationCount") or 0)
        item["endKnown"] = bool(channel.get("endKnown"))
        channels[cid] = item
    totals = dict(coverage.get("totals") or {})
    totals["withPrograms"] = with_programs
    totals["withoutPrograms"] = without_programs
    totals["unknownDuration"] = sum(1 for cid in (catalog.get("channels") or {})
                                    if (epg_channels.get(cid) or {}).get("unknownDurationCount", 0))
    totals["partial"] = sum(1 for cid in (catalog.get("channels") or {})
                            if (epg_channels.get(cid) or {}).get("programs")
                            and not (epg_channels.get(cid) or {}).get("endKnown"))
    coverage["totals"] = totals
    source_channels = int(totals.get("sourceChannels") or len(channels) or 1)
    mapped = int(totals.get("mapped") or len(catalog.get("channels") or {}))
    coverage["coverage"] = {
        "potentialMapping": mapped / source_channels if source_channels else 0.0,
        "effective": with_programs / source_channels if source_channels else 0.0,
    }
    coverage["channels"] = channels
    coverage["generatedAt"] = now
    return coverage


def build(source_epg: Path, universe_path: Path | None, catalog_path: Path,
          coverage_path: Path, m3u_path: Path | None, out_dir: Path,
          public_dir: Path | None, max_shard: int, now: int | None = None,
          catalog_only: bool = False, max_age: int = 6 * 3600) -> dict:
    epg = read_json(source_epg)
    freshness_now = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    validate_epg_freshness(epg, freshness_now, max_age)
    universe = read_json(universe_path) if universe_path and universe_path.exists() else {}
    catalog = update_catalog(read_json(catalog_path), epg, now or int(epg.get("generatedAt") or datetime.now(timezone.utc).timestamp()))
    now = int(now or epg.get("generatedAt") or datetime.now(timezone.utc).timestamp())
    catalog["generatedAt"] = now
    if catalog_only:
        wanted = set((catalog.get("channels") or {}).keys())
        epg["channels"] = {cid: channel for cid, channel in (epg.get("channels") or {}).items() if cid in wanted}
        epg["version"] = epg_version(epg, recompute=True)

    validate_epg_contract_and_programs(epg, catalog, catalog_only)

    old_coverage = read_json(coverage_path)
    if m3u_path and m3u_path.exists():
        items = parse_m3u(m3u_path.read_text(encoding="utf-8", errors="replace"))
        coverage = build_coverage(
            "real", items, catalog, epg,
            failed=[],
            generated_at=now,
            source_errors=old_coverage.get("sourceErrors") or [],
        )
    else:
        coverage = coverage_from_catalog(old_coverage, catalog, epg, now)
    coverage["global"] = global_coverage(universe, epg) if universe else {
        "totals": {"total": 0, "withPrograms": len(epg.get("channels") or {}), "coverage": 0.0},
        "byLanguage": {},
        "byCountry": {},
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("epg*.json"):
        stale.unlink()
    catalog_bytes = write_json(out_dir / "catalog.json", catalog)
    catalog_hash = sha(catalog_bytes)
    catalog_version = "c-" + catalog_hash[:16]
    catalog["version"] = catalog_version
    catalog_bytes = write_json(out_dir / "catalog.json", catalog)
    catalog_hash = sha(catalog_bytes)

    shards = split_epg(epg, max_shard)
    if catalog_only and len(shards) > 1:
        raise ValueError("Limited EPG generated shards")
    version = epg_version(epg)
    epg_files = []
    for name, shard in shards:
        shard["version"] = version
        data = write_json(out_dir / name, shard)
        epg_files.append({"version": version, "file": name, "hash": sha(data), "size": len(data)})
    if len(shards) == 1:
        epg_entry = epg_files[0]
    else:
        epg_entry = {
            "version": version,
            "files": epg_files,
            "sharded": True,
            "hash": sha(json_bytes(epg)),
            "size": len(json_bytes(epg)),
        }

    coverage_bytes = write_json(out_dir / "coverage.json", coverage)
    coverage_hash = sha(coverage_bytes)
    manifest = {
        "schema": 1,
        "version": "m-" + sha((catalog_hash + str(epg_entry.get("hash") or "") + coverage_hash).encode())[:16],
        "generatedAt": now,
        "refreshAfter": now + 3600,
        "windowStart": epg.get("windowStart"),
        "windowEnd": epg.get("windowEnd"),
        "catalog": {"version": catalog_version, "file": "catalog.json", "hash": catalog_hash, "size": len(catalog_bytes)},
        "epg": epg_entry,
        "coverage": {"file": "coverage.json", "hash": coverage_hash, "size": len(coverage_bytes)},
    }
    write_json(out_dir / "latest.json", manifest)
    public_result = prepare_public(out_dir, public_dir) if public_dir else None
    return {
        "source": str(out_dir),
        "public": str(public_dir) if public_dir else "",
        "sourceId": "real",
        "channels": len(epg.get("channels") or {}),
        "programs": sum(int(ch.get("programCount") or 0) for ch in (epg.get("channels") or {}).values()),
        "shards": len(shards),
        "maxShardBytes": max((entry["size"] for entry in epg_files), default=0),
        "coverage": coverage["coverage"],
        "global": coverage["global"]["totals"],
        "catalogOnly": catalog_only,
        "publicResult": public_result,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare local Roku staging artifacts")
    parser.add_argument("--epg", default=str(DEFAULT_EPG))
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE))
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--coverage", default=str(DEFAULT_COVERAGE))
    parser.add_argument("--m3u", default=str(DEFAULT_M3U))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--public", default=str(DEFAULT_PUBLIC))
    parser.add_argument("--max-shard-size", type=int, default=DEFAULT_MAX_SHARD)
    parser.add_argument("--max-age-seconds", type=int, default=6 * 3600)
    parser.add_argument("--catalog-only", action="store_true",
                        help="limit EPG to tvg-id present in the catalog")
    parser.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    now = int(datetime.fromisoformat(args.now.replace("Z", "+00:00")).timestamp()) if args.now else None
    public = Path(args.public) if args.public else None
    universe = Path(args.universe) if args.universe else None
    m3u = Path(args.m3u) if args.m3u else None
    try:
        result = build(
            Path(args.epg), universe, Path(args.catalog), Path(args.coverage),
            m3u, Path(args.out), public, args.max_shard_size,
            now, args.catalog_only, args.max_age_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
