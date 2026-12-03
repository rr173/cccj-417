#!/usr/bin/env python3
"""Crash a real capture process at the rename-ack boundary, then restart.

The deterministic power-loss matrix uses SimulatedPowerDisk to model lost
unfsynced directory entries.  This script additionally exercises actual
subprocess restart: the worker exits with status 42 at
``archive.group_rename_ack_before_entry_fsync`` (the rename call has returned,
before the parent-directory fsync), a fresh ``recover`` process reconciles the
operation, and the same operation id is retried.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation  # noqa: E402

FAULT_POINT = "archive.group_rename_ack_before_entry_fsync"


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + result["PYTHONPATH"] if result.get("PYTHONPATH") else ""
    )
    return result


def run_cli(root: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        *args,
        "--archive-dir",
        str(root / "photo-archive"),
        "--ticket-dir",
        str(root / "ticket-files"),
    ]
    return subprocess.run(
        cmd, cwd=ROOT, env=env(), text=True, capture_output=True, timeout=timeout
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    root = Path(args.root) if args.root else Path(
        tempfile.mkdtemp(prefix="paper-repair-process-fault-")
    )
    root.mkdir(parents=True, exist_ok=True)

    crash = run_cli(
        root,
        "submit",
        "--operation",
        "op-process-fault",
        "--repair",
        "R-PROC-FAULT",
        "--pages",
        "front:2,back:2",
        "--size",
        "48",
        "--seed",
        "process-fault",
        "--fault-point",
        FAULT_POINT,
    )
    print(f"crashed worker returncode={crash.returncode} (expected 42)")
    if crash.stderr:
        print("worker stderr tail:", crash.stderr[-1000:])
    if crash.returncode != 42:
        print("FAIL: worker did not exit at injected fault point")
        return 1

    recover = run_cli(root, "recover")
    print("recover stdout:", recover.stdout.strip())
    if recover.returncode != 0:
        print("recover failed:", recover.stderr)
        return 1
    recovery = json.loads(recover.stdout)

    retry = run_cli(
        root,
        "submit",
        "--operation",
        "op-process-fault",
        "--repair",
        "R-PROC-FAULT",
        "--pages",
        "front:2,back:2",
        "--size",
        "48",
        "--seed",
        "process-fault",
    )
    if retry.returncode != 0:
        print("retry failed:", retry.stderr)
        return 1
    result = json.loads(retry.stdout)

    station = CaptureStation(root / "photo-archive", root / "ticket-files")
    reader = station.open_version_reader("R-PROC-FAULT", int(result["version"]))
    photo_count = sum(1 for _ in reader.iter_photos())

    ok = (
        recovery["operations_seen"] >= 1
        and (recovery["completed_pending"] == 1 or recovery["committed_operations"] == 1)
        and result["version"] == 1
        and result["idempotent_replay"] is True
        and photo_count == 4
    )
    report = {
        "ok": ok,
        "root": str(root),
        "fault_point": FAULT_POINT,
        "crash_returncode": crash.returncode,
        "recovery": recovery,
        "retry_result": result,
        "photos_verified": photo_count,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.cleanup:
        import shutil

        shutil.rmtree(root, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
