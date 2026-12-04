"""Durable ticket, lease, withdrawal and catalog stores.

These stores live under ``ticket_root`` / ``archive_root`` respectively and
never share a database or transaction.  Cross-directory commit ordering is
implemented by :class:`capture_station.station.CaptureStation`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import LeaseError, OperationConflictError, ValidationError
from .fs import Disk, atomic_write_bytes, ensure_durable_directory
from .model import (
    PageDirectory,
    ReadCredential,
    SubmitResult,
    json_dumps,
    now_iso,
    validate_identifier,
)


@dataclass(frozen=True)
class Layout:
    archive_root: Path
    ticket_root: Path

    # Photo archive side (separate disk/directory from tickets).
    staging: Path = field(default=None)  # type: ignore[assignment]
    groups: Path = field(default=None)  # type: ignore[assignment]
    catalog_current: Path = field(default=None)  # type: ignore[assignment]
    catalog_directories: Path = field(default=None)  # type: ignore[assignment]
    trash: Path = field(default=None)  # type: ignore[assignment]

    # Ticket side.
    operations: Path = field(default=None)  # type: ignore[assignment]
    repair_tickets: Path = field(default=None)  # type: ignore[assignment]
    counters: Path = field(default=None)  # type: ignore[assignment]
    leases: Path = field(default=None)  # type: ignore[assignment]
    withdrawals: Path = field(default=None)  # type: ignore[assignment]
    gc_records: Path = field(default=None)  # type: ignore[assignment]
    locks: Path = field(default=None)  # type: ignore[assignment]

    # Dual-review quality-inspection side (all under the ticket root, so QC
    # evidence is independent of the photo archive and survives archive GC).
    qc_root: Path = field(default=None)  # type: ignore[assignment]
    qc_orders: Path = field(default=None)  # type: ignore[assignment]
    qc_batches: Path = field(default=None)  # type: ignore[assignment]
    qc_acceptances: Path = field(default=None)  # type: ignore[assignment]
    qc_evidence: Path = field(default=None)  # type: ignore[assignment]
    qc_staging: Path = field(default=None)  # type: ignore[assignment]
    qc_locks: Path = field(default=None)  # type: ignore[assignment]

    # Physical paper handover side (barcodes, boxes, seals, waybills and
    # shipment/receipt operation ledgers).  Also entirely under the ticket
    # root; it only references QC acceptance numbers, never copies evidence.
    handover_root: Path = field(default=None)  # type: ignore[assignment]
    handover_parties: Path = field(default=None)  # type: ignore[assignment]
    handover_volumes: Path = field(default=None)  # type: ignore[assignment]
    handover_packages: Path = field(default=None)  # type: ignore[assignment]
    handover_seals: Path = field(default=None)  # type: ignore[assignment]
    handover_waybills: Path = field(default=None)  # type: ignore[assignment]
    handover_operations: Path = field(default=None)  # type: ignore[assignment]
    handover_locks: Path = field(default=None)  # type: ignore[assignment]

    # Material batches, usages/treatments and recall quarantine.  Everything
    # lives in one atomically replaced ledger JSON under the ticket root: a
    # mix/correction touches several batches plus a treatment aggregate, and
    # one-file replacement gives the whole accounting change crash atomicity
    # without a database.
    materials_root: Path = field(default=None)  # type: ignore[assignment]
    material_ledger: Path = field(default=None)  # type: ignore[assignment]
    material_locks: Path = field(default=None)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        archive = Path(self.archive_root)
        ticket = Path(self.ticket_root)
        # dataclass frozen + object.__setattr__ for derived paths.
        object.__setattr__(self, "archive_root", archive)
        object.__setattr__(self, "ticket_root", ticket)
        object.__setattr__(self, "staging", archive / "staging")
        object.__setattr__(self, "groups", archive / "groups")
        object.__setattr__(self, "catalog_current", archive / "catalog" / "current")
        object.__setattr__(self, "catalog_directories", archive / "catalog" / "directories")
        object.__setattr__(self, "trash", archive / "trash")
        object.__setattr__(self, "operations", ticket / "operations")
        object.__setattr__(self, "repair_tickets", ticket / "repair-tickets")
        object.__setattr__(self, "counters", ticket / "counters")
        object.__setattr__(self, "leases", ticket / "leases")
        object.__setattr__(self, "withdrawals", ticket / "withdrawals")
        object.__setattr__(self, "gc_records", ticket / "gc")
        object.__setattr__(self, "locks", ticket / "locks")
        object.__setattr__(self, "qc_root", ticket / "qc")
        object.__setattr__(self, "qc_orders", ticket / "qc" / "orders")
        object.__setattr__(self, "qc_batches", ticket / "qc" / "batches")
        object.__setattr__(self, "qc_acceptances", ticket / "qc" / "acceptances")
        object.__setattr__(self, "qc_evidence", ticket / "qc" / "evidence")
        object.__setattr__(self, "qc_staging", ticket / "qc" / "evidence-staging")
        object.__setattr__(self, "qc_locks", ticket / "qc" / "locks")
        object.__setattr__(self, "handover_root", ticket / "handover")
        object.__setattr__(self, "handover_parties", ticket / "handover" / "parties")
        object.__setattr__(self, "handover_volumes", ticket / "handover" / "volumes")
        object.__setattr__(self, "handover_packages", ticket / "handover" / "packages")
        object.__setattr__(self, "handover_seals", ticket / "handover" / "seals")
        object.__setattr__(self, "handover_waybills", ticket / "handover" / "waybills")
        object.__setattr__(self, "handover_operations", ticket / "handover" / "operations")
        object.__setattr__(self, "handover_locks", ticket / "handover" / "locks")
        object.__setattr__(self, "materials_root", ticket / "materials")
        object.__setattr__(self, "material_ledger", ticket / "materials" / "ledger.json")
        object.__setattr__(self, "material_locks", ticket / "materials" / "locks")


def write_json(disk: Disk, path: str | Path, value: Mapping[str, Any]) -> None:
    data = (json_dumps(dict(value), indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(disk, path, data)


def read_json(disk: Disk, path: str | Path) -> dict[str, Any] | None:
    if not disk.exists(path):
        return None
    return json.loads(disk.read_bytes(path).decode("utf-8"))


def list_json_names(disk: Disk, directory: str | Path, suffix: str = ".json") -> list[str]:
    if not disk.exists(directory):
        return []
    return sorted(name for name in disk.list_names(directory) if name.endswith(suffix))


def ensure_layout(disk: Disk, layout: Layout) -> None:
    """Create and persist the fixed directory skeleton."""
    directories = [
        layout.archive_root,
        layout.staging,
        layout.groups,
        layout.catalog_current,
        layout.catalog_directories,
        layout.trash,
        layout.ticket_root,
        layout.operations,
        layout.repair_tickets,
        layout.counters,
        layout.leases,
        layout.withdrawals,
        layout.gc_records,
        layout.locks,
        layout.qc_root,
        layout.qc_orders,
        layout.qc_batches,
        layout.qc_acceptances,
        layout.qc_evidence,
        layout.qc_staging,
        layout.qc_locks,
        layout.handover_root,
        layout.handover_parties,
        layout.handover_volumes,
        layout.handover_packages,
        layout.handover_seals,
        layout.handover_waybills,
        layout.handover_operations,
        layout.handover_locks,
        layout.materials_root,
        layout.material_locks,
    ]
    for directory in directories:
        disk.mkdir(directory, parents=True, exist_ok=True)

    # Persist top-level entries in both roots, then the second-level catalog
    # and ticket directories whose own entries were created by parents=True.
    disk.fsync_dir(layout.archive_root)
    disk.fsync_dir(layout.ticket_root)
    disk.fsync_dir(layout.archive_root / "catalog")
    disk.fsync_dir(layout.catalog_current.parent)
    disk.fsync_dir(layout.catalog_directories.parent)
    disk.fsync_dir(layout.staging)
    disk.fsync_dir(layout.groups)
    disk.fsync_dir(layout.qc_root)
    disk.fsync_dir(layout.handover_root)
    disk.fsync_dir(layout.materials_root)
    for ticket_dir in (
        layout.operations,
        layout.repair_tickets,
        layout.counters,
        layout.leases,
        layout.withdrawals,
        layout.gc_records,
        layout.locks,
        layout.qc_orders,
        layout.qc_batches,
        layout.qc_acceptances,
        layout.qc_evidence,
        layout.qc_staging,
        layout.qc_locks,
        layout.handover_parties,
        layout.handover_volumes,
        layout.handover_packages,
        layout.handover_seals,
        layout.handover_waybills,
        layout.handover_operations,
        layout.handover_locks,
        layout.materials_root,
        layout.material_locks,
    ):
        disk.fsync_dir(ticket_dir)


class OperationStore:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def path(self, operation_id: str) -> Path:
        validate_identifier(operation_id, "operation_id")
        return self.layout.operations / f"{operation_id}.json"

    def load(self, operation_id: str) -> dict[str, Any] | None:
        return read_json(self.disk, self.path(operation_id))

    def save(self, record: Mapping[str, Any]) -> None:
        write_json(self.disk, self.path(str(record["operation_id"])), record)

    def lock(self, operation_id: str):
        return self.disk.lock(self.layout.locks / f"operation-{operation_id}.lock")

    def iter_records(self) -> Iterable[dict[str, Any]]:
        for name in list_json_names(self.disk, self.layout.operations):
            data = json.loads(
                self.disk.read_bytes(self.layout.operations / name).decode("utf-8")
            )
            yield data

    @staticmethod
    def assert_same_fingerprint(record: Mapping[str, Any], fingerprint: str) -> None:
        old = record.get("fingerprint")
        if old != fingerprint:
            raise OperationConflictError(
                "operation id was already used for a different request "
                f"(stored fingerprint={old!r}, new fingerprint={fingerprint!r})"
            )

    @staticmethod
    def result_from_record(record: Mapping[str, Any], *, replay: bool) -> SubmitResult:
        result_data = record.get("result")
        if not isinstance(result_data, Mapping):
            raise ValueError(f"operation {record.get('operation_id')} is committed without result")
        result = SubmitResult.from_dict(result_data)
        if replay:
            object.__setattr__(result, "idempotent_replay", True)
        return result


class RepairCounterStore:
    """Durable per-repair version allocator.

    Disjoint repairs use different files and lock files, so two capture
    processes do not serialize on a global submission lock.
    """

    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def path(self, repair_id: str) -> Path:
        validate_identifier(repair_id, "repair_id")
        return self.layout.counters / f"{repair_id}.json"

    def lock(self, repair_id: str):
        return self.disk.lock(self.layout.locks / f"repair-{repair_id}.lock")

    def load(self, repair_id: str) -> dict[str, Any]:
        data = read_json(self.disk, self.path(repair_id))
        if data is None:
            return {
                "repair_id": repair_id,
                "next_version": 1,
                "reservations": {},
                "committed_versions": [],
                "latest_version": 0,
                "updated_at": None,
            }
        data.setdefault("reservations", {})
        data.setdefault("committed_versions", [])
        data.setdefault("latest_version", max(data["committed_versions"] or [0]))
        return data

    def allocate(self, repair_id: str, operation_id: str) -> tuple[int, dict[str, Any]]:
        record = self.load(repair_id)
        reservations: dict[str, int] = record["reservations"]
        if operation_id in reservations:
            return int(reservations[operation_id]), record
        version = int(record["next_version"])
        reservations[operation_id] = version
        record["next_version"] = version + 1
        record["updated_at"] = now_iso()
        write_json(self.disk, self.path(repair_id), record)
        return version, record

    def mark_committed(self, repair_id: str, version: int, operation_id: str) -> dict[str, Any]:
        record = self.load(repair_id)
        versions = list(record["committed_versions"])
        if version not in versions:
            versions.append(version)
        versions.sort()
        record["committed_versions"] = versions
        record["latest_version"] = max(versions)
        record.setdefault("reservations", {})[operation_id] = version
        record["updated_at"] = now_iso()
        write_json(self.disk, self.path(repair_id), record)
        return record


class RepairTicketStore:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def path(self, repair_id: str, version: int) -> Path:
        validate_identifier(repair_id, "repair_id")
        if version < 1:
            raise ValidationError("version must be positive")
        return self.layout.repair_tickets / repair_id / f"v{version}.json"

    def write(self, directory: PageDirectory, result: SubmitResult) -> None:
        path = self.path(result.repair_id, result.version)
        ensure_durable_directory(self.disk, path.parent)
        payload = {
            "schema": "paper-repair-ticket/v1",
            "result": result.to_dict(),
            "page_directory": directory.to_dict(),
            "written_at": now_iso(),
        }
        write_json(self.disk, self.path(result.repair_id, result.version), payload)

    def load_result(self, repair_id: str, version: int) -> SubmitResult | None:
        data = read_json(self.disk, self.path(repair_id, version))
        if data is None:
            return None
        return SubmitResult.from_dict(data["result"])


class CatalogStore:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def current_path(self, repair_id: str) -> Path:
        validate_identifier(repair_id, "repair_id")
        return self.layout.catalog_current / f"{repair_id}.json"

    def versioned_path(self, repair_id: str, version: int) -> Path:
        validate_identifier(repair_id, "repair_id")
        return self.layout.catalog_directories / repair_id / f"v{version}.json"

    def read_current(self, repair_id: str) -> dict[str, Any] | None:
        return read_json(self.disk, self.current_path(repair_id))

    def write_versioned(self, catalog: Mapping[str, Any]) -> Path:
        path = self.versioned_path(
            str(catalog["repair_id"]), int(catalog["version"])
        )
        ensure_durable_directory(self.disk, path.parent)
        write_json(self.disk, path, catalog)
        return path

    def write_current(self, catalog: Mapping[str, Any]) -> Path:
        path = self.current_path(str(catalog["repair_id"]))
        write_json(self.disk, path, catalog)
        return path

    def publish(self, directory: PageDirectory, result: SubmitResult) -> dict[str, Any]:
        catalog = {
            "schema": "paper-repair-page-catalog/v1",
            "repair_id": result.repair_id,
            "version": result.version,
            "version_label": result.version_label,
            "operation_id": result.operation_id,
            "group_rel": result.group_rel,
            "page_directory_rel": result.page_directory_rel,
            "catalog_rel": self.versioned_rel(result.repair_id, result.version),
            "photo_count": result.photo_count,
            "total_bytes": result.total_bytes,
            "pages": list(result.pages),
            "published_at": now_iso(),
        }
        self.write_versioned(catalog)
        self.write_current(catalog)
        return catalog

    def versioned_rel(self, repair_id: str, version: int) -> str:
        return (
            self.layout.catalog_directories.relative_to(self.layout.archive_root)
            / repair_id
            / f"v{version}.json"
        ).as_posix()

    def delete_current_if_version(
        self, repair_id: str, version: int, *, persist: bool = True
    ) -> bool:
        path = self.current_path(repair_id)
        current = read_json(self.disk, path)
        if current is None or int(current.get("version", -1)) != version:
            return False
        self.disk.unlink(path, missing_ok=True)
        if persist:
            self.disk.fsync_dir(path.parent)
        return True


class LeaseStore:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def path(self, lease_id: str) -> Path:
        validate_identifier(lease_id, "lease_id")
        return self.layout.leases / f"{lease_id}.json"

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(
        self,
        *,
        repair_id: str,
        version: int,
        group_rel: str,
        holder: str = "reader",
    ) -> ReadCredential:
        lease_id = f"lease_{secrets.token_hex(12)}"
        token = f"rct_{secrets.token_urlsafe(24)}"
        record = {
            "schema": "paper-repair-read-lease/v1",
            "lease_id": lease_id,
            "token_sha256": self.token_hash(token),
            "repair_id": repair_id,
            "version": version,
            "group_rel": group_rel,
            "holder": holder,
            "status": "active",
            "created_at": now_iso(),
            "released_at": None,
        }
        write_json(self.disk, self.path(lease_id), record)
        return ReadCredential(
            lease_id=lease_id, token=token, repair_id=repair_id, version=version
        )

    def load(self, lease_id: str) -> dict[str, Any] | None:
        return read_json(self.disk, self.path(lease_id))

    def authenticate(self, credential: ReadCredential) -> dict[str, Any]:
        record = self.load(credential.lease_id)
        if record is None:
            raise LeaseError(f"read credential {credential.lease_id} is not persisted")
        if record.get("repair_id") != credential.repair_id or int(record.get("version", -1)) != credential.version:
            raise LeaseError("read credential does not match its lease record")
        expected = str(record.get("token_sha256", ""))
        actual = self.token_hash(credential.token)
        if not hmac.compare_digest(expected, actual):
            raise LeaseError("invalid read credential token")
        if record.get("status") != "active":
            raise LeaseError(
                f"lease {credential.lease_id} is {record.get('status')!r}; "
                "its read credential can no longer be used"
            )
        return record

    def release(self, credential: ReadCredential) -> dict[str, Any]:
        record = self.authenticate(credential)
        record["status"] = "released"
        record["released_at"] = now_iso()
        write_json(self.disk, self.path(credential.lease_id), record)
        return record

    def iter_records(self) -> Iterable[dict[str, Any]]:
        for name in list_json_names(self.disk, self.layout.leases):
            yield json.loads(
                self.disk.read_bytes(self.layout.leases / name).decode("utf-8")
            )

    def active_for(self, repair_id: str, version: int) -> list[dict[str, Any]]:
        return [
            record
            for record in self.iter_records()
            if record.get("status") == "active"
            and record.get("repair_id") == repair_id
            and int(record.get("version", -1)) == version
        ]


class WithdrawalStore:
    def __init__(self, disk: Disk, layout: Layout):
        self.disk = disk
        self.layout = layout

    def path(self, repair_id: str, version: int) -> Path:
        validate_identifier(repair_id, "repair_id")
        return self.layout.withdrawals / f"{repair_id}__v{version}.json"

    def withdraw(
        self,
        *,
        repair_id: str,
        version: int,
        group_rel: str,
        reason: str = "manual withdrawal",
        operator: str = "restoration-operator",
    ) -> dict[str, Any]:
        record = {
            "schema": "paper-repair-withdrawal/v1",
            "repair_id": repair_id,
            "version": version,
            "group_rel": group_rel,
            "reason": reason,
            "operator": operator,
            "status": "withdrawn",
            "withdrawn_at": now_iso(),
        }
        write_json(self.disk, self.path(repair_id, version), record)
        return record

    def get(self, repair_id: str, version: int) -> dict[str, Any] | None:
        return read_json(self.disk, self.path(repair_id, version))

    def iter_records(self) -> Iterable[dict[str, Any]]:
        for name in list_json_names(self.disk, self.layout.withdrawals):
            yield json.loads(
                self.disk.read_bytes(self.layout.withdrawals / name).decode("utf-8")
            )

    def write_gc_record(self, record: Mapping[str, Any]) -> Path:
        name = (
            f"{record['repair_id']}__v{int(record['version'])}__"
            f"{secrets.token_hex(6)}.json"
        )
        path = self.layout.gc_records / name
        write_json(self.disk, path, record)
        return path
