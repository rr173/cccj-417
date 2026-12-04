#!/usr/bin/env python3
"""End-to-end dual-review QC workflow driven by real CLI processes.

Every business operation is a separate ``python -m capture_station.cli``
process against the same archive/ticket directories:

  1. the original submit entry publishes repair versions (controlled test
     bytes via --photos-json manifests, so byte-identity/reorder scenarios
     are deterministic);
  2. the admin opens a two-reviewer QC order with explicit slot assignments;
  3. conflicting/offline batches are rejected without applying anything;
  4. two reviewers' batches (including a concurrent pair of processes) merge;
  5. re-shoot versions are adopted with full slot->photo mappings; byte
     changes invalidate passes and stale offline rounds are rejected;
  6. rework issues are closed by the raising reviewer's fresh valid passes;
  7. release emits the fixed acceptance document; repeated release replays;
  8. all 12 round evidence entries are read by acceptance number, including
     closure-photo bytes;
  9. withdrawing and GC-ing every original version does not touch QC
     evidence; an unrelated unreferenced repair is still reclaimed;
 10. ``recover``/``qc recover`` plus a fresh ``qc show`` prove restart
     durability.

The script prints one JSON report on stdout and progress on stderr.  Exit
code 0 means every assertion held.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capture_station.testing import test_bytes  # noqa: E402

REPAIR = "R-QC-WF"
ORDER = "QC-WF-001"
ACCEPTANCE = f"ACC-{ORDER}"
SIZE = 48
COORDS = [("front", 1), ("front", 2), ("back", 1), ("back", 2)]

SEED_S1 = "WF-S1-INIT"
SEED_S2 = "WF-S2-INIT"
SEED_S3 = "WF-S3-INIT"
SEED_S4 = "WF-S4-INIT"
SEED_V2_SLOT2 = "WF-V2-SLOT2-NEW"
SEED_V2_SLOT4 = "WF-V2-SLOT4-NEW"
SEED_V3_SLOT4 = "WF-V3-SLOT4-FIXED"

ASSIGN_V1 = [
    {"slot_no": 1, "page": "front", "sequence": 1},
    {"slot_no": 2, "page": "front", "sequence": 2},
    {"slot_no": 3, "page": "back", "sequence": 1},
    {"slot_no": 4, "page": "back", "sequence": 2},
]
MAP_V2 = [
    {"slot_no": 1, "page": "front", "sequence": 2},  # slot1 bytes S1 moved front/1->front/2
    {"slot_no": 2, "page": "front", "sequence": 1},  # slot2 gets new bytes
    {"slot_no": 3, "page": "back", "sequence": 1},  # unchanged
    {"slot_no": 4, "page": "back", "sequence": 2},  # changed
]
MAP_V3 = MAP_V2  # same coordinates; only slot4 bytes change again


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + result["PYTHONPATH"] if result.get("PYTHONPATH") else ""
    )
    return result


def run_cli(root: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        *args,
        "--archive-dir",
        str(root / "photo-archive"),
        "--ticket-dir",
        str(root / "ticket-files"),
    ]
    return subprocess.run(
        cmd, cwd=ROOT, env=env(), text=True, capture_output=True, timeout=timeout
    )


def run_cli_popen(root: Path, *args: str) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        "-m",
        "capture_station.cli",
        *args,
        "--archive-dir",
        str(root / "photo-archive"),
        "--ticket-dir",
        str(root / "ticket-files"),
    ]
    return subprocess.Popen(
        cmd, cwd=ROOT, env=env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def cli_json(root: Path, *args: str) -> dict:
    proc = run_cli(root, *args)
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI {' '.join(args[:4])} failed rc={proc.returncode}\n"
            f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}"
        )
    return json.loads(proc.stdout)


def write_json(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def sha_seed(seed: str) -> str:
    return hashlib.sha256(test_bytes(seed, SIZE)).hexdigest()


def head_map(view: dict, reviewer: str) -> dict[int, str | None]:
    slot_view = {int(s["slot_no"]): s for s in view["slots"]}
    return {
        slot: slot_view[slot]["reviewers"][reviewer]["head_judgment_id"]
        for slot in (1, 2, 3, 4)
    }


def accepted_map(result: dict) -> dict[int, str]:
    return {int(item["slot_no"]): item["judgment_id"] for item in result["accepted"]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    args = parser.parse_args()
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="qc-workflow-"))
    root.mkdir(parents=True, exist_ok=True)
    inbox = root / "inputs"
    inbox.mkdir(exist_ok=True)

    assertions: dict[str, bool] = {}
    steps: list[dict] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        assertions[name] = bool(condition)
        steps.append({"check": name, "ok": bool(condition), "detail": detail[:500]})
        print(f"[qc-script] {'PASS' if condition else 'FAIL'}: {name} {detail}", file=sys.stderr)
        if not condition:
            raise AssertionError(f"assertion failed: {name} {detail}")

    try:
        # ---- 1. Submit v1 with controlled test bytes --------------------
        write_json(
            inbox / "v1.json",
            {
                "photos": [
                    {"page": p, "sequence": s, "seed": seed}
                    for (p, s), seed in zip(COORDS, [SEED_S1, SEED_S2, SEED_S3, SEED_S4])
                ]
            },
        )
        write_json(inbox / "assign-v1.json", {"assignments": ASSIGN_V1})
        write_json(inbox / "map-v2.json", {"mapping": MAP_V2})
        write_json(inbox / "map-v3.json", {"mapping": MAP_V3})

        v1 = cli_json(
            root, "submit", "--operation", "op-qc-wf-v1", "--repair", REPAIR,
            "--photos-json", str(inbox / "v1.json"), "--size", str(SIZE),
        )
        check("v1_submitted", v1["version"] == 1, f"version={v1['version']}")

        # ---- 2. Open the QC order with two distinct reviewers -----------
        created = cli_json(
            root, "qc", "create", "--repair", REPAIR, "--version", "1",
            "--reviewer", "alice", "--reviewer", "bob",
            "--order-id", ORDER, "--assignments-file", str(inbox / "assign-v1.json"),
            "--created-by", "studio-admin",
        )
        view = created["view"]
        check("order_created", view["order_id"] == ORDER and view["slot_count"] == 4)
        check("reviewers_distinct", view["reviewers"] == ["alice", "bob"])

        # ---- 3. A wrong-prev batch is rejected as a whole --------------
        write_json(
            inbox / "batch-conflict.json",
            {"reviewer": "alice", "round": 1, "batch_id": "B-WF-CONFLICT",
             "items": [{"slot_no": 1, "verdict": "pass",
                        "prev_judgment_id": "J000000"}]},
        )
        conflict_proc = run_cli(root, "qc", "submit", "--order", ORDER,
                                "--items-file", str(inbox / "batch-conflict.json"))
        check("conflict_rc2", conflict_proc.returncode == 2,
              conflict_proc.stderr[-300:])
        try:
            err_payload = json.loads(conflict_proc.stderr)
            kinds = {c["kind"] for c in err_payload["error"].get("conflicts", [])}
            check("conflict_kind_prev_mismatch", "prev_mismatch" in kinds, str(kinds))
        except json.JSONDecodeError:
            check("conflict_json_error", False, conflict_proc.stderr[-500:])
        show = cli_json(root, "qc", "show", "--order", ORDER)
        check("conflict_applied_nothing", show["judgment_count"] == 0)
        check("conflict_batch_ticket_absent",
              not (root / "ticket-files" / "qc" / "batches" / "B-WF-CONFLICT.json").exists())
        assertions["conflict_batch_rejected"] = True

        # ---- 4a. Alice round-1 batch: slots 1 pass, 2 rework -----------
        write_json(
            inbox / "batch-a1.json",
            {"reviewer": "alice", "round": 1, "batch_id": "B-WF-A1", "items": [
                {"slot_no": 1, "verdict": "pass", "prev_judgment_id": None},
                {"slot_no": 2, "verdict": "rework", "note": "slot2 has a crease",
                 "prev_judgment_id": None},
            ]},
        )
        a1 = cli_json(root, "qc", "submit", "--order", ORDER,
                     "--items-file", str(inbox / "batch-a1.json"))
        a1_map = accepted_map(a1)
        check("a1_accepted", set(a1_map) == {1, 2}, json.dumps(a1_map))

        # ---- 4b. Concurrent processes: Bob all slots + Alice slots 3/4 -
        write_json(
            inbox / "batch-b1.json",
            {"reviewer": "bob", "round": 1, "batch_id": "B-WF-B1", "items": [
                {"slot_no": 1, "verdict": "pass", "prev_judgment_id": None},
                {"slot_no": 2, "verdict": "rework", "note": "slot2 mark visible",
                 "prev_judgment_id": None},
                {"slot_no": 3, "verdict": "pass", "prev_judgment_id": None},
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": None},
            ]},
        )
        write_json(
            inbox / "batch-a2.json",
            {"reviewer": "alice", "round": 1, "batch_id": "B-WF-A2", "items": [
                {"slot_no": 3, "verdict": "pass", "prev_judgment_id": None},
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": None},
            ]},
        )
        p_bob = run_cli_popen(root, "qc", "submit", "--order", ORDER,
                              "--items-file", str(inbox / "batch-b1.json"))
        p_alice = run_cli_popen(root, "qc", "submit", "--order", ORDER,
                                "--items-file", str(inbox / "batch-a2.json"))
        bob_out, bob_err = p_bob.communicate(timeout=180)
        alice_out, alice_err = p_alice.communicate(timeout=180)
        check("concurrent_bob_rc0", p_bob.returncode == 0, bob_err[-800:])
        check("concurrent_alice_rc0", p_alice.returncode == 0, alice_err[-800:])
        b1 = json.loads(bob_out)
        a2 = json.loads(alice_out)
        b1_map = accepted_map(b1)
        a2_map = accepted_map(a2)
        check("concurrent_merges_complete",
              set(b1_map) == {1, 2, 3, 4} and set(a2_map) == {3, 4})

        show = cli_json(root, "qc", "show", "--order", ORDER)
        check("round1_judgment_count", show["judgment_count"] == 8,
              str(show["judgment_count"]))
        alice_heads = head_map(show, "alice")
        bob_heads = head_map(show, "bob")
        slot2_alice = next(s for s in show["slots"] if s["slot_no"] == 2)["reviewers"]["alice"]
        check("alice_slot2_needs_rework",
              slot2_alice["status"] == "needs_rework" and slot2_alice["open_issue_count"] == 1)
        check("one_open_issue_round1", show["open_issue_count"] == 2)  # alice + bob slot2

        # Release must be blocked while reworks are open.
        release_blocked = run_cli(root, "qc", "release", "--order", ORDER)
        check("release_blocked_round1", release_blocked.returncode == 2,
              release_blocked.stderr[-300:])

        # ---- 5. Re-shoot v2 through the original submit entry ----------
        write_json(
            inbox / "v2.json",
            {"photos": [
                {"page": "front", "sequence": 1, "seed": SEED_V2_SLOT2},
                {"page": "front", "sequence": 2, "seed": SEED_S1},
                {"page": "back", "sequence": 1, "seed": SEED_S3},
                {"page": "back", "sequence": 2, "seed": SEED_V2_SLOT4},
            ]},
        )
        v2 = cli_json(root, "submit", "--operation", "op-qc-wf-v2", "--repair", REPAIR,
                      "--photos-json", str(inbox / "v2.json"), "--size", str(SIZE))
        check("v2_submitted", v2["version"] == 2)

        # ---- 6. Adopt round 2 with the full bijection mapping -----------
        adv2 = cli_json(root, "qc", "advance", "--order", ORDER, "--version", "2",
                        "--mapping-file", str(inbox / "map-v2.json"))["view"]
        changed2 = adv2["rounds"][1]["transition"]["changed_slots"]
        check("advance2_changed_slots", changed2 == [2, 4], str(changed2))
        s1 = next(s for s in adv2["slots"] if s["slot_no"] == 1)["reviewers"]
        check("slot1_bytes_unchanged_pass_survives",
              s1["alice"]["status"] == "qualified" and s1["bob"]["status"] == "qualified")
        s4 = next(s for s in adv2["slots"] if s["slot_no"] == 4)["reviewers"]
        check("slot4_passes_invalidated",
              s4["alice"]["pass_invalidated"] and s4["bob"]["pass_invalidated"])

        # ---- 7. Offline batch judged at round 1 on changed slot 4 -------
        stale_prev = alice_heads[4]
        write_json(
            inbox / "batch-stale.json",
            {"reviewer": "alice", "round": 1, "batch_id": "B-WF-STALE", "items": [
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": stale_prev},
            ]},
        )
        stale_proc = run_cli(root, "qc", "submit", "--order", ORDER,
                             "--items-file", str(inbox / "batch-stale.json"))
        check("stale_rc2", stale_proc.returncode == 2, stale_proc.stderr[-400:])
        stale_kinds: set[str] = set()
        try:
            stale_payload = json.loads(stale_proc.stderr)
            stale_kinds = {c["kind"] for c in stale_payload["error"].get("conflicts", [])}
        except json.JSONDecodeError:
            pass
        check("stale_kind_changed_since_round",
              "slot_changed_since_review_round" in stale_kinds, str(stale_kinds))
        show = cli_json(root, "qc", "show", "--order", ORDER)
        check("stale_applied_nothing", show["judgment_count"] == 8)
        assertions["stale_batch_rejected"] = True

        # ---- 8. Round-2 judgments: close slot-2 issues; re-issue slot4 --
        show = cli_json(root, "qc", "show", "--order", ORDER)
        ah = head_map(show, "alice")
        bh = head_map(show, "bob")
        write_json(
            inbox / "batch-a-r2.json",
            {"reviewer": "alice", "round": 2, "batch_id": "B-WF-A-R2", "items": [
                {"slot_no": 2, "verdict": "pass", "prev_judgment_id": ah[2]},
                {"slot_no": 4, "verdict": "rework", "note": "v2 slot4 still damaged",
                 "prev_judgment_id": ah[4]},
            ]},
        )
        write_json(
            inbox / "batch-b-r2.json",
            {"reviewer": "bob", "round": 2, "batch_id": "B-WF-B-R2", "items": [
                {"slot_no": 2, "verdict": "pass", "prev_judgment_id": bh[2]},
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": bh[4]},
            ]},
        )
        a_r2 = cli_json(root, "qc", "submit", "--order", ORDER,
                        "--items-file", str(inbox / "batch-a-r2.json"))
        b_r2 = cli_json(root, "qc", "submit", "--order", ORDER,
                        "--items-file", str(inbox / "batch-b-r2.json"))
        a_r2_map = accepted_map(a_r2)
        b_r2_map = accepted_map(b_r2)
        alice_s4_r2_rework = a_r2_map[4]
        check("r2_judgments_accepted",
              set(a_r2_map) == {2, 4} and set(b_r2_map) == {2, 4})

        # ---- 9. Re-shoot v3 fixes slot 4; adopt round 3 ----------------
        write_json(
            inbox / "v3.json",
            {"photos": [
                {"page": "front", "sequence": 1, "seed": SEED_V2_SLOT2},
                {"page": "front", "sequence": 2, "seed": SEED_S1},
                {"page": "back", "sequence": 1, "seed": SEED_S3},
                {"page": "back", "sequence": 2, "seed": SEED_V3_SLOT4},
            ]},
        )
        v3 = cli_json(root, "submit", "--operation", "op-qc-wf-v3", "--repair", REPAIR,
                      "--photos-json", str(inbox / "v3.json"), "--size", str(SIZE))
        check("v3_submitted", v3["version"] == 3)
        adv3 = cli_json(root, "qc", "advance", "--order", ORDER, "--version", "3",
                        "--mapping-file", str(inbox / "map-v3.json"))["view"]
        changed3 = adv3["rounds"][2]["transition"]["changed_slots"]
        check("advance3_only_slot4_changed", changed3 == [4], str(changed3))

        # A restart/recovery mid-workflow (all adopted groups still present)
        # reconciles every committed submission without pending leftovers.
        mid_rec = cli_json(root, "recover")
        check("station_recover_mid_workflow_clean",
              mid_rec.get("pending_remaining", 0) == 0
              and mid_rec.get("committed_operations", 0) >= 3,
              json.dumps({k: mid_rec.get(k) for k in
                          ("operations_seen", "committed_operations", "pending_remaining")}))

        # ---- 10. Round-3 fresh passes close the remaining issue --------
        show = cli_json(root, "qc", "show", "--order", ORDER)
        ah3 = head_map(show, "alice")
        bh3 = head_map(show, "bob")
        # Alice's slot-4 head is the round-2 rework; Bob's is the invalidated
        # round-2 pass.  Both now submit current valid passes.
        write_json(
            inbox / "batch-a-r3.json",
            {"reviewer": "alice", "round": 3, "batch_id": "B-WF-A-R3", "items": [
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": ah3[4]},
            ]},
        )
        write_json(
            inbox / "batch-b-r3.json",
            {"reviewer": "bob", "round": 3, "batch_id": "B-WF-B-R3", "items": [
                {"slot_no": 4, "verdict": "pass", "prev_judgment_id": bh3[4]},
            ]},
        )
        cli_json(root, "qc", "submit", "--order", ORDER,
                "--items-file", str(inbox / "batch-a-r3.json"))
        cli_json(root, "qc", "submit", "--order", ORDER,
                "--items-file", str(inbox / "batch-b-r3.json"))
        final_view = cli_json(root, "qc", "show", "--order", ORDER)
        check("gate_ready_before_release",
              final_view["release_ready"] and final_view["open_issue_count"] == 0
              and final_view["judgment_count"] == 14,
              f"ready={final_view['release_ready']} open={final_view['open_issue_count']} "
              f"judgments={final_view['judgment_count']}")

        # ---- 11. Release: fixed acceptance + idempotent replay ----------
        released = cli_json(root, "qc", "release", "--order", ORDER)
        check("release_id", released["acceptance_id"] == ACCEPTANCE)
        check("release_first", released["idempotent_replay"] is False)
        replay = cli_json(root, "qc", "release", "--order", ORDER)
        check("release_replay_same_id",
              replay["idempotent_replay"] is True
              and replay["acceptance_id"] == ACCEPTANCE)
        acceptance = cli_json(root, "qc", "acceptance", "--acceptance-id", ACCEPTANCE)
        check("acceptance_evidence_12", acceptance["evidence_count"] == 12,
              str(acceptance["evidence_count"]))
        # Alice slot-2 (round 1), Bob slot-2 (round 1) and Alice slot-4
        # (round 2): three opened-and-closed rectification records.
        check("acceptance_rectifications_3", len(acceptance["rectifications"]) == 3,
              str(len(acceptance["rectifications"])))
        final_s4 = next(item for item in acceptance["final_photo_correspondence"]
                        if item["slot_no"] == 4)
        check("final_slot4_bytes",
              final_s4["sha256"] == sha_seed(SEED_V3_SLOT4), final_s4["sha256"])

        # ---- 12. Read evidence original bytes by acceptance number ------
        ev_out = root / "ev-r3-s4.bin"
        ev_proc = run_cli(root, "qc", "evidence", "--acceptance-id", ACCEPTANCE,
                          "--evidence-id", "EV-R3-S0004", "--output", str(ev_out))
        check("evidence_cli_rc0", ev_proc.returncode == 0, ev_proc.stderr[-400:])
        check("evidence_r3_s4_bytes",
              ev_out.read_bytes() == test_bytes(SEED_V3_SLOT4, SIZE))

        closure_out = root / "ev-closure-a-s4-r2.bin"
        ev2 = run_cli(root, "qc", "evidence", "--acceptance-id", ACCEPTANCE,
                      "--judgment", alice_s4_r2_rework, "--output", str(closure_out))
        check("closure_evidence_rc0", ev2.returncode == 0, ev2.stderr[-400:])
        check("closure_photo_is_v2_slot4",
              closure_out.read_bytes() == test_bytes(SEED_V2_SLOT4, SIZE))

        meta = cli_json(root, "qc", "evidence", "--acceptance-id", ACCEPTANCE,
                        "--evidence-id", "EV-R1-S0001")
        check("evidence_r1_s1_sha", meta["sha256"] == sha_seed(SEED_S1))

        verify = cli_json(root, "qc", "verify-acceptance", "--acceptance-id", ACCEPTANCE)
        check("verify_acceptance_12", verify["ok"] and verify["evidence_entries"] == 12)

        # ---- 13. Withdraw + GC every original version ------------------
        for version in (1, 2, 3):
            w = run_cli(root, "withdraw", "--repair", REPAIR, "--version", str(version))
            check(f"withdraw_v{version}_rc0", w.returncode == 0, w.stderr[-400:])
        gc = cli_json(root, "gc")
        reclaimed = {
            (item.get("repair_id"), int(item["version"])) for item in gc["reclaimed"]
        }
        check("gc_reclaimed_all_qc_versions",
              {(REPAIR, 1), (REPAIR, 2), (REPAIR, 3)} <= reclaimed, str(sorted(reclaimed)))
        check("original_groups_gone",
              not (root / "photo-archive" / "groups" / REPAIR / "v1").exists()
              and not (root / "photo-archive" / "groups" / REPAIR / "v3").exists())

        verify_after_gc = cli_json(
            root, "qc", "verify-acceptance", "--acceptance-id", ACCEPTANCE
        )
        check("acceptance_evidence_after_gc",
              verify_after_gc["ok"] and verify_after_gc["evidence_entries"] == 12,
              json.dumps(verify_after_gc))
        assertions["acceptance_evidence_after_gc"] = True

        # ---- 14. Unrelated withdrawn repair is still reclaimable -------
        other = cli_json(
            root, "submit", "--operation", "op-qc-wf-other", "--repair", "R-QC-OTHER",
            "--pages", "front:1,back:1", "--size", "16", "--seed", "other-qc",
        )
        check("other_submitted", other["version"] == 1)
        run_cli(root, "withdraw", "--repair", "R-QC-OTHER", "--version", "1")
        gc2 = cli_json(root, "gc")
        check("unrelated_repair_reclaimed",
              any(item.get("repair_id") == "R-QC-OTHER" for item in gc2["reclaimed"]))

        # ---- 15. Restart recovery and fresh-process view --------------
        # The station recover CLI stays usable even though the original groups
        # were reclaimed by GC; the QC workflow's own recovery is the path
        # that must keep the QC order and its independent evidence intact.
        rec_proc = run_cli(root, "recover")
        check("station_recover_cli_rc0_after_gc", rec_proc.returncode == 0,
              rec_proc.stderr[-400:])
        qc_rec = cli_json(root, "qc", "recover")
        check("qc_recover_ok", qc_rec["ok"] and qc_rec["orders_checked"] == 1,
              json.dumps(qc_rec)[:500])
        restarted_view = cli_json(root, "qc", "show", "--order", ORDER)
        check("restart_view_ok",
              restarted_view["status"] == "released"
              and restarted_view["judgment_count"] == 14
              and restarted_view["acceptance_id"] == ACCEPTANCE,
              f"status={restarted_view['status']} count={restarted_view['judgment_count']}")
        assertions["restart_view_ok"] = True
        verify_final = cli_json(
            root, "qc", "verify-acceptance", "--acceptance-id", ACCEPTANCE
        )
        check("verify_after_restart", verify_final["ok"])

        ok = all(assertions.values())
        report = {
            "ok": ok,
            "root": str(root),
            "order_id": ORDER,
            "acceptance_id": ACCEPTANCE,
            "assertions": assertions,
            "judgment_count": 14,
            "evidence_entries": 12,
            "steps": steps,
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if ok else 1
    except AssertionError as exc:
        report = {
            "ok": False,
            "root": str(root),
            "assertions": assertions,
            "error": str(exc),
            "steps": steps[-10:],
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1
    except Exception as exc:  # noqa: BLE001 - report any harness failure
        report = {"ok": False, "root": str(root), "assertions": assertions,
                  "error": f"{type(exc).__name__}: {exc}", "steps": steps[-10:]}
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
