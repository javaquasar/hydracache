"""Local journal fault injection and independent §177 decision-model scenarios."""

from copy import deepcopy
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from c4_177 import matrix
from c4_177a import journal


ROWS = matrix.roster()


def _requests():
    return [
        dict(attempt_id=row.attempt_id, key=f"local:{row.attempt_id}", local_only=True,
             stand_authorized=False, documents={"plan_sha256": matrix.digest(row.attempt_id.encode())})
        for row in ROWS
    ]


class Artifacts(unittest.TestCase):
    def setUp(self):
        destination = os.environ.get("C4_177A_TEST_OUTPUT")
        if destination:
            self.path = Path(destination) / self._testMethodName
            self.path.mkdir(parents=True)
        else:
            folder = TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            self.path = Path(folder.name)


class DispatchJournal(Artifacts):
    def setUp(self):
        super().setUp()
        self.root = self.path / "journal"
        self.requests = _requests()
        self.sent = []
        self.validated = []

    def advance(self, through, *, transmit=None, validate=None, requests=None):
        return journal.advance(
            self.root, self.requests if requests is None else requests, through,
            transmit or self.transmit, validate or self.validate,
        )

    def transmit(self, request, folder):
        self.assertEqual(set(path.name for path in folder.iterdir()), {"reservation.json"})
        reservation = json.loads((folder / "reservation.json").read_bytes())
        self.assertEqual(reservation["request_sha256"], matrix.digest(matrix.json_bytes(request)))
        self.assertEqual(reservation["registry_sha256"], matrix.digest((self.root / "registry.json").read_bytes()))
        expected = matrix.digest(matrix.json_bytes(reservation))
        latest_event = (self.root / "ledger.jsonl").read_bytes().splitlines()[-1]
        self.assertEqual(json.loads(latest_event), {"event": "reserved", "record_sha256": expected})
        self.sent.append(request["attempt_id"])
        self.write_export(folder, request)
        return {"attempt_id": request["attempt_id"], "key": request["key"], "known": True}

    def write_export(self, folder, request):
        export = folder / "export"
        export.mkdir()
        evidence = matrix.json_bytes(request)
        (export / "evidence.tar.gz").write_bytes(evidence)
        (export / "export-receipt.json").write_bytes(matrix.json_bytes(dict(
            attempt_id=request["attempt_id"], key=request["key"], evidence_sha256=matrix.digest(evidence),
        )))

    def validate(self, request, folder, response):
        self.assertEqual(response["attempt_id"], request["attempt_id"])
        self.assertEqual(response["key"], request["key"])
        self.assertIs(response["known"], True)
        export = folder / "export"
        raw = (export / "evidence.tar.gz").read_bytes()
        receipt = json.loads((export / "export-receipt.json").read_bytes())
        expected = {"attempt_id": request["attempt_id"], "key": request["key"],
                    "evidence_sha256": matrix.digest(raw)}
        if receipt != expected or raw != matrix.json_bytes(request):
            raise ValueError("unmatched export receipt or evidence")
        self.validated.append(request["attempt_id"])
        return {"passed": True, "bytes": len(raw), "evidence_sha256": expected["evidence_sha256"]}

    def assert_reserved_only(self, position):
        folder = self.root / ROWS[position].attempt_id
        self.assertTrue((folder / "reservation.json").is_file())
        self.assertFalse((folder / "confirmation.json").exists())
        self.assertTrue(all(not (self.root / row.attempt_id).exists() for row in ROWS[position + 1:]))
        refusals = list((self.root / "refusals").glob("*.json"))
        self.assertTrue(refusals)
        self.assertTrue(all(json.loads(path.read_bytes())["reason"] for path in refusals))

    def test_complete_ordered_cycle_and_idempotent_resume(self):
        self.assertEqual(self.advance(0), [])
        first = self.advance(4)
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.advance(4), first)
        self.assertEqual(self.sent, self.validated[:4])
        self.assertEqual(len(self.validated), 8)
        fully = self.advance(12)
        ids = [row.attempt_id for row in ROWS]
        self.assertEqual(self.sent, ids)
        self.assertEqual(self.validated, ids[:4] + ids[:4] + ids)
        self.assertEqual(self.advance(12), fully)
        self.assertEqual(self.sent, ids)
        self.assertEqual(self.validated, ids[:4] + ids[:4] + ids + ids)
        self.assertEqual(fully[:4], first)
        previous = None
        for row, confirmed in zip(ROWS, fully, strict=True):
            self.assertEqual(confirmed["previous_confirmation_sha256"], previous)
            self.assertEqual(confirmed["ordinal"], row.ordinal)
            raw = (self.root / row.attempt_id / "confirmation.json").read_bytes()
            self.assertEqual(raw, matrix.json_bytes(confirmed))
            previous = matrix.digest(raw)
        with self.assertRaisesRegex(journal.JournalError, "backwards"):
            self.advance(11)
        self.assertEqual(self.sent, ids)

    def test_same_registration_required_before_any_resume(self):
        self.advance(1)
        changed = deepcopy(self.requests)
        changed[-1]["documents"]["plan_sha256"] = "0" * 64
        with self.assertRaisesRegex(journal.JournalError, "registry or request changed"):
            self.advance(2, requests=changed)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse((self.root / ROWS[1].attempt_id).exists())
        self.assertEqual(len(self.advance(2)), 2)

    def test_rejects_repeated_reordered_skipped_or_external_requests(self):
        for name, changes, message in (
            ("duplicate-key", lambda req: req[1].update(key=req[0]["key"]), "reused key"),
            ("duplicate-attempt", lambda req: req[1].update(attempt_id=req[0]["attempt_id"]), "duplicate"),
            ("reordered", lambda req: req.reverse(), "reordered"),
            ("skipped", lambda req: req.pop(1), "all 12"),
            ("external", lambda req: req[1].update(stand_authorized=True), "local-only"),
            ("unclear", lambda req: req[1].update(local_only=1), "local-only"),
        ):
            with self.subTest(case=name):
                self.root = self.path / name
                requests = deepcopy(self.requests)
                changes(requests)
                with self.assertRaisesRegex(journal.JournalError, message):
                    self.advance(12, requests=requests)
                self.assertFalse((self.root / ROWS[0].attempt_id).exists())
        self.assertEqual(self.sent, [])

    def test_transport_timeout_or_loss_never_reissues(self):
        self.advance(1)

        def loss(request, folder):
            self.sent.append(request["attempt_id"])
            return None

        with self.assertRaisesRegex(journal.JournalError, "uncertain response"):
            self.advance(12, transmit=loss)
        self.assert_reserved_only(1)
        for through in (1, 2, 12):
            with self.assertRaisesRegex(journal.JournalError, "unresolved reservation"):
                self.advance(through)
        self.assertEqual(self.sent, [row.attempt_id for row in ROWS[:2]])

    def test_transport_technical_stops_preserve_partial_data(self):
        for boundary in ("before_warmup", "measurement_boundary"):
            with self.subTest(boundary=boundary):
                self.root = self.path / boundary
                self.advance(1)

                def stop(request, folder):
                    self.sent.append(request["attempt_id"])
                    if boundary == "measurement_boundary":
                        (folder / "export").mkdir()
                        (folder / "export/evidence.tar.gz").write_bytes(b"partial")
                    raise TimeoutError(boundary)

                with self.assertRaisesRegex(journal.JournalError, boundary):
                    self.advance(12, transmit=stop)
                self.assert_reserved_only(1)
                expected = "incomplete or invalid export" if boundary == "measurement_boundary" else "unresolved reservation"
                with self.assertRaisesRegex(journal.JournalError, expected):
                    self.advance(12)
        self.assertEqual(self.sent, [row.attempt_id for row in ROWS[:2]] * 2)

    def test_rejects_incomplete_export_with_known_response_on_resume(self):
        def partial(request, folder):
            response = self.transmit(request, folder)
            (folder / "export/export-receipt.json").unlink()
            return response

        with self.assertRaisesRegex(journal.JournalError, "incomplete export: missing export-receipt"):
            self.advance(12, transmit=partial)
        self.assert_reserved_only(0)
        self.assertTrue((self.root / ROWS[0].attempt_id / "response.json").is_file())
        with self.assertRaisesRegex(journal.JournalError, "unresolved reservation with incomplete or invalid export"):
            self.advance(12)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])

    def test_response_and_export_receipts_must_belong_to_request(self):
        for name in ("response_id", "response_key", "response_hash", "export_receipt"):
            with self.subTest(name=name):
                self.root = self.path / name

                def foreign(request, folder):
                    response = self.transmit(request, folder)
                    if name == "response_id":
                        response["attempt_id"] = ROWS[1].attempt_id
                    elif name == "response_key":
                        response["key"] = self.requests[1]["key"]
                    elif name == "response_hash":
                        response["request_sha256"] = "0" * 64
                    else:
                        (folder / "export/export-receipt.json").write_bytes(b"{}")
                    return response

                with self.assertRaisesRegex(journal.JournalError, "response identity|response request digest|unmatched export"):
                    self.advance(12, transmit=foreign)
                self.assert_reserved_only(0)

    def test_corruption_after_confirmation_blocks_next_attempt(self):
        for target in ("registry.json", "ledger.jsonl", "reservation.json", "response.json", "confirmation.json",
                       "export/evidence.tar.gz", "export/export-receipt.json"):
            with self.subTest(target=target):
                self.root = self.path / target.split("/")[-1]
                self.advance(1)
                base = self.root if target in {"registry.json", "ledger.jsonl"} else self.root / ROWS[0].attempt_id
                path = base / target
                original = path.read_bytes()
                path.write_bytes(b"!" + original[1:])
                with self.assertRaises(journal.JournalError):
                    self.advance(12)
                self.assertFalse((self.root / ROWS[1].attempt_id).exists())
                self.assertTrue(list((self.root / "refusals").glob("*.json")))
        self.assertEqual(self.sent, [ROWS[0].attempt_id] * 7)

    def test_missing_attempt_folder_cannot_release_key(self):
        self.advance(1)
        (self.root / ROWS[0].attempt_id).rename(self.path / "removed-from-journal")
        with self.assertRaisesRegex(journal.JournalError, "incomplete journal entries"):
            self.advance(12)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])

    def test_extra_future_attempt_directory_blocks_current_attempt(self):
        self.advance(1)
        (self.root / ROWS[2].attempt_id).mkdir()
        with self.assertRaisesRegex(journal.JournalError, "extra"):
            self.advance(12)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])

    def test_foreign_hard_link_refused(self):
        foreign = self.path / "original-receipt.json"
        original_info = journal._safe_info
        mocked_receipt = None

        def link_info(path):
            info = original_info(path)
            if path == mocked_receipt:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=2, st_size=info.st_size)
            return info

        def linked(request, folder):
            nonlocal mocked_receipt
            response = self.transmit(request, folder)
            receipt = folder / "export/export-receipt.json"
            receipt.rename(foreign)
            try:
                os.link(foreign, receipt)
            except PermissionError as error:
                # The Windows workspace sandbox can prohibit creating hard links.
                mocked_receipt = receipt
                receipt.write_bytes(foreign.read_bytes())
                (self.path / "link-fixture.txt").write_text(str(error), encoding="utf-8")
            return response

        with patch.object(journal, "_safe_info", link_info):
            with self.assertRaisesRegex(journal.JournalError, "foreign or non-regular file"):
                self.advance(12, transmit=linked)
        self.assert_reserved_only(0)
        self.assertTrue(foreign.is_file())

    def test_partial_confirmation_cannot_advance(self):
        def inject(request, folder, response):
            (folder / "confirmation.json").write_bytes(b'{"partial":')
            return {"passed": True}

        with self.assertRaisesRegex(journal.JournalError, "extra .*confirmation.json"):
            self.advance(12, validate=inject)
        with self.assertRaisesRegex(journal.JournalError, "unresolved reservation"):
            self.advance(12)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])

    def test_validation_must_pass_and_preserve_evidence(self):
        for name in ("explicit-failure", "changed-evidence"):
            with self.subTest(name=name):
                self.root = self.path / name

                def invalid(request, folder, response):
                    metrics = self.validate(request, folder, response)
                    if name == "explicit-failure":
                        return {**metrics, "passed": False}
                    (folder / "export/evidence.tar.gz").write_bytes(b"changed")
                    return metrics

                with self.assertRaisesRegex(journal.JournalError, "did not pass|evidence changed"):
                    self.advance(12, validate=invalid)
                self.assert_reserved_only(0)

    def test_resume_revalidates_metrics_with_no_dispatch_on_mismatch(self):
        self.advance(1)

        def changed_metrics(request, folder, response):
            return {**self.validate(request, folder, response), "unexpected_metric": 123}

        with self.assertRaisesRegex(journal.JournalError, "validation metrics changed"):
            self.advance(12, validate=changed_metrics)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])

    def test_second_process_is_refused_while_transport_holds_lock(self):
        input_path = self.path / "requests.json"
        input_path.write_bytes(matrix.json_bytes(self.requests))

        def concurrent(request, folder):
            script = """
import json, sys
from pathlib import Path
from c4_177a.journal import advance, JournalError
def forbidden(*args):
    raise RuntimeError("transport or validator was called")
try:
    advance(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes()), 12, forbidden, forbidden)
except JournalError as error:
    print(error)
    if "already locked" in str(error):
        sys.exit(0)
sys.exit(1)
"""
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script, str(self.root), str(input_path)],
                cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True, timeout=15,
            )
            (self.path / "contender-stdout.txt").write_text(completed.stdout, encoding="utf-8")
            (self.path / "contender-stderr.txt").write_text(completed.stderr, encoding="utf-8")
            self.assertEqual(completed.returncode, 0)
            return self.transmit(request, folder)

        self.advance(1, transmit=concurrent)
        self.assertEqual(self.sent, [ROWS[0].attempt_id])
        self.assertEqual(len(self.advance(2)), 2)


