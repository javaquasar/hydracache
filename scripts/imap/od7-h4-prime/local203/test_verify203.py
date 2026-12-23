import copy
import json
import unittest

from verify203 import parse_jsonl, validate


BINARY = "a" * 64
TID = 207
BOOT = "069dd11b-321a-47b6-a270-1d640b931adb"
REF = {"index": 2, "repeat": 1, "iterations": 0, "arm": "B"}


def receipt():
    before = dict(wall_ns=100, thread_cpu_ns=200, user_us=0, system_us=0,
                  sched_run_ns=300, sched_wait_ns=400, sched_slices=20,
                  voluntary_csw=6, involuntary_csw=5, cpu=2, cpu_mask=[2])
    after = {**before, "wall_ns": 2000, "thread_cpu_ns": 1400, "user_us": 1,
             "sched_run_ns": 1400, "sched_wait_ns": 450}
    group = dict(scope="user", pid=0, cpu=-1, type=0, instructions_config=1,
                 cycles_config=0, exclude_user=False, exclude_kernel=True, exclude_hv=True,
                 read_format=15, read_nr=2, read_bytes=56, instructions_id=12, cycles_id=34,
                 instructions_fd=3, cycles_fd=4, read_words=[2, 480, 480, 790, 34, 1060, 12],
                 read_ids=[34, 12], read_values=[790, 1060], instructions=1060, cycles=790,
                 enabled_ns=480, running_ns=480, enable_ack_ns=210, disable_request_ns=710)
    return dict(REF, binary_sha256=BINARY, boot_id=BOOT, pid=TID, tid=TID, expected=1,
                result=1, schema_version=1, status="ok", stage=None, errno=0,
                before=before, after=after, outer_start_ns=190, outer_finish_ns=1100,
                outer_cpu_start_ns=250, outer_cpu_finish_ns=1100, cpu_ns=850, wall_ns=910,
                work_start_ns=220, work_finish_ns=700, work_cpu_start_ns=270,
                work_cpu_finish_ns=750, work_cpu_ns=480, cpu_mask=[2], group=group,
                monotonic_resolution_ns=1, thread_resolution_ns=1)


class Verify203Test(unittest.TestCase):
    def test_group_unordered_read(self):
        frame = (json.dumps(receipt()) + "\n").encode()
        validate(parse_jsonl(frame), REF, 1, BINARY, TID, BOOT)

    def test_a_and_missing_group(self):
        ref = dict(REF, index=1, arm="A")
        row = dict(receipt(), **ref)
        with self.assertRaisesRegex(ValueError, "contamination"):
            validate(row, ref, 1, BINARY, TID, BOOT)
        row["group"] = None
        validate(row, ref, 1, BINARY, TID, BOOT)
        del row["group"]
        with self.assertRaisesRegex(ValueError, "contamination"):
            validate(row, ref, 1, BINARY, TID, BOOT)

    def test_incomplete_or_ambiguous_frames(self):
        frames = (b"{}", b"{}\n{}\n", b'{"group":{"x":1,"x":2}}\n',
                  b'{"work_cpu_ns":NaN}\n', b'{"x":Infinity}\n', b"[]\n", b"{\n")
        for frame in frames:
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                parse_jsonl(frame)

    def test_error_prefix_surfaces_errno(self):
        row = dict(schema_version=1, status="error", stage="perf_open_leader", errno=2)
        with self.assertRaisesRegex(ValueError, "perf_open_leader.*errno=2"):
            validate(row, REF, 1, BINARY, TID, BOOT)

    def test_receipt_mutations(self):
        changes = (
            ((), "index", 3, "index"),
            ((), "iterations", True, "iterations"),
            ((), "result", 2, "result"),
            ((), "expected", 2, "expected"),
            ((), "tid", TID + 1, "tid"),
            ((), "pid", TID + 1, "pid"),
            ((), "boot_id", "another-boot", "boot_id"),
            ((), "binary_sha256", "0" * 64, "binary_sha256"),
            ((), "cpu_mask", [2, 5], "CPU mask"),
            ((), "monotonic_resolution_ns", 0, "monotonic_resolution_ns"),
            ((), "thread_resolution_ns", None, "thread_resolution_ns"),
            (("before",), "cpu", 3, "cpu"),
            (("after",), "cpu_mask", [0], "CPU mask"),
            (("after",), "sched_slices", 19, "nonmonotonic"),
            (("before",), "involuntary_csw", None, "involuntary_csw"),
            ((), "work_finish_ns", 1500, "wall fences"),
            ((), "work_cpu_finish_ns", 1300, "CPU fences"),
            ((), "work_cpu_ns", 481, "clock delta"),
            ((), "wall_ns", 911, "clock delta"),
            ((), "cpu_ns", 849, "clock delta"),
            ((), "group", None, "missing B group"),
            (("group",), "cpu", 2, "cpu"),
            (("group",), "pid", TID + 1, "pid"),
            (("group",), "scope", "all", "scope"),
            (("group",), "exclude_kernel", False, "exclude_kernel"),
            (("group",), "exclude_hv", 1, "exclude_hv"),
            (("group",), "cycles_config", 1, "cycles_config"),
            (("group",), "read_nr", 1, "read_nr"),
            (("group",), "read_bytes", 48, "read_bytes"),
            (("group",), "read_format", 7, "read_format"),
            (("group",), "cycles_fd", 3, "duplicate event fd"),
            (("group",), "read_words", [2, 480, 480, 790, 34, 1060, 13], "raw group words"),
            (("group",), "cycles_id", 12, "duplicate event ID"),
            (("group",), "read_ids", [34, 35], "event ID or value"),
            (("group",), "read_values", [1060, 790], "event ID or value"),
            (("group",), "instructions", 0, "instructions"),
            (("group",), "running_ns", 0, "running_ns"),
            (("group",), "running_ns", 479, "raw group words"),
            (("group",), "enable_ack_ns", 221, "group fences"),
            (("group",), "disable_request_ns", 699, "group fences"),
        )
        for path, key, value, reason in changes:
            row = receipt()
            obj = row
            for name in path:
                obj = obj[name]
            obj[key] = value
            with self.subTest(path=path, key=key, value=value), self.assertRaisesRegex(ValueError, reason):
                validate(row, REF, 1, BINARY, TID, BOOT)

    def test_exact_coverage_threshold(self):
        row = receipt()
        row["work_cpu_finish_ns"] = row["work_cpu_start_ns"] + 500
        row["work_cpu_ns"] = 500
        row["group"].update(running_ns=490, enabled_ns=490)
        row["group"]["read_words"][1:3] = [490, 490]
        validate(row, REF, 1, BINARY, TID, BOOT)
        below_threshold = copy.deepcopy(row)
        below_threshold["group"].update(running_ns=489, enabled_ns=489)
        below_threshold["group"]["read_words"][1:3] = [489, 489]
        with self.assertRaisesRegex(ValueError, "insufficient group coverage"):
            validate(below_threshold, REF, 1, BINARY, TID, BOOT)

    def test_self_consistent_multiplexed_read(self):
        row = receipt()
        row["group"].update(running_ns=479)
        row["group"]["read_words"][2] = 479
        with self.assertRaisesRegex(ValueError, "multiplexed"):
            validate(row, REF, 1, BINARY, TID, BOOT)
