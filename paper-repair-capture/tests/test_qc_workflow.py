"""Tests for the dual-review (双人质检) QC workflow.

These tests exercise the durable backend API directly on real local disks
(including restart with a fresh CaptureStation), the optimistic batch
protocol, round-transition byte-change latching, issue closure, release and
acceptance evidence, and independence from archive withdrawal/GC.
"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import (  # noqa: E402
    CaptureStation,
    PhotoInput,
    QcConflictError,
    QcNotFoundError,
    QcStateError,
    QcValidationError,
    SubmitRequest,
    test_bytes,
)

COORDS = (("front", 1), ("front", 2), ("back", 1), ("back", 2))
SIZE = 48

SLOT_ASSIGNMENTS = [
    {"slot_no": 1, "page": "front", "sequence": 1},
    {"slot_no": 2, "page": "front", "sequence": 2},
    {"slot_no": 3, "page": "back", "sequence": 1},
    {"slot_no": 4, "page": "back", "sequence": 2},
]


def seeds_for(values: list[str]) -> dict[tuple[str, int], str]:
    return {coord: seed for coord, seed in zip(COORDS, values)}


def submit_version(
    station: CaptureStation,
    operation: str,
    repair: str,
    seed_map: dict[tuple[str, int], str],
    *,
    size: int = SIZE,
) -> int:
    photos = [
        PhotoInput(page=page, sequence=sequence, data=test_bytes(seed_map[(page, sequence)], size))
        for page, sequence in COORDS
    ]
    result = station.submit_repair(
        SubmitRequest(operation_id=operation, repair_id=repair, photos=tuple(photos))
    )
    return int(result.version)


def pass_items(slots: list[int], *, prev: dict[int, str | None] | None = None) -> list[dict]:
    return [
        {"slot_no": slot, "verdict": "pass", "prev_judgment_id": (prev or {}).get(slot)}
        for slot in slots
    ]


class QcTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="qc-test-")
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "photo-archive"
        self.tickets = self.tmp / "ticket-files"
        self.station = CaptureStation(self.archive, self.tickets)
        self.seeds = ["seed-s1", "seed-s2", "seed-s3", "seed-s4"]
        submit_version(self.station, "op-qc-v1", "R-QC", seeds_for(self.seeds))
        self.order_id = "QC-TEST-1"
        self.view = self.station.create_qc_order(
            "R-QC", 1, ["alice", "bob"], SLOT_ASSIGNMENTS, order_id=self.order_id
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def restart_station(self) -> CaptureStation:
        return CaptureStation(self.archive, self.tickets)

    def head_id(self, order: dict, reviewer: str, slot: int) -> str | None:
        return order.get("heads", {}).get(reviewer, {}).get(str(slot))

    def submit_all_passes_round1(self, *, alice_batch="B-A1", bob_batch="B-B1") -> None:
        self.station.submit_qc_batch(
            self.order_id, "alice", 1, pass_items([1, 2, 3, 4]), batch_id=alice_batch
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 1, pass_items([1, 2, 3, 4]), batch_id=bob_batch
        )


class OrderCreationTests(QcTestCase):
    def test_order_records_slots_reviewers_and_round_evidence(self) -> None:
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(order["status"], "open")
        self.assertEqual(order["reviewers"], ["alice", "bob"])
        self.assertEqual(order["slot_numbers"], [1, 2, 3, 4])
        self.assertEqual(order["current_round"], 1)
        self.assertEqual(len(order["rounds"]), 1)
        round1 = order["rounds"][0]
        self.assertEqual(round1["version"], 1)
        for entry in round1["mapping"]:
            path = self.tickets / entry["evidence_rel"]
            self.assertTrue(path.is_file(), entry["evidence_rel"])
            data = path.read_bytes()
            self.assertEqual(__import__("hashlib").sha256(data).hexdigest(), entry["sha256"])
        # View exposes the three required states.
        self.assertEqual(
            {rv["status"] for slot in self.view["slots"] for rv in slot["reviewers"].values()},
            {"pending"},
        )
        self.assertFalse(self.view["release_ready"])

    def test_auto_assignment_uses_every_photo_in_order(self) -> None:
        view = self.station.create_qc_order(
            "R-QC", 1, ["carol", "dave"], order_id="QC-AUTO"
        )
        self.assertEqual([s["slot_no"] for s in view["slots"]], [1, 2, 3, 4])
        coords = {(s["current_photo"]["page"], s["current_photo"]["sequence"]) for s in view["slots"]}
        self.assertEqual(coords, set(COORDS))

    def test_create_rejects_unknown_or_uncommitted_version(self) -> None:
        with self.assertRaises(QcNotFoundError):
            self.station.create_qc_order("R-QC", 9, ["a", "b"], SLOT_ASSIGNMENTS)
        with self.assertRaises(QcNotFoundError):
            self.station.create_qc_order("R-NOPE", 1, ["a", "b"], SLOT_ASSIGNMENTS)

    def test_create_rejects_withdrawn_version(self) -> None:
        self.station.withdraw_version("R-QC", 1)
        with self.assertRaises(QcStateError):
            self.station.create_qc_order(
                "R-QC", 1, ["a", "b"], SLOT_ASSIGNMENTS, order_id="QC-WD"
            )

    def test_create_requires_two_distinct_reviewers(self) -> None:
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["alice"], SLOT_ASSIGNMENTS, order_id="QC-ONE"
            )
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["alice", "alice"], SLOT_ASSIGNMENTS, order_id="QC-SAME"
            )
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["  ", "bob"], SLOT_ASSIGNMENTS, order_id="QC-BLANK"
            )

    def test_create_validates_slot_bijection(self) -> None:
        # Duplicate slot number.
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["a", "b"],
                [
                    {"slot_no": 1, "page": "front", "sequence": 1},
                    {"slot_no": 1, "page": "front", "sequence": 2},
                    {"slot_no": 3, "page": "back", "sequence": 1},
                    {"slot_no": 4, "page": "back", "sequence": 2},
                ],
                order_id="QC-DUPSLOT",
            )
        # Slot references a coordinate that does not exist.
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["a", "b"],
                [
                    {"slot_no": 1, "page": "front", "sequence": 1},
                    {"slot_no": 2, "page": "front", "sequence": 99},
                    {"slot_no": 3, "page": "back", "sequence": 1},
                    {"slot_no": 4, "page": "back", "sequence": 2},
                ],
                order_id="QC-BADCOORD",
            )
        # One photo missing and one coordinate duplicated.
        with self.assertRaises(QcValidationError):
            self.station.create_qc_order(
                "R-QC", 1, ["a", "b"],
                [
                    {"slot_no": 1, "page": "front", "sequence": 1},
                    {"slot_no": 2, "page": "front", "sequence": 1},
                    {"slot_no": 3, "page": "back", "sequence": 1},
                    {"slot_no": 4, "page": "back", "sequence": 2},
                ],
                order_id="QC-COVER",
            )

    def test_duplicate_order_id_same_payload_is_idempotent(self) -> None:
        again = self.station.create_qc_order(
            "R-QC", 1, ["alice", "bob"], SLOT_ASSIGNMENTS, order_id=self.order_id
        )
        self.assertEqual(again["order_id"], self.order_id)
        self.assertEqual(len(self.station.list_qc_orders("R-QC")), 1)
        with self.assertRaises(QcConflictError):
            self.station.create_qc_order(
                "R-QC", 1, ["alice", "carol"], SLOT_ASSIGNMENTS, order_id=self.order_id
            )


class BatchConflictTests(QcTestCase):
    def test_first_judgment_uses_empty_prev_and_chain_links(self) -> None:
        result = self.station.submit_qc_batch(
            self.order_id, "alice", 1,
            [{"slot_no": 1, "verdict": "pass", "prev_judgment_id": None}],
            batch_id="B-1",
        )
        self.assertEqual(result["judgment_ids"], ["J000001"])
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(self.head_id(order, "alice", 1), "J000001")
        self.assertIsNone(order["judgments"][0]["prev_judgment_id"])
        # Batch ticket is durable.
        self.assertTrue((self.tickets / "qc" / "batches" / "B-1.json").is_file())

        # A second judgment must reference the current head.
        second = self.station.submit_qc_batch(
            self.order_id, "alice", 1,
            [{"slot_no": 1, "verdict": "rework", "note": "needs another look",
              "prev_judgment_id": "J000001"}],
            batch_id="B-2",
        )
        self.assertEqual(second["judgment_ids"], ["J000002"])
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(self.head_id(order, "alice", 1), "J000002")
        self.assertEqual(order["judgments"][1]["prev_judgment_id"], "J000001")

    def test_stale_empty_prev_after_another_submission_rejects_whole_batch(self) -> None:
        self.station.submit_qc_batch(
            self.order_id, "alice", 1,
            [{"slot_no": 1, "verdict": "pass"}], batch_id="B-FIRST",
        )
        before = len(self.station.get_qc_order(self.order_id)["judgments"])
        # Offline batch prepared when the slot was still empty now declares
        # prev=null although the record already has J000001.
        with self.assertRaises(QcConflictError) as ctx:
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [
                    {"slot_no": 1, "verdict": "pass", "prev_judgment_id": None},
                    {"slot_no": 2, "verdict": "pass", "prev_judgment_id": None},
                ],
                batch_id="B-STALE",
            )
        kinds = {c["kind"] for c in ctx.exception.conflicts}
        self.assertIn("prev_mismatch", kinds)
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(len(order["judgments"]), before)
        self.assertNotIn("B-STALE", order["batch_records"])
        self.assertFalse((self.tickets / "qc" / "batches" / "B-STALE.json").exists())
        # Slot 2 was in the same batch and must not have been applied either.
        self.assertIsNone(self.head_id(order, "alice", 2))

    def test_wrong_prev_id_conflicts_and_batch_is_atomic(self) -> None:
        self.station.submit_qc_batch(
            self.order_id, "alice", 1, pass_items([1]), batch_id="B-A1"
        )
        with self.assertRaises(QcConflictError) as ctx:
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [
                    {"slot_no": 1, "verdict": "pass", "prev_judgment_id": "J999999"},
                    {"slot_no": 3, "verdict": "pass"},
                ],
                batch_id="B-BADPREV",
            )
        mismatch = next(c for c in ctx.exception.conflicts if c["kind"] == "prev_mismatch")
        self.assertEqual(mismatch["expected_prev_judgment_id"], "J000001")
        self.assertEqual(mismatch["provided_prev_judgment_id"], "J999999")
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(len(order["judgments"]), 1)
        self.assertIsNone(self.head_id(order, "alice", 3))

    def test_duplicate_slot_within_batch_is_rejected(self) -> None:
        with self.assertRaises(QcConflictError) as ctx:
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [
                    {"slot_no": 1, "verdict": "pass"},
                    {"slot_no": 1, "verdict": "rework", "note": "x"},
                ],
                batch_id="B-DUP",
            )
        self.assertIn("duplicate_slot_in_batch", {c["kind"] for c in ctx.exception.conflicts})
        self.assertEqual(len(self.station.get_qc_order(self.order_id)["judgments"]), 0)

    def test_unknown_slot_and_unassigned_reviewer_rejected(self) -> None:
        with self.assertRaises(QcConflictError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 1, [{"slot_no": 42, "verdict": "pass"}],
                batch_id="B-UNK",
            )
        with self.assertRaises(QcValidationError):
            self.station.submit_qc_batch(
                self.order_id, "carol", 1, pass_items([1]), batch_id="B-CAROL"
            )

    def test_rework_requires_note(self) -> None:
        with self.assertRaises(QcValidationError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [{"slot_no": 1, "verdict": "rework", "note": "   "}],
                batch_id="B-NONOTE",
            )
        self.assertEqual(len(self.station.get_qc_order(self.order_id)["judgments"]), 0)

    def test_round_must_be_adopted_and_items_nonempty(self) -> None:
        with self.assertRaises(QcValidationError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 2, pass_items([1]), batch_id="B-R2"
            )
        with self.assertRaises(QcValidationError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 1, [], batch_id="B-EMPTY"
            )

    def test_batch_id_retry_is_idempotent_and_different_payload_conflicts(self) -> None:
        payload = [{"slot_no": 1, "verdict": "pass"}]
        first = self.station.submit_qc_batch(
            self.order_id, "alice", 1, payload, batch_id="B-IDEM"
        )
        retry = self.station.submit_qc_batch(
            self.order_id, "alice", 1, payload, batch_id="B-IDEM"
        )
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["judgment_ids"], first["judgment_ids"])
        self.assertEqual(len(self.station.get_qc_order(self.order_id)["judgments"]), 1)
        with self.assertRaises(QcConflictError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [{"slot_no": 1, "verdict": "rework", "note": "different"}],
                batch_id="B-IDEM",
            )

    def test_different_reviewers_and_slots_merge_in_any_order(self) -> None:
        # Alice judges slots 1-2, Bob slots 3-4; batches interleave freely.
        self.station.submit_qc_batch(
            self.order_id, "alice", 1, pass_items([1]), batch_id="A1"
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 1, pass_items([3]), batch_id="B1"
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 1, pass_items([4]), batch_id="B2"
        )
        self.station.submit_qc_batch(
            self.order_id, "alice", 1, pass_items([2]), batch_id="A2"
        )
        view = self.station.qc_order_view(self.order_id)
        for slot in view["slots"]:
            for reviewer, rv in slot["reviewers"].items():
                if (reviewer == "alice" and slot["slot_no"] in (1, 2)) or (
                    reviewer == "bob" and slot["slot_no"] in (3, 4)
                ):
                    self.assertEqual(rv["status"], "qualified")
                else:
                    self.assertEqual(rv["status"], "pending")


class RoundTransitionTests(QcTestCase):
    def _submit_v2(self, seed_map: dict[tuple[str, int], str], operation="op-qc-v2") -> int:
        return submit_version(self.station, operation, "R-QC", seed_map)

    def _map_v2_reorder(self) -> list[dict]:
        # Slot 1's initial bytes move to front/2 (coordinate swap);
        # slot 2 takes front/1 with new bytes; slots 3/4 keep coordinates.
        return [
            {"slot_no": 1, "page": "front", "sequence": 2},
            {"slot_no": 2, "page": "front", "sequence": 1},
            {"slot_no": 3, "page": "back", "sequence": 1},
            {"slot_no": 4, "page": "back", "sequence": 2},
        ]

    def test_advance_validates_version_and_bijection(self) -> None:
        self._submit_v2(seeds_for(["v2-a1", "v2-a2", "v2-a3", "v2-a4"]))
        with self.assertRaises(QcValidationError):
            self.station.advance_qc_round(self.order_id, 1, SLOT_ASSIGNMENTS)
        with self.assertRaises(QcNotFoundError):
            self.station.advance_qc_round(self.order_id, 9, SLOT_ASSIGNMENTS)
        # Mapping missing one photo / using wrong coordinate set.
        bad_map = [
            {"slot_no": 1, "page": "front", "sequence": 1},
            {"slot_no": 2, "page": "front", "sequence": 2},
            {"slot_no": 3, "page": "back", "sequence": 1},
        ]
        with self.assertRaises(QcValidationError):
            self.station.advance_qc_round(self.order_id, 2, bad_map)
        # Slot set must stay the original four slots.
        wrong_slots = [
            {"slot_no": 10, "page": "front", "sequence": 1},
            {"slot_no": 2, "page": "front", "sequence": 2},
            {"slot_no": 3, "page": "back", "sequence": 1},
            {"slot_no": 4, "page": "back", "sequence": 2},
        ]
        with self.assertRaises(QcValidationError):
            self.station.advance_qc_round(self.order_id, 2, wrong_slots)
        # Withdrawn target cannot be adopted.
        self.station.withdraw_version("R-QC", 2)
        with self.assertRaises(QcStateError):
            self.station.advance_qc_round(self.order_id, 2, SLOT_ASSIGNMENTS)

    def test_unchanged_bytes_survive_coordinate_reorder_changed_invalidates(self) -> None:
        self.submit_all_passes_round1()
        # v2 bytes: front/2 carries slot1's original seed (identical bytes at
        # a new sequence); front/1 is new; back/1 unchanged; back/2 changed.
        v2_seeds = {
            ("front", 1): "changed-slot2",
            ("front", 2): self.seeds[0],   # == slot1 initial bytes
            ("back", 1): self.seeds[2],    # == slot3 initial bytes
            ("back", 2): "changed-slot4",
        }
        self._submit_v2(v2_seeds)
        view = self.station.advance_qc_round(self.order_id, 2, self._map_v2_reorder())

        transition = view["rounds"][1]["transition"]
        self.assertEqual(transition["changed_slots"], [2, 4])
        changes = {c["slot_no"]: c for c in transition["slot_changes"]}
        self.assertFalse(changes[1]["changed"])
        self.assertTrue(changes[2]["changed"])
        self.assertFalse(changes[3]["changed"])
        self.assertTrue(changes[4]["changed"])
        # The unchanged-byte slots keep both reviewers' valid passes even
        # though slot 1's coordinate changed from front/1 to front/2.
        for slot_no in (1, 3):
            slot = next(s for s in view["slots"] if s["slot_no"] == slot_no)
            for reviewer in ("alice", "bob"):
                rv = slot["reviewers"][reviewer]
                self.assertEqual(rv["status"], "qualified", (slot_no, reviewer, rv))
                self.assertIsNotNone(rv["valid_pass_judgment_id"])
        # Changed slots: prior passes are invalidated -> back to pending.
        for slot_no in (2, 4):
            slot = next(s for s in view["slots"] if s["slot_no"] == slot_no)
            for reviewer in ("alice", "bob"):
                rv = slot["reviewers"][reviewer]
                self.assertEqual(rv["status"], "pending")
                self.assertTrue(rv["pass_invalidated"])
                self.assertEqual(len(rv["invalidating_transitions"]), 1)

        # Evidence for both rounds is independently readable and byte-correct.
        data_r1_s1, e1 = self.station.read_qc_evidence(self.order_id, 1, 1)
        data_r2_s1, e2 = self.station.read_qc_evidence(self.order_id, 2, 1)
        self.assertEqual(data_r1_s1, test_bytes(self.seeds[0], SIZE))
        self.assertEqual(data_r2_s1, test_bytes(self.seeds[0], SIZE))
        self.assertNotEqual(
            (e1["page"], e1["sequence"]), (e2["page"], e2["sequence"])
        )  # coordinate swapped front/1 -> front/2
        self.assertEqual(e1["sha256"], e2["sha256"])

    def test_byte_change_latch_survives_revert_to_initial_bytes(self) -> None:
        self.submit_all_passes_round1()
        # Round 2 changes every slot to fresh bytes.
        v2 = seeds_for(["r2-a1", "r2-a2", "r2-a3", "r2-a4"])
        self._submit_v2(v2, operation="op-qc-v2")
        map_same = SLOT_ASSIGNMENTS
        self.station.advance_qc_round(self.order_id, 2, map_same)
        order = self.station.get_qc_order(self.order_id)
        r1_passes = [j for j in order["judgments"] if j["round"] == 1]
        self.assertEqual(len(r1_passes), 8)
        for j in r1_passes:
            self.assertFalse(self.station.qc.pass_is_valid(order, j))

        # Round 3 maps every slot back to the exact initial bytes.
        v3 = seeds_for(self.seeds)
        submit_version(self.station, "op-qc-v3", "R-QC", v3)
        self.station.advance_qc_round(self.order_id, 3, map_same)
        order = self.station.get_qc_order(self.order_id)
        # The round-1 passes must STILL be invalid despite byte equality with
        # the current round-3 photos.
        for j in (j for j in order["judgments"] if j["round"] == 1):
            self.assertFalse(
                self.station.qc.pass_is_valid(order, j),
                f"{j['judgment_id']} should stay invalid after revert",
            )
        # Round-2 passes submitted after the first change are invalidated by
        # the round-2->3 change as well; fresh round-3 passes are valid.
        order = self.station.get_qc_order(self.order_id)
        alice_prev = {s: self.head_id(order, "alice", s) for s in (1, 2, 3, 4)}
        bob_prev = {s: self.head_id(order, "bob", s) for s in (1, 2, 3, 4)}
        self.station.submit_qc_batch(
            self.order_id, "alice", 3,
            pass_items([1, 2, 3, 4], prev=alice_prev), batch_id="A3"
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 3,
            pass_items([1, 2, 3, 4], prev=bob_prev), batch_id="B3"
        )
        view = self.station.qc_order_view(self.order_id)
        self.assertTrue(view["release_ready"])

    def test_offline_batch_is_merged_only_when_slot_unchanged_since_round(self) -> None:
        self.submit_all_passes_round1()
        # Seed layout matches _map_v2_reorder(): slot1 maps to front/2 and
        # keeps its initial bytes; slot2 maps to front/1 with new bytes.
        v2_seeds = {
            ("front", 1): "changed-slot2",
            ("front", 2): self.seeds[0],   # slot1 unchanged (coordinate swap)
            ("back", 1): self.seeds[2],    # slot3 unchanged
            ("back", 2): "changed-slot4",  # slot4 changed
        }
        self._submit_v2(v2_seeds)
        self.station.advance_qc_round(self.order_id, 2, self._map_v2_reorder())

        order = self.station.get_qc_order(self.order_id)
        # Alice's round-1 head on slot 1 is J000001 and slot1 never changed.
        # A late offline batch declaring round 1 with the matching prev id
        # merges even though the current round is 2.
        late = self.station.submit_qc_batch(
            self.order_id, "alice", 1,
            [{"slot_no": 1, "verdict": "pass", "prev_judgment_id": "J000001"}],
            batch_id="B-LATE-OK",
        )
        self.assertEqual(late["judgment_ids"], ["J000009"])
        view = self.station.qc_order_view(self.order_id)
        slot1_alice = next(s for s in view["slots"] if s["slot_no"] == 1)["reviewers"]["alice"]
        self.assertEqual(slot1_alice["status"], "qualified")
        self.assertEqual(slot1_alice["valid_pass_judgment_id"], "J000009")

        # The same late-round trick on changed slot 2 is rejected wholesale.
        alice_s2_head = self.head_id(order, "alice", 2)  # J000002 (round1 pass)
        with self.assertRaises(QcConflictError) as ctx:
            self.station.submit_qc_batch(
                self.order_id, "alice", 1,
                [{"slot_no": 2, "verdict": "pass", "prev_judgment_id": alice_s2_head}],
                batch_id="B-LATE-STALE",
            )
        self.assertIn(
            "slot_changed_since_review_round",
            {c["kind"] for c in ctx.exception.conflicts},
        )
        self.assertEqual(len(self.station.get_qc_order(self.order_id)["judgments"]), 9)


class ClosureReleaseAcceptanceTests(QcTestCase):
    def _complete_rework_cycle(self) -> str:
        """Drive a slot2 rework -> reshoot -> closure and return acceptance id."""
        # Round 1: Alice and Bob both flag slot 2; everything else passes.
        self.station.submit_qc_batch(
            self.order_id, "alice", 1,
            [
                {"slot_no": 1, "verdict": "pass"},
                {"slot_no": 2, "verdict": "rework", "note": "front crease"},
                {"slot_no": 3, "verdict": "pass"},
                {"slot_no": 4, "verdict": "pass"},
            ],
            batch_id="A1",
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 1,
            [
                {"slot_no": 1, "verdict": "pass"},
                {"slot_no": 2, "verdict": "rework", "note": "same crease"},
                {"slot_no": 3, "verdict": "pass"},
                {"slot_no": 4, "verdict": "pass"},
            ],
            batch_id="B1",
        )
        view = self.station.qc_order_view(self.order_id)
        slot2 = next(s for s in view["slots"] if s["slot_no"] == 2)
        self.assertEqual(slot2["reviewers"]["alice"]["status"], "needs_rework")
        self.assertEqual(slot2["reviewers"]["alice"]["open_issue_count"], 1)
        self.assertEqual(view["open_issue_count"], 2)
        with self.assertRaises(QcStateError):
            self.station.release_qc_order(self.order_id)

        # Re-shoot v2 fixes slot 2 (new bytes at front/1 via the reorder map).
        v2_seeds = {
            ("front", 1): "fixed-slot2",
            ("front", 2): self.seeds[0],
            ("back", 1): self.seeds[2],
            ("back", 2): self.seeds[3],
        }
        submit_version(self.station, "op-qc-v2", "R-QC", v2_seeds)
        mapping = [
            {"slot_no": 1, "page": "front", "sequence": 2},
            {"slot_no": 2, "page": "front", "sequence": 1},
            {"slot_no": 3, "page": "back", "sequence": 1},
            {"slot_no": 4, "page": "back", "sequence": 2},
        ]
        self.station.advance_qc_round(self.order_id, 2, mapping)

        # Round 2 passes from the same reviewers close their slot-2 issues.
        order = self.station.get_qc_order(self.order_id)
        a2_rework = self.head_id(order, "alice", 2)  # J000002
        b2_rework = self.head_id(order, "bob", 2)    # J000006
        self.station.submit_qc_batch(
            self.order_id, "alice", 2,
            [{"slot_no": 2, "verdict": "pass", "prev_judgment_id": a2_rework}],
            batch_id="A2",
        )
        self.station.submit_qc_batch(
            self.order_id, "bob", 2,
            [{"slot_no": 2, "verdict": "pass", "prev_judgment_id": b2_rework}],
            batch_id="B2",
        )
        view = self.station.qc_order_view(self.order_id)
        self.assertTrue(view["release_ready"], view["open_issue_count"])
        result = self.station.release_qc_order(self.order_id)
        return str(result["acceptance_id"])

    def test_full_cycle_produces_fixed_acceptance_with_traceable_evidence(self) -> None:
        acceptance_id = self._complete_rework_cycle()
        self.assertEqual(acceptance_id, f"ACC-{self.order_id}")
        acceptance = self.station.get_qc_acceptance(acceptance_id)
        self.assertEqual(acceptance["schema"], "paper-repair-qc-acceptance/v1")
        self.assertEqual(acceptance["final_version"], 2)
        self.assertEqual(acceptance["evidence_count"], 8)  # 2 rounds x 4 slots
        # Final correspondence follows the round-2 mapping.
        final = {item["slot_no"]: item for item in acceptance["final_photo_correspondence"]}
        self.assertEqual(final[2]["page"], "front")
        self.assertEqual(final[2]["sequence"], 1)
        self.assertEqual(final[1]["sequence"], 2)  # slot1 moved coordinate

        # Both rectifications record opening and closing judgment/photo coords.
        rects = {(r["reviewer"], r["slot_no"]): r for r in acceptance["rectifications"]}
        alice_rect = rects[("alice", 2)]
        self.assertEqual(alice_rect["issue_id"], "J000002")
        self.assertEqual(alice_rect["opened"]["judgment_id"], "J000002")
        self.assertEqual(alice_rect["opened"]["note"], "front crease")
        self.assertEqual(alice_rect["opened"]["photo"]["page"], "front")
        self.assertEqual(alice_rect["opened"]["photo"]["sequence"], 2)  # round1 coord
        self.assertEqual(alice_rect["closed"]["judgment_id"], "J000009")
        self.assertEqual(alice_rect["closed"]["round"], 2)
        self.assertEqual(alice_rect["closed"]["photo"]["sequence"], 1)  # round2 coord
        self.assertEqual(alice_rect["status"], "closed")
        bob_rect = rects[("bob", 2)]
        self.assertEqual(bob_rect["closed"]["judgment_id"], "J000010")

        # Bytes are readable by acceptance number via every selector.
        data, entry = self.station.read_qc_acceptance_bytes(
            acceptance_id, evidence_id="EV-R2-S0002"
        )
        self.assertEqual(data, test_bytes("fixed-slot2", SIZE))
        self.assertEqual(entry["sha256"], __import__("hashlib").sha256(data).hexdigest())
        closure_data, _ = self.station.read_qc_acceptance_bytes(
            acceptance_id, judgment_id="J000009"
        )
        self.assertEqual(closure_data, test_bytes("fixed-slot2", SIZE))
        opening_data, _ = self.station.read_qc_acceptance_bytes(
            acceptance_id, judgment_id="J000002"
        )
        self.assertEqual(opening_data, test_bytes(self.seeds[1], SIZE))
        r1_slot1, _ = self.station.read_qc_acceptance_bytes(
            acceptance_id, round_no=1, slot_no=1
        )
        self.assertEqual(r1_slot1, test_bytes(self.seeds[0], SIZE))
        report = self.station.qc.verify_acceptance_evidence(acceptance_id)
        self.assertTrue(report["ok"])
        self.assertEqual(report["evidence_entries"], 8)

        # Repeated release returns the original number and document.
        again = self.station.release_qc_order(self.order_id)
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["acceptance_id"], acceptance_id)
        self.assertEqual(again["acceptance"]["issued_at"], acceptance["issued_at"])

        # Released order is frozen.
        with self.assertRaises(QcStateError):
            self.station.submit_qc_batch(
                self.order_id, "alice", 2, pass_items([1]), batch_id="AFTER"
            )
        with self.assertRaises(QcStateError):
            self.station.advance_qc_round(self.order_id, 2, SLOT_ASSIGNMENTS)

    def test_release_blocked_when_pass_invalidated_and_no_new_judgment(self) -> None:
        self.submit_all_passes_round1()
        v2_seeds = seeds_for(["x1", "x2", "x3", "x4"])
        submit_version(self.station, "op-qc-v2", "R-QC", v2_seeds)
        self.station.advance_qc_round(self.order_id, 2, SLOT_ASSIGNMENTS)
        view = self.station.qc_order_view(self.order_id)
        self.assertFalse(view["release_ready"])
        with self.assertRaises(QcStateError) as ctx:
            self.station.release_qc_order(self.order_id)
        self.assertIn("release gate", str(ctx.exception))
        # No acceptance was produced.
        self.assertFalse((self.tickets / "qc" / "acceptances" / f"ACC-{self.order_id}.json").exists())


class DurabilityGcAndConcurrencyTests(QcTestCase):
    def test_restart_preserves_order_rounds_judgments_and_acceptance(self) -> None:
        self.submit_all_passes_round1()
        acceptance_id = str(self.station.release_qc_order(self.order_id)["acceptance_id"])

        restarted = self.restart_station()
        report = restarted.recover_qc()
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["orders_checked"], 1)
        self.assertEqual(report["evidence_entries_verified"], 4)

        order = restarted.get_qc_order(self.order_id)
        self.assertEqual(order["status"], "released")
        self.assertEqual(order["acceptance_id"], acceptance_id)
        self.assertEqual(len(order["judgments"]), 8)
        view = restarted.qc_order_view(self.order_id)
        self.assertTrue(view["release_ready"] is False)  # released flag shown separately
        self.assertEqual(view["status"], "released")
        acceptance = restarted.get_qc_acceptance(acceptance_id)
        self.assertEqual(acceptance["evidence_count"], 4)
        for evidence in acceptance["evidence_index"]:
            data, _ = restarted.read_qc_acceptance_bytes(
                acceptance_id, evidence_id=evidence["evidence_id"]
            )
            self.assertEqual(len(data), evidence["size"])
        # Repeated release from a brand-new process returns the same id.
        replay = restarted.release_qc_order(self.order_id)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["acceptance_id"], acceptance_id)

    def test_recover_sweeps_orphans_and_regenerates_batch_ticket(self) -> None:
        self.station.submit_qc_batch(
            self.order_id, "alice", 1, pass_items([1, 2]), batch_id="B-KEEP"
        )
        batch_ticket = self.tickets / "qc" / "batches" / "B-KEEP.json"
        self.assertTrue(batch_ticket.is_file())
        batch_ticket.unlink()

        qc_evidence = self.tickets / "qc" / "evidence"
        # Interrupted evidence-staging copy.
        dead_staging = self.tickets / "qc" / "evidence-staging" / "copy-dead" / "round-2"
        dead_staging.mkdir(parents=True)
        (dead_staging / "slot-0001.bin").write_bytes(b"orphan")
        # Unreferenced round directory inside a real order's evidence tree.
        orphan_round = qc_evidence / self.order_id / "round-9"
        orphan_round.mkdir(parents=True)
        (orphan_round / "slot-0001.bin").write_bytes(b"orphan-round")
        # Evidence tree for an order ticket that never committed.
        ghost = qc_evidence / "QC-GHOST" / "round-1"
        ghost.mkdir(parents=True)
        (ghost / "slot-0001.bin").write_bytes(b"ghost")

        report = self.station.recover_qc()
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue(any("copy-dead" in name for name in report["staging_removed"]))
        self.assertTrue(
            any("round-9" in name for name in report["orphan_round_evidence_removed"])
        )
        self.assertIn("QC-GHOST", report["orphan_order_evidence_removed"])
        self.assertIn("B-KEEP", report["batch_tickets_regenerated"])
        self.assertTrue(batch_ticket.is_file())
        self.assertFalse(orphan_round.exists())
        self.assertFalse(ghost.exists())
        # Confirmed round-1 evidence remains verified.
        self.assertEqual(report["evidence_entries_verified"], 4)
        # A second recovery is a no-op.
        second = self.station.recover_qc()
        self.assertEqual(second["staging_removed"], [])
        self.assertEqual(second["orphan_round_evidence_removed"], [])
        self.assertEqual(second["orphan_order_evidence_removed"], [])

    def test_qc_evidence_survives_withdrawal_and_gc_of_originals(self) -> None:
        self.submit_all_passes_round1()
        acceptance_id = str(self.station.release_qc_order(self.order_id)["acceptance_id"])

        # QC issues no read leases and does not pin the archive groups.
        self.assertEqual(self.station.leases.active_for("R-QC", 1), [])

        # Withdraw the QC version and reclaim the original group.
        self.station.withdraw_version("R-QC", 1, reason="old version takedown")
        gc = self.station.garbage_collect()
        reclaimed_versions = {item["version"] for item in gc.reclaimed if item["repair_id"] == "R-QC"}
        self.assertIn(1, reclaimed_versions)
        self.assertFalse((self.archive / "groups" / "R-QC" / "v1").exists())

        # QC evidence and acceptance remain fully readable after GC.
        report = self.station.qc.verify_acceptance_evidence(acceptance_id)
        self.assertTrue(report["ok"])
        for slot, seed in enumerate(self.seeds, start=1):
            data, _ = self.station.read_qc_acceptance_bytes(
                acceptance_id, evidence_id=f"EV-R1-S{slot:04d}"
            )
            self.assertEqual(data, test_bytes(seed, SIZE))

        # A withdrawn repair with no QC reference is still reclaimed normally.
        other = CaptureStation(self.archive, self.tickets)
        from capture_station import make_demo_request

        other.submit_repair(make_demo_request("op-other", "R-OTHER", per_page=1, size=16))
        other.withdraw_version("R-OTHER", 1)
        gc2 = other.garbage_collect()
        self.assertTrue(any(item["repair_id"] == "R-OTHER" for item in gc2.reclaimed))
        # The QC order and its evidence are untouched.
        self.assertTrue((self.tickets / "qc" / "orders" / f"{self.order_id}.json").is_file())
        self.assertTrue(self.station.qc.verify_acceptance_evidence(acceptance_id)["ok"])

    def test_concurrent_batches_from_separate_process_objects_merge(self) -> None:
        # Eight disjoint (reviewer, slot) first judgments, each from a brand
        # new station object (separate lock handles, like separate processes).
        tasks = [
            ("alice", slot, f"B-C-A{slot}") for slot in (1, 2, 3, 4)
        ] + [
            ("bob", slot, f"B-C-B{slot}") for slot in (1, 2, 3, 4)
        ]

        def run_task(task: tuple[str, int, str]) -> dict:
            reviewer, slot, batch_id = task
            station = CaptureStation(self.archive, self.tickets)
            result = station.submit_qc_batch(
                self.order_id, reviewer, 1,
                [{"slot_no": slot, "verdict": "pass"}], batch_id=batch_id,
            )
            return {"batch_id": batch_id, "ids": result["judgment_ids"]}

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(run_task, tasks))
        self.assertEqual(len(outcomes), 8)
        order = self.station.get_qc_order(self.order_id)
        self.assertEqual(len(order["judgments"]), 8)
        view = self.station.qc_order_view(self.order_id)
        self.assertTrue(view["all_reviewers_qualified"])
        self.assertEqual(view["open_issue_count"], 0)
        # Every chain head is a distinct accepted judgment.
        heads = [order["heads"][r][str(s)] for r in ("alice", "bob") for s in (1, 2, 3, 4)]
        self.assertEqual(len(set(heads)), 8)


class UnicodeAndAliasTests(QcTestCase):
    def test_unicode_reviewers_and_chinese_verdict_aliases(self) -> None:
        view = self.station.create_qc_order(
            "R-QC", 1, ["审阅员甲", "审阅员乙"], SLOT_ASSIGNMENTS, order_id="QC-UNICODE"
        )
        self.assertEqual(view["reviewers"], ["审阅员甲", "审阅员乙"])
        result = self.station.submit_qc_batch(
            "QC-UNICODE", "审阅员甲", 1,
            [
                {"slot_no": 1, "verdict": "合格"},
                {"slot_no": 2, "verdict": "需整改", "note": "页面有折痕"},
            ],
            batch_id="B-U1",
        )
        self.assertEqual(result["accepted"][0]["verdict"], "pass")
        self.assertEqual(result["accepted"][1]["verdict"], "rework")
        order = self.station.get_qc_order("QC-UNICODE")
        self.assertEqual(order["judgments"][1]["note"], "页面有折痕")
        view = self.station.qc_order_view("QC-UNICODE")
        slot2 = next(s for s in view["slots"] if s["slot_no"] == 2)
        self.assertEqual(slot2["reviewers"]["审阅员甲"]["status"], "needs_rework")


class QcScriptIntegrationTests(unittest.TestCase):
    """The reproducible multi-process workflow script must pass end to end."""

    def test_qc_workflow_script_real_processes(self) -> None:
        script = ROOT / "scripts" / "qc_workflow_check.py"
        with tempfile.TemporaryDirectory(prefix="qc-script-") as tmp:
            proc = subprocess.run(
                [sys.executable, str(script), "--root", str(Path(tmp) / "root")],
                cwd=ROOT,
                text=True,
                capture_output=True,
                timeout=300,
            )
            self.assertEqual(
                proc.returncode, 0,
                f"script failed\nSTDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}",
            )
            report = json.loads(proc.stdout[proc.stdout.index("{"):])
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["assertions"]["conflict_batch_rejected"], True)
            self.assertEqual(report["assertions"]["stale_batch_rejected"], True)
            self.assertEqual(report["assertions"]["acceptance_evidence_after_gc"], True)
            self.assertEqual(report["assertions"]["restart_view_ok"], True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
