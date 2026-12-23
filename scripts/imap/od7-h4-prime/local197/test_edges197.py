"""Negative controls use model receipts only. They never touch past registrations."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from anchors197 import extract, digest
from edges197 import capture, evaluate, export_pair, import_pair, signature
from model197 import model_context, sample


class BoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.anchors=extract()

    def setUp(self):
        self.c=model_context(self.anchors,1)
        self.x=sample(self.c,"before")
        self.y=sample(self.c,"after")
        self.end=self.y["snapshot"]
        self.p=self.end["processes"]["member-0"]
        self.g=self.p["tasks"][1]
        self.prev=self.x["snapshot"]["processes"]["member-0"]["tasks"][1]

    def measure(self):
        return evaluate(self.c,self.x,self.y)

    def test_one_shot_sources_and_denominator(self):
        with patch("edges197.snapshot",return_value=self.x["snapshot"]) as probe:
            self.assertEqual(capture(self.c["binding"],"before"),self.x)
            self.assertEqual(probe.call_count,1)
            self.assertEqual(len(probe.call_args.args[0]),4)
        r=self.measure()
        self.assertTrue(r["all_groups_usable"])
        self.assertFalse(r["new_load_admitted"])
        self.assertEqual(len(r["groups"]),7)
        seconds=r["span_ns"]["midpoint"]/1e9
        metric=r["groups"]["member-0/grid"]["metrics"]["cpu_ns"]
        self.assertAlmostEqual(metric["per_second"],1e9/seconds)
        self.assertEqual(metric["per_get"],1e9/28226)
        self.assertNotEqual(metric["per_get"],1e9/26420)

    def test_changed_clock(self):
        for key in ("boot_sha256","time_namespace","clock"):
            with self.subTest(key=key):
                original=self.end[key]
                self.end[key]="foreign"
                with self.assertRaisesRegex(ValueError,"clock"):
                    self.measure()
                self.end[key]=original
        self.end["ticks_per_second"]=250
        with self.assertRaisesRegex(ValueError,"configuration"):
            self.measure()

    def test_other_block_and_other_registration(self):
        self.y=sample(model_context(self.anchors,2),"after")
        with self.assertRaisesRegex(ValueError,"foreign"):
            self.measure()
        self.c["binding"]["registration_sha256"]="f"*64
        with self.assertRaisesRegex(ValueError,"foreign"):
            self.measure()

    def test_missing_process_grid_or_worker(self):
        saved=self.p["tasks"].pop()
        with self.assertRaisesRegex(ValueError,"incomplete"):
            self.measure()
        self.p["tasks"].append(saved)
        del self.end["processes"]["client"]
        with self.assertRaisesRegex(ValueError,"missing process"):
            self.measure()

    def test_secondary_worker_lost_or_reused(self):
        for snapshot in (self.x["snapshot"],self.end):
            rows=snapshot["processes"]["client"]["tasks"]
            leader=rows[0]
            rows.append(dict(leader,tid=99999,name="model-worker",started_ns=leader["finished_ns"]+1,
                             finished_ns=leader["finished_ns"]+50000))
        self.assertEqual(len(self.measure()["groups"]["client"]["threads"]),2)
        rows[1]["start_ticks"]+=1
        with self.assertRaisesRegex(ValueError,"identity"):
            self.measure()
        rows.pop()
        with self.assertRaisesRegex(ValueError,"roster"):
            self.measure()

    def test_tid_reuse_or_affinity_drift(self):
        for obj,key in [(self.p,"pid"),(self.p,"start_ticks"),(self.g,"tid"),(self.g,"start_ticks")]:
            obj[key]+=1
            with self.assertRaises(ValueError):
                self.measure()
            obj[key]-=1
        self.g["allowed_cpus"]=[3]
        with self.assertRaisesRegex(ValueError,"grid"):
            self.measure()

    def test_counter_reset(self):
        self.g["cpu_ns"]=0
        with self.assertRaisesRegex(ValueError,"counter reset"):
            self.measure()

    def test_absence_and_constant_zero(self):
        for row in (self.x,self.y):
            for t in row["snapshot"]["processes"]["member-0"]["tasks"][1:]:
                t["runqueue_wait_ns"]=0
        r=self.measure()
        self.assertFalse(r["all_groups_usable"])
        metric=r["groups"]["member-0/grid"]["metrics"]["runqueue_wait_ns"]
        self.assertEqual(metric["observed_delta"],0)
        self.assertIsNone(metric["per_get"])
        self.g["runqueue_wait_ns"]=None
        missing=self.measure()["groups"]["member-0/grid"]["metrics"]["runqueue_wait_ns"]
        self.assertIsNone(missing["observed_delta"])
        self.assertEqual(missing["available"],1)
        for t in [self.g,self.prev]:
            t["runqueue_wait_ns"]=0
        self.p["tasks"][2]["runqueue_wait_ns"]=10
        self.assertTrue(self.measure()["all_groups_usable"])

    def test_gap_and_historical_fences(self):
        for b in self.anchors["blocks"]:
            self.assertLess(b["post_upper_bound_ns"],self.end["finished_ns"]-self.end["started_ns"])
        self.c["gate_ns"]=self.c["drain_ns"]+self.anchors["blocks"][0]["post_upper_bound_ns"]
        with self.assertRaisesRegex(ValueError,"fence"):
            self.measure()
        self.c["gate_ns"]=self.c["after_ns"]
        self.c["max_extra_ns"]=21_000_000
        with self.assertRaisesRegex(ValueError,"gap"):
            self.measure()

    def test_duplicate_task_and_marker(self):
        self.p["tasks"][2]["tid"]=self.g["tid"]
        with self.assertRaisesRegex(ValueError,"duplicate"):
            self.measure()
        self.y=self.x
        with self.assertRaisesRegex(ValueError,"side"):
            self.measure()

    def test_no_overwrite_and_lost_export(self):
        with tempfile.TemporaryDirectory(dir="target") as temp:
            path=Path(temp)/"pair"
            pin,r=export_pair(path,self.c,self.x,self.y)
            context=signature(self.c)
            with self.assertRaises(FileExistsError):
                export_pair(path,self.c,self.x,self.y)
            with self.assertRaisesRegex(ValueError,"foreign"):
                import_pair(path,pin,"a"*64)
            with self.assertRaisesRegex(ValueError,"manifest"):
                import_pair(path,"a"*64,context)
            file=path/"after.json"
            file.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError,"receipt hash"):
                import_pair(path,pin,context)
            file.unlink()
            manifest=path/"manifest.json"
            obj=json.loads(manifest.read_bytes())
            del obj["after.json"]
            manifest.write_text(json.dumps(obj))
            with self.assertRaisesRegex(ValueError,"inventory"):
                import_pair(path,digest(manifest.read_bytes()),context)

    def test_export_failure_cannot_publish(self):
        from edges197 import write
        def fail(path,data):
            if path.name=="after.json":
                raise OSError("model write failure")
            return write(path,data)
        with tempfile.TemporaryDirectory(dir="target") as temp:
            path=Path(temp)/"pair"
            with patch("edges197.write",side_effect=fail), self.assertRaises(OSError):
                export_pair(path,self.c,self.x,self.y)
            self.assertTrue((path/"before.json").is_file())
            self.assertFalse((path/"manifest.json").exists())


if __name__=="__main__":
    unittest.main()
