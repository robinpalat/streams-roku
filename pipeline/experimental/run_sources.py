#!/usr/bin/env python3
"""Run selected iptv-org/epg grabbers in isolated batches."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from pipeline.xmltv import parse_xmltv_files

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = ROOT / "pipeline" / "experimental" / "sources.json"
DEFAULT_XMLTV = ROOT / "pipeline" / "experimental" / "xmltv"
DEFAULT_LOGS = ROOT / "pipeline" / "experimental" / "logs"
DEFAULT_STATUS = ROOT / "pipeline" / "experimental" / "status.json"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def inspect_xmltv(path: Path, now: int) -> dict:
    epg = parse_xmltv_files([path], now)
    channels = epg.get("channels") or {}
    with_programs = sum(1 for ch in channels.values() if ch.get("programCount", 0) > 0)
    programs = sum(int(ch.get("programCount", 0)) for ch in channels.values())
    return {
        "channels": len(channels),
        "withPrograms": with_programs,
        "programs": programs,
        "windowStart": epg.get("windowStart"),
        "windowEnd": epg.get("windowEnd"),
    }


def priority_prefix(enabled: bool) -> list[str]:
    if not enabled:
        return []
    prefix = []
    nice = shutil.which("nice")
    ionice = shutil.which("ionice")
    if nice:
        prefix.extend([nice, "-n", "10"])
    if ionice:
        prefix.extend([ionice, "-c", "2", "-n", "7"])
    return prefix


def command_for(source: dict, channels: Path, output: Path, days: int) -> list[str]:
    command = [
        "npm", "run", "grab", "---",
        f"--channels={channels}",
        f"--output={output}",
        f"--days={days}",
        f"--timeout={int(source.get('timeout') or 15000)}",
    ]
    if source.get("maxConnections"):
        command.append(f"--maxConnections={int(source['maxConnections'])}")
    return command


def run_source(source: dict, epg_repo: Path, xmltv_dir: Path, logs_dir: Path,
               now: int, attempts: int, low_priority: bool = True) -> dict:
    sid = str(source.get("id") or "unknown")
    channels = (ROOT / str(source.get("channels") or "")).resolve()
    output = xmltv_dir / f"{sid}.xml"
    log_path = logs_dir / f"{sid}.log"
    output.unlink(missing_ok=True)
    started = time.perf_counter()
    result = {
        "id": sid,
        "site": source.get("site", ""),
        "status": "failed",
        "attempts": 0,
        "duration": 0.0,
        "bytes": 0,
        "channels": 0,
        "withPrograms": 0,
        "programs": 0,
        "output": str(output),
        "log": str(log_path),
        "error": "",
    }
    if not channels.exists():
        result["error"] = f"channels file not found: {channels}"
        return result
    if not (epg_repo / "package.json").exists():
        result["error"] = f"not an EPG checkout: {epg_repo}"
        return result
    logs_dir.mkdir(parents=True, exist_ok=True)
    xmltv_dir.mkdir(parents=True, exist_ok=True)
    command = command_for(source, channels, output, int(source.get("days") or 1))
    launcher = priority_prefix(low_priority) + command
    total_attempts = max(1, int(attempts))
    log_lines = []
    for attempt in range(1, total_attempts + 1):
        result["attempts"] = attempt
        proc = None
        try:
            proc = subprocess.Popen(
                launcher, cwd=str(epg_repo), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
            stdout, stderr = proc.communicate(timeout=int(source.get("runTimeout") or 900))
            log_lines.append(f"attempt={attempt} command={' '.join(launcher)}")
            log_lines.append(stdout or "")
            log_lines.append(stderr or "")
            if proc.returncode == 0 and output.exists() and output.stat().st_size > 0:
                try:
                    info = inspect_xmltv(output, now)
                except Exception as exc:  # noqa: BLE001
                    result["error"] = f"invalid XMLTV: {exc}"
                else:
                    result["status"] = "ok"
                    result["bytes"] = output.stat().st_size
                    result.update(info)
                    result["error"] = ""
                    break
            result["error"] = (stderr or stdout or "grabber failed")[-1200:]
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.communicate()
            result["error"] = f"timeout after {int(source.get('runTimeout') or 900)}s"
        except Exception as exc:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            result["error"] = str(exc)
    log_path.write_text("\n".join(log_lines), encoding="utf-8")
    result["duration"] = round(time.perf_counter() - started, 3)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run experimental EPG sources")
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--epg-repo", required=True)
    parser.add_argument("--xmltv-dir", default=str(DEFAULT_XMLTV))
    parser.add_argument("--logs-dir", default=str(DEFAULT_LOGS))
    parser.add_argument("--status", default=str(DEFAULT_STATUS))
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--batch", default="")
    parser.add_argument("--max-concurrency", type=int, default=1)
    parser.add_argument("--attempts", type=int, default=1)
    parser.add_argument("--no-low-priority", action="store_true",
                        help="do not wrap grabbers with nice/ionice")
    parser.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    config = load_json(Path(args.sources))
    sources = [s for s in config.get("sources") or [] if s.get("enabled", True)]
    if args.source:
        wanted = set(args.source)
        sources = [s for s in sources if s.get("id") in wanted]
    if args.batch:
        sources = [s for s in sources if s.get("batch") == args.batch]
    if not sources:
        print("no sources selected", file=sys.stderr)
        return 2
    now = int(datetime.fromisoformat(args.now.replace("Z", "+00:00")).timestamp()) if args.now else int(datetime.now(timezone.utc).timestamp())
    epg_repo = Path(args.epg_repo)
    xmltv_dir = Path(args.xmltv_dir)
    logs_dir = Path(args.logs_dir)
    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.max_concurrency)) as pool:
        futures = {
            pool.submit(run_source, source, epg_repo, xmltv_dir, logs_dir, now,
                        args.attempts, not args.no_low_priority): source
            for source in sources
        }
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            print(f"{result['status']:6} {result['id']:10} {result['duration']:7.2f}s {result['programs']:6} programs")
    results.sort(key=lambda item: item["id"])
    status = {
        "schema": 1,
        "generatedAt": now,
        "sources": results,
        "ok": sum(1 for item in results if item["status"] == "ok"),
        "failed": sum(1 for item in results if item["status"] != "ok"),
    }
    status_path = Path(args.status)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"status: {status_path}")
    return 0 if status["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
