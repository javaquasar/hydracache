"""Offline test of the §198 independent importer using synthetic evidence."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from import198 import HERE, import_run, verify_block, checked_journal
from anchors197 import digest, extract, write
from edges197 import export_pair
from model197 import model_context, sample


def unpack(path):
    return json.loads(path.read_bytes())


def packet(request, expected_file, start, end):
    raw = json.dumps(request, separators=(",", ":"))
    response = dict(ok=True, request_sha256=digest(raw.encode()), sha256=expected_file,
                    started_ns=start, finished_ns=end)
    return dict(request=raw, response=json.dumps(response), sent_ns=start-1, ack_ns=end+1)


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.anchors = extract()

    def setUp(self):
        # Keep all transient copies inside the dedicated result area.
        temp_root = Path("target/od7-pipeline-075/section-198/importer")
        temp_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.index = {}
        for i in range(1,9):
            ctx = model_context(self.anchors, i)
            del ctx["source_series"]
            folder = self.root / f"{i:03}"
            folder.mkdir()
            x,y = (sample(ctx,s) for s in ("before","after"))
            pin,_ = export_pair(folder / "pair",ctx,x,y)
            if i == 1:
                limits = {k: ctx[k] for k in ("max_sweep_ns","max_extra_ns")}
                pre = deepcopy(x["snapshot"])
                revision = 50_000_000
                for item in (pre, *pre["processes"].values(),
                             *(t for p in pre["processes"].values() for t in p["tasks"])):
                    for k in ("started_ns", "finished_ns"):
                        item[k] -= revision
                pp = write(self.root/"preflight.json",pre)
                init = packet(dict(op="init",index=0,binding=ctx["binding"],limits=limits),pp,
                              pre["started_ns"],pre["finished_ns"])
                self.init = digest(init["request"].encode())
                self.index["init.json"] = write(self.root/"init.json", self.journal([init]))
            events = [packet(dict(op=s,index=i), digest((folder/"pair"/f"{s}.json").read_bytes()),
                             row["snapshot"]["started_ns"],row["snapshot"]["finished_ns"])
                      for s,row in (("before",x),("after",y))]
            events.append(packet(dict(op="flush",index=i,context=ctx),pin,ctx["after_ns"]+1,ctx["after_ns"]+10))
            self.index[f"{i:03}/controller.json"] = write(folder/"controller.json", self.journal(events))
        self.pin = write(self.root/"index.json",self.index)

    @staticmethod
    def journal(events):
        return dict(schema_version=1,error=None,events=events)

    def importing(self):
        return import_run(self.root,self.pin,self.init,"synthetic")

    def rewrite(self,path,mutate):
        f = self.root/path
        value = unpack(f)
        mutate(value)
        f.unlink()
        self.index[path] = write(f,value)
        (self.root/"index.json").unlink()
        self.pin = write(self.root/"index.json",self.index)

    def test_all_eight_pairs(self):
        r=self.importing()
        self.assertEqual(len(r["blocks"]),8)
        self.assertTrue(r["valid"])
        self.assertIsNone(r["aa_passed"])
        self.assertFalse(r["new_load_admitted"])

    def test_foreign_init_pin(self):
        self.init="f"*64
        with self.assertRaisesRegex(ValueError,"init pin"):
            self.importing()

    def test_foreign_index_pin(self):
        self.pin="f"*64
        with self.assertRaisesRegex(ValueError,"hash mismatch"):
            self.importing()

    def test_no_model_as_live(self):
        with self.assertRaisesRegex(ValueError,"kind"):
            import_run(self.root,self.pin,self.init,"diagnostic")

    def test_missing_controller_record(self):
        self.rewrite("003/controller.json",lambda j:j["events"].pop())
        with self.assertRaisesRegex(ValueError,"journal"):
            self.importing()

    def test_controller_request_substitution(self):
        def mutate(j):
            j["events"][0]["request"] += " "
        self.rewrite("001/controller.json",mutate)
        with self.assertRaisesRegex(ValueError,"binding"):
            self.importing()

    def test_clock_fence_for_controller(self):
        def mutate(j):
            ctx=json.loads(j["events"][2]["request"])["context"]
            j["events"][1]["sent_ns"]=ctx["drain_ns"]-1
        self.rewrite("001/controller.json",mutate)
        with self.assertRaisesRegex(ValueError,"crosses boundary"):
            self.importing()

    def test_stored_pair_mismatch_with_controller(self):
        def mutate(j):
            e=j["events"][0]
            r=json.loads(e["response"])
            r["sha256"]="f"*64
            e["response"]=json.dumps(r)
        self.rewrite("001/controller.json",mutate)
        with self.assertRaisesRegex(ValueError,"hash mismatch before"):
            self.importing()

    def test_flush_cannot_start_before_connections(self):
        def mutate(j):
            event = j["events"][2]
            ctx = json.loads(event["request"])["context"]
            event["sent_ns"] = ctx["after_ns"] - 1
        self.rewrite("001/controller.json", mutate)
        with self.assertRaisesRegex(ValueError, "flush starts before"):
            self.importing()

    def test_live_flush_waits_for_last_connection(self):
        initial = checked_journal(self.root,"init.json",self.index["init.json"],0)[0][0]
        journal = checked_journal(self.root,"001/controller.json",self.index["001/controller.json"],1)
        ctx = journal[2][0]["context"]
        sent = journal[2][2][0]
        verify_block(self.root/"001/pair",journal,1,initial,ctx,1,last_connection=sent)
        with self.assertRaisesRegex(ValueError, "flush starts before"):
            verify_block(self.root/"001/pair",journal,1,initial,ctx,1,last_connection=sent+1)

    def test_foreign_fixture_context(self):
        initial=checked_journal(self.root,"init.json",self.index["init.json"],0)[0][0]
        journal=checked_journal(self.root,"001/controller.json",self.index["001/controller.json"],1)
        ctx=deepcopy(journal[2][0]["context"])
        ctx["scored"]-=1
        with self.assertRaisesRegex(ValueError,"verified fixture"):
            verify_block(self.root/"001/pair",journal,1,initial,ctx,1)

    def test_missing_snapshot(self):
        (self.root/"001/pair/after.json").unlink()
        with self.assertRaisesRegex(ValueError,"missing"):
            self.importing()


if __name__=="__main__":
    unittest.main()

