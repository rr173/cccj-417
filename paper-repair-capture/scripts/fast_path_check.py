#!/usr/bin/env python3
"""Prove recovery/GC use ticket indexes and never scan a 100k-file photo pool.

The script creates 100,000 unrelated zero-byte placeholder photo entries in a
separate archive pool, then submits one small involved repair.  A fresh
station/disk counter simulates reboot recovery and GC.  Every directory listing
performed through the storage abstraction is recorded; the check fails if any
listing touches the decoy pool.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation, LocalDisk, make_demo_request  # noqa: E402


def create_decoy_pool(pool: Path, count: int, shard_count: int = 100) -> dict:
    pool.mkdir(parents=True, exist_ok=True)
    per_shard = count // shard_count
    created = 0
    started = time.monotonic()
    for shard in range(shard_count):
        shard_dir = pool / f"shard-{shard:03d}"
        shard_dir.mkdir(parents=True, exist_ok=True)
        this_count = per_shard if shard < shard_count - 1 else count - per_shard * (shard_count - 1)
        for index in range(this_count):
            path = shard_dir / f"decoy-photo-{index:06d}.jpg"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                # A few placeholder bytes are enough to make these look like
                # photo files; scan avoidance depends on directory entries.
                os.write(fd, b"DECOY-PHOTO\n")
            finally:
                os.close(fd)
            created += 1
    return {"created": created, "seconds": round(time.monotonic() - started, 3)}


def summarize_listings(disk: LocalDisk, pool: Path) -> dict:
    paths = list(disk.listed_paths)
    decoy_hits = [path for path in paths if str(pool) in path or "other-photo-pool" in path]
    return {
        "list_calls": disk.list_calls,
        "distinct_listed_directories": sorted(set(paths)),
        "decoy_listing_hits": decoy_hits,
        "listed_path_count": len(paths),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    parser.add_argument("--decoy-count", type=int, default=100_000)
    parser.add_argument("--shards", type=int, default=100)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()

    root = Path(args.root) if args.root else Path(
        tempfile.mkdtemp(prefix="paper-repair-fast-path-")
    )
    archive_dir = root / "photo-archive"
    ticket_dir = root / "ticket-files"
    root.mkdir(parents=True, exist_ok=True)

    # First station creates layout and the one involved submission.
    station = CaptureStation(archive_dir, ticket_dir)
    pool = archive_dir / "other-photo-pool"
    decoys = create_decoy_pool(pool, args.decoy_count, args.shards)

    request = make_demo_request(
        "op-fast-current",
        "R-FAST-CURRENT",
        pages=("front", "back"),
        per_page=10,
        size=64,
        seed_prefix="fast-current",
    )
    submitted = station.submit_repair(request)

    # Reboot: a new process and a new LocalDisk metrics object.
    restarted_disk = LocalDisk()
    restarted = CaptureStation(archive_dir, ticket_dir, disk=restarted_disk)
    started = time.monotonic()
    recovery = restarted.recover()
    recovery_seconds = round(time.monotonic() - started, 6)
    recovery_listings = summarize_listings(restarted_disk, pool)

    # Withdraw the involved group and run GC with counters isolated.
    restarted.withdraw_version("R-FAST-CURRENT", submitted.version)
    restarted_disk.list_calls = 0
    restarted_disk.listed_paths.clear()
    gc = restarted.garbage_collect()
    gc_listings = summarize_listings(restarted_disk, pool)

    recovery_clean = not recovery_listings["decoy_listing_hits"]
    gc_clean = not gc_listings["decoy_listing_hits"]
    gc_reclaimed = len(gc.reclaimed) == 1
    group_gone = not (archive_dir / submitted.group_rel).exists()
    ok = recovery_clean and gc_clean and gc_reclaimed and group_gone and recovery.pending_remaining == 0

    report = {
        "ok": ok,
        "root": str(root),
        "decoy_pool": str(pool),
        "decoys": decoys,
        "involved_result": submitted.to_dict(),
        "recovery_seconds": recovery_seconds,
        "recovery": recovery.to_dict(),
        "recovery_listings": recovery_listings,
        "gc": gc.to_dict(),
        "gc_listings": gc_listings,
        "group_gone_after_gc": group_gone,
    }
    print(json.dumps(report, indent=2, sort_keys=True))

    if args.cleanup:
        shutil.rmtree(root, ignore_errors=True)
        print(f"cleaned {root}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
