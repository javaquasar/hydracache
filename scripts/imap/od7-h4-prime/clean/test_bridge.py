"""Stand-free regression checks for the §174 inputs and the archived evidence boundary."""
from copy import deepcopy
from pathlib import Path
import unittest

import archive_reader as archive
import bridge as g
import controller as ctl


def plan(scope="input-174"):
    return ctl.make_plan(scope,ctl.file_sha(g.PROTOCOL),g.base.c.digest(g.base.c.json_bytes({"mock":1})),g.pins())


class Contract(unittest.TestCase):
    def test_scopes_and_bounds(self):
        p=plan()
        names={g.phase_scope(p["scope"],s) for s in g.SUFFIX}
        self.assertEqual(names,{"input-174-cal","input-174-aa","input-174-be"})
        g.check_plan(plan("z"*59))
        for bad in ("z"*60,"3abc"):
            with self.assertRaisesRegex(ValueError,"phase scope"):
                g.check_plan(plan(bad))

    def test_provenance(self):
        p=plan()
        for a,b in (("x"*64,p["sources"]),(p["protocol_sha256"],{"dummy":"a"*64})):
            with self.assertRaises(ValueError):
                g.check_plan(ctl.make_plan("origin",a,p["build_sha256"],b))
        p["slots"][0]["mode"]="c1"
        with self.assertRaises(ValueError):
            g.check_plan(p)

    def test_phase_and_build_substitutions(self):
        p=plan()
        raw,rows=g.compose(p,"aa",g.TEST_BUDGET,1024**3)
        check=g.base.private_module("_input_test",g.HERE/"bridge.py",raw).prime_inputs
        r=rows[0]
        for scope,build in (("input-174-be",{"mock":1}),(r["scope"],{"mock":2})):
            with self.assertRaises(ValueError):
                check(r,scope,build)

    def test_legacy_rejects_clean_calibration(self):
        r=g.specs(plan(),"calibration")[0]
        with self.assertRaisesRegex(ValueError,"stage does not permit"):
            g.historical.validate_spec(r,"calibration")
        g.clean_modules()[0].validate_spec(r,"calibration")

    def test_generated_inputs(self):
        result=g.verify_bridge(plan(),{"mock":1})["phases"]
        self.assertEqual([r["input_rows"] for r in result.values()],[4,16,8])
        self.assertEqual(sum(r["mutations_rejected"] for r in result.values()),168)

    def test_unregistered_archival_record(self):
        with self.assertRaisesRegex(ValueError,"missing external calibration"):
            archive.archive_record(plan(),0,Path("."),{},"0"*64,"a"*64)

    def test_nearest_ranks(self):
        self.assertEqual(archive.rank(range(1,49153)),(48661,48661))
        self.assertEqual(archive.rank(range(1,65537),9999),(65530,65530))


class Recorded(unittest.TestCase):
    """Use a real §161 archive if present. Its data never enter the §174 matrix."""
    @classmethod
    def setUpClass(cls):
        base=ctl.ROOT/"target/od7-pipeline-075/section-161/raa-01-p/attempts/aa-b-linux-1"
        if not (base/"archive/data/evidence").exists():
            raise unittest.SkipTest("requires §161 uncompressed primary data")
        cls.spec=ctl._read(base/"passport.json")["attempt"]
        cls.report=ctl._read(base/"analysis.json")
        cls.get=staticmethod(archive.source(base,cls.report["manifest_sha256"]))

    def test_archive_matches(self):
        arms=archive.observations(self.get,self.spec,ctl.ARMS)
        ranks,rare=archive.metrics(arms,self.report)
        self.assertIsNone(rare)
        self.assertEqual(ranks["A"]["all"]["reply_from_schedule"],5836685)
        ranks=deepcopy(arms)
        ranks["A"]["ranks"]["all"]["reply_from_schedule"]["n"]-=1
        with self.assertRaisesRegex(ValueError,"denominator"):
            archive.metrics(ranks,self.report)

    def test_substitutions(self):
        trials=[
            ("run.json",("quickack_variant",),"E"),("run.json",("seed",),1),
            ("run.json",("map_sha256",),"0"*64),
            ("owners-block-000-before-issue.json",("observation","Ok","leader_slot"),0),
            ("owners-block-000-after.json",("adapter_variants",0),"E"),
            ("block-000.json",("marked",),True),("block-000.json",("server_marks",),{}),
            ("block-000.json",("server_off","Ok","unchanged"),False),
            ("block-000.json",("measurement","transport"),{}),
            ("block-000.json",("warmup","phase","planned"),1000),
            ("block-000.json",("measurement","phase","attempts",7,"id"),6),
            ("block-000.json",("measurement","phase","attempts",7,"primary","reply_ns"),0),
            ("quickack-block-000-measurement.json",("slots",1,"after","value","failures"),1),
            ("quickack-block-000-measurement.json",("slots",0,"expected_values"),0)]
        for file,keys,value in trials:
            def bad(name):
                raw=self.get(name)
                if name==file:
                    item=raw
                    for segment in keys[:-1]:
                        item=item[segment]
                    item[keys[-1]]=value
                return raw
            with self.subTest(file=file,path=keys), self.assertRaises(ValueError):
                archive.observations(bad,self.spec,ctl.ARMS)


if __name__=="__main__":
    unittest.main()
