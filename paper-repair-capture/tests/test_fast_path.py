"""Fast-path recovery must not traverse a large unrelated photo pool."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation, SimulatedPowerDisk, make_demo_request  # noqa: E402


class FastPathTests(unittest.TestCase):
    def test_recovery_and_gc_only_list_ticket_and_known_directories(self) -> None:
        disk = SimulatedPowerDisk()
        archive_root = Path("/fast-path/photo-archive")
        ticket_root = Path("/fast-path/ticket-files")
        pool = archive_root / "other-photo-pool"

        # Build 100,000 unrelated photo directory entries in the simulated disk.
        total = 100_000
        shards = 100
        per_shard = total // shards
        for shard in range(shards):
            shard_dir = pool / f"shard-{shard:03d}"
            disk.mkdir(shard_dir, parents=True, exist_ok=True)
            for index in range(per_shard):
                disk.write_bytes(
                    shard_dir / f"decoy-photo-{index:06d}.jpg",
                    b"decoy-photo-bytes",
                )

        station = CaptureStation(archive_root, ticket_root, disk=disk)
        request = make_demo_request(
            "op-fast", "R-FAST", pages=("front", "back"), per_page=5, size=32
        )
        result = station.submit_repair(request)

        # Reboot recovery with metrics reset after the involved submission.
        disk.list_calls = 0
        disk.listed_paths.clear()
        report = station.recover()
        recovery_paths = list(disk.listed_paths)
        self.assertEqual(report.pending_remaining, 0)
        self.assertFalse(
            any("other-photo-pool" in path for path in recovery_paths),
            f"recovery scanned decoy pool: {recovery_paths}",
        )
        # Recovery lists only the small ticket index directories.
        self.assertTrue(all(str(ticket_root) in path for path in recovery_paths))

        # Withdraw the involved group and run GC with metrics isolated.
        station.withdraw_version("R-FAST", result.version)
        disk.list_calls = 0
        disk.listed_paths.clear()
        gc = station.garbage_collect()
        gc_paths = list(disk.listed_paths)
        self.assertFalse(
            any("other-photo-pool" in path for path in gc_paths),
            f"GC scanned decoy pool: {gc_paths}",
        )
        self.assertEqual(len(gc.reclaimed), 1)
        self.assertFalse(disk.exists(archive_root / result.group_rel))
        # GC may list the small trash directory and ticket indexes, but never
        # the 100k-file active pool.
        self.assertLessEqual(disk.list_calls, 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
