from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

import matrix as m


class C4MatrixTest(unittest.TestCase):
    def setUp(self):
        developer = m.SECTION / "section-177/developer"
        developer.mkdir(parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=developer, prefix="test-matrix-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.journal = m.Journal(self.root / "journal")
        self.rows = m.roster()

    def prepare(self, row, key=None):
        key = key or row.attempt_id
        sha = self.journal.prepare(row.attempt_id, m.expected_inputs(row), key)
        return m.example_reply(row, key, sha)

    def test_roster_and_denominators(self):
        self.assertEqual([row.attempt_id for row in self.rows], [
            "cal-c4-b-128-1", "cal-c4-e-128-1", "cal-c4-e-4096-1", "cal-c4-b-4096-1",
            "full-c4-b-128-1", "full-c4-e-128-1", "full-c4-e-4096-1", "full-c4-b-4096-1",
            "full-c4-b-4096-2", "full-c4-e-4096-2", "full-c4-e-128-2", "full-c4-b-128-2",
        ])
        for index, row in enumerate(self.rows):
            self.assertEqual(row.ordinal, index)
            self.assertEqual(row.order, ("ABBA", "ABBABAAB", "BAABABBA")[index // 4])
            self.assertEqual(row.order.count("A") * row.operations_per_block, 2048 if index < 4 else 49152)
            self.assertEqual(row.warmup_operations, 271 if index < 4 else 1024)
        self.assertEqual(m.verify_s2(), dict(m.S2_PINS))

    def test_only_same_arm_all_gets_schedule_p99_gates(self):
        summary = {arm: {role: dict(count=49152, schedule_ns=1000, sdk_ns=1)
                         for role in ("all", "leader", "f0", "f1")} for arm in "AB"}
        b, e = self.rows[4:6]
        candidate = deepcopy(summary)
        candidate["A"]["all"]["schedule_ns"] = 1050
        candidate["B"]["all"]["schedule_ns"] = 900
        for arm in "AB":
            candidate[arm]["all"]["sdk_ns"] = 800
            candidate[arm]["f0"]["schedule_ns"] = 2000
        result = m.compare_pair(b, summary, e, candidate)
        self.assertTrue(result["passed"])
        self.assertEqual(result["arms"]["A"]["bound_ns"], 1050)
        candidate["A"]["all"]["schedule_ns"] += 1
        result = m.compare_pair(b, summary, e, candidate)
        self.assertFalse(result["arms"]["A"]["passed"])
        self.assertTrue(result["arms"]["B"]["passed"])
        candidate["A"]["all"]["schedule_ns"] = 0
        with self.assertRaisesRegex(ValueError, "p99"):
            m.compare_pair(b, summary, e, candidate)
        for foreign in (self.rows[1], self.rows[6], self.rows[10]):
            with self.subTest(foreign=foreign), self.assertRaisesRegex(ValueError, "unmatched"):
                m.compare_pair(b, summary, foreign, summary)

    def test_nearest_rank_on_complete_measurement_excludes_warmup(self):
        row = self.rows[0]
        reply = self.prepare(row)
        self.assertEqual(m.p99(list(range(1, 101))), 99)
        self.assertEqual(m.p99(list(range(1, 102))), 100)
        blocks = list(reply.blocks)
        blocks[0] = replace(blocks[0], gets=tuple(
            replace(g, from_schedule_ns=5000) for g in blocks[0].gets))
        groups = m.ranks(row, blocks)
        self.assertEqual(groups["A"]["all"], dict(count=2048, schedule_ns=1000, sdk_ns=980))
        self.assertEqual(groups["A"]["f0"]["count"], 512)

    def test_partial_and_substituted_blocks_are_technical_errors(self):
        row = self.rows[0]
        reply = self.prepare(row)
        block = reply.blocks[1]
        for invalid, reason in (
            (replace(block, gets=block.gets[:-1]), "truncated"),
            (replace(block, gets=(block.gets[1], *block.gets[1:])), "duplicate GET ID"),
            (replace(block, gets=(replace(block.gets[0], value_bytes=4096), *block.gets[1:])), "GET value"),
            (replace(block, gets=(replace(block.gets[0], role="f1"), *block.gets[1:])), "owner role"),
            (replace(block, arm="B"), "substituted block"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                m.ranks(row, (reply.blocks[0], invalid, *reply.blocks[2:]))
        with self.assertRaisesRegex(ValueError, "incomplete block"):
            self.journal.record(row.attempt_id, reply.key, replace(reply, blocks=reply.blocks[:-1]))
        self.assertTrue(self.journal.snapshot()["technical_stop"])
        with self.assertRaisesRegex(ValueError, "blocks the series"):
            self.prepare(self.rows[2])

    def test_inputs_before_reservation_are_frozen(self):
        row = self.rows[0]
        for field, corrupt in (("sensors", "on"), ("s2", {}), ("transport", "other"),
                               ("leader_slot", 1), ("reactor_cpus", [0, 1, 2]),
                               ("sdk_marks", True), ("order_source", "cap4"),
                               ("quickack_value", True), ("stand_issue_allowed", True)):
            path = self.root / field
            journal = m.Journal(path)
            inputs = m.expected_inputs(row)
            inputs[field] = corrupt
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "registration"):
                journal.prepare(row.attempt_id, inputs, row.attempt_id)
            self.assertFalse(list((path / "reserved").iterdir()))
            self.assertTrue(list((path / "technical-stop").iterdir()))

    def test_lost_answer_keeps_reservation_and_refuses_retry(self):
        row = self.rows[0]
        reply = self.prepare(row)
        reserved = self.journal.path / "reserved" / f"{row.attempt_id}.json"
        self.assertEqual(m.digest(reserved.read_bytes()), reply.request_sha256)
        self.assertEqual(json.loads(reserved.read_bytes())["key"], reply.key)
        self.assertEqual(self.journal.snapshot()["attempts"][0]["status"], "uncertain")
        with self.assertRaisesRegex(ValueError, "unresolved attempt"):
            self.prepare(self.rows[1])
        self.journal.record(row.attempt_id, reply.key, None)
        self.assertTrue(reserved.exists())
        self.assertFalse(list((self.journal.path / "confirmed").iterdir()))
        self.assertEqual([r["status"] for r in self.journal.snapshot()["attempts"]],
                         ["uncertain"] + ["unissued"] * 11)
        with self.assertRaisesRegex(ValueError, "unresolved attempt"):
            self.prepare(row)
        with self.assertRaisesRegex(FileExistsError, "exists"):
            m.Journal(self.journal.path)

    def test_response_cannot_substitute_identity_or_inputs(self):
        row = self.rows[0]
        for field, corrupt in (("attempt_id", self.rows[1].attempt_id), ("request_sha256", "0" * 64),
                               ("key", "different"), ("inputs", {})):
            journal = m.Journal(self.root / field)
            key = row.attempt_id
            reply = m.example_reply(row, key, journal.prepare(row.attempt_id, m.expected_inputs(row), key))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "response"):
                journal.record(row.attempt_id, key, replace(reply, **{field: corrupt}))
            self.assertFalse(list((journal.path / "confirmed").iterdir()))

    def test_closed_key_and_confirmed_receipt_cannot_be_reused(self):
        row = self.rows[0]
        reply = self.prepare(row, key="once")
        self.journal.record(row.attempt_id, reply.key, reply)
        with self.assertRaisesRegex(ValueError, "reused"):
            self.prepare(self.rows[1], key="once")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.prepare(row)
        with self.assertRaisesRegex(ValueError, "no pending"):
            self.journal.record(row.attempt_id, reply.key, reply)

    def test_truncated_reservation_cannot_confirm_response(self):
        row = self.rows[0]
        reply = self.prepare(row)
        reserved = self.journal.path / "reserved" / f"{row.attempt_id}.json"
        reserved.write_bytes(reserved.read_bytes()[:-1])
        with self.assertRaisesRegex(ValueError, "reservation digest"):
            self.journal.record(row.attempt_id, reply.key, reply)
        self.assertFalse(list((self.journal.path / "confirmed").iterdir()))
        with self.assertRaisesRegex(ValueError, "unresolved attempt"):
            self.prepare(self.rows[1])

    def test_regression_only_withholds_remaining_positions_of_its_size(self):
        for row in self.rows:
            if row.ordinal != self.journal.position:
                continue
            key = row.attempt_id
            sha = self.journal.prepare(row.attempt_id, m.expected_inputs(row), key)
            ns = 1051 if row.ordinal == 5 else 1000
            reply = m.example_reply(row, key, sha, ns, 1000)
            self.journal.record(row.attempt_id, key, reply)
        summary = self.journal.snapshot()
        self.assertEqual(self.journal.position, 12)
        self.assertEqual([r["status"] for r in summary["attempts"]],
                         ["confirmed_model"] * 10 + ["unissued"] * 2)
        self.assertEqual([c["passed"] for c in summary["comparisons"]], [False, True, True])
        self.assertFalse(summary["stand_issue_allowed"])
        for row in self.rows[10:]:
            self.assertFalse((self.journal.path / "reserved" / f"{row.attempt_id}.json").exists())


if __name__ == "__main__":
    unittest.main()
