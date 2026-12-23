"""Regression for a partial local observation and interrupted publication. No OS collection."""
import tempfile
from pathlib import Path
import shutil
import unittest

import controller as gate
import os_probe
import proof
import prefixes


class Missing(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=proof.DATA/"analysis")
        self.addCleanup(work.cleanup)
        self.out = Path(work.name)

    @classmethod
    def setUpClass(cls):
        cls.rows, cls.matrix = proof.positions()
        cls.ref = proof.reference()
        cls.trial = proof.DATA/"analysis/trial-01"
        cls.pin = "4bf0975a4403d77dbc571c59107a8f6f8ed911681abbca33d1d2ba0a64a654be"
        cls.key = gate.ticket(cls.rows[0],cls.trial.name)
        cls.folder = cls.trial/"attempts"/cls.key["attempt"]

    def test_partial(self):
        for loss in ("process","network","memory","volumes"):
            with self.subTest(loss=loss):
                root = self.out/loss
                (root/"claims").mkdir(parents=True)
                case = root/"attempts"/self.key["attempt"]
                shutil.copytree(self.folder,case,ignore=shutil.ignore_patterns("decision.json"))
                obs = case/"observations"
                for point in os_probe.POINTS:
                    path = obs/"raw"/(point+".json")
                    raw = proof.read(path)
                    if loss=="process":
                        raw["processes"]["local_peer_1"] = None
                    if loss=="network":
                        raw["network_dev"] = None
                    if loss=="memory":
                        raw["meminfo"] = None
                    if loss=="volumes":
                        raw["volumes"] = dict.fromkeys(raw["volumes"])
                    path.write_bytes(os_probe.encoded(raw))
                content = os_probe.read_raw(obs)
                inventory = {name:dict(bytes=len(data),sha256=os_probe.digest(data)) for name,data in content.items()}
                (obs/"inventory.json").write_bytes(os_probe.encoded(inventory))
                pin = proof.digest(obs/"inventory.json")
                snap = os_probe.reconstruct(content,self.key,pin)
                (obs/"report.json").write_bytes(os_probe.encoded(snap))
                gate.written(root/"claims"/(self.key["attempt"]+".probe"),
                             dict(**self.key,inventory_sha256=pin,binding_sha256=proof.digest(case/"binding.json")))
                value = gate.decision(case,self.rows[0],self.matrix,self.ref,self.key)
                self.assertEqual(value["issued_gets"],0)
                self.assertEqual(value["state"],"refused_before_warmup")
                self.assertTrue(any(x.startswith("prewarm.") for x in value["missing"]))
                if loss == "process":
                    self.assertIsNone(value["local_processes"]["local_peer_1"])
                else:
                    field = dict(network="local_network_namespace",memory="local_mem_min",volumes="local_free_min")[loss]
                    self.assertIsNone(value[field])
                gate.written(case/"decision.json",value)
                self.assertEqual(gate.decision(case,self.rows[0],self.matrix,self.ref,self.key),value)

    def test_resume_offline(self):
        root = self.out/self.trial.name
        shutil.copytree(self.trial,root,ignore=shutil.ignore_patterns("ledger.json"))
        # Reconstruct a copy interrupted before the second refusal was published.
        for r in self.rows[1:]:
            name = gate.ticket(r,root.name)["attempt"]
            (root/"seals"/(name+".json")).rename(self.out/(name+".seal"))
            (root/"attempts"/name/"decision.json").rename(self.out/(name+".original"))
        gate.finish(root)
        self.assertEqual(proof.digest(root/"ledger.json"),self.pin)
        gate.finish(root,self.pin)
        with self.assertRaises((ValueError,FileExistsError)):
            gate.finish(root)
        with self.assertRaises(ValueError):
            gate.finish(root,"0"*64)

    def test_same_size_edit_between_prefixes(self):
        for name in ("P-1.json","C1-1.json"):
            saved = {}
            prefixes.publish(self.out,name,{"count":1024},saved)
            (self.out/name).write_bytes(proof.encode({"count":1023})+b"\n")
            with self.assertRaisesRegex(ValueError, "earlier prefix changed"):
                prefixes.publish(self.out,name+".next",{"count":2048},saved)
            self.assertFalse((self.out/(name+".next")).exists())

    def test_shared_volume(self):
        stat = proof.read(self.folder/"observations/report.json")["checkpoints"]["recheck"]
        charges = dict(temporary=100, persistent=200+2*(64<<20), evidence=300)
        shared = next(v for v in stat["volumes"] if "evidence" in v["roles"])
        self.assertIn("persistent",shared["roles"])
        for deficit in (0,1):
            shared["available_bytes"] = charges["persistent"]+charges["evidence"]-deficit
            result = prefixes.local_capacity(stat,charges)
            self.assertEqual(sum(v["missing"] for v in result["volumes"]),deficit)
        for missing in (dict(memory=None),dict(volumes=[])):
            result = prefixes.local_capacity(dict(stat,**missing),charges)
            self.assertIsNone(result["volumes"])
            self.assertFalse(result["execution_authorized"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
