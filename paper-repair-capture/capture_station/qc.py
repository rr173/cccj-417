"""Dual-review (双人质检) workflow built on top of the capture station.

Business summary
-----------------
An administrator opens a QC order for one repair against an already
submitted, not-withdrawn version.  The order names exactly two distinct
reviewers and assigns every photo of that version a unique in-order slot
number.

Each reviewer judges every slot with ``pass`` (合格) or ``rework`` (需整改,
with a note).  A submission (batch) belongs to exactly one designated
reviewer, carries the review round and, per item, the id of that reviewer's
previous judgment on the slot (empty for the first).  The whole batch is
applied atomically under the per-order lock; any previous-id mismatch (or a
stale offline round whose slot bytes changed since the review round) rejects
the entire batch with a conflict and applies nothing.

Re-shoots still go through :meth:`CaptureStation.submit_repair`.  The admin
advances the order to a higher committed, non-withdrawn version and maps all
original slots onto a bijection of that version's photos.  Byte identity is
compared per slot across consecutive rounds.  A byte change at *any*
transition invalidates the pass judgments that existed on the earlier side
of that transition -- the invalidation latches for the slot even if a later
round maps the slot back to the original bytes.  Passes on the new round are
fresh judgments and can become valid again.

Rework records (issues) never disappear with a re-shoot.  An issue is closed
only when the same reviewer submits a currently-valid pass on that slot; that
pass closes all of the reviewer's open issues on the slot and the closure is
recorded with the judgment and its photo coordinates.

Release requires every slot to carry a currently-valid pass from both
reviewers and zero open issues.  It produces one fixed acceptance document
(``ACC-<order_id>``) listing the final correspondence, every rectification
and its closure basis (judgment ids + photo coordinates) and an evidence
index whose original bytes can be read by acceptance number.

Every round's mapped photos are copied into a QC-private evidence area under
the ticket root (``qc/evidence/...``) before the round/order record that
references them is committed.  QC therefore never takes read leases on the
archive and never blocks withdrawal/GC: the original groups may be withdrawn
and reclaimed while all QC evidence remains independently readable.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from .errors import (
    QcConflictError,
    QcError,
    QcNotFoundError,
    QcStateError,
    QcValidationError,
)
from .fs import persist_directory_tree
from .model import (
    PhotoInfo,
    canonical_json,
    now_iso,
    sha256_bytes,
    validate_identifier,
)
from .stores import list_json_names, read_json, write_json

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .station import CaptureStation

PASS = "pass"
REWORK = "rework"

_VERDICT_ALIASES = {
    "pass": PASS,
    "ok": PASS,
    "qualified": PASS,
    "accept": PASS,
    "accepted": PASS,
    "合格": PASS,
    "通过": PASS,
    "rework": REWORK,
    "needs_rework": REWORK,
    "needs-fix": REWORK,
    "fix": REWORK,
    "rectify": REWORK,
    "整改": REWORK,
    "需整改": REWORK,
    "待整改": REWORK,
}

_REVIEWER_MAX_LEN = 64
_NOTE_MAX_LEN = 2000


def normalize_verdict(value: str) -> str:
    if not isinstance(value, str):
        raise QcValidationError(f"verdict must be a string, got {type(value).__name__}")
    key = value.strip().lower()
    verdict = _VERDICT_ALIASES.get(key) or _VERDICT_ALIASES.get(value.strip())
    if verdict is None:
        raise QcValidationError(
            f"unknown verdict {value!r}; expected {PASS!r} or {REWORK!r}"
        )
    return verdict


def validate_reviewer(value: Any) -> str:
    if not isinstance(value, str):
        raise QcValidationError(f"reviewer must be a string, got {type(value).__name__}")
    reviewer = value.strip()
    if not reviewer:
        raise QcValidationError("reviewer id/name must be non-empty")
    if len(reviewer) > _REVIEWER_MAX_LEN or any(ord(ch) < 0x20 for ch in reviewer):
        raise QcValidationError(
            f"reviewer {value!r} is invalid: use 1-{_REVIEWER_MAX_LEN} visible characters"
        )
    return reviewer


@dataclass(frozen=True)
class SlotAssignment:
    """One admin-assigned slot -> photo coordinate in a repair version."""

    slot_no: int
    page: str
    sequence: int

    @classmethod
    def coerce(cls, value: "SlotAssignment | Mapping[str, Any]") -> "SlotAssignment":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise QcValidationError(
                "slot assignment must be a mapping with slot_no/page/sequence"
            )
        slot = value.get("slot_no", value.get("slot"))
        page = value.get("page")
        sequence = value.get("sequence")
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 1:
            raise QcValidationError(f"slot_no must be a positive integer, got {slot!r}")
        if not isinstance(page, str) or not page:
            raise QcValidationError("assignment page must be a non-empty string")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise QcValidationError(
                f"assignment sequence must be a non-negative integer, got {sequence!r}"
            )
        return cls(slot_no=slot, page=page, sequence=sequence)

    def to_dict(self) -> dict[str, Any]:
        return {"slot_no": self.slot_no, "page": self.page, "sequence": self.sequence}


@dataclass(frozen=True)
class BatchItem:
    """One judgment line inside a reviewer's submission batch."""

    slot_no: int
    verdict: str
    note: str | None = None
    prev_judgment_id: str | None = None

    @classmethod
    def coerce(cls, value: "BatchItem | Mapping[str, Any]") -> "BatchItem":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise QcValidationError("batch item must be a mapping")
        slot = value.get("slot_no", value.get("slot"))
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 1:
            raise QcValidationError(f"item slot_no must be a positive integer, got {slot!r}")
        verdict = normalize_verdict(value.get("verdict"))
        note = value.get("note")
        if note is not None:
            if not isinstance(note, str):
                raise QcValidationError("judgment note must be a string or null")
            note = note.strip()
            if len(note) > _NOTE_MAX_LEN:
                raise QcValidationError(
                    f"note for slot {slot} exceeds {_NOTE_MAX_LEN} characters"
                )
            note = note or None
        prev = value.get("prev_judgment_id", value.get("prev"))
        if prev is not None:
            if not isinstance(prev, str):
                raise QcValidationError("prev_judgment_id must be a string or null")
            prev = prev.strip() or None
        return cls(slot_no=slot, verdict=verdict, note=note, prev_judgment_id=prev)

    def fingerprint_dict(self) -> dict[str, Any]:
        return {
            "slot_no": self.slot_no,
            "verdict": self.verdict,
            "note": self.note,
            "prev_judgment_id": self.prev_judgment_id,
        }


