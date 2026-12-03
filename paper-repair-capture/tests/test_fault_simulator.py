"""Tests for the deterministic power-failure simulator and restart ordering."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station.fault_sim import (  # noqa: E402
    run_acknowledged_reboot_scenario,
    run_all,
    run_crash_point,
    run_lease_reboot_withdrawal_gc_scenario,
)
from capture_station.faults import ALL_CRASH_POINTS, FaultPoints  # noqa: E402


class FaultMatrixTests(unittest.TestCase):
    def test_every_persistence_boundary_recovers_to_complete_group(self) -> None:
        report = run_all()
        self.assertTrue(
            report["ok"],
            msg="\n".join(
                f"{m['name']}: ok={m['ok']} error={m['error']}"
                for m in report["matrix"]
                if not m["ok"]
            ),
        )
        self.assertEqual(report["matrix_passed"], len(ALL_CRASH_POINTS))
        self.assertEqual(report["matrix_count"], len(ALL_CRASH_POINTS))
        self.assertTrue(report["acknowledged_reboot"]["ok"])
        self.assertTrue(report["lease_reboot_gc"]["ok"])

    def test_headline_rename_ack_before_photo_entry_fsync(self) -> None:
        result = run_crash_point(
            99, FaultPoints.GROUP_RENAME_ACK
        )  # unique virtual path index
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.crashed)
        self.assertFalse(result.final_group_after_crash_exists)
        self.assertTrue(result.stage_after_crash_exists)
        self.assertEqual(result.version, 1)
        self.assertEqual(result.photos_verified, 4)
        self.assertTrue(result.idempotent_replay or result.resumed)

    def test_acknowledged_repair_is_readable_after_power_cycle(self) -> None:
        scenario = run_acknowledged_reboot_scenario()
        self.assertTrue(scenario["ok"], scenario)
        self.assertEqual(scenario["first_version"], 1)
        self.assertEqual(scenario["replay_version"], 1)
        self.assertTrue(scenario["idempotent_replay"])

    def test_lease_withdrawal_release_gc_across_reboot(self) -> None:
        scenario = run_lease_reboot_withdrawal_gc_scenario()
        self.assertTrue(scenario["ok"], scenario)
        self.assertEqual(scenario["old_photos_after_reboot"], 4)
        self.assertEqual(scenario["old_photos_after_new_publish"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
