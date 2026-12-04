"""Tests for the physical paper handover service (实体纸本交接).

The tests exercise the durable API directly on real local disks, including
restart with a fresh CaptureStation, the packing/seal invariants, shipment
gates and idempotency, the full receipt exposure/scope rules, suspension
follow-through, repacking across outstanding waybills, history immutability
and cross-object thread concurrency.  The real multi-process CLI workflow is
covered by ``scripts/handover_workflow_check.py`` and a subprocess test at
the bottom of this module.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import (  # noqa: E402
    CaptureStation,
    HandoverConflictError,
    HandoverNotFoundError,
    HandoverRejectionError,
    HandoverStateError,
    HandoverValidationError,
    PhotoInput,
    ReceiptRequest,
    ShipmentRequest,
    SubmitRequest,
    test_bytes,
)
from capture_station.cli import main as cli_main  # noqa: E402

COORDS = (("front", 1), ("front", 2), ("back", 1), ("back", 2))
SLOTS = [
    {"slot_no": i, "page": page, "sequence": seq}
    for i, (page, seq) in enumerate(COORDS, start=1)
]


def release_acceptance(station: CaptureStation, repair: str, order_id: str) -> str:
    """Drive the existing QC flow to a formally released acceptance."""
    photos = [
        PhotoInput(
            page=page,
            sequence=seq,
            data=test_bytes(f"handover-test:{repair}:{page}:{seq}", 32),
        )
        for page, seq in COORDS
    ]
    station.submit_repair(
        SubmitRequest(operation_id=f"op-sub-{order_id}", repair_id=repair, photos=tuple(photos))
    )
    station.create_qc_order(
        repair, 1, ["qc-alice", "qc-bob"], SLOTS, order_id=order_id, created_by="admin"
    )
    passes = [{"slot_no": i, "verdict": "pass"} for i in range(1, 5)]
    station.submit_qc_batch(order_id, "qc-alice", 1, passes, batch_id=f"B-{order_id}-A")
    station.submit_qc_batch(order_id, "qc-bob", 1, passes, batch_id=f"B-{order_id}-B")
    result = station.release_qc_order(order_id)
    return str(result["acceptance_id"])


def reason_codes(exc: HandoverRejectionError) -> list[str]:
    return [str(r.get("code")) for r in exc.reasons]


class HandoverTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="handover-test-")
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "photo-archive"
        self.tickets = self.tmp / "ticket-files"
        self.station = CaptureStation(self.archive, self.tickets)
        self.h = self.station.handover
        self.h.register_party("STUDIO", "studio", "纸本修复工作室")
        self.h.register_party("CAR", "carrier", "承运人甲")
        self.h.register_party("LIB", "library", "省图书馆接收馆")
        self.acc_r1 = release_acceptance(self.station, "R-ONE", "QC-R1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def restart_station(self) -> CaptureStation:
        return CaptureStation(self.archive, self.tickets)

    def book(self, barcode: str, repair: str = "R-ONE", custodian: str = "STUDIO", **kwargs):
        return self.h.register_volume(barcode, repair, custodian, **kwargs)

    def ship_payload(
        self,
        op: str,
        packages: list[str],
        acceptances: dict[str, str],
        *,
        sender: str = "STUDIO",
        carrier: str = "CAR",
        receiver: str = "LIB",
        operator: str = "clerk",
    ) -> dict:
        return {
            "operation_id": op,
            "sender": sender,
            "carrier": carrier,
            "receiver": receiver,
            "packages": packages,
            "volume_acceptances": acceptances,
            "operator": operator,
        }

    def receipt_payload(self, op: str, waybill: str, scans: list[dict], *, operator: str = "lib-clerk") -> dict:
        return {
            "operation_id": op,
            "waybill_id": waybill,
            "scans": scans,
            "operator": operator,
        }

    def build_receipt_fixture(self, wid: str = "WB-1") -> dict:
        """OUT-1 > IN-1(BC1,BC2) + BC3; OUT-2 > IN-2(BC4,BC5) + BC6; IN-3(BC7)."""
        for i in range(1, 8):
            self.book(f"BC{i}")
        self.h.create_package("IN-1", "inner", custodian="STUDIO")
        self.h.create_package("IN-2", "inner", custodian="STUDIO")
        self.h.create_package("IN-3", "inner", custodian="STUDIO")
        self.h.create_package("OUT-1", "outer", custodian="STUDIO")
        self.h.create_package("OUT-2", "outer", custodian="STUDIO")

        self.h.add_volume_to_package("IN-1", "BC1", custodian="STUDIO")
        self.h.add_volume_to_package("IN-1", "BC2", custodian="STUDIO")
        self.h.add_volume_to_package("IN-2", "BC4", custodian="STUDIO")
        self.h.add_volume_to_package("IN-2", "BC5", custodian="STUDIO")
        self.h.add_volume_to_package("IN-3", "BC7", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-1", "BC3", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-2", "BC6", custodian="STUDIO")

        self.h.add_inner_package("OUT-1", "IN-1", custodian="STUDIO")
        self.h.add_inner_package("OUT-2", "IN-2", custodian="STUDIO")

        self.h.seal_package("IN-1", "SEAL-I1", operator="studio-clerk")
        self.h.seal_package("IN-2", "SEAL-I2", operator="studio-clerk")
        self.h.seal_package("IN-3", "SEAL-I3", operator="studio-clerk")
        self.h.seal_package("OUT-1", "SEAL-O1", operator="studio-clerk")
        self.h.seal_package("OUT-2", "SEAL-O2", operator="studio-clerk")

        acceptances = {f"BC{i}": self.acc_r1 for i in range(1, 8)}
        result = self.h.ship(
            ShipmentRequest.coerce(
                self.ship_payload(wid, ["OUT-1", "OUT-2", "IN-3"], acceptances)
            )
        )
        return result


class RegistrationTests(HandoverTestCase):
    def test_register_volume_records_identity_custodian_and_repair(self) -> None:
        view = self.book("BC-0001", repair="R-X", custodian="STUDIO")
        self.assertEqual(view["barcode"], "BC-0001")
        self.assertEqual(view["repair_id"], "R-X")
        self.assertEqual(view["custodian"], "STUDIO")
        self.assertFalse(view["suspended"])
        self.assertIsNone(view["package_id"])
        record = self.h.get_volume("BC-0001")
        self.assertEqual(record["schema"], "paper-handover-volume/v1")
        self.assertEqual(len(record["custody_history"]), 1)

    def test_duplicate_barcode_is_rejected(self) -> None:
        self.book("BC-DUP")
        with self.assertRaises(HandoverConflictError):
            self.book("BC-DUP", repair="R-OTHER")

    def test_unsafe_identifier_rejected(self) -> None:
        with self.assertRaises(HandoverValidationError):
            self.book("bad barcode!")

    def test_list_volumes_filters(self) -> None:
        self.book("BC-A", custodian="STUDIO")
        self.book("BC-B", custodian="CAR")
        self.h.suspend_volume("BC-B", actor="CAR", reason="受潮")
        self.assertEqual({v["barcode"] for v in self.h.list_volumes(custodian="CAR")}, {"BC-B"})
        self.assertEqual({v["barcode"] for v in self.h.list_volumes(suspended=True)}, {"BC-B"})
        self.assertEqual({v["barcode"] for v in self.h.list_volumes(suspended=False)}, {"BC-A"})
        self.assertEqual(
            {v["barcode"] for v in self.h.list_volumes(repair_id="R-ONE")},
            {"BC-A", "BC-B"},
        )

    def test_party_role_aliases_and_registration_conflict(self) -> None:
        out = self.h.register_party("P2", "承运人", "二号承运")
        self.assertEqual(out["party"]["role"], "carrier")
        with self.assertRaises(HandoverConflictError):
            self.h.register_party("P2", "library", "二号承运")
        with self.assertRaises(HandoverValidationError):
            self.h.register_party("P3", "courier-x")


class PackagingTests(HandoverTestCase):
    def test_containment_tree_and_unique_membership(self) -> None:
        self.book("BC1")
        self.book("BC2")
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("OUT1", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC2", custodian="STUDIO")
        self.h.add_inner_package("OUT1", "IN1", custodian="STUDIO")
        tree = self.h.package_tree("OUT1")
        self.assertEqual(tree["kind"], "outer")
        self.assertEqual([v["barcode"] for v in tree["inner_packages"][0]["volumes"]], ["BC1", "BC2"])
        self.assertEqual(self.h.volume_status("BC1")["package_id"], "IN1")
        self.assertEqual(self.h.get_package("IN1")["parent_package_id"], "OUT1")

    def test_volume_cannot_be_in_two_packages(self) -> None:
        self.book("BC1")
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("IN2", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")
        with self.assertRaises(HandoverConflictError):
            self.h.add_volume_to_package("IN2", "BC1", custodian="STUDIO")

    def test_inner_box_cannot_be_in_two_outers(self) -> None:
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("OUT1", "outer", custodian="STUDIO")
        self.h.create_package("OUT2", "outer", custodian="STUDIO")
        self.h.add_inner_package("OUT1", "IN1", custodian="STUDIO")
        with self.assertRaises(HandoverConflictError):
            self.h.add_inner_package("OUT2", "IN1", custodian="STUDIO")

    def test_kind_rules(self) -> None:
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("OUT1", "outer", custodian="STUDIO")
        # An inner cannot contain an inner.
        with self.assertRaises(HandoverValidationError):
            self.h.add_inner_package("IN1", "IN1", custodian="STUDIO")
        # Only inner-kind packages may be placed into an outer.
        with self.assertRaises(HandoverValidationError):
            self.h.add_inner_package("OUT1", "OUT1", custodian="STUDIO")

    def test_sealed_package_is_immutable(self) -> None:
        self.book("BC1")
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")
        self.h.seal_package("IN1", "SEAL1", operator="clerk")
        with self.assertRaises(HandoverStateError):
            self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")  # duplicate anyway
        self.book("BC2")
        with self.assertRaises(HandoverStateError):
            self.h.add_volume_to_package("IN1", "BC2", custodian="STUDIO")
        with self.assertRaises(HandoverStateError):
            self.h.remove_volume_from_package("IN1", "BC1", custodian="STUDIO")

    def test_seal_number_unique_and_reseal_uses_new_number(self) -> None:
        self.book("BC1")
        self.book("BC2")
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("IN2", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")
        self.h.add_volume_to_package("IN2", "BC2", custodian="STUDIO")
        self.h.seal_package("IN1", "SEAL-DUP", operator="clerk")
        with self.assertRaises(HandoverConflictError):
            self.h.seal_package("IN2", "SEAL-DUP", operator="clerk")
        # Break before shipment, then reseal the same box with a new number.
        self.h.unseal_package("IN1", operator="clerk", reason="repack")
        self.assertEqual(self.h.get_package("IN1")["seal_status"], "broken")
        self.assertEqual(self._seal_status("SEAL-DUP"), "broken")
        with self.assertRaises(HandoverConflictError):
            self.h.seal_package("IN1", "SEAL-DUP", operator="clerk")
        self.h.seal_package("IN1", "SEAL-NEW", operator="clerk")
        self.assertEqual(self.h.get_package("IN1")["seal_no"], "SEAL-NEW")
        self.assertEqual(self._seal_status("SEAL-DUP"), "broken")
        self.assertEqual(self._seal_status("SEAL-NEW"), "sealed")

    def _seal_status(self, seal_no: str) -> str:
        return self.h._load_seal(seal_no)["status"]

    def test_packing_requires_matching_custodian(self) -> None:
        self.book("BC1", custodian="STUDIO")
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        with self.assertRaises(HandoverStateError):
            self.h.add_volume_to_package("IN1", "BC1", custodian="OTHER-STUDIO")
        self.book("BC2", custodian="STUDIO-DEPT")
        with self.assertRaises(HandoverStateError):
            self.h.add_volume_to_package("IN1", "BC2", custodian="STUDIO")

    def test_empty_package_cannot_be_sealed(self) -> None:
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        with self.assertRaises(HandoverValidationError):
            self.h.seal_package("IN1", "SEAL-EMPTY", operator="clerk")


class ShipmentTests(HandoverTestCase):
    def _pack_standard(self) -> None:
        for bc in ("BC1", "BC2", "BC3", "BC4"):
            self.book(bc)
        self.h.create_package("IN1", "inner", custodian="STUDIO")
        self.h.create_package("OUT1", "outer", custodian="STUDIO")
        self.h.create_package("IN2", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC1", custodian="STUDIO")
        self.h.add_volume_to_package("IN1", "BC2", custodian="STUDIO")
        self.h.add_volume_to_package("OUT1", "BC3", custodian="STUDIO")
        self.h.add_inner_package("OUT1", "IN1", custodian="STUDIO")
        self.h.add_volume_to_package("IN2", "BC4", custodian="STUDIO")
        self.h.seal_package("IN1", "SEAL-I1", operator="c")
        self.h.seal_package("OUT1", "SEAL-O1", operator="c")
        self.h.seal_package("IN2", "SEAL-I2", operator="c")

    def test_ship_happy_path_freezes_manifest_and_transfers_custody(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        result = self.h.ship(
            ShipmentRequest.coerce(self.ship_payload("WB-1", ["OUT1", "IN2"], accepts))
        )
        self.assertEqual(result["status"], "in_transit")
        self.assertEqual(result["barcodes"], ["BC1", "BC2", "BC3", "BC4"])
        self.assertEqual(result["package_node_count"], 3)
        self.assertEqual(result["seal_count"], 3)
        for bc in ("BC1", "BC2", "BC3", "BC4"):
            status = self.h.volume_status(bc)
            self.assertEqual(status["custodian"], "CAR")
            self.assertEqual(status["open_waybill_id"], "WB-1")
        for pid in ("OUT1", "IN1", "IN2"):
            self.assertEqual(self.h.get_package(pid)["custodian"], "CAR")
        view = self.h.waybill_view("WB-1")
        self.assertEqual(view["status"], "in_transit")
        self.assertEqual(view["outstanding_barcodes"], ["BC1", "BC2", "BC3", "BC4"])
        self.assertEqual(view["delivered_barcodes"], [])
        by_barcode = {row["barcode"]: row for row in view["manifest"]}
        self.assertEqual(by_barcode["BC1"]["acceptance_id"], self.acc_r1)
        self.assertEqual(by_barcode["BC1"]["repair_id"], "R-ONE")
        seal_nos = {s["seal_no"] for s in view["seals"]}
        self.assertEqual(seal_nos, {"SEAL-O1", "SEAL-I1", "SEAL-I2"})
        # The operation ledger is queryable.
        op = self.h.get_operation("WB-1")
        self.assertEqual(op["kind"], "shipment")
        self.assertTrue(op["fingerprint"])

    def test_same_operation_same_content_replays_original_result(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        req = ShipmentRequest.coerce(self.ship_payload("WB-1", ["OUT1", "IN2"], accepts))
        first = self.h.ship(req)
        # State has moved to CAR; replay must still return the original result.
        again = self.h.ship(req)
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["shipped_at"], first["shipped_at"])
        self.assertEqual(again["barcodes"], first["barcodes"])

    def test_same_operation_changed_content_rejected(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        self.h.ship(ShipmentRequest.coerce(self.ship_payload("WB-1", ["OUT1", "IN2"], accepts)))
        changed = ShipmentRequest.coerce(
            self.ship_payload("WB-1", ["OUT1", "IN2"], accepts, operator="different-clerk")
        )
        with self.assertRaises(HandoverConflictError):
            self.h.ship(changed)

    def test_unknown_acceptance_rejects_whole_shipment_atomically(self) -> None:
        self._pack_standard()
        accepts = {bc: "ACC-DOES-NOT-EXIST" for bc in ("BC1", "BC2", "BC3", "BC4")}
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(ShipmentRequest.coerce(self.ship_payload("WB-BAD", ["OUT1", "IN2"], accepts)))
        codes = reason_codes(ctx.exception)
        self.assertIn("unknown_acceptance", codes)
        # Nothing was committed.
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_waybill("WB-BAD")
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_operation("WB-BAD")
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "STUDIO")
        self.assertEqual(self.h.get_package("OUT1")["custodian"], "STUDIO")

    def test_acceptance_must_belong_to_the_volume_repair(self) -> None:
        acc_r2 = release_acceptance(self.station, "R-TWO", "QC-R2")
        self.book("BC9", repair="R-ONE")
        self.h.create_package("IN9", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN9", "BC9", custodian="STUDIO")
        self.h.seal_package("IN9", "SEAL-9", operator="c")
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(
                ShipmentRequest.coerce(
                    self.ship_payload("WB-MISMATCH", ["IN9"], {"BC9": acc_r2})
                )
            )
        self.assertIn("acceptance_repair_mismatch", reason_codes(ctx.exception))

    def test_suspended_volume_blocks_shipment_then_resume_allows_it(self) -> None:
        self._pack_standard()
        self.h.suspend_volume("BC2", actor="STUDIO", reason="装箱后发现受潮")
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(ShipmentRequest.coerce(self.ship_payload("WB-SUSP", ["OUT1", "IN2"], accepts)))
        self.assertIn("volume_suspended", reason_codes(ctx.exception))
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_waybill("WB-SUSP")
        # Resume by the same custodian and ship.
        self.h.resume_volume("BC2", actor="STUDIO")
        result = self.h.ship(
            ShipmentRequest.coerce(self.ship_payload("WB-OK", ["OUT1", "IN2"], accepts))
        )
        self.assertEqual(result["waybill_id"], "WB-OK")

    def test_sender_must_hold_every_volume(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(
                ShipmentRequest.coerce(
                    self.ship_payload("WB-WRONG-SENDER", ["OUT1", "IN2"], accepts,
                                       sender="SOME-OTHER-STUDIO")
                )
            )
        self.assertIn("not_held_by_sender", reason_codes(ctx.exception))

    def test_requested_packages_must_be_independent(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        # IN1 is contained in OUT1.
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(
                ShipmentRequest.coerce(self.ship_payload("WB-OVERLAP", ["OUT1", "IN1"], accepts))
            )
        self.assertIn("packages_overlap", reason_codes(ctx.exception))

    def test_unsealed_package_cannot_ship(self) -> None:
        self.book("BC10")
        self.h.create_package("IN10", "inner", custodian="STUDIO")
        self.h.add_volume_to_package("IN10", "BC10", custodian="STUDIO")
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(
                ShipmentRequest.coerce(
                    self.ship_payload("WB-UNSEALED", ["IN10"], {"BC10": self.acc_r1})
                )
            )
        self.assertIn("package_not_sealed", reason_codes(ctx.exception))

    def test_volume_cannot_be_on_two_open_shipments(self) -> None:
        self._pack_standard()
        accepts = {bc: self.acc_r1 for bc in ("BC1", "BC2", "BC3", "BC4")}
        self.h.ship(ShipmentRequest.coerce(self.ship_payload("WB-1", ["OUT1", "IN2"], accepts)))
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(ShipmentRequest.coerce(self.ship_payload("WB-2", ["OUT1", "IN2"], accepts)))
        codes = reason_codes(ctx.exception)
        self.assertTrue(
            {"already_on_open_shipment", "not_held_by_sender", "custody_mismatch"} & set(codes),
            codes,
        )
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_waybill("WB-2")

    def test_acceptance_mapping_must_match_shipped_scope(self) -> None:
        self._pack_standard()
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.ship(
                ShipmentRequest.coerce(
                    self.ship_payload("WB-MISSING", ["OUT1", "IN2"],
                                       {"BC1": self.acc_r1, "BC2": self.acc_r1,
                                        "BC-EXTRA": self.acc_r1})
                )
            )
        codes = reason_codes(ctx.exception)
        self.assertIn("missing_acceptance", codes)  # BC3, BC4
        self.assertIn("extra_acceptance", codes)   # BC-EXTRA


class SuspensionTests(HandoverTestCase):
    def test_only_current_custodian_toggles_suspension(self) -> None:
        self.book("BC1")
        with self.assertRaises(HandoverStateError):
            self.h.suspend_volume("BC1", actor="CAR", reason="x")
        out = self.h.suspend_volume("BC1", actor="STUDIO", reason="受潮")
        self.assertTrue(out["changed"])
        self.assertTrue(self.h.volume_status("BC1")["suspended"])
        # Re-suspending is a no-op change.
        again = self.h.suspend_volume("BC1", actor="STUDIO", reason="再登记")
        self.assertFalse(again["changed"])
        self.h.resume_volume("BC1", actor="STUDIO")
        self.assertFalse(self.h.volume_status("BC1")["suspended"])

    def test_carrier_suspends_in_transit_and_library_receives_suspended_volume(self) -> None:
        self.build_receipt_fixture()
        # BC6 is the loose volume in OUT-2.
        self.h.suspend_volume("BC6", actor="CAR", reason="运输途中发现受潮迹象")
        status = self.h.volume_status("BC6")
        self.assertEqual(status["custodian"], "CAR")
        self.assertTrue(status["suspended"])
        # Whole OUT-2 receipt (its seal is intact) includes the suspended book.
        result = self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-O2"}])
            )
        )
        self.assertIn("BC6", result["received_barcodes"])
        status = self.h.volume_status("BC6")
        self.assertEqual(status["custodian"], "LIB")
        self.assertEqual(status["custodian_role"], "library")
        self.assertTrue(status["suspended"], "suspension must follow the volume through receipt")
        self.assertEqual(status["suspension_reason"], "运输途中发现受潮迹象")
        # The library, now custodian, clears the hold before re-shipping.
        self.h.resume_volume("BC6", actor="LIB", reason="馆内复查干燥合格")
        self.assertFalse(self.h.volume_status("BC6")["suspended"])


class ReceiptTests(HandoverTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.build_receipt_fixture()

    def test_wrong_waybill_rejected(self) -> None:
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-BAD-WB", "WB-NOPE",
                                         [{"type": "package", "seal_no": "SEAL-O1"}])
                )
            )
        self.assertIn("wrong_waybill", reason_codes(ctx.exception))
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_operation("RC-BAD-WB")

    def test_wrong_seal_rejected(self) -> None:
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-BAD-SEAL", "WB-1",
                                         [{"type": "package", "seal_no": "SEAL-FAKE"}])
                )
            )
        self.assertIn("wrong_seal", reason_codes(ctx.exception))
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "CAR")

    def test_single_volume_inside_sealed_package_rejected(self) -> None:
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-SINGLE", "WB-1",
                                         [{"type": "volume", "barcode": "BC1"}])
                )
            )
        codes = reason_codes(ctx.exception)
        self.assertIn("not_exposed", codes)
        reason = ctx.exception.reasons[0]
        self.assertEqual(reason["blocked_by_seal"], "SEAL-I1")

    def test_inner_box_inside_sealed_outer_rejected_whole_scan(self) -> None:
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-INNER-TOO-EARLY", "WB-1",
                                         [{"type": "package", "seal_no": "SEAL-I1"}])
                )
            )
        self.assertIn("not_exposed", reason_codes(ctx.exception))
        self.assertEqual(ctx.exception.reasons[0]["blocked_by_seal"], "SEAL-O1")

    def test_break_registration_does_not_move_custody(self) -> None:
        out = self.h.report_seal_broken(
            waybill_id="WB-1", seal_no="SEAL-O1", operator="lib-clerk", reason="到馆拆封"
        )
        self.assertFalse(out["custody_changed"])
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "CAR")
        self.assertEqual(self.h.volume_status("BC3")["custodian"], "CAR")
        view = self.h.waybill_view("WB-1")
        self.assertEqual(len(view["seal_events"]), 1)
        self.assertEqual(view["seal_events"][0]["seal_no"], "SEAL-O1")
        self.assertEqual(self.h.get_package("OUT-1")["seal_status"], "broken")

    def test_whole_outer_receipt_duplicate_and_replay(self) -> None:
        req = ReceiptRequest.coerce(
            self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-O1"}])
        )
        result = self.h.receive(req)
        self.assertEqual(result["received_barcodes"], ["BC1", "BC2", "BC3"])
        self.assertEqual(result["waybill_status"], "partially_received")
        self.assertEqual(result["outstanding_barcodes"], ["BC4", "BC5", "BC6", "BC7"])
        for bc in ("BC1", "BC2", "BC3"):
            self.assertEqual(self.h.volume_status(bc)["custodian"], "LIB")
        # Whole-package receipt transfers the box nodes too.
        self.assertEqual(self.h.get_package("OUT-1")["custodian"], "LIB")
        self.assertEqual(self.h.get_package("IN-1")["custodian"], "LIB")
        self.assertEqual(self.h.get_package("OUT-2")["custodian"], "CAR")

        # Duplicate scan with a new operation is rejected.
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-01-DUP", "WB-1",
                                          [{"type": "package", "seal_no": "SEAL-O1"}])
                )
            )
        self.assertIn("duplicate_receipt", reason_codes(ctx.exception))

        # Same op + same content replays the stored result.
        replay = self.h.receive(req)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["received_barcodes"], ["BC1", "BC2", "BC3"])

        # Same op + changed content conflicts.
        changed = ReceiptRequest.coerce(
            self.receipt_payload("RC-01", "WB-1",
                                 [{"type": "package", "seal_no": "SEAL-O2"}])
        )
        with self.assertRaises(HandoverConflictError):
            self.h.receive(changed)

    def test_break_outer_receive_inner_then_single_then_rest(self) -> None:
        # Break OUT-2.
        self.h.report_seal_broken(waybill_id="WB-1", seal_no="SEAL-O2", operator="lib")
        # BC4 is still inside sealed IN-2 -> blocked.
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-BLOCK", "WB-1", [{"type": "volume", "barcode": "BC4"}])
                )
            )
            self.assertIn("not_exposed", reason_codes(ctx.exception))
        # Whole-receive the exposed sealed inner IN-2.
        r2 = self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-02", "WB-1", [{"type": "package", "seal_no": "SEAL-I2"}])
            )
        )
        self.assertEqual(r2["received_barcodes"], ["BC4", "BC5"])
        self.assertEqual(self.h.volume_status("BC4")["custodian"], "LIB")
        self.assertEqual(self.h.get_package("IN-2")["custodian"], "LIB")
        # Loose BC6 in the broken OUT-2 can be scanned individually.
        r3 = self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-03", "WB-1", [{"type": "volume", "barcode": "BC6"}])
            )
        )
        self.assertEqual(r3["received_barcodes"], ["BC6"])
        status6 = self.h.volume_status("BC6")
        self.assertEqual(status6["custodian"], "LIB")
        self.assertIsNone(status6["package_id"], "individually scanned volume leaves the container")
        # The live container no longer lists BC6, but the frozen manifest does.
        self.assertNotIn("BC6", self.h.get_package("OUT-2")["children"]["volumes"])
        view = self.h.waybill_view("WB-1")
        self.assertIn("BC6", view["barcodes"])
        self.assertEqual(view["outstanding_barcodes"], ["BC1", "BC2", "BC3", "BC7"])
        # Finish the rest later (续收): whole OUT-1 and standalone IN-3.
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-04", "WB-1", [{"type": "package", "seal_no": "SEAL-O1"}])
            )
        )
        r5 = self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-05", "WB-1", [{"type": "package", "seal_no": "SEAL-I3"}])
            )
        )
        self.assertEqual(r5["waybill_status"], "completed")
        view = self.h.waybill_view("WB-1")
        self.assertEqual(view["outstanding_barcodes"], [])
        self.assertEqual(len(view["delivered_barcodes"]), 7)
        # RC-02 (IN-2), RC-03 (BC6), RC-04 (OUT-1), RC-05 (IN-3); RC-BLOCK rejected.
        self.assertEqual(len(view["receipts"]), 4)

    def test_receipt_batch_is_atomic(self) -> None:
        # One valid whole-outer scan plus one impossible single scan in one batch.
        payload = self.receipt_payload("RC-ATOMIC", "WB-1", [
            {"type": "package", "seal_no": "SEAL-O1"},
            {"type": "volume", "barcode": "BC7"},  # inside sealed IN-3
        ])
        with self.assertRaises(HandoverRejectionError):
            self.h.receive(ReceiptRequest.coerce(payload))
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_operation("RC-ATOMIC")
        view = self.h.waybill_view("WB-1")
        self.assertEqual(view["delivered_barcodes"], [])
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "CAR")
        self.assertEqual(self.h.volume_status("BC7")["custodian"], "CAR")

    def test_duplicate_volume_scan_rejected(self) -> None:
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-I3"}])
            )
        )
        # IN-3 whole receipt delivered BC7; a fresh single scan duplicates.
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-DUP-V", "WB-1", [{"type": "volume", "barcode": "BC7"}])
                )
            )
        self.assertIn("duplicate_receipt", reason_codes(ctx.exception))

    def test_child_box_scan_after_parent_whole_receipt_is_duplicate(self) -> None:
        # Whole OUT-1 delivers IN-1's books too; scanning IN-1's seal later is
        # a duplicate of transferred scope, not an exposure error.
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-O1"}])
            )
        )
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.h.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-DUP-CHILD", "WB-1",
                                         [{"type": "package", "seal_no": "SEAL-I1"}])
                )
            )
        self.assertEqual(reason_codes(ctx.exception), ["duplicate_receipt"])
        # Custody was not rewritten by the rejected repeat.
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "LIB")


class RepackAndHistoryTests(HandoverTestCase):
    def test_repack_received_book_and_reship_while_old_waybill_outstanding(self) -> None:
        self.build_receipt_fixture("WB-1")
        # Receive OUT-1 whole: BC1, BC2 (in IN-1) and BC3 (loose) reach LIB.
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-O1"}])
            )
        )
        view1 = self.h.waybill_view("WB-1")
        self.assertEqual(set(view1["delivered_barcodes"]), {"BC1", "BC2", "BC3"})
        self.assertEqual(set(view1["outstanding_barcodes"]), {"BC4", "BC5", "BC6", "BC7"})

        # Library opens the received outer and inner, takes BC1 out and repacks
        # it into a brand-new inner box for the next leg.
        self.h.report_seal_broken(waybill_id="WB-1", seal_no="SEAL-O1", operator="LIB")
        self.h.report_seal_broken(waybill_id="WB-1", seal_no="SEAL-I1", operator="LIB")
        self.h.remove_volume_from_package("IN-1", "BC1", custodian="LIB")
        self.h.create_package("IN-NEW", "inner", custodian="LIB")
        self.h.add_volume_to_package("IN-NEW", "BC1", custodian="LIB")
        self.h.seal_package("IN-NEW", "SEAL-NEW-1", operator="LIB-clerk")
        self.h.register_party("CAR2", "carrier", "承运人乙")
        self.h.register_party("LIB2", "library", "市馆接收")
        wb2 = self.h.ship(
            ShipmentRequest.coerce(
                self.ship_payload(
                    "WB-2", ["IN-NEW"], {"BC1": self.acc_r1},
                    sender="LIB", carrier="CAR2", receiver="LIB2", operator="LIB-resend",
                )
            )
        )
        self.assertEqual(wb2["barcodes"], ["BC1"])
        self.assertEqual(self.h.volume_status("BC1")["custodian"], "CAR2")
        self.assertEqual(self.h.volume_status("BC1")["open_waybill_id"], "WB-2")

        # The old waybill's facts are untouched: original manifest/seals and the
        # RC-01 delivery record remain exactly as they were.
        old = self.h.waybill_view("WB-1")
        self.assertEqual(old["status"], "partially_received")
        self.assertEqual(set(old["delivered_barcodes"]), {"BC1", "BC2", "BC3"})
        self.assertEqual(set(old["outstanding_barcodes"]), {"BC4", "BC5", "BC6", "BC7"})
        old_seals = {s["seal_no"]: s["package_id"] for s in old["seals"]}
        self.assertEqual(old_seals["SEAL-O1"], "OUT-1")
        self.assertEqual(old_seals["SEAL-I1"], "IN-1")
        self.assertEqual(old["receipts"][0]["receipt_op_id"], "RC-01")
        self.assertEqual(old["receipts"][0]["received_barcodes"], ["BC1", "BC2", "BC3"])
        # The new waybill carries its own new packaging/seal/acceptance.
        new = self.h.waybill_view("WB-2")
        self.assertEqual([s["seal_no"] for s in new["seals"]], ["SEAL-NEW-1"])
        self.assertEqual(new["manifest"][0]["acceptance_id"], self.acc_r1)

        # Restart with a fresh station: both waybills and custody survive.
        restarted = self.restart_station().handover
        self.assertEqual(restarted.volume_status("BC1")["custodian"], "CAR2")
        self.assertEqual(restarted.waybill_view("WB-1")["outstanding_barcodes"],
                         ["BC4", "BC5", "BC6", "BC7"])
        # Stable op retry after restart still returns the stored result.
        replay = restarted.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-O1"}])
            )
        )
        self.assertTrue(replay["idempotent_replay"])

        # A fresh late receipt for an already-delivered book on the old waybill
        # is a duplicate rejection and must not rewrite its later WB-2 custody.
        with self.assertRaises(HandoverRejectionError) as ctx:
            restarted.receive(
                ReceiptRequest.coerce(
                    self.receipt_payload("RC-LATE-DUP", "WB-1",
                                         [{"type": "volume", "barcode": "BC1"}])
                )
            )
        self.assertIn("duplicate_receipt", reason_codes(ctx.exception))
        self.assertEqual(restarted.volume_status("BC1")["custodian"], "CAR2")
        self.assertEqual(restarted.volume_status("BC1")["open_waybill_id"], "WB-2")

    def test_previous_waybill_history_not_rewritten_by_later_handover(self) -> None:
        self.build_receipt_fixture("WB-1")
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-I3"}])
            )
        )
        # BC7 is delivered to LIB and re-shipped on WB-2 as a single new package.
        self.h.create_package("IN-7", "inner", custodian="LIB")
        # BC7 was whole-received inside IN-3; break IN-3 then remove.
        self.h.report_seal_broken(waybill_id="WB-1", seal_no="SEAL-I3", operator="LIB")
        self.h.remove_volume_from_package("IN-3", "BC7", custodian="LIB")
        self.h.add_volume_to_package("IN-7", "BC7", custodian="LIB")
        self.h.seal_package("IN-7", "SEAL-7-NEW", operator="LIB")
        self.h.ship(
            ShipmentRequest.coerce(
                self.ship_payload("WB-2", ["IN-7"], {"BC7": self.acc_r1},
                                  sender="LIB", carrier="CAR", receiver="LIB")
            )
        )
        old = self.h.get_waybill("WB-1")
        # Frozen shipment-time packaging still names IN-3 / SEAL-I3.
        node = next(n for n in old["packages"] if n["package_id"] == "IN-3")
        self.assertEqual(node["seal_no"], "SEAL-I3")
        self.assertEqual(node["direct_volume_barcodes"], ["BC7"])
        self.assertEqual(old["accepted_barcodes"], ["BC7"])
        self.assertIn("RC-01", [r["receipt_op_id"] for r in old["receipts"]])
        # Current live package of the re-shipment is the new one.
        self.assertEqual(self.h.volume_status("BC7")["package_id"], "IN-7")
        self.assertEqual(self.h.volume_status("BC7")["open_waybill_id"], "WB-2")


class RestartRecoveryTests(HandoverTestCase):
    def test_confirmed_results_survive_restart_and_recover_repairs_ledgers(self) -> None:
        self.build_receipt_fixture("WB-1")
        self.h.report_seal_broken(waybill_id="WB-1", seal_no="SEAL-O1", operator="lib")
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-I1"}])
            )
        )
        self.h.suspend_volume("BC4", actor="CAR", reason="in transit hold")
        report = self.h.recover()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["operations_repaired"], [])

        fresh = self.restart_station()
        h2 = fresh.handover
        self.assertEqual(h2.volume_status("BC1")["custodian"], "LIB")
        self.assertEqual(h2.volume_status("BC4")["custodian"], "CAR")
        self.assertTrue(h2.volume_status("BC4")["suspended"])
        view = h2.waybill_view("WB-1")
        self.assertEqual(view["status"], "partially_received")
        self.assertIn("RC-01", [r["receipt_op_id"] for r in view["receipts"]])
        # Recovery is idempotent.
        self.assertEqual(h2.recover()["operations_repaired"], [])

    def test_recover_rebuilds_missing_operation_ledger(self) -> None:
        self.build_receipt_fixture("WB-1")
        # Delete the receipt ledger ticket to simulate a lost ledger record.
        op_path = self.tickets / "handover" / "operations" / "RC-01.json"
        self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-I3"}])
            )
        )
        op_path.unlink()
        report = self.h.recover()
        self.assertIn("receipt:RC-01", report["operations_repaired"])
        rebuilt = self.h.get_operation("RC-01")
        self.assertEqual(rebuilt["kind"], "receipt")
        self.assertEqual(rebuilt["result"]["received_barcodes"], ["BC7"])
        # The rebuilt ledger supports replay.
        replay = self.h.receive(
            ReceiptRequest.coerce(
                self.receipt_payload("RC-01", "WB-1", [{"type": "package", "seal_no": "SEAL-I3"}])
            )
        )
        self.assertTrue(replay["idempotent_replay"])


class ConcurrencyTests(HandoverTestCase):
    def test_concurrent_disjoint_shipments_all_commit(self) -> None:
        # Shared released acceptance for the common repair.
        barrier = threading.Barrier(8)

        def run(i: int) -> dict:
            station = CaptureStation(self.archive, self.tickets)
            h = station.handover
            bc = f"CC{i:02d}"
            pid = f"CP{i:02d}"
            seal = f"CS{i:02d}"
            op = f"CW{i:02d}"
            h.register_volume(bc, "R-ONE", "STUDIO")
            h.create_package(pid, "inner", custodian="STUDIO")
            h.add_volume_to_package(pid, bc, custodian="STUDIO")
            h.seal_package(pid, seal, operator=f"thread-{i}")
            barrier.wait()
            result = h.ship(
                ShipmentRequest.coerce(
                    self.ship_payload(op, [pid], {bc: self.acc_r1}, operator=f"thread-{i}")
                )
            )
            return {"op": op, "barcode": bc, "waybill": result["waybill_id"]}

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(run, range(8)))
        self.assertEqual(len(outcomes), 8)
        waybills = self.h.list_waybills()
        ids = {w["waybill_id"] for w in waybills}
        for i in range(8):
            self.assertIn(f"CW{i:02d}", ids)
            status = self.h.volume_status(f"CC{i:02d}")
            self.assertEqual(status["custodian"], "CAR")
            self.assertEqual(status["open_waybill_id"], f"CW{i:02d}")

    def test_concurrent_same_volume_shipment_exactly_one_wins(self) -> None:
        self.book("RACE1")
        self.book("RACE2")
        self.h.create_package("RACE-OUT", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("RACE-OUT", "RACE1", custodian="STUDIO")
        self.h.add_volume_to_package("RACE-OUT", "RACE2", custodian="STUDIO")
        self.h.seal_package("RACE-OUT", "SEAL-RACE", operator="setup")
        payload = self.ship_payload(
            "WB-RACE", ["RACE-OUT"], {"RACE1": self.acc_r1, "RACE2": self.acc_r1}
        )

        def run(op: str) -> tuple[str, str]:
            station = CaptureStation(self.archive, self.tickets)
            try:
                result = station.handover.ship(
                    ShipmentRequest.coerce({**payload, "operation_id": op})
                )
                return op, f"ok:{result['waybill_id']}"
            except HandoverRejectionError as exc:
                return op, f"reject:{','.join(reason_codes(exc))}"
            except HandoverConflictError as exc:
                return op, f"conflict:{exc}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, ["WB-RACE-A", "WB-RACE-B"]))
        statuses = [detail for _, detail in outcomes]
        winners = [op for op, detail in outcomes if detail.startswith("ok:")]
        self.assertEqual(len(winners), 1, outcomes)
        winner = winners[0]
        loser = "WB-RACE-B" if winner == "WB-RACE-A" else "WB-RACE-A"
        self.assertTrue(any(detail.startswith("reject:") for _, detail in outcomes), outcomes)
        self.assertEqual(self.h.volume_status("RACE1")["open_waybill_id"], winner)
        self.assertEqual(self.h.volume_status("RACE2")["open_waybill_id"], winner)
        self.h.get_waybill(winner)
        with self.assertRaises(HandoverNotFoundError):
            self.h.get_waybill(loser)


class CliInProcessTests(HandoverTestCase):
    def test_cli_handover_smoke(self) -> None:
        argv = [
            "handover", "party-register",
            "--archive-dir", str(self.archive), "--ticket-dir", str(self.tickets),
            "--party", "CLI-STUDIO", "--role", "studio", "--name", "CLI工作室",
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(argv)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["party"]["party_id"], "CLI-STUDIO")

        argv = [
            "handover", "volume-register",
            "--archive-dir", str(self.archive), "--ticket-dir", str(self.tickets),
            "--barcode", "CLI-BC1", "--repair", "R-ONE", "--custodian", "CLI-STUDIO",
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(argv)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["volume"]["barcode"], "CLI-BC1")

        argv = [
            "handover", "volume-show",
            "--archive-dir", str(self.archive), "--ticket-dir", str(self.tickets),
            "--barcode", "CLI-BC1",
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(argv)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["volume"]["custodian"], "CLI-STUDIO")

        # Package lifecycle + sealed/unsealed filters through the CLI.
        storage = ["--archive-dir", str(self.archive), "--ticket-dir", str(self.tickets)]
        for argv in (
            ["handover", "package-create", *storage, "--package", "CLI-IN",
             "--kind", "inner", "--custodian", "CLI-STUDIO"],
            ["handover", "package-add-volume", *storage, "--package", "CLI-IN",
             "--barcode", "CLI-BC1", "--custodian", "CLI-STUDIO"],
            ["handover", "seal", *storage, "--package", "CLI-IN", "--seal", "CLI-SEAL-1"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(argv), 0, buf.getvalue())

        for flag, expected in (("--sealed", 1), ("--unsealed", 0)):
            argv = ["handover", "packages", *storage, flag]
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(argv), 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["count"], expected, (flag, payload["packages"]))

        # A business rejection exits 2 and emits structured error JSON on stderr.
        argv = [
            "handover", "volume-show",
            "--archive-dir", str(self.archive), "--ticket-dir", str(self.tickets),
            "--barcode", "MISSING",
        ]
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = cli_main(argv)
        self.assertEqual(rc, 2)
        error_payload = json.loads(err.getvalue())
        self.assertIn("error", error_payload)


class HandoverScriptIntegrationTests(unittest.TestCase):
    """The reproducible real-process workflow script must pass end to end."""

    def test_handover_workflow_script_real_processes(self) -> None:
        script = ROOT / "scripts" / "handover_workflow_check.py"
        with tempfile.TemporaryDirectory(prefix="handover-script-") as tmp:
            root = Path(tmp) / "wf"
            proc = subprocess.run(
                [sys.executable, str(script), "--root", str(root)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
                timeout=300,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"], report)
            required = [
                "shipment_snapshot_recorded",
                "wrong_waybill_rejected",
                "wrong_seal_rejected",
                "inside_sealed_volume_rejected",
                "outer_break_custody_unchanged",
                "whole_inner_received",
                "suspended_volume_received_preserved",
                "repack_reship_while_outstanding",
                "old_waybill_history_unchanged",
                "restart_view_ok",
                "later_receipt_completes_waybill",
                "concurrent_race_one_winner",
                "idempotent_replay_and_conflict",
            ]
            for key in required:
                self.assertTrue(report["assertions"].get(key) is True, (key, report["assertions"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
