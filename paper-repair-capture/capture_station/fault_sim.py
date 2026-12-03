"""Deterministic fault matrix and end-to-end restart scenarios.

Run with ``python -m capture_station.fault_sim`` or via
``python scripts/run_fault_matrix.py``.

The matrix uses :class:`SimulatedPowerDisk`, whose ``power_cycle()`` retains
only explicitly fsynced state.  For every protocol crash point it:

* runs a two-page repair submission in a fresh "process";
* injects one power loss at the chosen persistence boundary;
* boots a new :class:`CaptureStation` against the same restarted disk;
* runs recovery and repeats the same operation id;
* verifies the returned first version and every test photo byte.

The requested example is point
``archive.group_rename_ack_before_entry_fsync``: the atomic directory rename
has returned, but the parent directory entry has not yet been fsynced.  The
runner explicitly observes that the final photo directory is absent after the
simulated power loss and that the complete staging group is still recoverable.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .faults import ALL_CRASH_POINTS, FaultController
from .fs import SimulatedPowerDisk
from .model import ReadCredential
from .station import CaptureStation
from .testing import make_demo_request


@dataclass
class ScenarioResult:
    name: str
    ok: bool = False
    crash_point: str | None = None
    crashed: bool = False
    version: int | None = None
    idempotent_replay: bool = False
    resumed: bool = False
    photos_verified: int = 0
    recovery: dict[str, Any] = field(default_factory=dict)
    final_group_after_crash_exists: bool | None = None
    stage_after_crash_exists: bool | None = None
    error: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)


def _verify_request_photos(reader, request) -> int:
    expected = {
        (photo.page, photo.sequence): bytes(photo.data) for photo in request.photos
    }
    count = 0
    for info, data in reader.iter_photos():
        key = (info.page, info.sequence)
        if key not in expected:
            raise AssertionError(f"unexpected photo {key}")
        if data != expected[key]:
            raise AssertionError(f"photo bytes mismatch for {key}")
        count += 1
    if count != len(expected):
        raise AssertionError(f"verified {count} photos, expected {len(expected)}")
    return count


def run_crash_point(index: int, point: str) -> ScenarioResult:
    archive_root = Path(f"/fault-matrix/{index:02d}/photo-archive")
    ticket_root = Path(f"/fault-matrix/{index:02d}/ticket-files")
    disk = SimulatedPowerDisk()
    controller = FaultController(triggers={point: "power_loss"}, disk=disk)
    station = CaptureStation(
        archive_root, ticket_root, disk=disk, fault=controller
    )
    operation_id = f"op-matrix-{index:02d}"
    request = make_demo_request(
        operation_id,
        "R-MATRIX",
        pages=("front", "back"),
        per_page=2,
        size=64,
        seed_prefix=f"matrix-{index:02d}",
    )

    result = ScenarioResult(name=point, crash_point=point)
    crashed_error = None
    submitted = None
    try:
        submitted = station.submit_repair(request)
    except Exception as exc:  # PowerLoss is the expected injected failure.
        crashed_error = exc
        result.crashed = getattr(exc, "point", None) == point or point in str(exc)
        if type(exc).__name__ != "PowerLoss":
            result.error = f"{type(exc).__name__}: {exc}"
            result.ok = False
            return result

    result.events = [asdict(event) for event in controller.events]

    # Observe the exact power-loss boundary before restarting.
    record = station.operations.load(operation_id)
    final_group = archive_root / "groups" / "R-MATRIX" / "v1"
    result.final_group_after_crash_exists = disk.exists(final_group)
    if record and record.get("stage_rel"):
        stage_path = archive_root / str(record["stage_rel"])
        result.stage_after_crash_exists = disk.exists(stage_path)

    # A new process boots against the powered-cycle disk.
    restarted = CaptureStation(archive_root, ticket_root, disk=disk)
    recovery = restarted.recover()
    result.recovery = recovery.to_dict()

    try:
        retry = restarted.submit_repair(request)
        result.version = retry.version
        result.idempotent_replay = retry.idempotent_replay
        result.resumed = retry.resumed or recovery.completed_pending > 0

        reader = restarted.open_version_reader("R-MATRIX", retry.version)
        result.photos_verified = _verify_request_photos(reader, request)

        persisted_result = restarted.get_operation_result(operation_id)
        if persisted_result is None or persisted_result.version != retry.version:
            raise AssertionError("operation ticket does not return the first version")

        # The acknowledged/retry version must also be present in the current
        # page catalog after recovery/retry.
        catalog = restarted.current_catalog("R-MATRIX")
        if catalog is None or int(catalog["version"]) != retry.version:
            raise AssertionError("current page catalog was not published")

        result.ok = result.photos_verified == len(request.photos)
        if point == "archive.group_rename_ack_before_entry_fsync":
            # This is the headline ordering example.  The rename ack happened,
            # but the parent directory fsync had not; power loss must erase
            # the new final directory entry while the durable stage remains.
            if result.final_group_after_crash_exists is not False:
                result.ok = False
                result.error = (
                    "expected final group entry to be absent after power loss at "
                    "rename-ack-before-fsync"
                )
            if result.stage_after_crash_exists is not True:
                result.ok = False
                result.error = (
                    "expected durable staging group to survive for resumption"
                )
    except Exception as exc:
        result.ok = False
        result.error = f"{type(exc).__name__}: {exc}"

    if crashed_error is None and point != "station.before_success_response":
        # Every configured point is inside submit and should fire.  The final
        # before-response point also raises after all durability work.
        result.ok = False
        result.error = result.error or "fault point did not fire"

    return result


def run_acknowledged_reboot_scenario() -> dict[str, Any]:
    disk = SimulatedPowerDisk()
    archive_root = Path("/fault-scenarios/ack/archive")
    ticket_root = Path("/fault-scenarios/ack/tickets")
    station = CaptureStation(archive_root, ticket_root, disk=disk)
    request = make_demo_request(
        "op-ack-001", "R-ACK", pages=("front", "back"), per_page=3, size=96
    )
    first = station.submit_repair(request)

    # The caller has received the success response.  Now reboot/power-cycle.
    disk.power_cycle()
    restarted = CaptureStation(archive_root, ticket_root, disk=disk)
    recovery = restarted.recover()
    replay = restarted.submit_repair(request)
    reader = restarted.open_version_reader("R-ACK", first.version)
    verified = _verify_request_photos(reader, request)

    ok = (
        replay.version == first.version
        and replay.idempotent_replay is True
        and recovery.committed_operations == 1
        and verified == len(request.photos)
    )
    return {
        "name": "acknowledged-repair-survives-reboot",
        "ok": ok,
        "first_version": first.version,
        "replay_version": replay.version,
        "idempotent_replay": replay.idempotent_replay,
        "photos_verified": verified,
        "recovery": recovery.to_dict(),
    }


def run_lease_reboot_withdrawal_gc_scenario() -> dict[str, Any]:
    disk = SimulatedPowerDisk()
    archive_root = Path("/fault-scenarios/lease/archive")
    ticket_root = Path("/fault-scenarios/lease/tickets")
    station = CaptureStation(archive_root, ticket_root, disk=disk)

    old_request = make_demo_request(
        "op-lease-v1", "R-READER", pages=("front", "back"), per_page=2, size=80,
        seed_prefix="old-v1",
    )
    v1 = station.submit_repair(old_request)
    old_reader = station.open_current_reader("R-READER", holder="archivist-a")
    credential_json = old_reader.credential.to_json()
    old_photos_before = _verify_request_photos(old_reader, old_request)

    new_request = make_demo_request(
        "op-lease-v2", "R-READER", pages=("front", "back"), per_page=2, size=80,
        seed_prefix="new-v2",
    )
    v2 = station.submit_repair(new_request)
    if station.current_catalog("R-READER")["version"] != v2.version:
        raise AssertionError("new version did not become current")

    # The old in-memory reader keeps reading the pinned v1 group after publish.
    old_photos_after_new_publish = _verify_request_photos(old_reader, old_request)

    # Reboot the station process.  The credential string is still held by the
    # reader and the lease ticket was explicitly persisted.
    disk.power_cycle()
    restarted = CaptureStation(archive_root, ticket_root, disk=disk)
    recovery = restarted.recover()
    resumed_reader = restarted.resume_reader(ReadCredential.from_json(credential_json))
    old_photos_after_reboot = _verify_request_photos(resumed_reader, old_request)

    # Manually withdraw the old group.  The active durable lease still pins it.
    withdrawal = restarted.withdraw_version("R-READER", v1.version, reason="old catalog takedown")
    gc_pinned = restarted.garbage_collect()
    v1_group = archive_root / v1.group_rel
    pinned_before_release = disk.exists(v1_group)
    pinned_entries = [
        item for item in gc_pinned.pinned if item["version"] == v1.version
    ]

    resumed_reader.release()
    gc_reclaimed = restarted.garbage_collect()
    v1_after_release = disk.exists(v1_group)
    reclaimed_entries = [
        item for item in gc_reclaimed.reclaimed if item["version"] == v1.version
    ]

    # v2 remains available to a new current reader.
    v2_reader = restarted.open_current_reader("R-READER", holder="archivist-b")
    v2_photos = _verify_request_photos(v2_reader, new_request)

    credential_after_release_ok = False
    credential_after_release_error = None
    try:
        restarted.resume_reader(ReadCredential.from_json(credential_json))
    except Exception as exc:  # expected LeaseError
        credential_after_release_ok = type(exc).__name__ == "LeaseError"
        credential_after_release_error = f"{type(exc).__name__}: {exc}"

    ok = all(
        [
            v1.version == 1,
            v2.version == 2,
            old_photos_before == len(old_request.photos),
            old_photos_after_new_publish == len(old_request.photos),
            old_photos_after_reboot == len(old_request.photos),
            recovery.leases_active >= 1,
            bool(withdrawal),
            pinned_before_release is True,
            bool(pinned_entries),
            v1_after_release is False,
            bool(reclaimed_entries),
            v2_photos == len(new_request.photos),
            credential_after_release_ok,
        ]
    )
    return {
        "name": "lease-survives-reboot-withdraw-release-gc",
        "ok": ok,
        "v1": v1.version,
        "v2": v2.version,
        "old_photos_before": old_photos_before,
        "old_photos_after_new_publish": old_photos_after_new_publish,
        "old_photos_after_reboot": old_photos_after_reboot,
        "recovery": recovery.to_dict(),
        "gc_pinned": gc_pinned.to_dict(),
        "gc_reclaimed": gc_reclaimed.to_dict(),
        "credential_after_release_error": credential_after_release_error,
    }


def run_all() -> dict[str, Any]:
    matrix = [run_crash_point(index, point) for index, point in enumerate(ALL_CRASH_POINTS)]
    ack = run_acknowledged_reboot_scenario()
    lease = run_lease_reboot_withdrawal_gc_scenario()
    ok = all(item.ok for item in matrix) and ack["ok"] and lease["ok"]
    return {
        "ok": ok,
        "matrix_count": len(matrix),
        "matrix_passed": sum(1 for item in matrix if item.ok),
        "matrix": [asdict(item) for item in matrix],
        "acknowledged_reboot": ack,
        "lease_reboot_gc": lease,
    }


def main() -> int:
    report = run_all()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
