"""Synthetic tests only. No native code or PMU events."""
import json
import unittest

from control203 import consume, design, failure, gold, references, request, verdict
from test_verify203 import BINARY, TID, BOOT, receipt

CASE = dict(tid=TID, boot_id=BOOT, binary=BINARY)


def frame(ref):
    r = receipt()
    del r["binary_sha256"]
    r.update(ref)
    r["result"] = r["expected"] = gold(ref["iterations"])
    delta = ref["index"] * 3000
    for key in ("work_start_ns", "work_finish_ns", "outer_start_ns", "outer_finish_ns",
                "work_cpu_start_ns", "work_cpu_finish_ns", "outer_cpu_start_ns", "outer_cpu_finish_ns"):
        r[key] += delta
    for snap in ("before", "after"):
        for key in ("wall_ns", "thread_cpu_ns"):
            r[snap][key] += delta
    if ref["arm"] == "A":
        r["group"] = None
    else:
        g = r["group"]
        g["enable_ack_ns"] += delta
        g["disable_request_ns"] += delta
        g["instructions_id"] += delta
        g["cycles_id"] += delta
        g["read_ids"] = [g["instructions_id"], g["cycles_id"]]
        g["instructions"] += ref["iterations"]
        g["cycles"] += ref["iterations"]
        g["read_values"] = [g["instructions"], g["cycles"]]
        g["read_words"] = [2, g["enabled_ns"], g["running_ns"], g["instructions"],
                           g["instructions_id"], g["cycles"], g["cycles_id"]]
    return (json.dumps(r)+"\n").encode()


class ControlTests(unittest.TestCase):
    def test_schedule(self):
        plan = design()["rows"]
        self.assertEqual(list(references().values()), [1, 578414563784928001, 9062683424560928257])
        self.assertEqual(request(plan[1]), b"2 1 0 B 1\n")
        rows = []
        for ref in plan:
            consume(frame(ref), ref, CASE, rows)
        self.assertEqual(verdict(rows)["status"], "pass")
        with self.assertRaises(ValueError):
            verdict(rows[:-1])
        with self.assertRaises(ValueError):
            consume(frame(plan[0]), plan[1], CASE, [])

    def test_prefix(self):
        ref = design()["rows"][1]
        r = dict(json.loads(frame(ref)), status="error", errno=2, stage="open")
        raw = (json.dumps(r)+"\n").encode()
        with self.assertRaises(ValueError) as err:
            consume(raw, ref, CASE, [])
        self.assertEqual(failure(raw, err.exception)["errno"], 2)
        with self.assertRaisesRegex(ValueError, "truncated"):
            consume(raw[:-1], ref, CASE, [])
        with self.assertRaisesRegex(ValueError, "overlap"):
            consume(frame(ref), ref, CASE, [json.loads(frame(ref))])

    def test_reused_group(self):
        a, b = design()["rows"][1:3]
        rows = []
        consume(frame(a), a, CASE, rows)
        r = json.loads(frame(b))
        for field in ("read_ids", "instructions_id", "cycles_id"):
            r["group"][field] = rows[0]["group"][field]
        r["group"]["read_words"][4::2] = r["group"]["read_ids"]
        with self.assertRaisesRegex(ValueError, "reused IDs"):
            consume((json.dumps(r)+"\n").encode(), b, CASE, rows)

    def test_native_error_binding(self):
        from control203 import check_failure
        ref = design()["rows"][1]
        r = json.loads(frame(ref))
        r.update(status="error", errno=2, stage="perf_open_instructions",
                 result=None, work_start_ns=None, outer_start_ns=None, wall_ns=None)
        for k in ("instructions_fd", "cycles_fd", "instructions_id", "cycles_id", "read_bytes",
                  "instructions", "cycles", "enabled_ns", "running_ns"):
            r["group"][k] = None
        r["group"]["read_words"] = []
        check_failure(r, ref, CASE)
        for k, v in (("tid", 0), ("boot_id", "other"), ("errno", 0), ("result", 1), ("index", 3)):
            with self.assertRaises(ValueError):
                check_failure(dict(r, **{k: v}), ref, CASE)
