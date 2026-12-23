"""Offline acceptance checks for the quarter-rate reader."""
from copy import deepcopy
from collections import Counter
import hashlib
import io
import json
import tarfile
import tempfile
from pathlib import Path
import unittest

import check_quarter as q
from check_controls import PROCESS, cpu_ok, same_rank


EVIDENCE = Path("target/od7-pipeline-075")
ARCHITECT_DIGESTS = {
    "ABBABAAB":"1d8a5cfa950ed74b3ee1badd8eae7d2bb670361be77ae0b2806fd3828f9e439c",
    "BAABABBA":"23f263719c97aea962d8abcad86e58534b870843d139ecb8a16eca94adcb7f19",
}


class QuarterChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.histories = q.prior_inputs(EVIDENCE/"section-161")

    def registration(self):
        cases = []
        for tag, mode, order in zip(q.TAGS,q.MODES,q.ORDERS):
            baseline = mode == "baseline"
            cases.append(dict(tag=tag, mode=mode, order=order, build="obs01" if baseline else "obs02",
                server_sha256=("a" if baseline else "b")*64, harness_sha256=("c" if baseline else "d")*64,
                overlay_sha256=("e" if baseline else "f")*64,
                schedules={w["name"]:w["expected"]["schedule_sha256"] for w in self.histories[order]["windows"]}))
        return dict(section=172,scope="local_loopback",qualification=False,timeout_s=360,rate_percent=25,
                    rate=q.RATE,map_sha256=q.MAP,leader=2,term=1,cpu=[1,2,3],pacer=4,cap=1024,generator="linux",
                    mask="off",hz=100,value_bytes=128,protocol_sha256="b"*64,runner_sha256="c"*64,cases=cases,
                    baseline_comparison=["q01-off-off","q03-off-off"],timing=q.expected_timing())

    def test_deadlines_match_independent_pin(self):
        self.assertEqual([q.deadline_ns(i) for i in (0,625,1023,12287)],
                         [0,1432512259,2344736066,28162045012])
        blob = "".join(f"{q.deadline_ns(i)}\n" for i in range(12288)).encode("ascii")
        self.assertEqual(hashlib.sha256(blob).hexdigest(),
                         "143192b1711b2beaa01f310c7805bd91edd87472586fdea46f647dca22fb51ef")
        self.assertEqual(8*(q.deadline_ns(1023)+q.deadline_ns(12287)),244054248624)

    def test_schedules_match_independent_pins(self):
        for order, expected in ARCHITECT_DIGESTS.items():
            hashes = [w["expected"]["schedule_sha256"] for w in self.histories[order]["windows"]]
            self.assertEqual(len(hashes),16)
            self.assertEqual(hashlib.sha256("".join(f"{v}\n" for v in hashes).encode("ascii")).hexdigest(),expected)

    def test_stale_rate_watchdog_build_and_schedule(self):
        original = self.registration()
        q.bind_registration(original, self.histories)
        for key,value in (("rate",q.FULL),("timeout_s",240),("rate_percent",50)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError,"registration profile"):
                q.bind_registration(dict(original, **{key:value}),self.histories)
        altered = deepcopy(original)
        altered["cases"][1]["schedules"].pop(next(iter(altered["cases"][1]["schedules"])))
        with self.assertRaisesRegex(ValueError,"registered schedules"):
            q.bind_registration(altered,self.histories)
        altered = deepcopy(original)
        altered["cases"][2]["harness_sha256"] = "9"*64
        with self.assertRaisesRegex(ValueError,"two frozen variants"):
            q.bind_registration(altered,self.histories)

    def test_old_native_reference_refused(self):
        old = self.histories["ABBABAAB"]["reference"]
        with self.assertRaisesRegex(ValueError,"quarter schedule differs"):
            q.bind_reference(self.histories["ABBABAAB"], old)

    def test_real_early_wrong_leader_receipt(self):
        _,docs,_,_ = q.load_archive(EVIDENCE/"section-170/runs","p04-off-off")
        result = q.startup_outcome(docs,docs["receipt.json"])
        self.assertEqual(result["status"],"leader_mismatch")
        self.assertEqual(result["startup_states"]["initial"]["leader_slot"],0)
        self.assertEqual(result["startup_states"]["initial"]["term"],1)

    def test_load_sealed_authority(self):
        with tempfile.TemporaryDirectory(dir=EVIDENCE/"section-172/tester") as tmp:
            root = Path(tmp)
            proof = dict(expected_leader=2,expected_term=1,observed_term=2,passed=False)
            stamp = dict(tag="case")
            files = {"receipt.json":json.dumps(stamp).encode("ascii"),
                     q.AUTHORITY:json.dumps(proof).encode("ascii")}
            files["SHA256SUMS"] = "".join(f"{hashlib.sha256(body).hexdigest()}  {name}\n"
                                           for name,body in files.items()).encode("ascii")
            path = root/"case.tar.gz"
            with tarfile.open(path,"x:gz") as pkg:
                for name, body in files.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(body)
                    pkg.addfile(entry,io.BytesIO(body))
            outer = dict(receipt=stamp, files=len(files), bytes=path.stat().st_size, sha256=q.digest(path))
            (root/"case.json").write_text(json.dumps(outer),encoding="utf-8")
            self.assertEqual(q.load_archive(root,"case")[1][q.AUTHORITY],proof)

    def test_early_wrong_term_with_run_plan(self):
        docs = {"evidence/run.json":{}, "evidence/plan.json":{},
                "evidence/owners-before-preload.json":dict(observation={"Ok":{
                   "leader_slot":2,"placement":{"leader":{"term":2}}}}),
                q.AUTHORITY:dict(expected_leader=2,expected_term=1,observed_term=2,passed=False)}
        stamp = dict(exit_code=1)
        self.assertEqual(q.startup_outcome(docs,stamp)["status"],"term_mismatch")
        with self.assertRaisesRegex(ValueError,"contains preload"):
            q.startup_outcome(dict(docs, **{"evidence/preload.json":{}}),stamp)

    def test_real_old_baseline_with_stale_deadline(self):
        _, docs, _, _ = q.load_archive(EVIDENCE/"section-170/runs","p00-baseline")
        window = docs["evidence/block-000.json"]["warmup"]
        q.check_runtime_affinity(docs["evidence/cpu-block-000-warmup.json"],window,
                                 docs["evidence/run.json"]["processes"])
        bad = deepcopy(docs["evidence/cpu-block-000-warmup.json"])
        bad["boundaries"]["window_end"]["timer"]["Ok"]["affinity"] = "5"
        with self.assertRaisesRegex(ValueError,"timer placement"):
            q.check_runtime_affinity(bad,window,docs["evidence/run.json"]["processes"])
        with self.assertRaisesRegex(ValueError,"pacer or release differs"):
            q.phase(window,"warmup",docs["evidence/plan.json"]["slots"],
                    docs["evidence/preload.json"]["value_sha256"],
                    docs["evidence/run.json"]["processes"],{},None)

    def test_rank_and_tick_boundaries(self):
        self.assertTrue(same_rank(100,105))
        self.assertFalse(same_rank(100,106))
        self.assertTrue(cpu_ok(352,352))
        self.assertFalse(cpu_ok(351,351))
        issued = {a:Counter(dict.fromkeys(PROCESS,1800)) for a in "AB"}
        issued["B"]["member/0"] = 2300
        stats = q.cpu_report(issued,{a:Counter() for a in "AB"})
        self.assertTrue(stats["aggregate_passed"])
        self.assertFalse(stats["every_process_passed"])

    def test_on_rejects_missing_decisive_proof(self):
        per_slot = {0:10,1:11,2:12}
        row = dict(owner_coverage=dict(successes_by_slot=per_slot, successful_contexts_seen_by_slot=per_slot,
                   count_match=True,id_binding=dict(complete=True), decisive_proofs=deepcopy(per_slot),
                   missing_or_ambiguous_proofs={}))
        self.assertTrue(q.has_complete_on_proofs(row))
        row["owner_coverage"]["decisive_proofs"][1] -= 1
        self.assertFalse(q.has_complete_on_proofs(row))

    def test_cross_build_control_and_premature_on(self):
        rows = [dict(tag=t,mode=m,order=o,status="unissued")
                for t,m,o in zip(q.TAGS,q.MODES,q.ORDERS)]
        for idx,row in enumerate(rows[:5]):
            row.update(status="verified", archive_sha256=str(idx)*64, windows=[dict(passed=True)]*16,
                       ranks={pop: {metric:dict(a_ns=100,b_ns=100)
                              for metric in ("reply_from_schedule","reply_from_sdk")}
                              for pop in ("all","follower_slot_0","follower_slot_1")},
                       cpu=dict(by_process={name:dict(issue_a_ticks=400,issue_b_ticks=400) for name in PROCESS}))
            if idx == 0:
                row["observer"] = dict(verified_baseline_absence=True)
            else:
                row["observer"] = dict(status="complete",
                    windows=[dict(index=i,arm=arm,on=False,measurement_present=True,
                                  members=[dict(slot=j,written=0,attempted=0,dropped=0) for j in range(3)])
                             for i,arm in enumerate(row["order"])])
        self.assertTrue(q.campaign_report(rows,"a"*64)["controls_admissible"])
        rows[3]["ranks"]["all"]["reply_from_schedule"] = dict(a_ns=106,b_ns=106)
        denied = q.campaign_report(rows,"a"*64)
        self.assertFalse(denied["controls_admissible"])
        self.assertFalse(denied["baseline_matches"]["q03-off-off"]["passed"])
        rows[-1]["status"] = "startup_stop"
        with self.assertRaisesRegex(ValueError,"premature OFF/ON"):
            q.campaign_report(rows,"a"*64)

    def test_startup_abort_preserves_ineligible_campaign(self):
        rows = [dict(tag=t,mode=m,order=o,status="startup_stop" if i<5 else "unissued")
                for i,(t,m,o) in enumerate(zip(q.TAGS,q.MODES,q.ORDERS))]
        outcome = q.campaign_report(rows,"a"*64)
        self.assertFalse(outcome["controls_admissible"])
        self.assertEqual(outcome["off_off_passed"],0)
        self.assertEqual(set(outcome["baseline_matches"]),{"q01-off-off","q03-off-off"})
        rows[-1]["status"] = "startup_stop"
        with self.assertRaisesRegex(ValueError,"without prior"):
            q.campaign_report(rows,"a"*64)


if __name__ == "__main__":
    unittest.main()
