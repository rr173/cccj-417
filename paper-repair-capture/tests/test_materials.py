"""Tests for material batch accounting, treatment usage and recall quarantine.

The tests exercise the durable API directly on real local disks: exact
integer accounting across mixes, partial draws and corrections, transitive
contact closure, live recall impact with paths, all-or-nothing rejections,
per-recall disposition confirmation, reopening on new hits, the shipment
gate on the original handover entry point, restart durability and operation
id replay/conflict.  The multi-process CLI workflow is covered by
``scripts/materials_recall_check.py``.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import (  # noqa: E402
    CaptureStation,
    HandoverRejectionError,
    MaterialsConflictError,
    MaterialsRejectionError,
    MaterialsStateError,
    PhotoInput,
    RecallDispositionConfirmation,
    SubmitRequest,
    test_bytes,
)

COORDS = (("front", 1), ("front", 2), ("back", 1), ("back", 2))
SLOTS = [
    {"slot_no": i, "page": page, "sequence": seq}
    for i, (page, seq) in enumerate(COORDS, start=1)
]


def release_acceptance(station: CaptureStation, repair: str, order_id: str) -> str:
    """Drive the existing QC flow to one formally released acceptance sheet."""
    photos = [
        PhotoInput(
            page=page,
            sequence=seq,
            data=test_bytes(f"materials-test:{repair}:{page}:{seq}", 32),
        )
        for page, seq in COORDS
    ]
    station.submit_repair(
        SubmitRequest(
            operation_id=f"op-sub-{order_id}", repair_id=repair, photos=tuple(photos)
        )
    )
    station.create_qc_order(
        repair, 1, ["qc-alice", "qc-bob"], SLOTS, order_id=order_id, created_by="admin"
    )
    passes = [{"slot_no": i, "verdict": "pass"} for i in range(1, 5)]
    station.submit_qc_batch(order_id, "qc-alice", 1, passes, batch_id=f"B-{order_id}-A")
    station.submit_qc_batch(order_id, "qc-bob", 1, passes, batch_id=f"B-{order_id}-B")
    return str(station.release_qc_order(order_id)["acceptance_id"])


class MaterialsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="materials-test-")
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "photo-archive"
        self.tickets = self.tmp / "ticket-files"
        self.station = CaptureStation(self.archive, self.tickets)
        self.m = self.station.materials
        self.h = self.station.handover
        self.h.register_party("STUDIO", "studio", "纸本修复工作室")
        self.h.register_party("CAR", "carrier", "承运人甲")
        self.h.register_party("LIB", "library", "省图书馆接收馆")
        self.acc = release_acceptance(self.station, "R-ONE", "QC-R1")
        for barcode in ("BC1", "BC2", "BC3"):
            self.h.register_volume(barcode, "R-ONE", "STUDIO")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def restart(self) -> CaptureStation:
        return CaptureStation(self.archive, self.tickets)

    def ship(self, op: str, barcodes: list[str], packages: list[str]) -> dict:
        return self.h.ship(
            {
                "operation_id": op,
                "sender": "STUDIO",
                "carrier": "CAR",
                "receiver": "LIB",
                "packages": packages,
                "volume_acceptances": {bc: self.acc for bc in barcodes},
                "operator": "clerk",
            }
        )

    def code_of(self, exc: Exception) -> list[str]:
        return [str(r.get("code")) for r in getattr(exc, "reasons", [])]

    # -- registration / mix accounting ---------------------------------

    def test_register_and_partial_mix_conserve_weight(self) -> None:
        self.m.register_batch("RAW-A", 1000)
        self.m.register_batch("RAW-B", 500)
        mixed = self.m.mix_batches({"RAW-A": 600, "RAW-B": 200}, output_batch_id="MIX-1")
        self.assertEqual(mixed["total_mg"], 800)
        self.assertEqual(self.m.batch_balance("MIX-1")["balance_mg"], 800)
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 400)
        self.assertEqual(self.m.batch_balance("RAW-B")["balance_mg"], 300)
        # sources are transitive and include the output itself
        self.assertEqual(
            self.m.batch_balance("MIX-1")["sources"], ["MIX-1", "RAW-A", "RAW-B"]
        )

    def test_insufficient_or_unknown_mix_rejects_whole(self) -> None:
        self.m.register_batch("RAW-A", 100)
        before = self.m.batch_balance("RAW-A")["balance_mg"]
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.mix_batches({"RAW-A": 101, "NOPE": 5}, output_batch_id="MIX-X")
        codes = self.code_of(ctx.exception)
        self.assertIn("insufficient_balance", codes)
        self.assertIn("unknown_batch", codes)
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], before)
        with self.assertRaises(Exception):
            self.m.batch_balance("MIX-X")

    def test_weights_must_be_positive_integer_mg(self) -> None:
        with self.assertRaises(Exception):
            self.m.register_batch("BAD", 0)
        with self.assertRaises(Exception):
            self.m.register_batch("BAD2", -4)
        with self.assertRaises(Exception):
            self.m.register_batch("BAD3", 1.5)
        with self.assertRaises(Exception):
            self.m.register_batch("BAD4", True)

    # -- treatment usage and corrections ----------------------------------

    def test_record_and_correct_usage_versions(self) -> None:
        self.m.register_batch("RAW-A", 400)
        self.m.register_batch("RAW-B", 400)
        out = self.m.record_usage(
            "BC1",
            {"RAW-A": 100, "RAW-B": 50},
            treatment_id="TRT-1",
            repair_id="R-ONE",
        )
        self.assertEqual(out["treatment"]["current_version"], 1)
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 300)

        with self.assertRaises(MaterialsConflictError):
            self.m.correct_usage("TRT-1", 9, {"RAW-B": 500}, operation_id="corr-bad")
        # replacing the whole detail may credit v1 back, but 500mg still
        # exceeds what RAW-B can supply once the 50mg is restored.
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.correct_usage("TRT-1", 1, {"RAW-B": 500}, operation_id="corr-bad-2")
        self.assertIn("insufficient_balance", self.code_of(ctx.exception))

        corrected = self.m.correct_usage(
            "TRT-1", 1, {"RAW-B": 200}, operation_id="corr-1"
        )
        self.assertEqual(corrected["treatment"]["current_version"], 2)
        # v1 debits reversed, v2 debits applied; RAW-A fully restored.
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 400)
        self.assertEqual(self.m.batch_balance("RAW-B")["balance_mg"], 200)
        view = self.m.get_treatment("TRT-1")
        self.assertEqual(len(view["versions"]), 2)
        self.assertEqual(view["versions"][0]["usage"], [
            {"batch_id": "RAW-A", "amount_mg": 100},
            {"batch_id": "RAW-B", "amount_mg": 50},
        ])
        # only the current version is the actual usage fact
        self.assertEqual(corrected["usage"], [{"batch_id": "RAW-B", "amount_mg": 200}])

    def test_stale_or_negative_correction_rejected_whole(self) -> None:
        self.m.register_batch("RAW-A", 100)
        self.m.record_usage("BC1", {"RAW-A": 40}, treatment_id="TRT-1")
        self.m.correct_usage("TRT-1", 1, {"RAW-A": 70})
        with self.assertRaises(MaterialsConflictError):
            self.m.correct_usage("TRT-1", 1, {"RAW-A": 10})
        # Reversal of the current 70mg brings RAW-A back to 100mg available,
        # so replacing with 101mg must still be refused as a whole; the
        # treatment and its balance stay untouched.
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.correct_usage("TRT-1", 2, {"RAW-A": 101})
        self.assertIn("insufficient_balance", self.code_of(ctx.exception))
        self.assertEqual(self.m.get_treatment("TRT-1")["current_version"], 2)
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 30)
        # Replacing with exactly the available amount is allowed.
        self.m.correct_usage("TRT-1", 2, {"RAW-A": 100})
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 0)

    def test_partial_draw_then_exhaustion_keeps_traceability(self) -> None:
        self.m.register_batch("RAW-A", 300)
        self.m.mix_batches({"RAW-A": 120}, output_batch_id="MIX-1")
        self.m.mix_batches({"MIX-1": 60}, output_batch_id="MIX-2")
        self.m.record_usage("BC1", {"MIX-2": 60}, treatment_id="TRT-1")
        self.assertEqual(self.m.batch_balance("MIX-2")["balance_mg"], 0)
        # even exhausted, the source closure of MIX-2 still names RAW-A.
        self.assertIn("RAW-A", self.m.batch_balance("MIX-2")["sources"])
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 180)

    # -- recall impact ---------------------------------------------------

    def test_recall_impact_paths_and_dispositions(self) -> None:
        self.m.register_batch("RAW-A", 1000)
        self.m.register_batch("RAW-B", 500)
        self.m.mix_batches({"RAW-A": 200, "RAW-B": 100}, output_batch_id="MIX-1")
        self.m.mix_batches({"MIX-1": 150}, output_batch_id="MIX-2")
        self.m.record_usage("BC1", {"MIX-2": 30}, treatment_id="TRT-1")
        self.m.record_usage("BC3", {"RAW-B": 20}, treatment_id="TRT-3")
        recall = self.m.open_recall("RAW-A", recall_id="RCL-1", reason="批次受潮")
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["affected_count"], 1)
        self.assertEqual(impact["pending_barcodes"], ["BC1"])
        volume = impact["volumes"][0]
        self.assertEqual(volume["barcode"], "BC1")
        self.assertEqual(volume["custodian"], "STUDIO")
        treatment = volume["treatments"][0]
        self.assertEqual(treatment["treatment_id"], "TRT-1")
        self.assertEqual(treatment["version"], 1)
        self.assertEqual(treatment["status"], "pending")
        self.assertFalse(treatment["confirmed"])
        self.assertEqual(
            treatment["paths"], [["RAW-A", "MIX-1", "MIX-2"]]
        )
        # a recall on the mixed batch itself does not reach unrelated volumes
        recall2 = self.m.open_recall("MIX-2", recall_id="RCL-2")
        self.assertEqual(self.m.recall_impact("RCL-2")["pending_barcodes"], ["BC1"])
        self.assertEqual(self.m.recall_impact("RAW-B" if False else "RCL-2")["affected_count"], 1)

    def test_recall_follows_current_correction_facts(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.register_batch("RAW-B", 500)
        self.m.record_usage("BC1", {"RAW-A": 30}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        self.assertEqual(self.m.recall_impact("RCL-1")["pending_barcodes"], ["BC1"])
        # correction removes the recalled material entirely -> no hit
        self.m.correct_usage("TRT-1", 1, {"RAW-B": 40})
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["affected_count"], 0)
        # and re-adding it brings the volume back as a fresh unconfirmed hit
        self.m.correct_usage("TRT-1", 2, {"RAW-A": 10, "RAW-B": 5})
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["pending_barcodes"], ["BC1"])
        self.assertEqual(impact["volumes"][0]["hit_versions"], [3])

    # -- disposition confirmation ---------------------------------------

    def test_confirmation_completeness_and_reopening(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-1")
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-2")
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["pending_barcodes"], ["BC1"])

        # missing one current hit -> whole confirmation rejected, no record kept
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.confirm_disposition(
                {
                    "recall_id": "RCL-1",
                    "barcode": "BC1",
                    "hits": [{"treatment_id": "TRT-1", "version": 1}],
                }
            )
        self.assertIn("missing_hit", self.code_of(ctx.exception))

        # stale version -> rejected
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.confirm_disposition(
                {
                    "recall_id": "RCL-1",
                    "barcode": "BC1",
                    "hits": [
                        {"treatment_id": "TRT-1", "version": 1},
                        {"treatment_id": "TRT-2", "version": 1},
                        {"treatment_id": "TRT-2", "version": 0},
                    ],
                }
            )
        self.assertIn("stale_hit", self.code_of(ctx.exception))

        confirmed = self.m.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [
                    {"treatment_id": "TRT-1", "version": 1},
                    {"treatment_id": "TRT-2", "version": 1},
                ],
                "operator": "studio-clerk",
            }
        )
        self.assertEqual(confirmed["status"], "confirmed")
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["confirmed_barcodes"], ["BC1"])
        self.assertEqual(impact["pending_count"], 0)

        # correcting one treatment creates a new version -> that hit version is
        # unconfirmed again; the other confirmed hit stays valid.
        self.m.correct_usage("TRT-1", 1, {"RAW-A": 15})
        impact = self.m.recall_impact("RCL-1")
        volume = impact["volumes"][0]
        self.assertEqual(volume["status"], "pending")
        self.assertEqual(
            volume["confirmed_hits"], [{"treatment_id": "TRT-2", "version": 1}]
        )
        self.assertEqual(
            volume["unconfirmed_hits"], [{"treatment_id": "TRT-1", "version": 2}]
        )
        # confirming only the new hit is enough because the old one stays valid
        self.m.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [
                    {"treatment_id": "TRT-1", "version": 2},
                    {"treatment_id": "TRT-2", "version": 1},
                ],
            }
        )
        self.assertEqual(self.m.recall_impact("RCL-1")["pending_count"], 0)

    def test_confirmation_rejects_no_hit_and_open_waybill(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.confirm_disposition(
                {"recall_id": "RCL-1", "barcode": "BC2", "hits": []}
            )
        self.assertIn("no_current_hit", self.code_of(ctx.exception))

        # in-transit volume: the library custodian has a pending receipt
        self.h.create_package("OUT-1", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-1", "BC1", custodian="STUDIO")
        self.h.seal_package("OUT-1", "SEAL-1", operator="packer")
        with self.assertRaises(HandoverRejectionError) as ship_ctx:
            self.ship("WB-1", ["BC1"], ["OUT-1"])
        self.assertIn("recall_pending", self.code_of(ship_ctx.exception))

    def test_independent_recalls_and_shipment_gate(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.register_batch("RAW-B", 500)
        self.m.record_usage("BC1", {"RAW-A": 10, "RAW-B": 10}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-A")
        self.m.open_recall("RAW-B", recall_id="RCL-B")
        for recall in ("RCL-A", "RCL-B"):
            self.m.confirm_disposition(
                {
                    "recall_id": recall,
                    "barcode": "BC1",
                    "hits": [{"treatment_id": "TRT-1", "version": 1}],
                }
            )
        # both recalls confirmed -> the original ship entry accepts the volume
        self.h.create_package("OUT-1", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-1", "BC1", custodian="STUDIO")
        self.h.seal_package("OUT-1", "SEAL-1", operator="packer")
        ship = self.ship("WB-1", ["BC1"], ["OUT-1"])
        self.assertEqual(ship["status"], "in_transit")

        # a new correction hits BC2 in only one recall: a shipment containing
        # BC2 is rejected naming both the barcode and that recall id.
        self.m.record_usage("BC2", {"RAW-A": 5}, treatment_id="TRT-2")
        self.h.register_volume("BC4", "R-ONE", "STUDIO")
        self.h.create_package("OUT-2", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-2", "BC4", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-2", "BC2", custodian="STUDIO")
        self.h.seal_package("OUT-2", "SEAL-2", operator="packer")
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.ship("WB-2", ["BC2", "BC4"], ["OUT-2"])
        recall_ids = {
            r.get("recall_id") for r in ctx.exception.reasons if r.get("code") == "recall_pending"
        }
        self.assertEqual(recall_ids, {"RCL-A"})
        shipped = [r for r in ctx.exception.reasons if r.get("code") == "recall_pending"]
        self.assertEqual(shipped[0]["barcode"], "BC2")

    def test_recall_includes_historically_shipped_volumes_and_current_custodian(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        # BC1 may be confirmed before shipment; then ship it and recall it later
        self.m.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
            }
        )
        self.h.create_package("OUT-1", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-1", "BC1", custodian="STUDIO")
        self.h.seal_package("OUT-1", "SEAL-1", operator="packer")
        self.ship("WB-1", ["BC1"], ["OUT-1"])
        # in transit, custody is the carrier; the original waybill is frozen
        impact = self.m.recall_impact("RCL-1")
        volume = impact["volumes"][0]
        self.assertEqual(volume["custodian"], "CAR")
        self.assertEqual(volume["in_transit_waybill"]["waybill_id"], "WB-1")
        self.assertEqual(self.h.waybill_view("WB-1")["manifest"][0]["acceptance_id"], self.acc)
        # shipping it again while on an open waybill is rejected separately
        with self.assertRaises(HandoverRejectionError) as ctx:
            self.ship("WB-9", ["BC1"], ["OUT-1"])
        codes = self.code_of(ctx.exception)
        self.assertIn("already_on_open_shipment", codes)

    # -- rejections are all-or-nothing -------------------------------------------

    def test_bad_usage_unknown_batch_rejects_whole(self) -> None:
        self.m.register_batch("RAW-A", 100)
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-1")
        with self.assertRaises(MaterialsRejectionError) as ctx:
            self.m.record_usage("BC2", {"RAW-A": 5, "NOPE": 2}, treatment_id="TRT-2")
        self.assertIn("unknown_batch", self.code_of(ctx.exception))
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 90)
        with self.assertRaises(Exception):
            self.m.get_treatment("TRT-2")

    # -- idempotency / replay -------------------------------------------

    def test_operation_replay_and_conflict(self) -> None:
        first = self.m.register_batch("RAW-A", 200, operation_id="op-reg-1")
        again = self.m.register_batch("RAW-A", 200, operation_id="op-reg-1")
        self.assertTrue(again["idempotent_replay"])
        with self.assertRaises(MaterialsConflictError):
            self.m.register_batch("RAW-A", 300, operation_id="op-reg-1")

        mix = self.m.mix_batches({"RAW-A": 100}, output_batch_id="MIX-1", operation_id="op-mix-1")
        replay = self.m.mix_batches({"RAW-A": 100}, output_batch_id="MIX-1", operation_id="op-mix-1")
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["batch"]["batch_id"], "MIX-1")
        mixed = self.m.record_usage("BC1", {"MIX-1": 10}, treatment_id="TRT-1", operation_id="op-use-1")
        self.assertEqual(self.m.record_usage(
            "BC1", {"MIX-1": 10}, treatment_id="TRT-1", operation_id="op-use-1"
        )["idempotent_replay"], True)
        self.assertEqual(mixed["treatment"]["current_version"], 1)

    # -- restart --------------------------------------------------------

    def test_restart_preserves_batches_usage_and_dispositions(self) -> None:
        self.m.register_batch("RAW-A", 500)
        self.m.record_usage("BC1", {"RAW-A": 30}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        self.m.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
                "operation_id": "op-conf-1",
            }
        )
        fresh = self.restart()
        self.assertEqual(fresh.materials.batch_balance("RAW-A")["balance_mg"], 470)
        self.assertEqual(fresh.materials.get_treatment("TRT-1")["current_version"], 1)
        impact = fresh.materials.recall_impact("RCL-1")
        self.assertEqual(impact["confirmed_barcodes"], ["BC1"])
        replay = fresh.materials.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
                "operation_id": "op-conf-1",
            }
        )
        self.assertTrue(replay["idempotent_replay"])
        with self.assertRaises(MaterialsConflictError):
            fresh.materials.confirm_disposition(
                {
                    "recall_id": "RCL-1",
                    "barcode": "BC1",
                    "hits": [{"treatment_id": "TRT-1", "version": 2}],
                    "operation_id": "op-conf-1",
                }
            )
        self.assertTrue(fresh.recover_materials()["ok"])

    def test_confirm_disposition_requires_holding_party_role(self) -> None:
        self.m.register_batch("RAW-A", 200)
        self.m.record_usage("BC1", {"RAW-A": 10}, treatment_id="TRT-1")
        # Ship before the recall exists; afterwards the in-transit hit has the
        # carrier as holder, which is not a party that may confirm.
        self.h.create_package("OUT-1", "outer", custodian="STUDIO")
        self.h.add_volume_to_package("OUT-1", "BC1", custodian="STUDIO")
        self.h.seal_package("OUT-1", "SEAL-1", operator="packer")
        self.ship("WB-1", ["BC1"], ["OUT-1"])
        self.m.open_recall("RAW-A", recall_id="RCL-1")
        # in transit the carrier is the holder, but only studio/library may
        # confirm a physical disposition
        with self.assertRaises(MaterialsStateError):
            self.m.confirm_disposition(
                {
                    "recall_id": "RCL-1",
                    "barcode": "BC1",
                    "hits": [{"treatment_id": "TRT-1", "version": 1}],
                }
            )
        # once the library receives it, its custodian may confirm
        self.h.report_seal_broken(
            waybill_id="WB-1", seal_no="SEAL-1", operator="lib-clerk"
        )
        self.h.receive(
            {
                "operation_id": "RC-1",
                "waybill_id": "WB-1",
                "scans": [{"type": "volume", "barcode": "BC1"}],
                "operator": "lib-clerk",
            }
        )
        out = self.m.confirm_disposition(
            {
                "recall_id": "RCL-1",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
            }
        )
        self.assertEqual(out["status"], "confirmed")
        impact = self.m.recall_impact("RCL-1")
        self.assertEqual(impact["volumes"][0]["custodian"], "LIB")
        self.assertEqual(impact["volumes"][0]["contact"]["name"], "省图书馆接收馆")

    def test_batch_lineage_reports_downstream_use(self) -> None:
        self.m.register_batch("RAW-A", 300)
        self.m.mix_batches({"RAW-A": 100}, output_batch_id="MIX-1")
        self.m.record_usage("BC1", {"MIX-1": 20}, treatment_id="TRT-1")
        lineage = self.m.batch_lineage("RAW-A")
        self.assertEqual(lineage["used_by_batches"], ["MIX-1"])
        self.assertEqual(lineage["used_by_treatments"], [])
        # a recall on the raw ancestor still reaches the mixed-batch usage
        self.assertEqual(
            lineage["recall_reaches_treatments"],
            [{"treatment_id": "TRT-1", "barcode": "BC1", "version": 1}],
        )
        # direct use is reported on the batch actually consumed
        mixed_lineage = self.m.batch_lineage("MIX-1")
        self.assertEqual(
            mixed_lineage["used_by_treatments"],
            [{"treatment_id": "TRT-1", "barcode": "BC1", "version": 1}],
        )

    def test_volume_view_lists_pending_recall_ids(self) -> None:
        self.m.register_batch("RAW-A", 200)
        self.m.register_batch("RAW-B", 200)
        self.m.record_usage("BC1", {"RAW-A": 10, "RAW-B": 10}, treatment_id="TRT-1")
        self.m.open_recall("RAW-A", recall_id="RCL-A")
        self.m.open_recall("RAW-A", recall_id="RCL-A2")
        view = self.m.volume_material_view("BC1")
        self.assertTrue(view["has_pending_recall"])
        self.assertEqual(view["pending_recall_ids"], ["RCL-A", "RCL-A2"])
        self.m.confirm_disposition(
            {
                "recall_id": "RCL-A",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
            }
        )
        view = self.m.volume_material_view("BC1")
        self.assertEqual(view["pending_recall_ids"], ["RCL-A2"])
        self.m.confirm_disposition(
            {
                "recall_id": "RCL-A2",
                "barcode": "BC1",
                "hits": [{"treatment_id": "TRT-1", "version": 1}],
            }
        )
        view = self.m.volume_material_view("BC1")
        self.assertFalse(view["has_pending_recall"])
        self.assertEqual(view["pending_recall_ids"], [])

    def test_threaded_mixes_never_go_negative(self) -> None:
        self.m.register_batch("RAW-A", 1000)
        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                self.m.mix_batches(
                    {"RAW-A": 100}, output_batch_id=f"MIX-{index}"
                )
            except Exception as exc:  # pragma: no cover - only on failure
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.m.batch_balance("RAW-A")["balance_mg"], 400)
        self.assertEqual(len([b for b in self.m.list_batches() if b["kind"] == "mixed"]), 6)


if __name__ == "__main__":
    unittest.main()
