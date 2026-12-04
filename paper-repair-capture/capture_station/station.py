"""Orchestration for the portable paper-repair capture station.

Commit ordering (persistence-first)
-----------------------------------
1. Copy all photo bytes lock-free into a private staging directory and
   fsync each file/page directory.
2. Persist an idempotent operation claim and a per-repair version reservation
   in the separate ticket directory.
3. Write the complete two-page ``page-directory.json`` into staging.
4. Atomically rename the complete group directory into the photo archive and
   explicitly fsync the source/target parent directories and group tree.
   This is the point where a directory rename acknowledgement can occur before
   the directory entry is durable; the fault matrix exercises that exact
   ordering.
5. Persist the repair ticket and committed operation record in the ticket
   directory.  A success result is reconstructable from the operation id.
6. Atomically publish the versioned page catalog and the current pointer in
   the photo archive.
7. Only then return the success version.

Because the photo and ticket directories have no shared database or
transaction, recovery and idempotent retries reconcile the durable pieces.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .archive import PhotoArchive, StagedPhotos
from .errors import (
    GroupNotReadableError,
    LeaseError,
    UnknownRepairVersionError,
    ValidationError,
)
from .faults import FaultController, FaultPoints
from .fs import Disk, LocalDisk
from .model import (
    MAX_PHOTOS_PER_SUBMISSION,
    PageDirectory,
    PhotoInfo,
    ReadCredential,
    RecoveryReport,
    SubmitRequest,
    SubmitResult,
    now_iso,
)
from .reader import Reader
from .qc import BatchItem, QcService, SlotAssignment
from .handover import HandoverService
from .materials import MaterialsService, RecallDispositionConfirmation
from .stores import (
    CatalogStore,
    Layout,
    LeaseStore,
    OperationStore,
    RepairCounterStore,
    RepairTicketStore,
    WithdrawalStore,
    ensure_layout,
)


@dataclass
class GCResult:
    reclaimed: list[dict[str, Any]] = field(default_factory=list)
    pinned: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)
    cleaned_trash: list[str] = field(default_factory=list)
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "reclaimed": self.reclaimed,
            "pinned": self.pinned,
            "missing": self.missing,
            "cleaned_trash": self.cleaned_trash,
            "dry_run": self.dry_run,
            "reclaimed_count": len(self.reclaimed),
            "pinned_count": len(self.pinned),
        }


class CaptureStation:
    def __init__(
        self,
        archive_root: str | Path,
        ticket_root: str | Path | None = None,
        *,
        disk: Disk | None = None,
        fault: FaultController | None = None,
    ):
        archive_path = Path(archive_root)
        if ticket_root is None:
            ticket_path = archive_path.parent / f"{archive_path.name}.ticket-files"
        else:
            ticket_path = Path(ticket_root)
        if archive_path == ticket_path:
            raise ValidationError(
                "photo archive directory and ticket directory must be different"
            )

        self.archive_root = archive_path
        self.ticket_root = ticket_path
        self.disk: Disk = disk or LocalDisk()
        self.layout = Layout(archive_path, ticket_path)
        self.fault = fault
        if fault is not None and fault.disk is None:
            fault.configure_disk(self.disk)

        ensure_layout(self.disk, self.layout)
        self.operations = OperationStore(self.disk, self.layout)
        self.counters = RepairCounterStore(self.disk, self.layout)
        self.repair_tickets = RepairTicketStore(self.disk, self.layout)
        self.catalogs = CatalogStore(self.disk, self.layout)
        self.leases = LeaseStore(self.disk, self.layout)
        self.withdrawals = WithdrawalStore(self.disk, self.layout)
        self.archive = PhotoArchive(self.disk, self.layout)
        # Dual-review QC workflow; it owns its own order/batch/acceptance
        # tickets and an independent copy of every round's evidence bytes.
        self.qc = QcService(self)
        # Physical paper handover (barcodes, boxes, seals, waybills, receipt).
        # It references QC acceptance numbers but never manages photo evidence.
        self.handover = HandoverService(self)
        # Material batches, per-volume treatment usage and recall quarantine.
        # The ship gate in HandoverService reads this ledger under the same
        # critical section as its custody commit.
        self.materials = MaterialsService(self)

    # ------------------------------------------------------------------
    # Submission / idempotency
    # ------------------------------------------------------------------

    def submit_repair(
        self,
        request: SubmitRequest,
        fault: FaultController | None = None,
    ) -> SubmitResult:
        if len(request.photos) > MAX_PHOTOS_PER_SUBMISSION:
            raise ValidationError(
                f"at most {MAX_PHOTOS_PER_SUBMISSION} photos per submission"
            )
        injector = fault or self.fault

        existing = self.operations.load(request.operation_id)
        if existing is not None:
            self.operations.assert_same_fingerprint(
                existing, request.fingerprint()
            )
            if existing.get("state") == "committed" and isinstance(
                existing.get("result"), Mapping
            ):
                result = OperationStore.result_from_record(existing, replay=True)
                # A retry of an old operation must never move current backwards.
                self._ensure_catalog_for_committed(existing)
                return result
            return self._resume_pending_record(existing, request, injector)

        # Lock-free byte copying happens before any operation lock is taken.
        staged = self.archive.stage_request(request, injector)
        return self._commit_staged(request, staged, injector)

    def _initial_record(self, request: SubmitRequest, fingerprint: str) -> dict[str, Any]:
        return {
            "schema": "paper-repair-operation/v1",
            "operation_id": request.operation_id,
            "fingerprint": fingerprint,
            "repair_id": request.repair_id,
            "client": request.client,
            "metadata": dict(request.metadata),
            "state": "claimed",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "planned_version": None,
            "stage_rel": None,
            "group_rel": None,
            "photo_count": len(request.photos),
            "total_bytes": request.total_bytes(),
            "pages": list(request.pages()),
            "photos": [
                PhotoInfo(
                    page=p.page,
                    sequence=p.sequence,
                    name=p.generated_name,
                    rel_path=(Path("pages") / p.page / p.generated_name).as_posix(),
                    size=len(p.data),
                    sha256=p.digest,
                ).to_dict()
                for p in sorted(request.photos, key=lambda x: (x.page, x.sequence))
            ],
            "result": None,
        }

    def _commit_staged(
        self,
        request: SubmitRequest,
        staged: StagedPhotos,
        injector: FaultController | None,
    ) -> SubmitResult:
        fingerprint = request.fingerprint()
        with self.operations.lock(request.operation_id):
            record = self.operations.load(request.operation_id)
            if record is None:
                record = self._initial_record(request, fingerprint)
                self.operations.save(record)
            else:
                self.operations.assert_same_fingerprint(record, fingerprint)
                if record.get("state") == "committed":
                    result = OperationStore.result_from_record(record, replay=True)
                    self._ensure_catalog_for_committed(record)
                    return result
                # A concurrent duplicate won the claim; use its durable summary
                # but the freshly staged bytes are equivalent.  Prefer the
                # record's stage if it already has one.
            return self._finish_commit(
                record=record,
                entries=staged.entries,
                stage_dir=staged.stage_dir,
                injector=injector,
                resumed=False,
            )

    def _resume_pending_record(
        self,
        record: Mapping[str, Any],
        request: SubmitRequest,
        injector: FaultController | None,
    ) -> SubmitResult:
        operation_id = str(record["operation_id"])
        with self.operations.lock(operation_id):
            current = self.operations.load(operation_id)
            if current is None:
                # Very unusual: the lock file existed but the ticket vanished.
                staged = self.archive.stage_request(request, injector)
                fresh = self._initial_record(request, request.fingerprint())
                self.operations.save(fresh)
                return self._finish_commit(
                    record=fresh,
                    entries=staged.entries,
                    stage_dir=staged.stage_dir,
                    injector=injector,
                    resumed=True,
                )

            self.operations.assert_same_fingerprint(current, request.fingerprint())
            if current.get("state") == "committed":
                result = OperationStore.result_from_record(current, replay=True)
                self._ensure_catalog_for_committed(current)
                return result

            entries = self._entries_from_record(current)
            stage_dir: Path | None = None
            stage_rel = current.get("stage_rel")
            if stage_rel:
                candidate = self.archive_root / str(stage_rel)
                if self.disk.exists(candidate):
                    stage_dir = candidate

            if stage_dir is None:
                # The staged bytes were lost before the operation became
                # durable; copy them again without changing the operation id
                # or reserved version.
                staged = self.archive.stage_request(request, injector)
                entries = staged.entries
                stage_dir = staged.stage_dir

            return self._finish_commit(
                record=dict(current),
                entries=entries,
                stage_dir=stage_dir,
                injector=injector,
                resumed=True,
            )

    @staticmethod
    def _entries_from_record(record: Mapping[str, Any]) -> tuple[PhotoInfo, ...]:
        raw = record.get("photos")
        if not isinstance(raw, list) or not raw:
            raise GroupNotReadableError(
                f"operation {record.get('operation_id')} has no persisted photo directory"
            )
        return tuple(PhotoInfo.from_dict(item) for item in raw)

    def _finish_commit(
        self,
        *,
        record: dict[str, Any],
        entries: Sequence[PhotoInfo],
        stage_dir: Path | None,
        injector: FaultController | None,
        resumed: bool,
    ) -> SubmitResult:
        operation_id = str(record["operation_id"])
        repair_id = str(record["repair_id"])

        with self.counters.lock(repair_id):
            if record.get("state") == "committed" and isinstance(
                record.get("result"), Mapping
            ):
                result = OperationStore.result_from_record(record, replay=resumed)
                self._ensure_catalog_for_committed(record)
                return result

            planned_version = record.get("planned_version")
            if planned_version is None:
                version, _counter = self.counters.allocate(repair_id, operation_id)
            else:
                version = int(planned_version)

            group_dir = self.archive.group_dir(repair_id, version)
            group_rel = f"groups/{repair_id}/v{version}"

            record["state"] = "planned"
            record["planned_version"] = version
            record["group_rel"] = group_rel
            record["photo_count"] = len(entries)
            record["total_bytes"] = sum(item.size for item in entries)
            record["pages"] = tuple(sorted({item.page for item in entries}))
            record["photos"] = [item.to_dict() for item in entries]
            record["updated_at"] = now_iso()

            group_already_published = self.disk.exists(group_dir)
            if not group_already_published:
                if stage_dir is None or not self.disk.exists(stage_dir):
                    raise GroupNotReadableError(
                        "cannot publish repair group: staging directory is absent"
                    )
                record["stage_rel"] = stage_dir.relative_to(
                    self.archive_root
                ).as_posix()
            else:
                # A previous attempt reached the atomic rename.  The source
                # staging path may already be gone.
                record.setdefault("stage_rel", None)

            self.operations.save(record)
            if injector is not None:
                injector.hit(FaultPoints.OP_CLAIM_PERSISTED, self.disk)

            directory = self.archive.build_directory(
                repair_id=repair_id,
                version=version,
                operation_id=operation_id,
                entries=entries,
            )

            if group_already_published:
                # The manifest was written before the rename in the normal
                # path; read/verify the published group rather than writing
                # into the immutable-looking final tree.
                directory = self.archive.read_page_directory(group_dir)
                self.archive.verify_group(group_dir, directory, check_hashes=True)
            else:
                assert stage_dir is not None
                self.archive.write_page_directory(stage_dir, directory)
                if injector is not None:
                    injector.hit(FaultPoints.MANIFEST_STAGED, self.disk)

                # Make sure the per-repair destination parent exists and its
                # directory entry for repair_id is durable.
                repair_groups_dir = self.layout.groups / repair_id
                self.disk.mkdir(repair_groups_dir, parents=True, exist_ok=True)
                self.disk.fsync_dir(self.layout.groups)
                self.disk.fsync_dir(repair_groups_dir)

                if injector is not None:
                    injector.hit(FaultPoints.BEFORE_GROUP_RENAME, self.disk)

                # Atomic directory rename.  The call returning is the
                # "directory acknowledgement"; the parent fsync below is what
                # makes the new entry survive power loss.
                self.disk.rename(stage_dir, group_dir)
                if injector is not None:
                    injector.hit(
                        FaultPoints.GROUP_RENAME_ACK, self.disk
                    )  # may raise PowerLoss

                self.disk.fsync_dir(repair_groups_dir)
                self.disk.fsync_dir(stage_dir.parent)
                self.disk.fsync_dir(self.layout.groups)
                from .fs import persist_directory_tree

                persist_directory_tree(self.disk, group_dir)
                if injector is not None:
                    injector.hit(FaultPoints.GROUP_DIRECTORY_PERSISTED, self.disk)

                directory = self.archive.verify_group(
                    group_dir, directory, check_hashes=True
                )

            committed_at = now_iso()
            result = SubmitResult(
                operation_id=operation_id,
                repair_id=repair_id,
                version=version,
                group_rel=group_rel,
                page_directory_rel=f"{group_rel}/page-directory.json",
                photo_count=directory.photo_count,
                total_bytes=directory.total_bytes,
                pages=tuple(sorted(directory.pages)),
                committed_at=committed_at,
                idempotent_replay=False,
                resumed=resumed,
            )

            # Ticket first: once this record is durable, a retried operation
            # can return the first version even if catalog publication is
            # interrupted.
            self.repair_tickets.write(directory, result)
            if injector is not None:
                injector.hit(FaultPoints.TICKET_WRITTEN, self.disk)

            record["state"] = "committed"
            record["updated_at"] = now_iso()
            record["result"] = result.to_dict()
            self.operations.save(record)
            if injector is not None:
                injector.hit(FaultPoints.OP_COMMITTED, self.disk)

            self.counters.mark_committed(repair_id, version, operation_id)
            if injector is not None:
                injector.hit(FaultPoints.COUNTER_COMMITTED, self.disk)

            catalog = self._catalog_payload(directory, result)
            self.catalogs.write_versioned(catalog)
            if injector is not None:
                injector.hit(FaultPoints.CATALOG_VERSIONED, self.disk)
            self.catalogs.write_current(catalog)
            if injector is not None:
                injector.hit(FaultPoints.CATALOG_CURRENT_PUBLISHED, self.disk)

            if injector is not None:
                injector.hit(FaultPoints.BEFORE_SUCCESS_RESPONSE, self.disk)
            return result

    def _catalog_payload(
        self, directory: PageDirectory, result: SubmitResult
    ) -> dict[str, Any]:
        return {
            "schema": "paper-repair-page-catalog/v1",
            "repair_id": result.repair_id,
            "version": result.version,
            "version_label": result.version_label,
            "operation_id": result.operation_id,
            "group_rel": result.group_rel,
            "page_directory_rel": result.page_directory_rel,
            "catalog_rel": self.catalogs.versioned_rel(
                result.repair_id, result.version
            ),
            "photo_count": result.photo_count,
            "total_bytes": result.total_bytes,
            "pages": list(result.pages),
            "published_at": directory.created_at,
        }

    def _ensure_catalog_for_committed(self, record: Mapping[str, Any]) -> None:
        result_data = record.get("result")
        if not isinstance(result_data, Mapping):
            return
        result = SubmitResult.from_dict(result_data)
        with self.counters.lock(result.repair_id):
            current = self.catalogs.read_current(result.repair_id)
            if current is not None and int(current.get("version", 0)) > result.version:
                # A newer version is already published; retrying an old
                # operation must not roll the current directory backwards.
                return
            group_dir = self.archive_root / result.group_rel
            directory = self.archive.read_page_directory(group_dir)
            catalog = self._catalog_payload(directory, result)
            if current is None or int(current.get("version", -1)) != result.version:
                self.catalogs.write_versioned(catalog)
                self.catalogs.write_current(catalog)
            else:
                # Content may still be repaired if the previous crash happened
                # between versioned and current writes; rewrite current.
                self.catalogs.write_current(catalog)

    def get_operation_result(self, operation_id: str) -> SubmitResult | None:
        record = self.operations.load(operation_id)
        if record is None or record.get("state") != "committed":
            return None
        return OperationStore.result_from_record(record, replay=True)

    # ------------------------------------------------------------------
    # Restart recovery
    # ------------------------------------------------------------------

    def recover(self) -> RecoveryReport:
        notes: list[str] = []
        operations_seen = committed = completed = pending = 0

        for record in list(self.operations.iter_records()):
            operations_seen += 1
            try:
                if record.get("state") == "committed":
                    committed += 1
                    self._ensure_catalog_for_committed(record)
                    continue

                # Pending/planned/claimed: finish only if all referenced bytes
                # and the complete page directory are durable.  Otherwise leave
                # the whole operation for an idempotent retry.
                finished = self._recover_pending_record(record)
                if finished:
                    completed += 1
                else:
                    pending += 1
                    notes.append(
                        f"operation {record.get('operation_id')} remains pending; "
                        "its complete group is not yet durable"
                    )
            except (GroupNotReadableError, ValidationError, KeyError, TypeError) as exc:
                pending += 1
                notes.append(f"recovery deferred {record.get('operation_id')}: {exc}")

        active_leases = sum(
            1 for lease in self.leases.iter_records() if lease.get("status") == "active"
        )
        withdrawals = sum(1 for _ in self.withdrawals.iter_records())
        archive_list_calls = sum(
            1
            for listed in getattr(self.disk, "listed_paths", [])
            if listed.startswith(str(self.archive_root))
        )
        return RecoveryReport(
            operations_seen=operations_seen,
            committed_operations=committed,
            completed_pending=completed,
            pending_remaining=pending,
            leases_active=active_leases,
            withdrawals_seen=withdrawals,
            photo_list_calls=archive_list_calls,
            notes=tuple(notes),
        )

    def _recover_pending_record(self, record: Mapping[str, Any]) -> bool:
        operation_id = str(record["operation_id"])
        with self.operations.lock(operation_id):
            current = self.operations.load(operation_id)
            if current is None:
                return False
            if current.get("state") == "committed":
                self._ensure_catalog_for_committed(current)
                return True

            entries = self._entries_from_record(current)
            repair_id = str(current["repair_id"])
            version = int(current.get("planned_version") or 0)
            if version <= 0:
                # Claimed before version allocation completed.  Allocate under
                # the normal counter and then finish.
                with self.counters.lock(repair_id):
                    version, _ = self.counters.allocate(repair_id, operation_id)
                current["planned_version"] = version

            group_dir = self.archive.group_dir(repair_id, version)
            stage_dir: Path | None = None
            stage_rel = current.get("stage_rel")
            if not self.disk.exists(group_dir) and stage_rel:
                candidate = self.archive_root / str(stage_rel)
                if self.disk.exists(candidate):
                    stage_dir = candidate

            if not self.disk.exists(group_dir) and stage_dir is None:
                return False

            self._finish_commit(
                record=dict(current),
                entries=entries,
                stage_dir=stage_dir,
                injector=None,
                resumed=True,
            )
            return True

    # ------------------------------------------------------------------
    # Readers, credentials, withdrawal and reclamation
    # ------------------------------------------------------------------

    def current_catalog(self, repair_id: str) -> dict[str, Any] | None:
        return self.catalogs.read_current(repair_id)

    def open_current_reader(self, repair_id: str, *, holder: str = "reader") -> Reader:
        catalog = self.catalogs.read_current(repair_id)
        if catalog is None:
            raise UnknownRepairVersionError(
                f"no published current page directory for repair {repair_id!r}"
            )
        return self._open_catalog_reader(catalog, holder=holder)

    def open_version_reader(
        self,
        repair_id: str,
        version: int,
        *,
        holder: str = "reader",
        allow_withdrawn: bool = False,
    ) -> Reader:
        group_dir = self.archive.group_dir(repair_id, version)
        directory = self.archive.read_page_directory(group_dir)
        withdrawal = self.withdrawals.get(repair_id, version)
        if withdrawal is not None and not allow_withdrawn:
            raise GroupNotReadableError(
                f"repair {repair_id} v{version} has been manually withdrawn; "
                "an existing read credential can still be resumed"
            )
        group_rel = group_dir.relative_to(self.archive_root).as_posix()
        credential = self.leases.issue(
            repair_id=repair_id,
            version=version,
            group_rel=group_rel,
            holder=holder,
        )
        record = self.leases.load(credential.lease_id)
        assert record is not None
        return Reader(
            credential=credential,
            archive=self.archive,
            leases=self.leases,
            lease_record=record,
        )

    def _open_catalog_reader(self, catalog: Mapping[str, Any], *, holder: str) -> Reader:
        repair_id = str(catalog["repair_id"])
        version = int(catalog["version"])
        group_rel = str(catalog["group_rel"])
        group_dir = self.archive_root / group_rel
        self.archive.read_page_directory(group_dir)
        withdrawal = self.withdrawals.get(repair_id, version)
        if withdrawal is not None:
            raise GroupNotReadableError(
                f"current catalog points at withdrawn {repair_id} v{version}"
            )
        credential = self.leases.issue(
            repair_id=repair_id,
            version=version,
            group_rel=group_rel,
            holder=holder,
        )
        record = self.leases.load(credential.lease_id)
        assert record is not None
        return Reader(
            credential=credential,
            archive=self.archive,
            leases=self.leases,
            lease_record=record,
        )

    def resume_reader(self, credential: ReadCredential | str | Mapping[str, Any]) -> Reader:
        if isinstance(credential, str):
            cred = ReadCredential.from_json(credential)
        elif isinstance(credential, Mapping):
            cred = ReadCredential.from_dict(credential)
        else:
            cred = credential
        record = self.leases.authenticate(cred)
        group_dir = self.archive_root / str(record["group_rel"])
        # The lease record is durable and the group is pinned until release.
        self.archive.read_page_directory(group_dir)
        return Reader(
            credential=cred,
            archive=self.archive,
            leases=self.leases,
            lease_record=record,
        )

    def withdraw_version(
        self,
        repair_id: str,
        version: int,
        *,
        reason: str = "manual withdrawal",
        operator: str = "restoration-operator",
    ) -> dict[str, Any]:
        result = self.repair_tickets.load_result(repair_id, version)
        group_dir = self.archive.group_dir(repair_id, version)
        if result is not None:
            group_rel = result.group_rel
        else:
            # Even without a ticket (e.g. recovered from a catalog), use the
            # canonical immutable path.
            if not self.disk.exists(group_dir):
                raise UnknownRepairVersionError(
                    f"repair {repair_id} v{version} is not present in the archive"
                )
            group_rel = f"groups/{repair_id}/v{version}"

        record = self.withdrawals.withdraw(
            repair_id=repair_id,
            version=version,
            group_rel=group_rel,
            reason=reason,
            operator=operator,
        )
        # Remove the current pointer only if it specifically names this version.
        self.catalogs.delete_current_if_version(repair_id, version)
        return record

    def garbage_collect(self, *, dry_run: bool = False) -> GCResult:
        result = GCResult(dry_run=dry_run)

        # Finish any trash moves interrupted by a crash.  This only touches
        # the small trash directory, never the 100k-file active photo pool.
        if self.disk.exists(self.layout.trash):
            for name in self.disk.list_names(self.layout.trash):
                path = self.layout.trash / name
                result.cleaned_trash.append(name)
                if not dry_run:
                    self.disk.rmtree(path)
                    self.disk.fsync_dir(self.layout.trash)

        for withdrawal in self.withdrawals.iter_records():
            repair_id = str(withdrawal["repair_id"])
            version = int(withdrawal["version"])
            group_rel = str(withdrawal["group_rel"])
            group_dir = self.archive_root / group_rel

            active = self.leases.active_for(repair_id, version)
            if active:
                result.pinned.append(
                    {
                        "repair_id": repair_id,
                        "version": version,
                        "lease_ids": [item["lease_id"] for item in active],
                    }
                )
                continue

            current = self.catalogs.read_current(repair_id)
            if current is not None and int(current.get("version", -1)) == version:
                result.pinned.append(
                    {
                        "repair_id": repair_id,
                        "version": version,
                        "reason": "still-current",
                    }
                )
                continue

            if not self.disk.exists(group_dir):
                result.missing.append(
                    {"repair_id": repair_id, "version": version, "group_rel": group_rel}
                )
                continue

            directory = self.archive.read_page_directory(group_dir)
            candidate = {
                "repair_id": repair_id,
                "version": version,
                "group_rel": group_rel,
                "photo_count": directory.photo_count,
                "total_bytes": directory.total_bytes,
                "reclaimed_at": now_iso(),
            }
            if dry_run:
                result.reclaimed.append(candidate)
                continue

            trash_path = self.archive.reclaim_to_trash(
                group_dir, repair_id=repair_id, version=version
            )
            self.archive.delete_tree(trash_path)
            gc_record = dict(candidate)
            gc_record["trash_rel"] = trash_path.relative_to(
                self.archive_root
            ).as_posix()
            gc_record["active_lease_count"] = 0
            self.withdrawals.write_gc_record(gc_record)
            result.reclaimed.append(gc_record)

        return result

    # ------------------------------------------------------------------
    # Dual-review quality inspection (QC) delegation
    # ------------------------------------------------------------------

    def create_qc_order(
        self,
        repair_id: str,
        version: int,
        reviewers: Sequence[str],
        assignments: Sequence[SlotAssignment | Mapping[str, Any]] | None = None,
        *,
        order_id: str | None = None,
        created_by: str = "admin",
    ) -> dict[str, Any]:
        """Open a two-reviewer QC order on a committed, non-withdrawn version."""
        return self.qc.create_order(
            repair_id,
            version,
            reviewers,
            assignments,
            order_id=order_id,
            created_by=created_by,
        )

    def get_qc_order(self, order_id: str) -> dict[str, Any]:
        return self.qc.get_order(order_id)

    def qc_order_view(self, order_id: str) -> dict[str, Any]:
        """Per-slot reviewer states, open issues and full judgment history."""
        return self.qc.order_view(order_id)

    def list_qc_orders(self, repair_id: str | None = None) -> list[dict[str, Any]]:
        return self.qc.list_orders(repair_id)

    def submit_qc_batch(
        self,
        order_id: str,
        reviewer: str,
        round_no: int,
        items: Sequence[BatchItem | Mapping[str, Any]],
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically merge one reviewer's offline/online judgment batch."""
        return self.qc.submit_batch(
            order_id, reviewer, round_no, items, batch_id=batch_id
        )

    def advance_qc_round(
        self,
        order_id: str,
        version: int,
        mapping: Sequence[SlotAssignment | Mapping[str, Any]],
        *,
        operator: str = "admin",
    ) -> dict[str, Any]:
        """Adopt a higher re-shoot version with a full slot photo mapping."""
        return self.qc.advance_round(order_id, version, mapping, operator=operator)

    def release_qc_order(
        self, order_id: str, *, operator: str = "admin"
    ) -> dict[str, Any]:
        """Validate the dual-pass gate and issue the fixed acceptance doc."""
        return self.qc.release_order(order_id, operator=operator)

    def get_qc_acceptance(self, acceptance_id: str) -> dict[str, Any]:
        return self.qc.get_acceptance(acceptance_id)

    def read_qc_acceptance_bytes(
        self,
        acceptance_id: str,
        *,
        evidence_id: str | None = None,
        judgment_id: str | None = None,
        round_no: int | None = None,
        slot_no: int | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        """Read original evidence bytes by acceptance number and selector."""
        return self.qc.read_acceptance_bytes(
            acceptance_id,
            evidence_id=evidence_id,
            judgment_id=judgment_id,
            round_no=round_no,
            slot_no=slot_no,
        )

    def read_qc_evidence(
        self, order_id: str, round_no: int, slot_no: int
    ) -> tuple[bytes, dict[str, Any]]:
        return self.qc.read_order_evidence(order_id, round_no, slot_no)

    def recover_qc(self) -> dict[str, Any]:
        """Reconcile QC tickets/evidence and sweep unfinished leftovers."""
        return self.qc.recover()

    def recover_handover(self) -> dict[str, Any]:
        """Reconcile handover tickets and rebuild missing op ledgers."""
        return self.handover.recover()

    # ------------------------------------------------------------------
    # Material batches, treatment usage and recall quarantine delegation
    # ------------------------------------------------------------------

    def register_material_batch(self, batch_id, weight_mg, **kwargs):
        return self.materials.register_batch(batch_id, weight_mg, **kwargs)

    def material_batch(self, batch_id):
        return self.materials.batch_balance(batch_id)

    def list_material_batches(self):
        return self.materials.list_batches()

    def mix_material_batches(self, inputs, **kwargs):
        return self.materials.mix_batches(inputs, **kwargs)

    def record_material_usage(self, barcode, usage, **kwargs):
        return self.materials.record_usage(barcode, usage, **kwargs)

    def correct_material_usage(self, treatment_id, expected_version, usage, **kwargs):
        return self.materials.correct_usage(
            treatment_id, expected_version, usage, **kwargs
        )

    def get_material_treatment(self, treatment_id, **kwargs):
        return self.materials.get_treatment(treatment_id, **kwargs)

    def material_batch_lineage(self, batch_id):
        return self.materials.batch_lineage(batch_id)

    def open_material_recall(self, batch_id, **kwargs):
        return self.materials.open_recall(batch_id, **kwargs)

    def material_recall_impact(self, recall_id):
        return self.materials.recall_impact(recall_id)

    def confirm_material_disposition(self, confirmation):
        return self.materials.confirm_disposition(confirmation)

    def volume_material_status(self, barcode):
        return self.materials.volume_material_view(barcode)

    def recover_materials(self) -> dict[str, Any]:
        """Validate the material ledger and sweep atomic-write leftovers."""
        return self.materials.recover()

    # ------------------------------------------------------------------
    # Diagnostics / test support
    # ------------------------------------------------------------------

    def disk_listing_summary(self) -> dict[str, int]:
        paths = getattr(self.disk, "listed_paths", [])
        return {
            "list_calls": int(getattr(self.disk, "list_calls", len(paths))),
            "archive_list_calls": sum(
                1 for path in paths if path.startswith(str(self.archive_root))
            ),
            "ticket_list_calls": sum(
                1 for path in paths if path.startswith(str(self.ticket_root))
            ),
        }
