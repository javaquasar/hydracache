"""Independent fixtures for §188. Never submitted as native observations."""
import os
import unittest
from pathlib import Path
import gzip

import r9

BIND = dict(kind="constructed", registration_id="1"*64, build_sha256="2"*64,
            roster_sha256="3"*64, member_generations=[1, 1, 1], network_us=200,
            same_process_clock=True, build_matches_registration=True, live_background=False)


def phases(base, loaded):
    result = []
    for offset, (name, count) in enumerate([("preflight", 6), ("warmup", 12), ("measurement", 10002)]):
        run = base + offset
        series = dict(stage=name, run=run, loaded=loaded, stopped=None, samples=[])
        series["binding_sha256"] = r9.digest(r9.encoded(BIND))
        result.append(series)
        for i in range(count):
            source, target = ((0,1),(0,2),(1,0),(1,2),(2,0),(2,1))[i%6]
            header = b"OD7RTTv1"+run.to_bytes(8, "big")+i.to_bytes(8, "big")+bytes([source,target,loaded])
            plan = 2_500_000_000 + i*2_500_000 if offset == 2 else 0
            start = (plan if offset == 2 else i*1_000_000) + 60_000
            duration = 200_000+1000*(i%6) + 100_000*loaded
            if offset < 2:
                duration = 900_000
            series["samples"].append({"id":i, "from":source,"to":target,
                "request":list(header+bytes(37)), "response":list(header+b"\x01"+bytes(36)),
                "issue":None, "planned_ns":plan,"sent_ns":start,"received_ns":start+duration})
    return result


def background(profile=r9.WRITE):
    rows = [dict(id=i, planned_ns=i*1_000_000, permit_ns=i*1_000_000,
                 done_ns=i*1_000_000+600_000, ok=True) for i in range(32_000)]
    return dict(**BIND, profile=profile, run=43, rate_milli=1_000_000,
                fresh_saturation_milli=2_000_000, ladder_id="write-128", rows=rows)


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idle = phases(31, False)
        cls.load = phases(41, True)
        cls.traffic = background()

    def test_exact_ranks_and_overlap(self):
        idle = r9.assemble(self.idle,BIND,31,"idle")
        load = r9.assemble(self.load,BIND,41,r9.WRITE,self.traffic)
        self.assertEqual((idle["p99_ns"],load["p99_ns"]),(205_000,305_000))
        for rec in (idle, load):
            self.assertEqual((rec["n"],rec["rank"],rec["direction_rank"]),(10002,9902,1651))
            self.assertEqual(rec["direction_counts"],[1667]*6)
            self.assertTrue(rec["complete"])
            self.assertFalse(rec["member_rtt_qualified"])
            self.assertIsNone(rec["budget_input_ns"])
        self.assertEqual(load["overlap"]["full"]["completed"],30000)
        self.assertEqual(len(load["overlap"]["fifths"]),5)
        if path := os.environ.get("OD7_R9_CONTROL_EXPORT"):
            folder=Path(path)
            folder.mkdir()
            for label, rows in [("idle",self.idle),("under_load",self.load),("background",self.traffic)]:
                (folder/(label+".json.gz")).write_bytes(gzip.compress(r9.encoded(rows),mtime=0))
            (folder/"controls.json").write_bytes(r9.encoded({"binding":BIND,"idle":idle,"loaded":load})+b"\n")

    def test_probe_rejections(self):
        s=self.idle
        rows=s[2]["samples"]
        p=rows[0]
        mutations=[
            (s[1],"run",31), (s[0],"stopped","disabled"), (s[2],"loaded",True),
            (s[1]["samples"][0],"received_ns",12_000_000),
            (s[2],"binding_sha256","0"*64),
            (s[2],"samples",rows[:-1]), (rows,"__item__",rows[1]),
            (p,"from",1),(p,"id",True),(p,"response",p["response"][:-1]+[1]),
            (p,"request",[]),(p,"request",[False]+p["request"][1:]),(p,"issue","timeout"),
            (p,"received_ns",p["sent_ns"]+100_000_001),
            (p,"received_ns",p["sent_ns"]+16_000_000),
            (p,"sent_ns",p["planned_ns"]-1),(p,"planned_ns",0)]
        for obj,key,value in mutations:
            if key=="__item__":
                key=0
            before=obj[key]
            try:
                obj[key]=value
                with self.subTest(field=key),self.assertRaises(ValueError):
                    r9.validate_probes(s,BIND,31,False)
            finally:
                obj[key]=before
        for key,value in [("registration_id","a"*64),("member_generations",[555,666,777]),
                          ("build_sha256","b"*64),("roster_sha256","c"*64),
                          ("same_process_clock",False),("build_matches_registration",False),
                          ("network_us",0),("member_generations",[0,1,1])]:
            with self.subTest(field=key),self.assertRaises(ValueError):
                r9.validate_probes(s,{**BIND,key:value},31,False)

    def test_no_live_claim_from_local_control(self):
        local={**BIND,"kind":"local_tls","network_us":0}
        phases_local=[{**x,"binding_sha256":r9.digest(r9.encoded(local))} for x in self.load]
        rec=r9.assemble(phases_local, local,41,"wire-only")
        self.assertFalse(rec["complete"])
        self.assertFalse(rec["member_rtt_qualified"])
        with self.assertRaises(ValueError):
            r9.assemble(phases_local,local,41,r9.WRITE,self.traffic)
        with self.assertRaises(ValueError):
            r9.assemble(self.load,BIND,41,r9.WRITE)

    def test_background_rate_gaps_ceiling_and_c1(self):
        t=self.traffic["rows"]
        data=dict(probe_first_ns=2_500_000_000,probe_last_ns=27_502_805_000)
        for rows,rate in [(t,3_125_001),(t[:-1],1_000_000),([],1_000_000),(t,0)]:
            with self.assertRaises(ValueError):
                r9.check_load(rows,data,rate,r9.WRITE)
        with self.assertRaises(ValueError):
            r9.check_load(t,{**data,"probe_last_ns":17_499_999_999},1_000_000,r9.WRITE)
        # Completions clump in the next fifth. The overall 30 s rate still matches.
        delayed=[{**x,"done_ns":10_000_000_000} if 8000<=x["id"]<9000 else x for x in t]
        with self.assertRaisesRegex(ValueError,"rate"):
            r9.check_load(delayed,data,1_000_000,r9.WRITE)
        congested=[{**x,"done_ns":x["permit_ns"]+1_100_000_000} for x in t]
        with self.assertRaisesRegex(ValueError,"in-flight"):
            r9.check_load(congested,data,1_000_000,r9.WRITE)
        with self.assertRaises(ValueError):
            r9.check_load(t,data,1_000_000,"read-128-inflight_1")
        self.assertEqual(r9.check_load(t,data,1_000_000,"read-128-inflight_1",t)["drain"],0)
        changed=list(t)
        changed[0]={**t[0],"done_ns":1_010_000}
        with self.assertRaisesRegex(ValueError,"C1"):
            r9.check_load(changed,data,1_000_000,"read-128-inflight_1",t)


if __name__=="__main__":
    unittest.main()
