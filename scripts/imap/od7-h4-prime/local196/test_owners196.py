"""Checks for §196 matching, scored boundaries and rank reweighting."""
import unittest

from owners196 import LOWER, UPPER, Sample, compare, parse_block, quantile, weighted_p99


class Owners196Test(unittest.TestCase):
    def test_scored_boundaries_and_preceding_warm_owner(self):
        plan = {"slots": [{"id": i, "owner": 2, "endpoint": 2} for i in range(3)]}
        previous = 0
        attempts = []
        for i, done in enumerate((LOWER - 1, LOWER, UPPER)):
            attempts.append(dict(id=i, owner_slot=2, endpoint_slot=2,
                                 scheduled_ns=previous, permit_ns=previous,
                                 done_ns=done, issue=None, restore=None,
                                 primary=dict(start_ns=previous, reply_ns=done, issue=None)))
            previous = done
        phase = {"mode": "closed", "in_flight_limit": 1,
                 "measurement": {"ledger": {"attempts": attempts}}}
        self.assertEqual(parse_block(phase, plan), {1: Sample(2, 2, 2, 0, 1, 1)})
        attempts.pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            parse_block(phase, plan)

    def test_rejects_different_previous_slot_or_run(self):
        row = Sample(2, 1, 1, 10, 100, 110)
        for previous, run in ((0, 1), (1, 2)):
            with self.assertRaisesRegex(ValueError, "history differs"):
                compare({11: row}, {11: row._replace(previous=previous, run_length=run)}, 2)

    def test_rank_and_weighted_mix(self):
        low = Sample(2, 1, 1, 0, 100, 100)
        high = Sample(0, 1, 1, 0, 900, 900)
        self.assertEqual(quantile(range(1, 101), 99), 99)
        self.assertEqual(weighted_p99([low, high], {(2, 1, 1): 100, (0, 1, 1): 1}), 100)

    def test_independent_p99_and_paired_delta(self):
        a = {1: Sample(2, 1, 1, 0, 100, 100), 2: Sample(0, 2, 1, 0, 900, 900)}
        b = {1: Sample(2, 1, 1, 0, 110, 110), 2: Sample(0, 2, 1, 0, 890, 890)}
        result = compare(a, b, 2)
        self.assertEqual(result["common"]["median_paired_delta_ns"], 0)
        self.assertEqual([x["p99_total_ns"] for x in result["common"]["arms"]], [900, 890])
        self.assertEqual(result["transition"]["2->0"]["median_paired_delta_ns"], -10)


if __name__ == "__main__":
    unittest.main()