class DecisionModel(Artifacts):
    def test_equal_and_one_ns_over_on_all_pairs_and_arms(self):
        comparisons = []
        for position in range(4, len(ROWS), 2):
            b_row, e_row = sorted(ROWS[position:position + 2], key=lambda row: row.policy)
            for arm in "AB":
                for increment in (0, 1):
                    with self.subTest(size=b_row.payload_bytes, order=b_row.order, arm=arm, increment=increment):
                        count = b_row.order.count(arm) * b_row.operations_per_block
                        baseline = {letter: {"all": {"count": count, "schedule_ns": 1000}} for letter in "AB"}
                        experiment = {letter: {"all": {"count": count, "schedule_ns": 1050}} for letter in "AB"}
                        experiment[arm]["all"]["schedule_ns"] += increment
                        result = matrix.compare_pair(b_row, baseline, e_row, experiment)
                        self.assertEqual(result["passed"], increment == 0)
                        self.assertEqual(result["arms"][arm]["passed"], increment == 0)
                        self.assertTrue(result["arms"]["B" if arm == "A" else "A"]["passed"])
                        comparisons.append(dict(tested_arm=arm, increment_ns=increment, comparison=result))
        matrix.save(self.path / "comparisons.json", comparisons)
        self.assertEqual(len(comparisons), 16)

    def test_regression_withholds_only_later_pairs_of_its_size(self):
        for size in (128, 4096):
            with self.subTest(size=size):
                model = matrix.Journal(self.path / str(size))
                while model.position < len(ROWS):
                    row = ROWS[model.position]
                    key = f"model:{row.attempt_id}"
                    request_sha = model.prepare(row.attempt_id, matrix.expected_inputs(row), key)
                    bound = 1050 if row.policy == "E" else 1000
                    over = int(row.policy == "E" and row.phase == "full" and row.replicate == 1
                               and row.payload_bytes == size)
                    reply = matrix.example_reply(row, key, request_sha, bound + over, bound)
                    model.record(row.attempt_id, key, reply)
                outcome = model.snapshot()
                matrix.save(model.path / "outcome.json", outcome)
                for row, attempt in zip(ROWS, outcome["attempts"], strict=True):
                    withheld = row.phase == "full" and row.replicate == 2 and row.payload_bytes == size
                    self.assertEqual(attempt["status"], "unissued" if withheld else "confirmed_model")
                    self.assertEqual((model.path / "reserved" / f"{row.attempt_id}.json").exists(), not withheld)
                self.assertEqual(sorted(pair["passed"] for pair in outcome["comparisons"]), [False, True, True])

    def test_technical_loss_withholds_all_later_pairs(self):
        model = matrix.Journal(self.path / "technical")
        for row in ROWS[:7]:
            key = f"model:{row.attempt_id}"
            request_sha = model.prepare(row.attempt_id, matrix.expected_inputs(row), key)
            reply = None if row == ROWS[6] else matrix.example_reply(row, key, request_sha)
            model.record(row.attempt_id, key, reply)
        outcome = model.snapshot()
        matrix.save(model.path / "outcome.json", outcome)
        self.assertEqual([attempt["status"] for attempt in outcome["attempts"]],
                         ["confirmed_model"] * 6 + ["uncertain"] + ["unissued"] * 5)
        with self.assertRaisesRegex(ValueError, "unresolved attempt"):
            row = ROWS[7]
            model.prepare(row.attempt_id, matrix.expected_inputs(row), f"model:{row.attempt_id}")
        self.assertTrue(all(not (model.path / "reserved" / f"{row.attempt_id}.json").exists() for row in ROWS[7:]))


if __name__ == "__main__":
    unittest.main()
