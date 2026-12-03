"""Core submission, idempotency and durability-order tests on real disks."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capture_station import (  # noqa: E402
    CaptureStation,
    OperationConflictError,
    PhotoInput,
    SubmitRequest,
    ValidationError,
    make_demo_request,
)


class CoreProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="capture-core-")
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "photo-disk"
        self.tickets = self.tmp / "ticket-disk"
        self.station = CaptureStation(self.archive, self.tickets)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def expected_photos(self, request: SubmitRequest) -> dict[tuple[str, int], bytes]:
        return {(p.page, p.sequence): bytes(p.data) for p in request.photos}

    def test_two_page_group_is_atomically_published_and_readable(self) -> None:
        request = make_demo_request(
            "op-core-1", "R-CORE", pages=("front", "back"), per_page=3, size=64
        )
        result = self.station.submit_repair(request)

        self.assertEqual(result.version, 1)
        self.assertEqual(result.photo_count, 6)
        self.assertEqual(result.pages, ("back", "front"))

        group_dir = self.archive / result.group_rel
        self.assertTrue((group_dir / "page-directory.json").is_file())
        for photo in request.photos:
            self.assertTrue(
                (group_dir / "pages" / photo.page / photo.generated_name).is_file()
            )

        # Ticket and photo archive are separate directories and no database is
        # used anywhere in the two roots.
        self.assertNotEqual(self.archive.resolve(), self.tickets.resolve())
        db_files = list(self.tmp.rglob("*.db")) + list(self.tmp.rglob("*.sqlite"))
        db_files += list(self.tmp.rglob("*.sqlite3"))
        self.assertEqual(db_files, [])
        self.assertTrue((self.tickets / "operations" / "op-core-1.json").is_file())
        self.assertTrue(
            (
                self.tickets
                / "repair-tickets"
                / "R-CORE"
                / "v1.json"
            ).is_file()
        )
        self.assertTrue(
            (self.archive / "catalog" / "current" / "R-CORE.json").is_file()
        )

        reader = self.station.open_current_reader("R-CORE")
        expected = self.expected_photos(request)
        seen = set()
        for info, data in reader.iter_photos():
            key = (info.page, info.sequence)
            self.assertEqual(data, expected[key])
            seen.add(key)
        self.assertEqual(seen, set(expected))

    def test_repeated_operation_returns_first_version(self) -> None:
        request = make_demo_request("op-repeat", "R-REPEAT", per_page=2, size=32)
        first = self.station.submit_repair(request)
        second = self.station.submit_repair(request)

        self.assertEqual(second.version, first.version)
        self.assertTrue(second.idempotent_replay)
        records = list(self.station.operations.iter_records())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "committed")

    def test_same_operation_id_with_different_payload_conflicts(self) -> None:
        first = make_demo_request("op-conflict", "R-CONFLICT", seed_prefix="one")
        self.station.submit_repair(first)
        different = make_demo_request(
            "op-conflict", "R-CONFLICT", seed_prefix="two-different-bytes"
        )
        with self.assertRaises(OperationConflictError):
            self.station.submit_repair(different)

    def test_submission_limit_is_10000_photos(self) -> None:
        photos = tuple(
            PhotoInput("front", sequence, b"x") for sequence in range(1, 10_002)
        )
        with self.assertRaises(ValidationError):
            SubmitRequest(
                operation_id="op-too-many",
                repair_id="R-TOO-MANY",
                photos=photos,
            )

        allowed = tuple(
            PhotoInput("front", sequence, b"x") for sequence in range(1, 10_001)
        )
        request = SubmitRequest(
            operation_id="op-exactly-max",
            repair_id="R-MAX",
            photos=allowed,
        )
        self.assertEqual(len(request.photos), 10_000)

    def test_unsafe_identifiers_and_pages_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            CaptureStation(self.tmp / "same-root", self.tmp / "same-root")

        with self.assertRaises(ValueError):
            SubmitRequest(
                operation_id="../escape",
                repair_id="R",
                photos=(PhotoInput("front", 1, b"x"),),
            )
        with self.assertRaises(ValueError):
            SubmitRequest(
                operation_id="ok",
                repair_id="R",
                photos=(PhotoInput("../../etc", 1, b"x"),),
            )

    def test_new_version_publishes_without_downgrading_old_retry(self) -> None:
        old = make_demo_request("op-v1", "R-VERSIONS", pages=("front", "back"), per_page=2)
        v1 = self.station.submit_repair(old)
        old_reader = self.station.open_current_reader("R-VERSIONS")
        credential = old_reader.credential.to_json()
        old_bytes = {
            (p.page, p.sequence): bytes(p.data) for p in old.photos
        }

        new = make_demo_request(
            "op-v2", "R-VERSIONS", pages=("front", "back"), per_page=1,
            seed_prefix="version-two",
        )
        v2 = self.station.submit_repair(new)
        self.assertEqual((v1.version, v2.version), (1, 2))
        self.assertEqual(self.station.current_catalog("R-VERSIONS")["version"], 2)

        # The already-open old reader continues image-by-image after publish.
        for info, data in old_reader.iter_photos():
            self.assertEqual(data, old_bytes[(info.page, info.sequence)])

        # A retry of the old operation after a newer publish returns v1 and
        # must not replace the current v2 pointer.
        replay_v1 = self.station.submit_repair(old)
        self.assertEqual(replay_v1.version, 1)
        self.assertTrue(replay_v1.idempotent_replay)
        self.assertEqual(self.station.current_catalog("R-VERSIONS")["version"], 2)

        # A fresh station (process restart) can resume the persisted credential.
        restarted = CaptureStation(self.archive, self.tickets)
        restarted.recover()
        resumed = restarted.resume_reader(credential)
        self.assertEqual(resumed.version, 1)
        for info, data in resumed.iter_photos():
            self.assertEqual(data, old_bytes[(info.page, info.sequence)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
