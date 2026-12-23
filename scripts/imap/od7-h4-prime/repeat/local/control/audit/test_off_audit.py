from unittest import TestCase

from off_audit import compare, cpu_pass, rank_pass, stats, ticks


class OffAuditTest(TestCase):
    def test_exact_p99_rank(self):
        self.assertEqual(stats([9000, *range(1,100)]), 99)
        self.assertEqual(stats([9000, *range(1,99)]), 9000)

    def test_tolerance_is_inclusive(self):
        self.assertTrue(rank_pass(100, 105))
        self.assertTrue(rank_pass(100, 95))
        self.assertFalse(rank_pass(100, 106))
        self.assertFalse(rank_pass(100, 94))
        self.assertFalse(rank_pass(0, 0))
        self.assertTrue(cpu_pass(532, 568))
        self.assertFalse(cpu_pass(532, 569))
        self.assertFalse(cpu_pass(32, 0))

    def test_compares_like_arms_without_collapsing_them(self):
        plain = dict(ranks={"all":{"rank":{"a_ns":100,"b_ns":200}}},
                     cpu={"A":{"x":532},"B":{"x":1000}})
        probe = dict(ranks={"all":{"rank":{"a_ns":108,"b_ns":200}}},
                     cpu={"A":{"x":568},"B":{"x":1300}})
        row = compare(plain, probe)
        self.assertFalse(row["A"]["ranks"]["all/rank"]["passed"])
        self.assertTrue(row["B"]["ranks"]["all/rank"]["passed"])
        self.assertTrue(row["A"]["cpu_pass"])
        self.assertFalse(row["B"]["cpu_pass"])

    def test_cpu_uses_reports_at_three_boundaries(self):
        roles = [dict(role="generator",slot=None,pid=10)]
        roles.extend(dict(role="member",slot=i,pid=11+i) for i in range(3))
        data = {"resources": {}}
        for t, name in enumerate(("before","window_end","after")):
            data["resources"][name] = [dict(process=role,read_begin_mono_ns=t*100,
                                           read_end_mono_ns=t*100+10,
                                           usage={"Ok":dict(start_ticks=10+i,user_ticks=20+2*t,
                                                            system_ticks=10+3*t)})
                                         for i,role in enumerate(roles)]
        self.assertEqual(ticks(data,roles), {"generator/None":10,"member/0":10,"member/1":10,"member/2":10})
        data["resources"]["after"][1]["usage"]["Ok"]["start_ticks"] += 1
        with self.assertRaisesRegex(ValueError, "PID reuse"):
            ticks(data,roles)
