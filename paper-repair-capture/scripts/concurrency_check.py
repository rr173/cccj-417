#!/usr/bin/env python3
"""Run two real capture processes concurrently on disjoint repairs.

Each child invokes ``python -m capture_station.cli submit`` against the same
archive/ticket directories but a different repair and operation id.  The
parent then verifies both committed versions and every photo hash through the
durable reader path.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation  # noqa: E402


def run_one_process(
    archive_dir: Path,
    ticket_dir: Path,
    *,
    operation: str,
    repair: str,
    pages: str,
    size: int,
    seed: str,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        "submit",
        "--archive-dir",
        str(archive_dir),
        "--ticket-dir",
        str(ticket_dir),
        "--operation",
        operation,
        "--repair",
        repair,
        "--pages",
        pages,
        "--size",
        str(size),
        "--seed",
        seed,
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        check=False,
        text=True,
        capture_output=True,
        timeout=120,
    )


def launch_pair(
    root: Path,
    round_index: int,
    *,
    photo_count_per_page: int,
    size: int,
) -> dict:
    archive_dir = root / "photo-archive"
    ticket_dir = root / "ticket-files"
    archive_dir.mkdir(parents=True, exist_ok=True)
    ticket_dir.mkdir(parents=True, exist_ok=True)

    jobs = [
        {
            "name": "process-A",
            "operation": f"op-conc-a-r{round_index}",
            "repair": f"R-CONC-A",
            "seed": f"conc-a-r{round_index}",
        },
        {
            "name": "process-B",
            "operation": f"op-conc-b-r{round_index}",
            "repair": f"R-CONC-B",
            "seed": f"conc-b-r{round_index}",
        },
    ]
    pages = f"front:{photo_count_per_page},back:{photo_count_per_page}"

    started = time.monotonic()
    processes = []
    for job in jobs:
        cmd = [
            sys.executable,
            "-m",
            "capture_station.cli",
            "submit",
            "--archive-dir",
            str(archive_dir),
            "--ticket-dir",
            str(ticket_dir),
            "--operation",
            job["operation"],
            "--repair",
            job["repair"],
            "--pages",
            pages,
            "--size",
            str(size),
            "--seed",
            job["seed"],
        ]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        processes.append(
            (
                job["name"],
                job,
                subprocess.Popen(
                    cmd,
                    cwd=ROOT,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
            )
        )

    outcomes = []
    for name, job, proc in processes:
        stdout, stderr = proc.communicate(timeout=120)
        outcomes.append(
            {
                "name": name,
                "job": job,
                "returncode": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
            }
        )
    elapsed = time.monotonic() - started

    station = CaptureStation(archive_dir, ticket_dir)
    verified = {}
    for outcome in outcomes:
        if outcome["returncode"] != 0:
            continue
        result = json.loads(outcome["stdout"])
        reader = station.open_version_reader(
            outcome["job"]["repair"], int(result["version"])
        )
        count = 0
        for _info, _data in reader.iter_photos():
            count += 1
        expected = 2 * photo_count_per_page
        verified[outcome["job"]["repair"]] = {
            "version": result["version"],
            "photos_verified": count,
            "expected": expected,
            "idempotent_replay": result["idempotent_replay"],
        }

    ok = all(item["returncode"] == 0 for item in outcomes)
    ok = ok and all(
        info["photos_verified"] == info["expected"] for info in verified.values()
    ) and len(verified) == 2
    return {
        "round": round_index,
        "ok": ok,
        "elapsed_seconds": round(elapsed, 3),
        "outcomes": [
            {
                "name": item["name"],
                "operation": item["job"]["operation"],
                "repair": item["job"]["repair"],
                "returncode": item["returncode"],
                "stderr_tail": item["stderr"][-1000:],
            }
            for item in outcomes
        ],
        "verified": verified,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--photos-per-page", type=int, default=50)
    parser.add_argument("--size", type=int, default=64)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()

    root = Path(args.root) if args.root else Path(
        tempfile.mkdtemp(prefix="paper-repair-concurrency-")
    )
    root.mkdir(parents=True, exist_ok=True)
    reports = []
    try:
        for round_index in range(args.rounds):
            report = launch_pair(
                root,
                round_index,
                photo_count_per_page=args.photos_per_page,
                size=args.size,
            )
            reports.append(report)
            print(
                f"round {round_index}: ok={report['ok']} "
                f"elapsed={report['elapsed_seconds']}s verified={report['verified']}"
            )
            for outcome in report["outcomes"]:
                if outcome["returncode"] != 0:
                    print(f"  {outcome['name']} failed rc={outcome['returncode']}\n{outcome['stderr_tail']}")
        overall = all(item["ok"] for item in reports)
        print(json.dumps({"ok": overall, "root": str(root), "rounds": reports}, indent=2))
        return 0 if overall else 1
    finally:
        if args.cleanup:
            import shutil

            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
