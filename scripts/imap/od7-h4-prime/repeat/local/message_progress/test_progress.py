"""Negative controls exercise actual §156 rows and synthetic receiver boundaries."""
import copy
from pathlib import Path
import unittest

from common import checked, inputs, stream
from inbound import candidate
from stages import matched, split


class Timing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        f = checked(inputs()["runs"][0]["ledger"])
        cls.rows = {}
        for r in stream(f):
            cls.rows.setdefault(r["role"], r)
            if not r["decisive_ack"]["same_context"]:
                cls.rows["shared"] = r

    def setUp(self):
        self.row = copy.deepcopy(self.rows["follower"])
        self.a, self.b = self.row["causal_path"][3:5]
        self.a["ns"], self.b["ns"] = 20, 100
        self.clocks = {self.a["pid"]: (0, 1), self.b["pid"]: (0, 2)}
        self.hit = (80, 72, (2, 8), 9, "a", (53, 55, 62), (10, 0, 40, 42), 0, 10)

    def test_exact_conservation_and_prefix(self):
        for r in self.rows.values():
            self.assertEqual(split(r)["owner_wait"], r["owner_wait"]["hi_ns"])
        self.assertEqual(split(self.rows["shared"])["later_context"], 1)

    def test_clock_shift_cancels(self):
        original = self.rows["follower"]
        ref = split(original)
        row = copy.deepcopy(original)
        for e in row["causal_path"]:
            if e["pid"] == row["leader_pid"]:
                e["ns"] += 700000000
        self.assertEqual(ref, split(row))

    def test_reject_crossed_ack(self):
        row = copy.deepcopy(self.rows["shared"])
        row["decisive_ack"]["context"] = row["context"]
        with self.assertRaisesRegex(ValueError, "context"):
            split(row)

    def test_reject_misrouted_response(self):
        row = copy.deepcopy(self.rows["follower"])
        row["causal_path"][10]["fields"][1] = "0"
        with self.assertRaisesRegex(ValueError, "endpoint"):
            split(row)

    def test_reject_clock_mismatch(self):
        row = copy.deepcopy(self.rows["follower"])
        for k, v in row["intervals"].items():
            if k.startswith("owner.http_send_submit:"):
                v["hi_ns"] += 2
        with self.assertRaisesRegex(ValueError, "uncancelled"):
            split(row)

    def test_epoch(self):
        row = copy.deepcopy(self.rows["follower"])
        row["causal_path"][3]["epoch"] += 1
        with self.assertRaisesRegex(ValueError, "epoch"):
            split(row)

    def test_no_donor_substitution(self):
        keys = {(0, i, 0 if i < 99 else 1): {"x": i} for i in range(100)}
        with self.assertRaisesRegex(ValueError, "controls"):
            list(matched(keys, "x"))

    def read(self, hits, packet=True):
        return candidate(self.a, self.b, self.clocks, {self.b["pid"]: hits}, set(), packet, [2], 0)

    def test_single_candidate_bounds(self):
        c = self.read([self.hit])
        self.assertEqual(c["reason"], "unique_candidate")
        self.assertEqual(c["intervals_ns"]["submit_to_loopback"], [19, 22])
        self.assertEqual(c["intervals_ns"]["waker_to_poll"], [10, 10])

    def test_packet_stop(self):
        c = self.read([self.hit], False)
        self.assertEqual(c["reason"], "mono_only")
        self.assertNotIn("loopback", c)
        self.assertNotIn("submit_to_loopback", c["intervals_ns"])

    def test_overlapping_clock_or_unproved_waker(self):
        self.clocks[self.a["pid"]] = (0, 24)
        self.assertEqual(self.read([self.hit])["reason"], "order_not_proved")
        self.assertEqual(self.read([self.hit[:5]+(None,)+self.hit[6:]])["reason"], "no_single_readiness_wake")

    def test_ambiguity(self):
        for hits in ([], [self.hit]*2):
            self.assertEqual(self.read(hits)["reason"], "multiple_or_no_reads")


if __name__ == "__main__":
    unittest.main()
