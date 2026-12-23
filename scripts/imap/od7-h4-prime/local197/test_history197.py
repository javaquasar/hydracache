"""Controls for the §197 reader of archived scheduler snapshots."""
import unittest

from history197 import compare, parse_tasks, summarize


def row(tid, running=0, wait=0, slot=0):
    return [slot, tid, "hydracache-grid", 2, [2], running, wait, running, running, running]


def sweep(begin, end, rows):
    return dict(begin=begin, end=end, tasks=rows)


class HistoryReader(unittest.TestCase):
    def test_scored_interior_with_clock_and_count_bounds(self):
        points = [sweep(1,10,[row(15)]), sweep(20,25,[row(15,100,50)])]
        result = summarize(points, [1,9,10,19,20,24,25])
        one = result["groups"]["slot0_grid"]
        self.assertEqual(result["duration_bounds_ns"], [10,24])
        self.assertEqual(result["completed_gets_bounds"], [2,6])
        self.assertEqual(result["completed_gets"], 4)
        self.assertEqual(one["delta"]["runtime_ns"], 100)
        self.assertEqual(one["delta"]["wait_ns"], 50)
        self.assertEqual(one["tasks_with_increase"]["wait_ns"], 1)
        self.assertEqual(one["cpu_us_per_completed_get"], 100/1000/4)
        self.assertEqual(one["cpu_us_per_completed_get_bounds"], [100/1000/6,100/1000/2])

    def test_loss_then_reappearance_invalidates_group_sum(self):
        points = [sweep(1,2,[row(15)]), sweep(3,4,[]), sweep(5,6,[row(15,10,3)])]
        result = summarize(points, [2,3,4,5])["groups"]["slot0_grid"]
        self.assertEqual(result["stable_tids"], 0)
        self.assertEqual(result["seen_tids"], 1)
        self.assertFalse(result["same_observed_roster"])
        self.assertNotIn("delta", result)

    def test_endpoints_can_mask_sampled_reset(self):
        points = [sweep(1,2,[row(15)]), sweep(3,4,[row(15,20,10)]), sweep(5,6,[row(15,12,8)])]
        with self.assertRaisesRegex(ValueError, "backwards"):
            summarize(points, [2,3,4,5])

    def test_zero_counter_records_no_positive_evidence(self):
        points = [sweep(1,2,[row(15)]), sweep(3,6,[row(15,20)])]
        result = summarize(points, [2,3,4,5])["groups"]["slot0_grid"]
        self.assertEqual(result["delta"]["wait_ns"], 0)
        self.assertEqual(result["tasks_with_increase"]["wait_ns"], 0)
        self.assertEqual(result["tasks_with_increase"]["runtime_ns"], 1)

    def test_duplicate_identity_and_affinity_change(self):
        with self.assertRaisesRegex(ValueError, "duplicate TID"):
            parse_tasks(sweep(1,2,[row(15),row(15,slot=1)]))
        first = row(15)
        last = row(15,10,5)
        last[4] = [3]
        with self.assertRaisesRegex(ValueError, "affinity changed"):
            compare(first,last)

    def test_mixed_sweep_order_and_bad_units(self):
        with self.assertRaisesRegex(ValueError, "overlap"):
            summarize([sweep(2,4, [row(15)]), sweep(3,5,[row(15)])], [3,4])
        bad = row(15)
        bad[6] = 3.9
        with self.assertRaisesRegex(ValueError, "invalid task fields"):
            parse_tasks(sweep(1,2,[bad]))


if __name__ == "__main__":
    unittest.main()

