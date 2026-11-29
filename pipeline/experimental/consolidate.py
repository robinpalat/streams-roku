#!/usr/bin/env python3
"""Consolidate experimental XMLTV sources into one deterministic EPG."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from pipeline.m3u import normalized_name
from pipeline.xmltv import parse_xmltv_files

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_UNIVERSE = ROOT / "pipeline" / "out" / "epg_universe.json"
DEFAULT_REGISTRY = ROOT / "pipeline" / "config" / "epg_mappings.json"
DEFAULT_SOURCES = ROOT / "pipeline" / "experimental" / "sources.json"
DEFAULT_XMLTV = ROOT / "pipeline" / "experimental" / "xmltv"
DEFAULT_OUT = ROOT / "pipeline" / "experimental" / "out"
DEFAULT_BASELINE = ROOT / "pipeline" / "out" / "real" / "epg.json"


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class Recorder:
    def __init__(self, limit: int):
        self.limit = max(0, int(limit))
        self.total = 0
        self.samples: list[dict] = []

    def add(self, **item) -> None:
        self.total += 1
        if len(self.samples) < self.limit:
            self.samples.append(item)

    def as_dict(self, kind: str) -> dict:
        return {"type": kind, "total": self.total, "samples": self.samples}


class Resolver:
    def __init__(self, universe: dict, registry: dict):
        self.canonical = universe.get("channels") or {}
        self.by_pair: dict[tuple[str, str], str] = {}
        self.by_xmltv: dict[str, set[str]] = {}
        for mapping in registry.get("mappings") or []:
            if mapping.get("verified") is not True:
                continue
            cid = str(mapping.get("canonical_tvg_id") or "")
            xid = str(mapping.get("xmltv_channel_id") or "")
            source = str(mapping.get("source") or "")
            if not cid or not xid or cid not in self.canonical:
                continue
            if source:
                self.by_pair[(source, xid)] = cid
            self.by_xmltv.setdefault(xid, set()).add(cid)

    def resolve(self, source: str, xmltv_id: str) -> tuple[str | None, str]:
        if xmltv_id in self.canonical:
            return xmltv_id, "exact"
        cid = self.by_pair.get((source, xmltv_id))
        if not cid:
            cid = self.by_pair.get((f"guide-{source}.xml", xmltv_id))
        if cid:
            return cid, "alias"
        matches = self.by_xmltv.get(xmltv_id) or set()
        if len(matches) == 1:
            return next(iter(matches)), "alias"
        if len(matches) > 1:
            return None, "ambiguous"
        return None, "unmatched"


def load_source(path: Path, source: dict, resolver: Resolver, now: int,
                unknown: Recorder) -> tuple[dict, dict]:
    sid = str(source.get("id") or "")
    result = {
        "id": sid,
        "site": source.get("site", ""),
        "status": "failed",
        "bytes": 0,
        "channels": 0,
        "withPrograms": 0,
        "mappedChannels": 0,
        "unmatchedChannels": 0,
        "programs": 0,
        "configuredChannels": int(source.get("channelCount") or 0),
        "error": "",
    }
    candidates: dict[str, list[dict]] = {}
    if not path.exists() or path.stat().st_size == 0:
        result["error"] = "missing or empty XMLTV"
        return result, candidates
    result["bytes"] = path.stat().st_size
    try:
        root = ET.parse(str(path)).getroot()
        if root.tag != "tv":
            raise ValueError(f"unexpected root {root.tag!r}")
        epg = parse_xmltv_files([path], now)
    except (ET.ParseError, OSError, ValueError) as exc:
        result["error"] = str(exc)
        return result, candidates
    result["status"] = "ok"
    result["channels"] = len(epg.get("channels") or {})
    priority = int(source.get("priority") or 100)
    for xmltv_id, channel in (epg.get("channels") or {}).items():
        programs = channel.get("programs") or []
        if programs:
            result["withPrograms"] += 1
        result["programs"] += len(programs)
        cid, mapping = resolver.resolve(sid, xmltv_id)
        if not cid:
            result["unmatchedChannels"] += 1
            unknown.add(source=sid, xmltvChannelId=xmltv_id, name=channel.get("name", ""),
                        reason=mapping, programCount=len(programs))
            continue
        result["mappedChannels"] += 1
        for program in programs:
            item = dict(program)
            item["src"] = sid
            item["priority"] = priority
            item["mapping"] = mapping
            candidates.setdefault(cid, []).append(item)
    return result, candidates


def program_key(program: dict) -> tuple:
    return (int(program["s"]), program.get("e"), normalized_name(str(program.get("t") or "")))


def ranges_overlap(one: dict, two: dict) -> bool:
    if "e" not in one or "e" not in two:
        return False
    return one["s"] < two["e"] and two["s"] < one["e"]


def possible_unknown_overlap(one: dict, two: dict) -> bool:
    if "e" in one and "e" in two:
        return False
    first, second = sorted((one, two), key=lambda item: item["s"])
    return "e" not in first or first["s"] == second["s"]


def merge_channel(cid: str, candidates: list[dict], policy: str,
                  conflicts: Recorder, duplicates: Recorder,
                  unknown_overlaps: Recorder) -> tuple[list[dict], dict]:
    ordered = sorted(candidates, key=lambda p: (p["s"], p["priority"], p["src"], p.get("t", "")))
    selected: list[dict] = []
    seen: dict[tuple, dict] = {}
    for candidate in ordered:
        key = program_key(candidate)
        previous = seen.get(key)
        if previous is not None:
            if candidate["priority"] < previous["priority"]:
                selected.remove(previous)
                seen.pop(key, None)
                duplicates.add(canonical=cid, kept=candidate["src"], dropped=previous["src"],
                               start=candidate["s"], stop=candidate.get("e"), title=candidate.get("t", ""))
            else:
                duplicates.add(canonical=cid, kept=previous["src"], dropped=candidate["src"],
                               start=candidate["s"], stop=candidate.get("e"), title=candidate.get("t", ""))
                continue
        overlaps = [existing for existing in selected if ranges_overlap(existing, candidate)]
        if not overlaps:
            selected.append(candidate)
            seen[key] = candidate
            continue
        if policy == "keep":
            selected.append(candidate)
            seen[key] = candidate
            conflicts.add(canonical=cid, kept=candidate["src"], dropped=overlaps[0]["src"],
                          start=candidate["s"], stop=candidate.get("e"), title=candidate.get("t", ""),
                          reason="policy_keep")
            continue
        blocking = [existing for existing in overlaps if existing["priority"] <= candidate["priority"]]
        if blocking:
            conflicts.add(canonical=cid, kept=blocking[0]["src"], dropped=candidate["src"],
                          start=candidate["s"], stop=candidate.get("e"), title=candidate.get("t", ""),
                          reason="priority")
            continue
        for existing in overlaps:
            selected.remove(existing)
            seen.pop(program_key(existing), None)
            conflicts.add(canonical=cid, kept=candidate["src"], dropped=existing["src"],
                          start=existing["s"], stop=existing.get("e"), title=existing.get("t", ""),
                          reason="priority")
        selected.append(candidate)
        seen[key] = candidate
    # A no-stop programme cannot be proven to overlap: preserve it and surface it.
    for one_index, one in enumerate(selected):
        for two in selected[one_index + 1:]:
            if possible_unknown_overlap(one, two):
                unknown_overlaps.add(canonical=cid, one=one["src"], two=two["src"],
                                     start=one["s"], stop=one.get("e"), title=one.get("t", ""))
    selected.sort(key=lambda p: (p["s"], p.get("e") or 0, p["src"]))
    for program in selected:
        program.pop("priority", None)
        program.pop("mapping", None)
    stats = {
        "inputPrograms": len(candidates),
        "programs": len(selected),
        "sources": len({p["src"] for p in selected}),
        "unknownDurationCount": sum(1 for p in selected if "e" not in p),
    }
    return selected, stats


def build_epg(universe: dict, merged: dict[str, list[dict]], now: int) -> dict:
    canonical = universe.get("channels") or {}
    channels = {}
    for cid in sorted(merged):
        programs = merged[cid]
        if not programs:
            continue
        known = [p["e"] for p in programs if "e" in p]
        last_stop = max(known) if known else None
        end_known = False
        if programs and "e" in programs[-1] and last_stop is not None:
            end_known = last_stop >= now + 24 * 3600
        info = canonical.get(cid) or {}
        channels[cid] = {
            "name": info.get("name") or cid,
            "icon": info.get("logo") or "",
            "programCount": len(programs),
            "unknownDurationCount": sum(1 for p in programs if "e" not in p),
            "lastStop": last_stop,
            "endKnown": end_known,
            "sources": sorted({p["src"] for p in programs}),
            "programs": programs,
        }
    body = {
        "schema": 1,
        "generatedAt": now,
        "windowStart": now - 6 * 3600,
        "windowEnd": now + 24 * 3600,
        "channels": channels,
    }
    digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    body["version"] = digest[:16]
    return body


def bucket(ids: set[str], with_programs: set[str]) -> dict:
    total = len(ids)
    return {
        "total": total,
        "withPrograms": len(ids & with_programs),
        "coverage": round(len(ids & with_programs) / total, 6) if total else 0.0,
    }


def build_report(universe: dict, epg: dict, source_results: list[dict],
                 policy: str, now: int, baseline: dict | None,
                 conflict_logs: dict[str, dict], unmatched: dict,
                 scope_mode: str = "full") -> dict:
    canonical = universe.get("channels") or {}
    epg_channels = epg.get("channels") or {}
    with_programs = set(epg_channels)
    languages = {}
    for code in universe.get("languages") or {}:
        ids = {cid for cid, ch in canonical.items() if code in (ch.get("languages") or [])}
        languages[code] = bucket(ids, with_programs)
    countries = {}
    for cid, ch in canonical.items():
        countries.setdefault(ch.get("country") or "unknown", set()).add(cid)
    country_stats = {key: bucket(ids, with_programs) for key, ids in sorted(countries.items())}
    baseline_channels = (baseline or {}).get("channels") or {}
    baseline_ids = set(baseline_channels)
    new_ids = with_programs - baseline_ids
    lost_ids = baseline_ids - with_programs
    source_programs = sum(int(row.get("programs") or 0) for row in source_results)
    program_counts = [int(ch.get("programCount") or 0) for ch in epg_channels.values()]
    configured_channels = sum(int(row.get("configuredChannels") or 0) for row in source_results)
    output_channels = sum(int(row.get("channels") or 0) for row in source_results)
    baseline_note = ("all baseline channels are present"
                     if not lost_ids else
                     "baseline channels absent from this run are not regressions")
    return {
        "schema": 1,
        "generatedAt": now,
        "policy": policy,
        "scope": {
            "mode": scope_mode,
            "sample": scope_mode == "sample",
            "configuredChannelEntries": configured_channels,
            "outputChannels": output_channels,
            "note": "configured entries may resolve to fewer unique XMLTV channel ids",
        },
        "totals": {
            "canonicalIds": len(canonical),
            "withPrograms": len(with_programs),
            "programs": sum(program_counts),
            "coverage": round(len(with_programs) / len(canonical), 6) if canonical else 0.0,
            "sourcesConfigured": len(source_results),
            "sourcesOk": sum(1 for row in source_results if row.get("status") == "ok"),
            "sourcesFailed": sum(1 for row in source_results if row.get("status") != "ok"),
            "sourcePrograms": source_programs,
            "mergedPrograms": sum(program_counts),
            "duplicatePrograms": conflict_logs["duplicates"]["total"],
            "overlapConflicts": conflict_logs["conflicts"]["total"],
            "unknownOverlaps": conflict_logs["unknownOverlaps"]["total"],
            "unmatchedChannels": unmatched["total"],
        },
        "byLanguage": languages,
        "byCountry": country_stats,
        "sources": source_results,
        "merge": conflict_logs,
        "unmatched": unmatched,
        "baseline": {
            "ids": len(baseline_ids),
            "programs": sum(int(ch.get("programCount") or 0) for ch in baseline_channels.values()),
            "newIds": len(new_ids),
            "newIdsSample": sorted(new_ids)[:100],
            "baselineIdsNotIncluded": sorted(lost_ids),
            "baselineNote": baseline_note,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consolidate experimental XMLTV sources")
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE))
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--xmltv-dir", default=str(DEFAULT_XMLTV))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--policy", choices=["priority", "keep"], default="priority")
    parser.add_argument("--conflict-limit", type=int, default=500)
    parser.add_argument("--scope", choices=["full", "sample"], default="full")
    parser.add_argument("--now", default=None)
    parser.add_argument("--source", action="append", default=[])
    args = parser.parse_args(argv)
    now = int(datetime.fromisoformat(args.now.replace("Z", "+00:00")).timestamp()) if args.now else int(datetime.now(timezone.utc).timestamp())
    universe = read_json(Path(args.universe))
    if not universe:
        print(f"universe not found: {args.universe}", file=sys.stderr)
        return 2
    registry = read_json(Path(args.registry), {"mappings": []})
    config = read_json(Path(args.sources), {"sources": []})
    selected = [row for row in config.get("sources") or [] if row.get("enabled", True)]
    if args.source:
        wanted = set(args.source)
        selected = [row for row in selected if row.get("id") in wanted]
    resolver = Resolver(universe, registry)
    conflicts = Recorder(args.conflict_limit)
    duplicates = Recorder(args.conflict_limit)
    unknown_overlaps = Recorder(args.conflict_limit)
    unknown = Recorder(args.conflict_limit)
    candidates: dict[str, list[dict]] = {}
    source_results = []
    for source in selected:
        path = Path(args.xmltv_dir) / f"{source.get('id')}.xml"
        result, found = load_source(path, source, resolver, now, unknown)
        source_results.append(result)
        for cid, programs in found.items():
            candidates.setdefault(cid, []).extend(programs)
    merged = {}
    merge_stats = {}
    for cid, programs in sorted(candidates.items()):
        merged[cid], merge_stats[cid] = merge_channel(
            cid, programs, args.policy, conflicts, duplicates, unknown_overlaps,
        )
    epg = build_epg(universe, merged, now)
    baseline = read_json(Path(args.baseline)) if args.baseline else None
    conflict_logs = {
        "conflicts": conflicts.as_dict("overlap"),
        "duplicates": duplicates.as_dict("duplicate"),
        "unknownOverlaps": unknown_overlaps.as_dict("unknown_overlap"),
    }
    report = build_report(universe, epg, source_results, args.policy, now, baseline,
                          conflict_logs, unknown.as_dict("unmatched"), args.scope)
    report["mergeChannels"] = merge_stats
    out_dir = Path(args.out_dir)
    write_json(out_dir / "epg.json", epg)
    write_json(out_dir / "coverage.json", report)
    write_json(out_dir / "conflicts.json", {
        "schema": 1,
        "generatedAt": now,
        "policy": args.policy,
        **conflict_logs,
    })
    write_json(out_dir / "sources.json", {"schema": 1, "generatedAt": now, "sources": source_results})
    print(f"ids: {report['totals']['withPrograms']}/{report['totals']['canonicalIds']} "
          f"programs: {report['totals']['programs']} "
          f"duplicates: {duplicates.total} overlaps: {conflicts.total} "
          f"unknown-overlaps: {unknown_overlaps.total}")
    print(f"written: {out_dir}")
    return 0 if report["totals"]["sourcesFailed"] == 0 or not selected else 1


if __name__ == "__main__":
    raise SystemExit(main())
