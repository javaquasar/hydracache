"""Regression cases for the immutable H4 prime controller and the first preserved E run."""
import copy
import os
from pathlib import Path
import tempfile
import unittest

import campaign as c


class ControllerTests(unittest.TestCase):
    def test_release_rate_uses_actual_dispatch_even_for_a_noop(self):
        rows = [dict(released_ns=round(i*1e9/c.check.RATE), decision_ns=0) for i in range(1024)]
        self.assertAlmostEqual(c.rate_from_releases(rows), c.check.RATE, places=5)
        rows[-1]["released_ns"] += 7_000_000
        self.assertLess(c.rate_from_releases(rows), .99*c.check.RATE)

    def test_orders_and_registration(self):
        self.assertEqual(len(c.roster("p", "a"*64, "aa")), 40)
        scope = "prime-test"
        build = {"session":"no-load"}
        rows = c.roster(scope,c.digest(c.json_bytes(build)),"calibration")
        self.assertEqual(len({r["attempt_id"] for r in rows}),11)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"sealed.py"
            path.write_bytes(c.compose.compose())
            driver = c.mod("controller_test",path)
            for row in rows:
                driver.prime_inputs(row,scope,build)
            for key, value in [("profile","instrumented"),("map_sha256","0"*64),("quickack_variant","X"),
                               ("stage","aa"),("scope","alien"),("arm_a",{"generator":"tokio","marked":False})]:
                with self.assertRaises(ValueError):
                    driver.prime_inputs(dict(rows[1],**{key:value}),scope,build)
            self.assertTrue(driver.export_allowed("attempts","evidence/cpu-block-000-warmup.json"))
            self.assertFalse(driver.export_allowed("attempts","evidence/cpu-other.json"))

    def test_timer_entry_is_specific_to_prepared_producer(self):
        item = {"timer":{"producer_terminal":"completed","error":None,"thread":{
            "tid":1,"affinity":[4],"entered_mono_ns":1,"stopped_mono_ns":8,
            "status_before":[1,2],"status_after":[2,2]}},
            "clock":{"bridge_before_ns":3,"bridge_after_ns":4},
            "releases":[{"decision_mono_ns":5,"producer_release_mono_ns":6}]}
        c.check.timer_lifecycle(item,"linux",True,"schema2",prepared=True)
        with self.assertRaises(ValueError):
            c.check.timer_lifecycle(item,"linux",True,"historical")
        item["timer"]["thread"]["entered_mono_ns"] = 5
        c.check.timer_lifecycle(item,"linux",True,"historical")
        with self.assertRaises(ValueError):
            c.check.timer_lifecycle(item,"linux",True,"schema2",prepared=True)
        item["timer"]["thread"]["entered_mono_ns"] = 1
        item["releases"][0]["decision_mono_ns"] = 3
        with self.assertRaises(ValueError):
            c.check.timer_lifecycle(item,"linux",True,"schema2",prepared=True)


@unittest.skipUnless(os.environ.get("OD7_PRIME_SAMPLE"), "requires preserved schema 2 external receipt")
class LiveTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(os.environ["OD7_PRIME_SAMPLE"])
        self.evidence = self.data / "evidence"
        self.spec = c.read(self.data/"attempt-receipt.json")["attempt"]

    def test_live_and_missing_or_corrupted_network_sample(self):
        value = c.check_traffic(self.data,self.evidence,self.spec)
        self.assertTrue(any(x["in_block"] is not None for x in value["samples"]))
        rows = [c.load(line) for line in (self.data/"namespace-traffic.jsonl").read_bytes().splitlines()]
        when = value["samples"][0]["start_ns"]
        i = next(i for i,sample in enumerate(rows) if sample["monotonic_before_ns"]==when)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"namespace-traffic.jsonl"
            def reject(data):
                path.write_bytes(b"".join((c.json.dumps(x)+"\n").encode() for x in data))
                with self.assertRaises(ValueError):
                    c.check_traffic(path.parent,self.evidence,self.spec)
            reject([])
            reject([{"read_error":"lost"}])
            reject([row for row in rows if not any(x["in_block"] is not None and
                     x["start_ns"] == row["monotonic_before_ns"] for x in value["samples"])])
            broken = copy.deepcopy(rows)
            broken[i]["filters"]["1:"].pop()
            reject(broken)
            broken = copy.deepcopy(rows)
            next(q for q in broken[i]["qdisc"] if q["kind"] == "netem")["options"]["delay"]["delay"] *= 2
            reject(broken)

    def test_cpu_joins_and_late_timer(self):
        get = lambda n:c.read(self.evidence/n)
        run = get("run.json")
        stamp = {key:self.spec[key] for key in ("schema_version","quickack_variant","reference_sha256","map_sha256")}
        self.assertEqual(len(c.check.fixed_cpu_files(get,run,stamp,4,"live")),9)
        for key in ["tid", "nr_migrations", "start_ticks"]:
            row = get("cpu-block-000-warmup.json")
            row["boundaries"]["after"]["timer"]["Ok"][key] += 1
            fake = lambda name:row if name=="cpu-block-000-warmup.json" else get(name)
            with self.assertRaises(ValueError):
                c.check.fixed_cpu_files(fake,run,stamp,4,"altered")
