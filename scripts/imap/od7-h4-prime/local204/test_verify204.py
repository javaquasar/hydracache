import copy
import json
import unittest

from verify204 import parse_jsonl, schedule, validate


BINARY = "a" * 64
TID = 207
BOOT = "069dd11b-321a-47b6-a270-1d640b931adb"
VALUES = {0: 1, 10_000_000: 578414563784928001, 20_000_000: 9062683424560928257}


def receipt(ref=None):
    if ref is None:
        ref = schedule()[0]
    before = dict(wall_ns=100, thread_cpu_ns=200, user_us=0, system_us=0,
                  sched_run_ns=300, sched_wait_ns=400, sched_slices=20,
                  voluntary_csw=6, involuntary_csw=5, cpu=2, cpu_mask=[2])
    after = {**before, "wall_ns": 2000, "thread_cpu_ns": 1400, "user_us": 1,
             "sched_run_ns": 1400, "sched_wait_ns": 450}
    expected = VALUES[ref["iterations"]]
    return dict(ref, binary_sha256=BINARY, boot_id=BOOT, pid=TID, tid=TID,
                expected=expected, result=expected, schema_version=204, status="ok",
                stage=None, errno=0, before=before, after=after, outer_start_ns=190,
                outer_finish_ns=1100, outer_cpu_start_ns=250, outer_cpu_finish_ns=1100,
                cpu_ns=850, wall_ns=910, work_start_ns=220, work_finish_ns=700,
                work_cpu_start_ns=270, work_cpu_finish_ns=750, work_cpu_ns=480,
                cpu_mask=[2], group=None, monotonic_resolution_ns=1, thread_resolution_ns=1)


class Verify204Test(unittest.TestCase):
    def validate(self, row, ref=None, expected=1):
        validate(row, ref if ref is not None else schedule()[0], expected, BINARY, TID, BOOT)

    def test_schedule_and_references(self):
        plan = schedule()
        order = [row["iterations"] // 10_000_000 for row in plan]
        first_half = [0, 1, 2, 1, 2, 0, 2, 0, 1, 0, 2, 1]
        self.assertEqual(order, first_half + first_half[::-1])
        self.assertEqual([row["repeat"] for row in plan], [1] * 12 + [2] * 12)
        for ref in plan:
            with self.subTest(index=ref["index"]):
                frame = (json.dumps(receipt(ref)) + "\n").encode()
                self.validate(parse_jsonl(frame), ref, VALUES[ref["iterations"]])

    def test_schedule_and_oracle_are_independent(self):
        ref = dict(schedule()[0], iterations=10_000_000)
        with self.assertRaisesRegex(ValueError, "iterations"):
            self.validate(receipt(ref), ref, VALUES[10_000_000])
        with self.assertRaisesRegex(ValueError, "caller result"):
            self.validate(dict(receipt(), expected=2, result=2), expected=2)
        with self.assertRaisesRegex(ValueError, "schedule"):
            self.validate(dict(receipt(), index=25))

    def test_invalid_framing(self):
        frames = (b"{}", b"{}\n{}\n", b'{"a":{"x":1,"x":2}}\n',
                  b'{"x":NaN}\n', b'{"x":Infinity}\n', b"[]\n", b"\xff\n")
        for frame in frames:
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                parse_jsonl(frame)

    def test_boundaries_and_errors(self):
        row = receipt()
        row["after"] = copy.deepcopy(row["before"])
        with self.assertRaisesRegex(ValueError, "wall fences"):
            self.validate(row)
        row = dict(receipt(), status="error", stage="before_schedstat", errno=2)
        with self.assertRaisesRegex(ValueError, "before_schedstat.*errno=2"):
            self.validate(row)
        row = receipt()
        row["work_finish_ns"] = row["work_start_ns"] + 50
        self.validate(row)  # Clock brackets differ. The measurements need not be equal.

    def test_changed_fields(self):
        cases = (
            (None, "schema_version", 1), (None, "repeat", 2),
            (None, "arm", "A"), (None, "iterations", False),
            (None, "result", 0), (None, "expected", True),
            (None, "tid", TID + 1), (None, "pid", TID + 1),
            (None, "boot_id", "wrong"), (None, "binary_sha256", "0" * 64),
            (None, "group", {}), (None, "cpu_mask", [1]),
            ("before", "cpu_mask", [2, 3]), ("after", "cpu", 0),
            (None, "outer_finish_ns", 2200), (None, "outer_cpu_finish_ns", 1401),
            (None, "work_start_ns", 700), (None, "work_cpu_start_ns", 750),
            (None, "cpu_ns", 851), (None, "wall_ns", 911),
            (None, "work_cpu_ns", 481), (None, "monotonic_resolution_ns", 0),
            (None, "thread_resolution_ns", False), ("after", "sched_wait_ns", 399),
            ("after", "voluntary_csw", 5), ("before", "system_us", None),
            ("after", "involuntary_csw", True), ("after", "sched_slices", None),
            ("after", "user_us", -1), ("before", "sched_run_ns", 1401),
        )
        for parent, key, value in cases:
            row = receipt()
            (row if parent is None else row[parent])[key] = value
            with self.subTest(parent=parent, key=key), self.assertRaises(ValueError):
                self.validate(row)
        for key in ("group", "after", "work_cpu_ns"):
            row = receipt()
            del row[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.validate(row)


if __name__ == "__main__":
    unittest.main()

