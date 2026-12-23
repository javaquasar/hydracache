"""Negative controls for joining D1 scheduler counters to a measured arm."""
from pathlib import Path
import tempfile
import unittest

import d1_compare


def write(root, name, data):
    import json
    (root / name).write_text(json.dumps(data), encoding="utf-8")


class SchedulerReceipts(unittest.TestCase):
    def fixture(self, path, **changes):
        rows = {"pid": 42, "rows": [[0, 0, 4, 5],[6, 8, 11, 12]], "wall_ns": 12}
        receipt = {"pid": 42,"p99_ns": 5,"cpu": 7,"samples": 2,"cpu_ns_per_sample_process_inclusive": 3}
        row = dict(pid=42,code=0,timed_out=False,runtime_ns=20,user_ns=5,system_ns=1,
                   voluntary=4,involuntary=3,sampled=False,task_observations=[])
        write(path,"rows.json",rows)
        receipt["rows_sha256"] = d1_compare.sha(path / "rows.json")
        write(path,"scheduler.json",{**row, **changes})
        return receipt

    def test_receipt_identity_and_rank(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            r = self.fixture(path)
            counts = d1_compare.scheduler(path,r)
            self.assertEqual((counts["p99_ns"],counts["lag_ns"],counts["involuntary"]), (5,2,3))
            for changes in ({"pid":43}, {"system_ns":2002}, {"runtime_ns":11}, {"timed_out":True}):
                corrupt = self.fixture(path, **changes)
                with self.subTest(changes=changes),self.assertRaises(ValueError):
                    d1_compare.scheduler(path,corrupt)

    def test_reject_other_cpu_and_decreasing_task_counters(self):
        task = {"tid":43, "comm":"measure_static", "affinity":"7","schedstat":[4,3,2],"switches":[1,2]}
        for changes in ({"affinity":"6"}, {"switches":[1,1]}, {"schedstat":[3,3,2]}):
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp)
                r = self.fixture(path, sampled=True, task_observations=[
                    {"monotonic_ns":10,"tasks":[task]},
                    {"monotonic_ns":20,"tasks":[{**task,**changes}]},
                ])
                with self.subTest(changes=changes),self.assertRaises(ValueError):
                    d1_compare.scheduler(path,r)


if __name__ == "__main__":
    unittest.main()
