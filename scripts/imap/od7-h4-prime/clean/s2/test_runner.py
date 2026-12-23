"""Offline H4' registration, controls and archive checks. Never invokes a workload entry."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

import experiment as ex
import runner


class Local(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data=ex.WORK
        cls.w=Path(os.environ["W"])
        assert cls.w==Path("/var/tmp/hydracache-od7-175b-20261217")
        assert (cls.w/"owned-175b").read_text().strip()=="hc175b-20261217"
        cls.root=cls.w/os.environ["BUILD"]
        cls.out=cls.data/("checks-"+os.environ["TRIAL"])
        cls.out.mkdir()
        cls.build=ex.read(cls.data/(cls.root.name+"-build.json"))

    def folder(self,case):
        work=self.w/self.out.name/self._testMethodName/case["tag"]
        work.mkdir(parents=True)
        for sub in ("control","evidence","private","tmp"):
            (work/sub).mkdir()
        ex.save(work/"config.json",runner.config(work,case))
        return work

    def test_native_registration_offline(self):
        for case in ex.cases(self.data):
            with self.subTest(case=case["tag"]):
                work=self.folder(case)
                try:
                    runner.prepare(work,self.data,self.root,case,self.build,{})
                finally:
                    for p in work.iterdir():
                        if p.is_file():
                            (self.out/(case["tag"]+"-"+p.name)).write_bytes(p.read_bytes())
                print("offline",case["tag"],"16 registered phases, no start")

    def test_configs(self):
        matrix=ex.cases(self.data)
        self.assertEqual(len(matrix),8)
        self.assertEqual(len({(v['mode'],v['variant'],v['order']) for v in matrix}),8)
        for row in matrix:
            cfg=runner.config(self.w,row)
            self.assertEqual(cfg["arm_a"],cfg["arm_b"])
            self.assertEqual(cfg["network"],{"kind":"local_loopback"})
            self.assertEqual(cfg["observation_sensors"],"off")
            self.assertFalse(cfg["arm_a"]["marked"])
        for bad in (dict(mode="tokio"),dict(variant="D"),dict(order="ABBA")):
            with self.assertRaises(ValueError):
                runner.config(self.w,{**matrix[0],**bad})

    def test_local_rejects_recording_and_old_directory(self):
        case=ex.cases(self.data)[0]
        work=self.folder(case)
        _,_,common,env=runner.prepare(work,self.data,self.root,case,self.build,{})
        (work/"s2").mkdir()
        for label,extra,want in [("traces",dict(HC_OD7_LOCAL_STARTUP_RECORD="1"),"unregistered instrumentation"),
                                 ("directory",{},"requires a fresh directory")]:
            result=subprocess.run(common+["od7_s2_local"],cwd=self.root/"src",env={**env,**extra},
                                  timeout=15,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            (self.out/(label+".log")).write_bytes(result.stdout)
            self.assertNotEqual(result.returncode,0)
            self.assertIn(want,result.stdout.decode())
            self.assertFalse(list((work/"evidence").iterdir()))
            self.assertFalse(list((work/"private").iterdir()))
            self.assertFalse(list((work/"s2").iterdir()))

    def test_early_failure_logs_survive_drop(self):
        # Only the three member logs should survive a TempDir drop.
        with tempfile.TemporaryDirectory(dir=self.w) as tmp:
            work=Path(tmp)
            (work/"private").mkdir()
            handles={}
            with tempfile.TemporaryDirectory(dir=work/"private",prefix="od7-h4-ax42-") as p:
                home=Path(p)/"members"
                home.mkdir()
                (home/"irrelevant.bin").write_bytes(b"fixture")
                for i in range(3):
                    (home/f"member-{i}.log").write_bytes(b"first reason")
                runner.capture_logs(work,handles)
                with (home/"member-1.log").open("ab") as log:
                    log.write(b" retained")
            runner.finish_logs(work,handles)
            ex.save(work/"receipt.json",dict(tag="synthetic",exit_code=1))
            dest=self.out/"synthetic.tar.gz"
            runner.helper.pack(work,dest,dict(tag="synthetic",exit_code=1))
            with tarfile.open(dest) as t:
                self.assertEqual(set(t.getnames()),{"member-0.log","member-1.log","member-2.log",
                                                    "receipt.json","SHA256SUMS"})
                self.assertEqual(t.extractfile("member-1.log").read(),b"first reason retained")


if __name__=="__main__":
    unittest.main(verbosity=2)