class QcService:
    """Durable dual-review QC workflow bound to a :class:`CaptureStation`."""

    def __init__(self, station: "CaptureStation") -> None:
        self.station = station
        self.disk = station.disk
        self.layout = station.layout

    # ------------------------------------------------------------------
    # Paths and small durable helpers
    # ------------------------------------------------------------------

    def _order_path(self, order_id: str):
        order_id = validate_identifier(order_id, "order_id")
        return self.layout.qc_orders / f"{order_id}.json"

    def _batch_path(self, batch_id: str):
        batch_id = validate_identifier(batch_id, "batch_id")
        return self.layout.qc_batches / f"{batch_id}.json"

    def _acceptance_path(self, acceptance_id: str):
        acceptance_id = validate_identifier(acceptance_id, "acceptance_id")
        return self.layout.qc_acceptances / f"{acceptance_id}.json"

    def _lock_order(self, order_id: str):
        return self.disk.lock(self.layout.qc_locks / f"qc-order-{order_id}.lock")

    def _load_order(self, order_id: str) -> dict[str, Any] | None:
        return read_json(self.disk, self._order_path(order_id))

    def _require_order(self, order_id: str) -> dict[str, Any]:
        order = self._load_order(order_id)
        if order is None:
            raise QcNotFoundError(f"QC order {order_id!r} does not exist")
        return order

    def _save_order(self, order: Mapping[str, Any]) -> None:
        write_json(self.disk, self._order_path(str(order["order_id"])), order)

    def list_orders(self, repair_id: str | None = None) -> list[dict[str, Any]]:
        orders: list[dict[str, Any]] = []
        for name in list_json_names(self.disk, self.layout.qc_orders):
            data = json_loads(self.disk.read_bytes(self.layout.qc_orders / name))
            if repair_id is None or data.get("repair_id") == repair_id:
                orders.append(data)
        orders.sort(key=lambda item: (str(item.get("created_at", "")), str(item.get("order_id"))))
        return orders

    # ------------------------------------------------------------------
    # Version resolution / slot assignment
    # ------------------------------------------------------------------

    def _load_committed_version(
        self, repair_id: str, version: int
    ) -> tuple[Any, Any]:
        """Return ``(PageDirectory, group_dir)`` for a committed version.

        The repair ticket is the durable "submitted" fact; the immutable
        group directory and its page directory must also be readable.
        """
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise QcValidationError(f"version must be a positive integer, got {version!r}")
        result = self.station.repair_tickets.load_result(repair_id, version)
        if result is None:
            raise QcNotFoundError(
                f"repair {repair_id!r} v{version} has no committed submission ticket"
            )
        group_dir = self.station.archive.group_dir(repair_id, version)
        try:
            directory = self.station.archive.read_page_directory(group_dir)
        except Exception as exc:  # GroupNotReadableError etc.
            raise QcNotFoundError(
                f"repair {repair_id!r} v{version} photo group is not readable: {exc}"
            ) from exc
        if directory.repair_id != repair_id or directory.version != version:
            raise QcStateError(
                f"page directory identity mismatch for {repair_id} v{version}"
            )
        return directory, group_dir

    def _resolve_assignments(
        self, directory: Any, assignments: Sequence[SlotAssignment | Mapping[str, Any]]
    ) -> list[tuple[int, PhotoInfo]]:
        """Validate slot assignments as a bijection onto a version's photos."""
        coerced = [SlotAssignment.coerce(item) for item in assignments]
        if not coerced:
            raise QcValidationError("at least one slot assignment is required")

        photos = [
            info
            for page_name in sorted(directory.pages)
            for info in sorted(directory.pages[page_name], key=lambda p: p.sequence)
        ]
        photo_keys = {(info.page, info.sequence) for info in photos}

        resolved: list[tuple[int, PhotoInfo]] = []
        seen_slots: set[int] = set()
        assigned_keys: set[tuple[str, int]] = set()
        for assignment in coerced:
            if assignment.slot_no in seen_slots:
                raise QcValidationError(
                    f"slot number {assignment.slot_no} is assigned more than once"
                )
            seen_slots.add(assignment.slot_no)
            try:
                info = directory.photo(assignment.page, assignment.sequence)
            except KeyError as exc:
                raise QcValidationError(
                    f"slot {assignment.slot_no} references photo "
                    f"{assignment.page!r}/{assignment.sequence} which is not in "
                    f"version v{directory.version}"
                ) from exc
            key = (info.page, info.sequence)
            if key in assigned_keys:
                raise QcValidationError(
                    f"photo {key[0]}/{key[1]} is assigned to multiple slots"
                )
            assigned_keys.add(key)
            resolved.append((assignment.slot_no, info))

        if len(resolved) != len(photos) or assigned_keys != photo_keys:
            missing = sorted(photo_keys - assigned_keys)
            extra = sorted(assigned_keys - photo_keys)
            raise QcValidationError(
                "slot assignments must use every photo of the version exactly once "
                f"(version has {len(photos)} photos, assignments cover {len(resolved)}; "
                f"missing={missing[:8]}, unknown={extra[:8]})"
            )
        resolved.sort(key=lambda item: item[0])
        return resolved

    @staticmethod
    def _auto_assignments(directory: Any) -> list[tuple[int, PhotoInfo]]:
        photos = [
            info
            for page_name in sorted(directory.pages)
            for info in sorted(directory.pages[page_name], key=lambda p: p.sequence)
        ]
        return [
            (index, info)
            for index, info in enumerate(photos, start=1)
        ]

    def _mapping_entry(
        self, slot_no: int, info: PhotoInfo, order_id: str, round_no: int
    ) -> dict[str, Any]:
        evidence_rel = (
            self.layout.qc_evidence
            / order_id
            / f"round-{round_no}"
            / f"slot-{slot_no:04d}.bin"
        ).relative_to(self.layout.ticket_root).as_posix()
        return {
            "slot_no": slot_no,
            "page": info.page,
            "sequence": info.sequence,
            "name": info.name,
            "rel_path": info.rel_path,
            "size": info.size,
            "sha256": info.sha256,
            "evidence_rel": evidence_rel,
        }

    # ------------------------------------------------------------------
    # Independent evidence copies
    # ------------------------------------------------------------------

    def _evidence_round_dir(self, order_id: str, round_no: int):
        return self.layout.qc_evidence / order_id / f"round-{round_no}"

    def _round_evidence_complete(
        self, round_dir: Any, sources: Sequence[Mapping[str, Any]]
    ) -> bool:
        for source in sources:
            slot_no = int(source["slot_no"])
            info: PhotoInfo = source["info"]
            path = round_dir / f"slot-{slot_no:04d}.bin"
            if not self.disk.exists(path):
                return False
            try:
                data = self.disk.read_bytes(path)
            except OSError:
                return False
            if len(data) != info.size or sha256_bytes(data) != info.sha256:
                return False
        return True

    def _publish_round_evidence(
        self,
        *,
        order_id: str,
        round_no: int,
        sources: Sequence[Mapping[str, Any]],
        group_dir: Any,
    ) -> tuple[Any, bool]:
        """Copy one round's slot photos into QC-private evidence.

        Copies land in a private staging tree first, are fsynced, then the
        complete round directory is atomically renamed into the final evidence
        area.  A complete final directory from an interrupted earlier attempt
        is reused (the operation can complete on retry); a partial one is
        replaced.  Returns ``(final_round_dir, reused)``.
        """
        final_round_dir = self._evidence_round_dir(order_id, round_no)
        if self._round_evidence_complete(final_round_dir, sources):
            return final_round_dir, True

        if self.disk.exists(final_round_dir):
            self.disk.rmtree(final_round_dir)
            self.disk.fsync_dir(final_round_dir.parent)

        nonce = secrets.token_hex(6)
        staging_parent = self.layout.qc_staging / f"copy-{nonce}"
        stage_round_dir = staging_parent / f"round-{round_no}"
        self.disk.mkdir(stage_round_dir, parents=True, exist_ok=True)
        self.disk.fsync_dir(self.layout.qc_staging)
        self.disk.fsync_dir(staging_parent)

        for source in sources:
            slot_no = int(source["slot_no"])
            info: PhotoInfo = source["info"]
            source_path = Path(group_dir) / info.rel_path
            data = self.disk.read_bytes(source_path)
            if len(data) != info.size or sha256_bytes(data) != info.sha256:
                raise QcStateError(
                    f"source photo bytes for slot {slot_no} failed hash verification"
                )
            target = stage_round_dir / f"slot-{slot_no:04d}.bin"
            self.disk.write_bytes(target, data)
            self.disk.fsync_file(target)

        persist_directory_tree(self.disk, stage_round_dir)

        self.disk.mkdir(final_round_dir.parent, parents=True, exist_ok=True)
        self.disk.fsync_dir(self.layout.qc_evidence)
        self.disk.fsync_dir(final_round_dir.parent)
        self.disk.rename(stage_round_dir, final_round_dir)
        self.disk.fsync_dir(final_round_dir.parent)
        order_evidence_dir = self.layout.qc_evidence / order_id
        if self.disk.exists(order_evidence_dir):
            self.disk.fsync_dir(order_evidence_dir)
        persist_directory_tree(self.disk, final_round_dir)

        # Remove the now-empty private staging parent.
        if self.disk.exists(staging_parent):
            self.disk.rmtree(staging_parent)
            self.disk.fsync_dir(self.layout.qc_staging)

        if not self._round_evidence_complete(final_round_dir, sources):
            raise QcStateError(
                f"QC evidence for order {order_id} round {round_no} is incomplete"
            )
        return final_round_dir, False

    def read_evidence_bytes(
        self, evidence_rel: str, *, expected_sha256: str | None = None
    ) -> bytes:
        path = self.layout.ticket_root / evidence_rel
        if not self.disk.exists(path):
            raise QcNotFoundError(f"QC evidence bytes are missing: {evidence_rel}")
        data = self.disk.read_bytes(path)
        if expected_sha256 is not None and sha256_bytes(data) != expected_sha256:
            raise QcStateError(f"QC evidence hash mismatch for {evidence_rel}")
        return data

    def read_order_evidence(
        self, order_id: str, round_no: int, slot_no: int
    ) -> tuple[bytes, dict[str, Any]]:
        """Read the preserved bytes of one slot in one adopted round."""
        order = self._require_order(order_id)
        if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
            raise QcValidationError("round must be a positive integer")
        if isinstance(slot_no, bool) or not isinstance(slot_no, int) or slot_no < 1:
            raise QcValidationError("slot_no must be a positive integer")
        rounds = order.get("rounds", [])
        if round_no > len(rounds):
            raise QcNotFoundError(
                f"order {order_id} has no round {round_no} (current round {len(rounds)})"
            )
        mapping = rounds[round_no - 1].get("mapping", [])
        entry = next((item for item in mapping if int(item["slot_no"]) == slot_no), None)
        if entry is None:
            raise QcNotFoundError(
                f"order {order_id} round {round_no} has no slot {slot_no}"
            )
        data = self.read_evidence_bytes(
            str(entry["evidence_rel"]), expected_sha256=str(entry["sha256"])
        )
        return data, dict(entry)

    # ------------------------------------------------------------------
    # Order creation
    # ------------------------------------------------------------------

    @staticmethod
    def _create_fingerprint(
        *,
        repair_id: str,
        version: int,
        reviewers: Sequence[str],
        assignments: Sequence[SlotAssignment],
    ) -> str:
        payload = {
            "schema": "paper-repair-qc-create/v1",
            "repair_id": repair_id,
            "version": version,
            "reviewers": list(reviewers),
            "assignments": [a.to_dict() for a in assignments],
        }
        return sha256_bytes(canonical_json(payload))

    def create_order(
        self,
        repair_id: str,
        version: int,
        reviewers: Sequence[str],
        assignments: Sequence[SlotAssignment | Mapping[str, Any]] | None = None,
        *,
        order_id: str | None = None,
        created_by: str = "admin",
    ) -> dict[str, Any]:
        """Open a QC order for a committed, non-withdrawn repair version."""
        repair_id = validate_identifier(repair_id, "repair_id")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise QcValidationError(f"version must be a positive integer, got {version!r}")
        rev = [validate_reviewer(r) for r in reviewers]
        if len(rev) != 2 or len(set(rev)) != 2:
            raise QcValidationError(
                "a QC order requires exactly two different designated reviewers"
            )
        operator = str(created_by or "admin")[: _REVIEWER_MAX_LEN] or "admin"
        if order_id is None:
            order_id = f"QC-{secrets.token_hex(6)}"
        else:
            order_id = validate_identifier(order_id, "order_id")

        with self._lock_order(order_id):
            existing = self._load_order(order_id)
            if existing is not None:
                # Idempotent create with the same logical payload.
                if (
                    existing.get("repair_id") != repair_id
                    or int(existing.get("seed_version", -1)) != version
                    or list(existing.get("reviewers", [])) != rev
                ):
                    raise QcConflictError(
                        f"order id {order_id!r} is already used by a different QC order"
                    )
                return self.order_view(existing)

            directory, group_dir = self._load_committed_version(repair_id, version)
            withdrawal = self.station.withdrawals.get(repair_id, version)
            if withdrawal is not None:
                raise QcStateError(
                    f"repair {repair_id} v{version} has been withdrawn; "
                    "a QC order can only use a submitted and non-withdrawn version"
                )

            if assignments is None:
                resolved = self._auto_assignments(directory)
            else:
                resolved = self._resolve_assignments(directory, assignments)

            fingerprint = self._create_fingerprint(
                repair_id=repair_id,
                version=version,
                reviewers=rev,
                assignments=[SlotAssignment(s, info.page, info.sequence) for s, info in resolved],
            )

            sources = [
                {"slot_no": slot_no, "info": info} for slot_no, info in resolved
            ]
            self._publish_round_evidence(
                order_id=order_id, round_no=1, sources=sources, group_dir=group_dir
            )
            mapping = [
                self._mapping_entry(slot_no, info, order_id, 1)
                for slot_no, info in resolved
            ]
            now = now_iso()
            order: dict[str, Any] = {
                "schema": "paper-repair-qc-order/v1",
                "order_id": order_id,
                "repair_id": repair_id,
                "status": "open",
                "created_at": now,
                "updated_at": now,
                "created_by": operator,
                "reviewers": rev,
                "slot_numbers": [slot_no for slot_no, _ in resolved],
                "current_round": 1,
                "seed_version": version,
                "create_fingerprint": fingerprint,
                "rounds": [
                    {
                        "round": 1,
                        "version": version,
                        "created_at": now,
                        "group_rel": group_dir.relative_to(
                            self.station.archive_root
                        ).as_posix(),
                        "mapping": mapping,
                        "transition": None,
                        "operator": operator,
                    }
                ],
                "judgments": [],
                "heads": {reviewer: {} for reviewer in rev},
                "issues": [],
                "batch_records": {},
                "batch_ids": [],
                "next_judgment_seq": 0,
                "acceptance_id": None,
                "released_at": None,
                "released_by": None,
            }
            self._save_order(order)
            return self.order_view(order)

    # ------------------------------------------------------------------
    # Round advancement (adopt a re-shoot version)
    # ------------------------------------------------------------------

    def advance_round(
        self,
        order_id: str,
        version: int,
        mapping: Sequence[SlotAssignment | Mapping[str, Any]],
        *,
        operator: str = "admin",
    ) -> dict[str, Any]:
        """Adopt a higher committed version with a full slot->photo mapping."""
        order = self._require_order(order_id)
        order_id = str(order["order_id"])
        with self._lock_order(order_id):
            order = self._require_order(order_id)
            if order.get("status") == "released":
                raise QcStateError(
                    f"QC order {order_id} is released; its rounds are frozen"
                )

            repair_id = str(order["repair_id"])
            directory, group_dir = self._load_committed_version(repair_id, version)
            current_version = int(order["rounds"][-1]["version"])
            if isinstance(version, bool) or not isinstance(version, int):
                raise QcValidationError(f"version must be an integer, got {version!r}")
            if version <= current_version:
                raise QcValidationError(
                    f"can only advance to a higher version: order currently uses "
                    f"v{current_version}, requested v{version}"
                )
            if self.station.withdrawals.get(repair_id, version) is not None:
                raise QcStateError(
                    f"target version {repair_id} v{version} has been withdrawn"
                )

            resolved = self._resolve_assignments(directory, mapping)
            requested_slots = {slot_no for slot_no, _ in resolved}
            expected_slots = set(int(s) for s in order["slot_numbers"])
            if requested_slots != expected_slots:
                raise QcValidationError(
                    "advance mapping must name exactly the order's original slots: "
                    f"missing={sorted(expected_slots - requested_slots)}, "
                    "unknown=" + str(sorted(requested_slots - expected_slots))
                )

            round_no = int(order["current_round"]) + 1
            sources = [{"slot_no": slot_no, "info": info} for slot_no, info in resolved]
            self._publish_round_evidence(
                order_id=order_id, round_no=round_no, sources=sources, group_dir=group_dir
            )
            new_mapping = [
                self._mapping_entry(slot_no, info, order_id, round_no)
                for slot_no, info in resolved
            ]

            previous = {
                int(entry["slot_no"]): entry for entry in order["rounds"][-1]["mapping"]
            }
            slot_changes: list[dict[str, Any]] = []
            changed_slots: list[int] = []
            for entry in new_mapping:
                slot_no = int(entry["slot_no"])
                old = previous[slot_no]
                changed = str(old["sha256"]) != str(entry["sha256"])
                if changed:
                    changed_slots.append(slot_no)
                slot_changes.append(
                    {
                        "slot_no": slot_no,
                        "changed": changed,
                        "from_sha256": old["sha256"],
                        "to_sha256": entry["sha256"],
                        "from_photo": {
                            "page": old["page"],
                            "sequence": old["sequence"],
                            "name": old["name"],
                        },
                        "to_photo": {
                            "page": entry["page"],
                            "sequence": entry["sequence"],
                            "name": entry["name"],
                        },
                    }
                )

            now = now_iso()
            round_record = {
                "round": round_no,
                "version": version,
                "created_at": now,
                "group_rel": group_dir.relative_to(self.station.archive_root).as_posix(),
                "mapping": new_mapping,
                "operator": str(operator or "admin")[:_REVIEWER_MAX_LEN],
                "transition": {
                    "from_round": round_no - 1,
                    "to_round": round_no,
                    "from_version": current_version,
                    "to_version": version,
                    "adopted_at": now,
                    "changed_slots": changed_slots,
                    "slot_changes": slot_changes,
                },
            }
            order["rounds"].append(round_record)
            order["current_round"] = round_no
            order["updated_at"] = now
            self._save_order(order)
            return self.order_view(order)

    # ------------------------------------------------------------------
    # Judgment batches
    # ------------------------------------------------------------------

    @staticmethod
    def _batch_fingerprint(
        *, order_id: str, reviewer: str, round_no: int, items: Sequence[BatchItem]
    ) -> str:
        payload = {
            "schema": "paper-repair-qc-batch/v1",
            "order_id": order_id,
            "reviewer": reviewer,
            "round": round_no,
            "items": [item.fingerprint_dict() for item in items],
        }
        return sha256_bytes(canonical_json(payload))

    def _validate_round(self, order: Mapping[str, Any], round_no: Any) -> int:
        if isinstance(round_no, bool) or not isinstance(round_no, int):
            raise QcValidationError(f"batch round must be an integer, got {round_no!r}")
        current = int(order["current_round"])
        if round_no < 1 or round_no > current:
            raise QcValidationError(
                f"batch round {round_no} is not an adopted round of order "
                f"{order['order_id']} (rounds 1..{current})"
            )
        return round_no

    @staticmethod
    def _slot_changed_since(
        order: Mapping[str, Any], slot_no: int, from_round: int, current_round: int
    ) -> list[dict[str, Any]]:
        """Return transition change records for ``slot_no`` at/after ``from_round``.

        A judgment made in round ``R`` is based on the round-``R`` mapping; the
        transition ``R -> R+1`` is the first one that can invalidate it.  Any
        later change counts too -- including a change back to earlier bytes.
        """
        events: list[dict[str, Any]] = []
        for round_record in order.get("rounds", []):
            transition = round_record.get("transition")
            if not isinstance(transition, Mapping):
                continue
            t_from = int(transition["from_round"])
            t_to = int(transition["to_round"])
            if t_from < from_round or t_to > current_round:
                continue
            for change in transition.get("slot_changes", []):
                if int(change["slot_no"]) == slot_no and change.get("changed"):
                    events.append(dict(change))
        return events

    def pass_is_valid(self, order: Mapping[str, Any], judgment: Mapping[str, Any]) -> bool:
        """Whether a pass judgment still counts at the order's current round.

        A pass is invalidated by *any* byte-change transition on its slot at
        or after the round it reviewed.  The latch is event-based: returning
        to the original bytes later does not restore the old pass.
        """
        if judgment.get("verdict") != PASS:
            return False
        slot_no = int(judgment["slot_no"])
        reviewed_round = int(judgment["round"])
        return not self._slot_changed_since(
            order, slot_no, reviewed_round, int(order["current_round"])
        )

    def submit_batch(
        self,
        order_id: str,
        reviewer: str,
        round_no: int,
        items: Sequence[BatchItem | Mapping[str, Any]],
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Accept one reviewer's atomic submission batch.

        On any optimistic-check failure the whole batch is rejected and no
        judgment/head/issue is changed.
        """
        order = self._require_order(order_id)
        order_id = str(order["order_id"])
        reviewer = validate_reviewer(reviewer)
        parsed_items = [BatchItem.coerce(item) for item in items]
        if not parsed_items:
            raise QcValidationError("a QC batch must contain at least one judgment")
        if batch_id is None:
            batch_id = f"B-{secrets.token_hex(8)}"
        else:
            batch_id = validate_identifier(batch_id, "batch_id")

        with self._lock_order(order_id):
            order = self._require_order(order_id)

            fingerprint = self._batch_fingerprint(
                order_id=order_id, reviewer=reviewer, round_no=round_no, items=parsed_items
            )
            prior = order.get("batch_records", {}).get(batch_id)
            if isinstance(prior, Mapping):
                if prior.get("fingerprint") != fingerprint:
                    raise QcConflictError(
                        f"batch_id {batch_id!r} was already used with different content",
                        conflicts=[
                            {
                                "kind": "batch_id_reused",
                                "batch_id": batch_id,
                                "expected_fingerprint": prior.get("fingerprint"),
                                "provided_fingerprint": fingerprint,
                            }
                        ],
                    )
                self._write_batch_ticket(order, dict(prior), replay=True)
                return {
                    "ok": True,
                    "order_id": order_id,
                    "batch_id": batch_id,
                    "reviewer": reviewer,
                    "round": int(prior["round"]),
                    "accepted": [
                        {"slot_no": item["slot_no"], "judgment_id": jid,
                         "verdict": item["verdict"]}
                        for item, jid in zip(prior["items"], prior["judgment_ids"])
                    ],
                    "judgment_ids": list(prior["judgment_ids"]),
                    "accepted_count": len(prior["judgment_ids"]),
                    "idempotent_replay": True,
                }

            if order.get("status") == "released":
                raise QcStateError(
                    f"QC order {order_id} is released; no further judgments accepted"
                )
            if reviewer not in list(order.get("reviewers", [])):
                raise QcValidationError(
                    f"reviewer {reviewer!r} is not one of the two designated "
                    f"reviewers of order {order_id}: {order['reviewers']}"
                )
            round_no = self._validate_round(order, round_no)

            slot_set = {int(s) for s in order["slot_numbers"]}
            conflicts: list[dict[str, Any]] = []
            seen_in_batch: set[int] = set()

            for item in parsed_items:
                if item.slot_no not in slot_set:
                    conflicts.append(
                        {
                            "kind": "unknown_slot",
                            "slot_no": item.slot_no,
                            "reviewer": reviewer,
                        }
                    )
                    continue
                if item.slot_no in seen_in_batch:
                    conflicts.append(
                        {
                            "kind": "duplicate_slot_in_batch",
                            "slot_no": item.slot_no,
                            "reviewer": reviewer,
                        }
                    )
                seen_in_batch.add(item.slot_no)
                if item.verdict == REWORK and not item.note:
                    raise QcValidationError(
                        f"slot {item.slot_no}: a rework judgment must include a note"
                    )

            heads = order.setdefault("heads", {reviewer: {}})
            reviewer_heads = heads.setdefault(reviewer, {})
            current_round = int(order["current_round"])

            for item in parsed_items:
                if item.slot_no not in slot_set:
                    continue
                expected_prev = reviewer_heads.get(str(item.slot_no))
                provided_prev = item.prev_judgment_id
                if provided_prev != expected_prev:
                    conflicts.append(
                        {
                            "kind": "prev_mismatch",
                            "slot_no": item.slot_no,
                            "reviewer": reviewer,
                            "expected_prev_judgment_id": expected_prev,
                            "provided_prev_judgment_id": provided_prev,
                        }
                    )
                changes = self._slot_changed_since(
                    order, item.slot_no, round_no, current_round
                )
                if changes:
                    conflicts.append(
                        {
                            "kind": "slot_changed_since_review_round",
                            "slot_no": item.slot_no,
                            "reviewer": reviewer,
                            "review_round": round_no,
                            "current_round": current_round,
                            "changed_transitions": changes,
                        }
                    )

            if conflicts:
                raise QcConflictError(
                    "batch rejected: one or more items failed optimistic checks; "
                    "the entire batch was not applied",
                    conflicts=conflicts,
                )

            round_record = order["rounds"][round_no - 1]
            mapping_by_slot = {
                int(entry["slot_no"]): entry for entry in round_record["mapping"]
            }
            now = now_iso()
            seq = int(order.get("next_judgment_seq", 0))
            accepted_lines: list[dict[str, Any]] = []
            judgment_ids: list[str] = []

            for item in parsed_items:
                seq += 1
                judgment_id = f"J{seq:06d}"
                entry = mapping_by_slot[item.slot_no]
                note = item.note
                judgment: dict[str, Any] = {
                    "judgment_id": judgment_id,
                    "order_id": order_id,
                    "batch_id": batch_id,
                    "reviewer": reviewer,
                    "slot_no": item.slot_no,
                    "round": round_no,
                    "version": int(round_record["version"]),
                    "verdict": item.verdict,
                    "note": note,
                    "prev_judgment_id": item.prev_judgment_id,
                    "photo": {
                        key: entry[key]
                        for key in ("page", "sequence", "name", "rel_path", "size", "sha256")
                    },
                    "evidence_rel": entry["evidence_rel"],
                    "submitted_at": now,
                    "accepted_at": now,
                }
                order["judgments"].append(judgment)
                reviewer_heads[str(item.slot_no)] = judgment_id
                judgment_ids.append(judgment_id)
                accepted_lines.append(
                    {
                        "slot_no": item.slot_no,
                        "judgment_id": judgment_id,
                        "verdict": item.verdict,
                    }
                )

                if item.verdict == REWORK:
                    order["issues"].append(
                        {
                            "issue_id": judgment_id,
                            "order_id": order_id,
                            "reviewer": reviewer,
                            "slot_no": item.slot_no,
                            "status": "open",
                            "note": note,
                            "opened_by": judgment_id,
                            "opened_round": round_no,
                            "opened_version": int(round_record["version"]),
                            "opened_at": now,
                            "opening_photo": dict(judgment["photo"]),
                            "opening_evidence_rel": entry["evidence_rel"],
                            "closed_by": None,
                            "closed_at": None,
                            "closed_round": None,
                            "closed_version": None,
                            "closure_photo": None,
                            "closure_evidence_rel": None,
                        }
                    )
                else:
                    # A currently-valid new pass closes ALL of this reviewer's
                    # open issues on the slot.  (Freshness/prev checks above
                    # guarantee this pass is current at acceptance.)
                    for issue in order["issues"]:
                        if (
                            issue["reviewer"] == reviewer
                            and int(issue["slot_no"]) == item.slot_no
                            and issue["status"] == "open"
                        ):
                            issue["status"] = "closed"
                            issue["closed_by"] = judgment_id
                            issue["closed_at"] = now
                            issue["closed_round"] = round_no
                            issue["closed_version"] = int(round_record["version"])
                            issue["closure_photo"] = dict(judgment["photo"])
                            issue["closure_evidence_rel"] = entry["evidence_rel"]

            order["next_judgment_seq"] = seq
            order["batch_ids"].append(batch_id)
            record = {
                "batch_id": batch_id,
                "fingerprint": fingerprint,
                "reviewer": reviewer,
                "round": round_no,
                "items": [item.fingerprint_dict() for item in parsed_items],
                "accepted": accepted_lines,
                "judgment_ids": judgment_ids,
                "accepted_at": now,
            }
            order.setdefault("batch_records", {})[batch_id] = record
            order["updated_at"] = now
            self._save_order(order)
            self._write_batch_ticket(order, record, replay=False)

            return {
                "ok": True,
                "order_id": order_id,
                "batch_id": batch_id,
                "reviewer": reviewer,
                "round": round_no,
                "accepted": accepted_lines,
                "judgment_ids": judgment_ids,
                "accepted_count": len(judgment_ids),
                "idempotent_replay": False,
            }

    def _batch_ticket_payload(
        self, order: Mapping[str, Any], record: Mapping[str, Any]
    ) -> dict[str, Any]:
        return {
            "schema": "paper-repair-qc-batch-ticket/v1",
            "batch_id": record["batch_id"],
            "order_id": str(order["order_id"]),
            "reviewer": record["reviewer"],
            "round": int(record["round"]),
            "fingerprint": record["fingerprint"],
            "items": record["items"],
            "accepted": record["accepted"],
            "judgment_ids": record["judgment_ids"],
            "status": "accepted",
            "accepted_at": record["accepted_at"],
        }

    def _write_batch_ticket(
        self, order: Mapping[str, Any], record: Mapping[str, Any], *, replay: bool
    ) -> None:
        payload = self._batch_ticket_payload(order, record)
        path = self._batch_path(str(record["batch_id"]))
        if replay and self.disk.exists(path):
            return
        write_json(self.disk, path, payload)

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        data = read_json(self.disk, self._batch_path(batch_id))
        if data is None:
            raise QcNotFoundError(f"QC batch {batch_id!r} does not exist")
        return data

    # ------------------------------------------------------------------
    # Query view
    # ------------------------------------------------------------------

    def build_view(self, order: Mapping[str, Any]) -> dict[str, Any]:
        slot_numbers = [int(s) for s in order["slot_numbers"]]
        current_round = int(order["current_round"])
        current_mapping = {
            int(entry["slot_no"]): entry
            for entry in order["rounds"][current_round - 1]["mapping"]
        }

        chain: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for judgment in order.get("judgments", []):
            chain.setdefault(
                (str(judgment["reviewer"]), int(judgment["slot_no"])), []
            ).append(judgment)

        issues_by_reviewer_slot: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for issue in order.get("issues", []):
            issues_by_reviewer_slot.setdefault(
                (str(issue["reviewer"]), int(issue["slot_no"])), []
            ).append(issue)

        slots_view: list[dict[str, Any]] = []
        for slot_no in slot_numbers:
            current_entry = current_mapping[slot_no]
            reviewers_view: dict[str, Any] = {}
            for reviewer in order["reviewers"]:
                judgments = chain.get((reviewer, slot_no), [])
                head = judgments[-1] if judgments else None
                slot_issues = issues_by_reviewer_slot.get((reviewer, slot_no), [])
                open_issues = [i for i in slot_issues if i["status"] == "open"]

                invalidating: list[dict[str, Any]] = []
                if head is not None and head.get("verdict") == PASS:
                    if self.pass_is_valid(order, head):
                        status = "qualified"
                    else:
                        status = "pending"
                        invalidating = self._slot_changed_since(
                            order, slot_no, int(head["round"]), current_round
                        )
                elif head is not None and head.get("verdict") == REWORK:
                    status = "needs_rework"
                else:
                    status = "pending"

                valid_pass_id = None
                if (
                    head is not None
                    and head.get("verdict") == PASS
                    and status == "qualified"
                ):
                    valid_pass_id = head["judgment_id"]

                reviewers_view[reviewer] = {
                    "status": status,
                    "status_label": {
                        "pending": "待判",
                        "qualified": "合格",
                        "needs_rework": "待整改",
                    }[status],
                    "head_judgment_id": head["judgment_id"] if head else None,
                    "head_verdict": head["verdict"] if head else None,
                    "head_round": int(head["round"]) if head else None,
                    "valid_pass_judgment_id": valid_pass_id,
                    "pass_invalidated": bool(
                        head is not None
                        and head.get("verdict") == PASS
                        and status == "pending"
                    ),
                    "invalidating_transitions": invalidating,
                    "judgment_count": len(judgments),
                    "open_issue_count": len(open_issues),
                    "open_issues": [
                        {
                            "issue_id": issue["issue_id"],
                            "opened_by": issue["opened_by"],
                            "opened_round": issue["opened_round"],
                            "note": issue["note"],
                            "opening_photo": issue["opening_photo"],
                        }
                        for issue in open_issues
                    ],
                    "judgments": [
                        {
                            "judgment_id": j["judgment_id"],
                            "round": j["round"],
                            "version": j["version"],
                            "verdict": j["verdict"],
                            "note": j["note"],
                            "prev_judgment_id": j["prev_judgment_id"],
                            "batch_id": j["batch_id"],
                            "photo": j["photo"],
                            "evidence_rel": j["evidence_rel"],
                            "accepted_at": j["accepted_at"],
                        }
                        for j in judgments
                    ],
                }

            slots_view.append(
                {
                    "slot_no": slot_no,
                    "current_photo": {
                        "round": current_round,
                        "version": int(order["rounds"][current_round - 1]["version"]),
                        "page": current_entry["page"],
                        "sequence": current_entry["sequence"],
                        "name": current_entry["name"],
                        "sha256": current_entry["sha256"],
                        "evidence_rel": current_entry["evidence_rel"],
                    },
                    "reviewers": reviewers_view,
                }
            )

        open_issue_total = sum(
            1 for issue in order.get("issues", []) if issue["status"] == "open"
        )
        all_qualified = all(
            rv["status"] == "qualified"
            for slot in slots_view
            for rv in slot["reviewers"].values()
        )
        return {
            "order_id": str(order["order_id"]),
            "repair_id": str(order["repair_id"]),
            "status": str(order["status"]),
            "reviewers": list(order["reviewers"]),
            "current_round": current_round,
            "slot_count": len(slot_numbers),
            "judgment_count": len(order.get("judgments", [])),
            "issue_count": len(order.get("issues", [])),
            "open_issue_count": open_issue_total,
            "all_reviewers_qualified": all_qualified,
            "release_ready": bool(
                order.get("status") == "open" and all_qualified and open_issue_total == 0
            ),
            "slots": slots_view,
            "rounds": order.get("rounds", []),
            "judgments": order.get("judgments", []),
            "issues": order.get("issues", []),
            "acceptance_id": order.get("acceptance_id"),
        }

    def order_view(self, order: str | Mapping[str, Any]) -> dict[str, Any]:
        """Return the query view (and full history) for an order id/record."""
        record = self._require_order(order) if isinstance(order, str) else dict(order)
        view = self.build_view(record)
        view["order"] = record
        return view

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self._require_order(order_id)

    # ------------------------------------------------------------------
    # Release and acceptance
    # ------------------------------------------------------------------

    def _gate_failures(self, order: Mapping[str, Any], view: Mapping[str, Any]) -> list[dict[str, Any]]:
        failures: list[dict[str, Any]] = []
        for slot in view["slots"]:
            slot_no = int(slot["slot_no"])
            for reviewer, rv in slot["reviewers"].items():
                if rv["status"] != "qualified":
                    if rv["status"] == "needs_rework":
                        reason = "reviewer_has_open_rework"
                    elif rv["pass_invalidated"]:
                        reason = "pass_invalidated_by_later_byte_change"
                    else:
                        reason = "reviewer_has_no_valid_judgment"
                    failures.append(
                        {
                            "slot_no": slot_no,
                            "reviewer": reviewer,
                            "reason": reason,
                            "head_judgment_id": rv["head_judgment_id"],
                            "open_issue_count": rv["open_issue_count"],
                        }
                    )
        for issue in order.get("issues", []):
            if issue["status"] == "open":
                failures.append(
                    {
                        "reason": "unclosed_issue",
                        "issue_id": issue["issue_id"],
                        "reviewer": issue["reviewer"],
                        "slot_no": int(issue["slot_no"]),
                        "opened_by": issue["opened_by"],
                    }
                )
        return failures

    def build_acceptance(
        self, order: Mapping[str, Any], acceptance_id: str, *, operator: str
    ) -> dict[str, Any]:
        view = self.build_view(order)
        current_round = int(order["current_round"])
        final_round = order["rounds"][current_round - 1]

        evidence_index: list[dict[str, Any]] = []
        for round_record in order["rounds"]:
            round_no = int(round_record["round"])
            for entry in round_record["mapping"]:
                slot_no = int(entry["slot_no"])
                evidence_index.append(
                    {
                        "evidence_id": f"EV-R{round_no}-S{slot_no:04d}",
                        "order_id": str(order["order_id"]),
                        "round": round_no,
                        "version": int(round_record["version"]),
                        "slot_no": slot_no,
                        "page": entry["page"],
                        "sequence": entry["sequence"],
                        "name": entry["name"],
                        "rel_path": entry["rel_path"],
                        "size": int(entry["size"]),
                        "sha256": entry["sha256"],
                        "evidence_rel": entry["evidence_rel"],
                    }
                )

        rectifications: list[dict[str, Any]] = []
        for issue in order.get("issues", []):
            rectifications.append(
                {
                    "issue_id": issue["issue_id"],
                    "reviewer": issue["reviewer"],
                    "slot_no": int(issue["slot_no"]),
                    "status": issue["status"],
                    "note": issue["note"],
                    "opened": {
                        "judgment_id": issue["opened_by"],
                        "round": issue["opened_round"],
                        "version": issue["opened_version"],
                        "at": issue["opened_at"],
                        "note": issue["note"],
                        "photo": issue["opening_photo"],
                        "evidence_rel": issue["opening_evidence_rel"],
                    },
                    "closed": (
                        None
                        if issue["status"] == "open"
                        else {
                            "judgment_id": issue["closed_by"],
                            "round": issue["closed_round"],
                            "version": issue["closed_version"],
                            "at": issue["closed_at"],
                            "photo": issue["closure_photo"],
                            "evidence_rel": issue["closure_evidence_rel"],
                        }
                    ),
                }
            )

        final_correspondence = [
            {
                "slot_no": int(entry["slot_no"]),
                "evidence_id": f"EV-R{current_round}-S{int(entry['slot_no']):04d}",
                "round": current_round,
                "version": int(final_round["version"]),
                "page": entry["page"],
                "sequence": entry["sequence"],
                "name": entry["name"],
                "rel_path": entry["rel_path"],
                "size": int(entry["size"]),
                "sha256": entry["sha256"],
                "evidence_rel": entry["evidence_rel"],
            }
            for entry in final_round["mapping"]
        ]

        gate_snapshot = [
            {
                "slot_no": int(slot["slot_no"]),
                "reviewer": reviewer,
                "valid_pass_judgment_id": rv["valid_pass_judgment_id"],
                "status": rv["status"],
            }
            for slot in view["slots"]
            for reviewer, rv in slot["reviewers"].items()
        ]

        return {
            "schema": "paper-repair-qc-acceptance/v1",
            "acceptance_id": acceptance_id,
            "order_id": str(order["order_id"]),
            "repair_id": str(order["repair_id"]),
            "status": "issued",
            "issued_at": now_iso(),
            "issued_by": str(operator or "admin")[:_REVIEWER_MAX_LEN],
            "reviewers": list(order["reviewers"]),
            "order_created_at": order.get("created_at"),
            "final_round": current_round,
            "final_version": int(final_round["version"]),
            "final_photo_correspondence": final_correspondence,
            "rounds": order.get("rounds", []),
            "judgments": order.get("judgments", []),
            "rectifications": rectifications,
            "gate_snapshot": gate_snapshot,
            "evidence_index": evidence_index,
            "evidence_count": len(evidence_index),
        }

    def release_order(
        self, order_id: str, *, operator: str = "admin"
    ) -> dict[str, Any]:
        """Validate the gate and issue the fixed acceptance document.

        Repeated release of a released order returns the original acceptance
        number and document.  The acceptance id is deterministic per order so
        a crash between the acceptance write and the order commit converges
        on the same number.
        """
        order = self._require_order(order_id)
        order_id = str(order["order_id"])
        acceptance_id = f"ACC-{order_id}"

        with self._lock_order(order_id):
            order = self._require_order(order_id)
            if order.get("status") == "released":
                acceptance = self._load_acceptance_or_rebuild(order, acceptance_id, operator)
                return {
                    "ok": True,
                    "order_id": order_id,
                    "acceptance_id": acceptance_id,
                    "acceptance": acceptance,
                    "idempotent_replay": True,
                }

            view = self.build_view(order)
            failures = self._gate_failures(order, view)
            if failures:
                details = "; ".join(
                    f"slot={f.get('slot_no')} reviewer={f.get('reviewer')} "
                    f"reason={f['reason']}"
                    for f in failures
                )
                raise QcStateError(
                    "release gate not satisfied: every slot needs a currently "
                    "valid pass from both reviewers and no open issues; "
                    f"{len(failures)} unresolved condition(s): {details}"
                )

            acceptance = self.build_acceptance(order, acceptance_id, operator=operator)
            write_json(self.disk, self._acceptance_path(acceptance_id), acceptance)

            now = now_iso()
            order["status"] = "released"
            order["acceptance_id"] = acceptance_id
            order["released_at"] = now
            order["released_by"] = str(operator or "admin")[:_REVIEWER_MAX_LEN]
            order["updated_at"] = now
            self._save_order(order)

            # Re-read through the durable path so callers get exactly what was
            # persisted.
            persisted = self.get_acceptance(acceptance_id)
            return {
                "ok": True,
                "order_id": order_id,
                "acceptance_id": acceptance_id,
                "acceptance": persisted,
                "idempotent_replay": False,
            }

    def _load_acceptance_or_rebuild(
        self, order: Mapping[str, Any], acceptance_id: str, operator: str
    ) -> dict[str, Any]:
        data = read_json(self.disk, self._acceptance_path(acceptance_id))
        if data is not None:
            return data
        acceptance = self.build_acceptance(order, acceptance_id, operator=operator)
        write_json(self.disk, self._acceptance_path(acceptance_id), acceptance)
        return acceptance

    def get_acceptance(self, acceptance_id: str) -> dict[str, Any]:
        data = read_json(self.disk, self._acceptance_path(acceptance_id))
        if data is None:
            raise QcNotFoundError(f"acceptance {acceptance_id!r} does not exist")
        return data

    def read_acceptance_bytes(
        self,
        acceptance_id: str,
        *,
        evidence_id: str | None = None,
        judgment_id: str | None = None,
        round_no: int | None = None,
        slot_no: int | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        """Read the original evidence bytes referenced by an acceptance doc.

        Exactly one selector must be supplied: ``evidence_id``,
        ``judgment_id`` (a judgment's reviewed photo), or ``(round, slot)``.
        """
        acceptance = self.get_acceptance(acceptance_id)
        index = {item["evidence_id"]: item for item in acceptance.get("evidence_index", [])}
        entry: dict[str, Any] | None = None

        if evidence_id is not None:
            entry = index.get(evidence_id)
            if entry is None:
                raise QcNotFoundError(
                    f"acceptance {acceptance_id} has no evidence {evidence_id!r}"
                )
        elif judgment_id is not None:
            judgment = next(
                (j for j in acceptance.get("judgments", []) if j.get("judgment_id") == judgment_id),
                None,
            )
            if judgment is None:
                raise QcNotFoundError(
                    f"acceptance {acceptance_id} has no judgment {judgment_id!r}"
                )
            rel = str(judgment.get("evidence_rel"))
            entry = next(
                (item for item in acceptance["evidence_index"] if item["evidence_rel"] == rel),
                None,
            )
            if entry is None:  # defensive: index is built from the same mappings
                entry = {
                    "evidence_id": f"EV-J-{judgment_id}",
                    "evidence_rel": rel,
                    "sha256": judgment["photo"]["sha256"],
                    "size": judgment["photo"]["size"],
                }
        elif round_no is not None and slot_no is not None:
            eid = f"EV-R{int(round_no)}-S{int(slot_no):04d}"
            entry = index.get(eid)
            if entry is None:
                raise QcNotFoundError(
                    f"acceptance {acceptance_id} has no evidence {eid}"
                )
        else:
            raise QcValidationError(
                "provide one of evidence_id, judgment_id, or round+slot_no"
            )

        assert entry is not None
        data = self.read_evidence_bytes(
            str(entry["evidence_rel"]), expected_sha256=str(entry["sha256"])
        )
        return data, dict(entry)

    def verify_acceptance_evidence(self, acceptance_id: str) -> dict[str, Any]:
        """Read and hash every evidence entry of an acceptance document."""
        acceptance = self.get_acceptance(acceptance_id)
        verified = 0
        total_bytes = 0
        for entry in acceptance.get("evidence_index", []):
            data = self.read_evidence_bytes(
                str(entry["evidence_rel"]), expected_sha256=str(entry["sha256"])
            )
            verified += 1
            total_bytes += len(data)
        return {
            "ok": True,
            "acceptance_id": acceptance_id,
            "order_id": acceptance.get("order_id"),
            "evidence_entries": verified,
            "total_bytes": total_bytes,
            "rectifications": len(acceptance.get("rectifications", [])),
            "final_version": acceptance.get("final_version"),
        }

    # ------------------------------------------------------------------
    # Restart recovery / orphan cleanup
    # ------------------------------------------------------------------

    def recover(self) -> dict[str, Any]:
        """Reconcile QC state after a process restart.

        * Private evidence-staging trees from interrupted copies are removed.
        * Confirmed orders are checked for complete evidence and missing
          batch audit tickets are regenerated from the order aggregate.
        * Round evidence directories not referenced by the committed order
          (an adoption whose order update never committed) are removed as
          the whole-operation cancel path.
        * Evidence directories whose order ticket is missing are removed.
        """
        report: dict[str, Any] = {
            "ok": True,
            "orders_checked": 0,
            "evidence_entries_verified": 0,
            "staging_removed": [],
            "orphan_round_evidence_removed": [],
            "orphan_order_evidence_removed": [],
            "batch_tickets_regenerated": [],
            "errors": [],
        }

        # 1. Private staging is never part of a confirmed fact.
        if self.disk.exists(self.layout.qc_staging):
            for name in self.disk.list_names(self.layout.qc_staging):
                path = self.layout.qc_staging / name
                try:
                    self.disk.rmtree(path)
                    report["staging_removed"].append(name)
                except OSError as exc:
                    report["errors"].append(f"staging cleanup {name}: {exc}")
            self.disk.fsync_dir(self.layout.qc_staging)

        # 2. Reconcile every committed order.
        for name in list_json_names(self.disk, self.layout.qc_orders):
            try:
                order = json_loads(self.disk.read_bytes(self.layout.qc_orders / name))
            except (OSError, ValueError) as exc:
                report["errors"].append(f"unreadable order {name}: {exc}")
                report["ok"] = False
                continue
            order_id = str(order.get("order_id", name[:-5]))
            report["orders_checked"] += 1

            referenced_round_dirs: set[str] = set()
            for round_record in order.get("rounds", []):
                round_no = int(round_record["round"])
                referenced_round_dirs.add(f"round-{round_no}")
                for entry in round_record.get("mapping", []):
                    try:
                        self.read_evidence_bytes(
                            str(entry["evidence_rel"]),
                            expected_sha256=str(entry["sha256"]),
                        )
                        report["evidence_entries_verified"] += 1
                    except (QcNotFoundError, QcStateError, OSError) as exc:
                        report["errors"].append(
                            f"order {order_id} round {round_no} slot "
                            f"{entry.get('slot_no')}: {exc}"
                        )
                        report["ok"] = False

            for batch_id, record in order.get("batch_records", {}).items():
                if not self.disk.exists(self._batch_path(str(batch_id))):
                    try:
                        self._write_batch_ticket(order, dict(record), replay=False)
                        report["batch_tickets_regenerated"].append(str(batch_id))
                    except OSError as exc:
                        report["errors"].append(
                            f"batch ticket regeneration {batch_id}: {exc}"
                        )

            order_evidence_dir = self.layout.qc_evidence / order_id
            if self.disk.exists(order_evidence_dir):
                for dir_name in self.disk.list_names(order_evidence_dir):
                    if dir_name.startswith("round-") and dir_name not in referenced_round_dirs:
                        try:
                            self.disk.rmtree(order_evidence_dir / dir_name)
                            report["orphan_round_evidence_removed"].append(
                                f"{order_id}/{dir_name}"
                            )
                        except OSError as exc:
                            report["errors"].append(
                                f"orphan round cleanup {order_id}/{dir_name}: {exc}"
                            )
                self.disk.fsync_dir(order_evidence_dir)

            # A released order must have its acceptance document.
            if order.get("status") == "released" and order.get("acceptance_id"):
                acc_id = str(order["acceptance_id"])
                if not self.disk.exists(self._acceptance_path(acc_id)):
                    try:
                        acceptance = self.build_acceptance(
                            order, acc_id, operator=str(order.get("released_by") or "admin")
                        )
                        write_json(self.disk, self._acceptance_path(acc_id), acceptance)
                        report["batch_tickets_regenerated"].append(f"acceptance:{acc_id}")
                    except (QcError, OSError) as exc:
                        report["errors"].append(f"acceptance rebuild {acc_id}: {exc}")
                        report["ok"] = False

        # 3. Evidence trees with no order ticket are ownerless leftovers of a
        #    create that never committed; remove them as whole-op cancels.
        if self.disk.exists(self.layout.qc_evidence):
            for order_dir_name in self.disk.list_names(self.layout.qc_evidence):
                if not self.disk.exists(self.layout.qc_orders / f"{order_dir_name}.json"):
                    try:
                        self.disk.rmtree(self.layout.qc_evidence / order_dir_name)
                        report["orphan_order_evidence_removed"].append(order_dir_name)
                    except OSError as exc:
                        report["errors"].append(
                            f"orphan order evidence cleanup {order_dir_name}: {exc}"
                        )
            self.disk.fsync_dir(self.layout.qc_evidence)

        if report["errors"]:
            report["ok"] = False
        return report


def json_loads(data: bytes) -> dict[str, Any]:
    import json

    return json.loads(data.decode("utf-8"))


__all__ = [
    "QcService",
    "SlotAssignment",
    "BatchItem",
    "PASS",
    "REWORK",
    "normalize_verdict",
    "validate_reviewer",
]
