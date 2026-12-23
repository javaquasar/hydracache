"""Cross-controller regressions using the sealed §182 builds and the retained §183 local inputs."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from binding import BASE,builds,launch,read,verify_run
import c1_review
import journal
from local_measures import cpu_limit,within,rank


class Controls(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.refs=builds()
        cls.inputs=BASE/"section-183"

    def test_receipt_only_substitutions(self):
        for kind,ref in self.refs.items():
            name=launch(ref,0)["position"]
            path=self.inputs/"analysis/stops-02"/kind/"stop-after_gate"/name
            original=journal.verify_journal(path)
            self.assertEqual(original["state"],"stopped")
            for key,altered in [("reason",None),("checkpoint","receipt"),("input_ids_accounted",4096),
                                ("state","local_complete"),("measurements_verified",4),("warmups_verified",False)]:
                with self.subTest(kind=kind,field=key),patch.object(journal,"read",return_value=original|{key:altered}):
                    with self.assertRaisesRegex(ValueError,"receipt differs from journal"):
                        journal.verify_journal(path)

    def test_exact_boundaries(self):
        self.assertTrue(cpu_limit(392,400))
        self.assertFalse(cpu_limit(392,401))
        self.assertFalse(cpu_limit(32,0))
        self.assertTrue(within(1_000_000,950_000))
        self.assertTrue(within(1_000_000,1_050_000))
        self.assertFalse(within(1_000_000,949_999))
        self.assertFalse(within(1_000_000,1_050_001))
        self.assertEqual([rank(n) for n in (100,101,49152,65536)],[99,100,48661,64881])
        for bad in (False,0,1.0):
            with self.assertRaises(ValueError):
                rank(bad)

    def test_missing_phase_verdict_and_mutation_between_blocks(self):
        c1_review.refusals(self.inputs/"c1/full-02")

    def test_pid_and_generation_binding(self):
        for kind,ref in self.refs.items():
            item=launch(ref,0)
            if kind=="C1":
                run=read(self.inputs/"c1/full-02/manifest.json")["positions"][0]["run"]
            else:
                run=read(self.inputs/"p/model-03"/item["position"]/"evidence/run.json")
            verify_run(run,item)
            for field in ("processes","generation"):
                altered=deepcopy(run)
                if field=="processes":
                    altered["processes"][0]["pid"]=0
                elif kind=="P":
                    altered["members"][2]["connection_generation"]+=1
                else:
                    altered["generations"][2]+=1
                with self.assertRaises(ValueError):
                    verify_run(altered,item)
