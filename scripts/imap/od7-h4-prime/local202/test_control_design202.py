"""Constructed records only. No timing loops or PMU access."""
import unittest
from control_design202 import CPU, SIZES, assess, design


class ProposedControls(unittest.TestCase):
    def setUp(self):
        self.binary = "a"*64
        self.expected = dict(zip(SIZES, [1, 2, 3]))
        self.rows = []
        for ref in design()["rows"]:
            n = ref["iterations"]
            group = None if ref["arm"] == "A" else dict(scope="user", enabled_ns=30+n, running_ns=30+n,
                                                       enable_ack_ns=90, disable_request_ns=160+n,
                                                       instructions=10+3*n, cycles=20+5*n)
            self.rows.append(dict(ref, binary_sha256=self.binary, cpu_mask=[CPU], result=self.expected[n],
                                  group=group, work_start_ns=100, work_finish_ns=150+n, work_cpu_ns=30+n,
                                  cpu_ns=100+n, wall_ns=200+n))

    def test_scoped_model(self):
        self.assertEqual(len(self.rows), 24)
        outcome = assess(self.rows, self.expected, self.binary)
        self.assertTrue(outcome["within_overhead"])
        self.assertEqual(outcome["scope"], "user")
        self.assertFalse(outcome["release_eligible"])

    def test_bad_receipts(self):
        for key, value in (("result", -1), ("cpu_mask", [3]), ("index", 5), ("binary_sha256", "x"),
                           ("group", None), ("cpu_ns", 0)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                assess([self.rows[0], dict(self.rows[1], **{key: value}), *self.rows[2:]], self.expected, self.binary)
        for key, value in (("scope", "all"), ("enabled_ns", 9), ("running_ns", 0),
                           ("cycles", 0), ("instructions", 1_000_000_000)):
            row = self.rows[5]
            with self.subTest(key=key), self.assertRaises(ValueError):
                assess([*self.rows[:5], dict(row, group=dict(row["group"], **{key: value})),
                        *self.rows[6:]], self.expected, self.binary)

    def test_frozen_cycles_or_brief_group(self):
        for delta in (dict(cycles=300), dict(enabled_ns=10, running_ns=10),
                      dict(enable_ack_ns=101), dict(disable_request_ns=110)):
            changed = [dict(r, group=dict(r["group"], **delta)) if r["group"] else r for r in self.rows]
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                assess(changed, self.expected, self.binary)

    def test_coverage_threshold(self):
        for elapsed in (97, 98):
            changed = [dict(r, work_cpu_ns=100, group=dict(r["group"], enabled_ns=elapsed,
                       running_ns=elapsed)) if r["group"] and r["iterations"] else r for r in self.rows]
            if elapsed == 97:
                with self.assertRaisesRegex(ValueError, "insufficient coverage"):
                    assess(changed, self.expected, self.binary)
            else:
                self.assertTrue(assess(changed, self.expected, self.binary)["within_overhead"])

    def test_cost_threshold(self):
        for rate in (102, 103):
            rows = [dict(r, wall_ns=rate*1_000_000 if r["arm"] == "B" else 100_000_000) for r in self.rows]
            self.assertEqual(assess(rows, self.expected, self.binary)["within_overhead"], rate == 102)
        with self.assertRaises(ValueError):
            assess(self.rows[:-1], self.expected, self.binary)
