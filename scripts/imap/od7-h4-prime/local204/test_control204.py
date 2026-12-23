"""Synthetic exercise of the parent and offline reducer. No native execution."""
import json
import unittest

from analysis204 import records, summaries, ratio, SNAPS
from control204 import consume, design, gold, references, request, verdict
from test_verify204 import BOOT, BINARY, TID, VALUES, receipt
from verify204 import schedule

CASE = dict(tid=TID, boot_id=BOOT, binary=BINARY, resolution=[1, 1])


def frame(ref, shift=0):
    item = receipt(ref)
    del item["binary_sha256"]
    offset = 999_999_600+(ref["index"]-1)*3000+shift
    for key in ("work_start_ns", "work_finish_ns", "outer_start_ns", "outer_finish_ns",
                "work_cpu_start_ns", "work_cpu_finish_ns", "outer_cpu_start_ns", "outer_cpu_finish_ns"):
        item[key] += offset
    for snap in ("before", "after"):
        for key in ("wall_ns", "thread_cpu_ns"):
            item[snap][key] += offset
        for key in SNAPS:
            item[snap][key] += ref["index"]*2000
    return (json.dumps(item)+"\n").encode()


class TestControl(unittest.TestCase):
    def test_schedule_and_rollover(self):
        plan = design()["rows"]
        self.assertEqual(schedule(), plan)
        self.assertEqual(references(), VALUES)
        self.assertEqual(request(plan[1]), b"2 1 10000000 C 578414563784928001\n")
        rows = []
        for ref in plan:
            consume(frame(ref), ref, CASE, rows)
        self.assertEqual(verdict(rows)["status"], "complete")
        positions = records(rows)
        self.assertEqual(positions[0]["inner_wall"], 480)
        self.assertEqual(positions[1]["gap_before_outer_ns"], 2090)
        self.assertLess(rows[0]["work_start_ns"], 10**9)
        self.assertGreater(rows[0]["work_finish_ns"], 10**9)
        self.assertEqual(len(summaries(positions)[0]), 36)
        for contrast in summaries(positions)[1]:
            self.assertIsNone(contrast["corrected"])
        for method in (verdict, records):
            with self.assertRaises(ValueError):
                method(rows[:-1])

    def test_bad_neighbours(self):
        a, b = schedule()[:2]
        prefix = []
        consume(frame(a), a, CASE, prefix)
        for msg in (frame(b, -2000), frame(a), frame(b)[:-1]):
            with self.assertRaises(ValueError):
                consume(msg, b, CASE, prefix)
        with self.assertRaisesRegex(ValueError, "resolution"):
            consume(frame(b), b, dict(CASE, resolution=[2, 1]), prefix)
        row = json.loads(frame(b))
        row["before"]["sched_wait_ns"] = 0
        with self.assertRaisesRegex(ValueError, "regression"):
            consume((json.dumps(row)+"\n").encode(), b, CASE, prefix)
        self.assertEqual(len(prefix), 1)

    def test_medians(self):
        from analysis204 import METRICS
        self.assertIsNone(ratio(100, 8, 9))
        self.assertIsNone(ratio(100, 0))
        data = []
        for r in schedule():
            n = r["iterations"]//10_000_000
            value = (10, 110, 210)[n] + 30*(r["repeat"]-1)
            data.append(dict(half=r["repeat"], iterations=r["iterations"],
                             **{k: value*(i+1) for i, k in enumerate(METRICS)}))
        metrics, ratios = summaries(data)
        self.assertEqual(len(ratios), 8)
        for r in ratios:
            self.assertEqual(r["corrected"], 2)
            self.assertEqual(r["raw"], 210/110 if r["half"] == 1 else 240/140)
        self.assertEqual(metrics[-1]["median_ns_per_iter"], 900/20_000_000)
