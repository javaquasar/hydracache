from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import linux_rows as target


PLAN_SHA = "1" * 64


def fixture(slots, starts, replies):
    rows = []
    for i, (slot, start, reply) in enumerate(zip(slots, starts, replies)):
        rows.append(dict(id=i, owner_slot=slot, endpoint_slot=slot, issue=None, restore=None,
                         scheduled_ns=i, released_ns=i, primary=dict(start_ns=start, reply_ns=reply, issue=None)))
    return dict(index=2, arm="A", generator="linux", passed=True, marked=False,
                server_marks=None, server_off={"Ok": {"unchanged": True}}, write_counters_unchanged=True,
                plan_sha256=PLAN_SHA, measurement=dict(passed=True, transport=None, stop_reason=None,
                                                        phase=dict(planned=len(rows), attempts=rows)))


class LinuxRows(unittest.TestCase):
    def reduce(self, slots, starts, replies):
        return target.reduce_block(fixture(slots, starts, replies), slots, 2, "A", PLAN_SHA)

    def test_planned_and_actual_overlap_agree_when_in_order(self):
        rows, order = self.reduce([1, 1, 2, 1], [10, 20, 25, 30], [40, 30, 55, 60])
        self.assertEqual([r.pending_by_id for r in rows], [False, True, False, True])
        self.assertEqual([r.pending_by_start for r in rows], [False, True, False, True])
        self.assertEqual([r.planned_next_id for r in rows], [1, 3, None, None])
        self.assertEqual([r.streak for r in rows], [1, 2, 1, 1])
        self.assertEqual(order["successor_mismatches"], 0)

    def test_reordered_sdk_uses_only_strictly_earlier_starts(self):
        rows, order = self.reduce([0, 0, 0, 1], [50, 20, 40, 45], [80, 35, 90, 55])
        self.assertEqual([r.pending_by_id for r in rows[:3]], [False, True, True])
        self.assertEqual([r.pending_by_start for r in rows[:3]], [True, False, False])
        self.assertEqual([r.sdk_next_id for r in rows], [None, 2, 0, None])
        self.assertEqual(order["adjacent_start_regressions"], 1)
        self.assertEqual(order["strict_start_inversions"], 3)
        self.assertEqual(order["ids_outside_actual_start_rank_interval"], 4)
        self.assertEqual(order["successor_mismatches"], 2)

    def test_equal_sdk_start_times_do_not_imply_overlap_or_successor(self):
        rows, order = self.reduce([0, 0, 0, 0], [10, 10, 30, 50], [40, 20, 45, 70])
        self.assertEqual([r.pending_by_start for r in rows], [False, False, True, False])
        self.assertEqual([r.pending_by_id for r in rows], [False, True, True, False])
        self.assertEqual(order["ids_with_tied_start_ns"], 2)
        self.assertEqual(order["ids_outside_actual_start_rank_interval"], 0)
        self.assertEqual(order["successor_ambiguous"], 2)
        self.assertEqual(order["strict_start_inversions"], 0)

    def test_planned_distance_fit_keeps_mismatch(self):
        rows = [target.Sample(i, 0, i, i+10, i+10+y, 1, i+x, i+x+1 if i==0 else i+x)
                for i, (x, y) in enumerate([(2, 30), (3, 40), (4, 50)])]
        rows.append(target.Sample(3, 0, 3, 15, 30, 1))
        fit = target.ols_tail(rows, "reply_from_sdk")
        self.assertEqual((fit["tail_count"], fit["n"], fit["no_next"], fit["successor_mismatches"]), (4, 3, 1, 1))
        self.assertEqual((fit["slope_ns_per_slot"], fit["intercept_ns"], fit["r_squared"]), (10, 10, 1))
        self.assertIsNone(target.ols_tail([rows[0]], "reply_from_sdk")["slope_ns_per_slot"])

    def test_external_witness_rejects_changed_crosscheck(self):
        logs = target.ctl.ROOT / "target/od7-pipeline-075/section-175/developer"
        with TemporaryDirectory(dir=logs) as temp:
            path = Path(temp)
            target.ctl._write(path / "passport.json", {"attempt": {}})
            target.ctl._write(path / "crosscheck.json", {"changed": True})
            target.ctl._write(path / "witness.json", {"sha256": "0"*64})
            with self.assertRaisesRegex(ValueError, "crosscheck SHA differs"):
                target._check_input(path)

    def test_independent_p99_binds_each_follower(self):
        rows, summary = self.reduce([0, 1, 2], [10, 20, 30], [40, 50, 60])
        n = dict(all=3, follower_slot_0=1, follower_slot_1=1)
        ranks = {pop:{target.CLOCKS[0]:ns, target.CLOCKS[1]:30}
                 for pop, ns in zip(n, (58,40,49))}
        ind = dict(ranks={"A":ranks}, rank_denominators={"A":n})
        self.assertEqual(target._summarize(rows, {0:summary}, ind, "A")["clocks"][target.CLOCKS[1]]["p99_ns"], 30)
        ranks["follower_slot_1"][target.CLOCKS[0]] += 1
        with self.assertRaisesRegex(ValueError, "p99 differs"):
            target._summarize(rows, {0:summary}, ind, "A")

    def test_nearest_rank_keeps_ties_out_of_tail(self):
        req = [target.Sample(i, 0, i, i, i+ns, 1) for i, ns in enumerate([20]*99+[30])]
        group = target._group(req, "reply_from_schedule", 20, with_streaks=True)
        self.assertEqual((group["p99_rank"], group["p99_ns"], group["count_strictly_above_global_p99"]), (99,20,1))
        self.assertEqual(group["streaks"]["5+"]["n"], 0)
        self.assertIsNone(group["streaks"]["5+"]["p99_ns"])
        self.assertEqual(group["rest"]["n"], 99)

    def test_returns_to_same_slot_reset_streak(self):
        slots = [0]*6 + [1, 0]
        rows, _ = self.reduce(slots, list(range(10,18)), list(range(20,28)))
        self.assertEqual([r.streak for r in rows], [1,2,3,4,5,6,1,1])
        self.assertEqual([r.id for r in target._streak(rows, 5)], [4,5])

    def test_rejects_bad_owner_clock_mark_and_plan_pin(self):
        base = fixture([1, 2], [10,20], [30,40])
        variants = [dict(base, marked=True), dict(base, plan_sha256="0"*64)]
        for field, value in (("released_ns", 30), ("endpoint_slot", 2), ("id", 1)):
            block = deepcopy(base)
            block["measurement"]["phase"]["attempts"][0][field] = value
            variants.append(block)
        for block in variants:
            with self.assertRaises(ValueError):
                target.reduce_block(block, [1,2], 2, "A", PLAN_SHA)


if __name__ == "__main__":
    unittest.main()
