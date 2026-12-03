"""Durable read credentials, manual withdrawal and reference-based GC."""

from __future__ import annotations

import concurrent.futures
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import CaptureStation, LeaseError, make_demo_request  # noqa: E402


class LeaseAndGCTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="capture-lease-")
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "photo-archive"
        self.tickets = self.tmp / "ticket-files"
        self.station = CaptureStation(self.archive, self.tickets)

        self.v1_request = make_demo_request(
            "op-lease-v1", "R-LEASE", pages=("front", "back"), per_page=3, size=48,
            seed_prefix="lease-v1",
        )
        self.v1 = self.station.submit_repair(self.v1_request)
        self.v2_request = make_demo_request(
            "op-lease-v2", "R-LEASE", pages=("front", "back"), per_page=2, size=48,
            seed_prefix="lease-v2",
        )
        self.v2 = self.station.submit_repair(self.v2_request)
        self.v1_bytes = {
            (p.page, p.sequence): bytes(p.data) for p in self.v1_request.photos
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_credential_survives_restart_and_pins_old_group_until_release(self) -> None:
        reader = self.station.open_version_reader("R-LEASE", self.v1.version)
        credential_json = reader.credential.to_json()
        lease_file = self.tickets / "leases" / f"{reader.lease_id}.json"
        self.assertTrue(lease_file.is_file())

        # New process/reboot: reconstruct station and recover durable leases.
        restarted = CaptureStation(self.archive, self.tickets)
        report = restarted.recover()
        self.assertGreaterEqual(report.leases_active, 1)

        resumed = restarted.resume_reader(json.loads(credential_json))
        self.assertEqual(resumed.version, 1)
        for info, data in resumed.iter_photos():
            self.assertEqual(data, self.v1_bytes[(info.page, info.sequence)])

        # Manual withdrawal does not delete a group with an active credential.
        restarted.withdraw_version("R-LEASE", 1, reason="operator takedown")
        gc_pinned = restarted.garbage_collect()
        self.assertTrue(
            any(item["version"] == 1 for item in gc_pinned.pinned)
        )
        self.assertTrue((self.archive / self.v1.group_rel).exists())

        # Releasing the persisted credential makes the group unreferenced.
        resumed.release()
        gc_reclaimed = restarted.garbage_collect()
        self.assertTrue(
            any(item["version"] == 1 for item in gc_reclaimed.reclaimed)
        )
        self.assertFalse((self.archive / self.v1.group_rel).exists())
        gc_records = list((self.tickets / "gc").glob("*.json"))
        self.assertEqual(len(gc_records), 1)

        # The released token cannot resume reads.
        with self.assertRaises(LeaseError):
            restarted.resume_reader(credential_json)

        # The new version remains readable and current.
        v2_reader = restarted.open_current_reader("R-LEASE")
        self.assertEqual(v2_reader.version, 2)
        self.assertEqual(len(v2_reader.list_photos()), 4)

    def test_many_concurrent_readers_can_read_old_group(self) -> None:
        old_reader = self.station.open_version_reader("R-LEASE", 1)
        credential = old_reader.credential.to_dict()
        # Publish a third version while readers are active.
        v3_request = make_demo_request(
            "op-lease-v3", "R-LEASE", pages=("front",), per_page=4, size=32,
            seed_prefix="lease-v3",
        )
        self.station.submit_repair(v3_request)

        def read_all(_index: int) -> int:
            station = CaptureStation(self.archive, self.tickets)
            reader = station.resume_reader(credential)
            count = 0
            for info, data in reader.iter_photos():
                self.assertEqual(data, self.v1_bytes[(info.page, info.sequence)])
                count += 1
            return count

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(read_all, range(32)))
        self.assertEqual(counts, [6] * 32)

    def test_gc_dry_run_does_not_delete(self) -> None:
        self.station.withdraw_version("R-LEASE", 1)
        dry = self.station.garbage_collect(dry_run=True)
        self.assertEqual(len(dry.reclaimed), 1)
        self.assertTrue((self.archive / self.v1.group_rel).exists())

        # Without release there are no leases on v1 because this test did not
        # open one; GC is allowed to reclaim the withdrawn group immediately.
        real = self.station.garbage_collect()
        self.assertEqual(len(real.reclaimed), 1)
        self.assertFalse((self.archive / self.v1.group_rel).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
