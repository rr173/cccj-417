"""Fault injection hooks and the deterministic power-failure simulator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import FaultInjectionError, PowerLoss
from .fs import Disk, SimulatedPowerDisk


class FaultPoints:
    """Named persistence boundaries exercised by the protocol.

    The most important one is ``GROUP_RENAME_ACK``: the atomic directory
    rename has returned (the directory operation has acknowledged), but the
    parent directory entry has not yet been explicitly fsynced.  A real power
    loss at that instant is allowed to make the new directory entry disappear.
    """

    SUBMIT_START = "submit.start"
    PHOTOS_STAGED = "archive.photos_staged"
    MANIFEST_STAGED = "archive.manifest_staged"
    OP_CLAIM_PERSISTED = "ticket.op_claim_persisted"
    BEFORE_GROUP_RENAME = "archive.before_group_rename"
    GROUP_RENAME_ACK = "archive.group_rename_ack_before_entry_fsync"
    GROUP_DIRECTORY_PERSISTED = "archive.group_directory_persisted"
    TICKET_WRITTEN = "ticket.committed_written"
    OP_COMMITTED = "ticket.operation_committed"
    COUNTER_COMMITTED = "ticket.counter_committed"
    CATALOG_VERSIONED = "catalog.versioned_written"
    CATALOG_CURRENT_PUBLISHED = "catalog.current_published"
    BEFORE_SUCCESS_RESPONSE = "station.before_success_response"
    AFTER_RESPONSE = "station.after_response"


ALL_CRASH_POINTS: tuple[str, ...] = (
    FaultPoints.PHOTOS_STAGED,
    FaultPoints.MANIFEST_STAGED,
    FaultPoints.OP_CLAIM_PERSISTED,
    FaultPoints.BEFORE_GROUP_RENAME,
    FaultPoints.GROUP_RENAME_ACK,
    FaultPoints.GROUP_DIRECTORY_PERSISTED,
    FaultPoints.TICKET_WRITTEN,
    FaultPoints.OP_COMMITTED,
    FaultPoints.COUNTER_COMMITTED,
    FaultPoints.CATALOG_VERSIONED,
    FaultPoints.CATALOG_CURRENT_PUBLISHED,
    FaultPoints.BEFORE_SUCCESS_RESPONSE,
)


@dataclass
class FaultEvent:
    point: str
    cycle: int
    detail: str = ""


@dataclass
class FaultController:
    """Trigger a simulated power loss once at each configured point."""

    triggers: Mapping[str, str] = field(default_factory=dict)
    disk: Disk | None = None
    fired: set[str] = field(default_factory=set)
    events: list[FaultEvent] = field(default_factory=list)

    def configure_disk(self, disk: Disk) -> None:
        self.disk = disk

    def hit(self, point: str, disk: Disk | None = None) -> None:
        if point not in self.triggers or point in self.fired:
            return
        action = self.triggers[point]
        target = disk or self.disk
        self.fired.add(point)
        if action == "power_loss":
            if not isinstance(target, SimulatedPowerDisk):
                raise FaultInjectionError(
                    "power_loss fault injection requires SimulatedPowerDisk"
                )
            cycles_before = target.power_cycles
            target.power_cycle()
            self.events.append(
                FaultEvent(point=point, cycle=target.power_cycles, detail=action)
            )
            raise PowerLoss(
                point,
                f"power cycle #{target.power_cycles} discarded unpersisted state "
                f"(cycles before={cycles_before})",
            )
        if action == "process_exit":
            # Used by the subprocess worker: terminate without a Python
            # exception handler.  The OS backend has already performed the
            # fsyncs reached before the hook.
            raise SystemExit(42)
        raise FaultInjectionError(f"unknown fault action: {action!r}")

    def fired_points(self) -> list[str]:
        return sorted(self.fired)


def make_matrix_controller(point: str) -> tuple[SimulatedPowerDisk, FaultController]:
    disk = SimulatedPowerDisk()
    controller = FaultController(triggers={point: "power_loss"}, disk=disk)
    return disk, controller
