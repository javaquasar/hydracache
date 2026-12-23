"""Negative controls for audit logic, independent of actual §170 runs."""
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import tempfile
import tarfile
import unittest

from check_controls import (ORDERS, PROCESS, campaign, cpu_ok, cpu_report, load_archive, rank,
                            register, same_rank, totals_ranks)


class Checks(unittest.TestCase):
    def fixture(self):
        names = ["baseline"]+["off_off"]*4+["off_on"]*4
        orders = [ORDERS[0]]+list(ORDERS)*2+list(reversed(ORDERS))*2
        return dict(runner_sha256="b"*64,
                    cases=[dict(tag=f"case-{i}",mode=mode,order=order,
                                harness_sha256="c"*64,server_sha256=("a" if i else "d")*64)
                           for i,(mode,order) in enumerate(zip(names,orders))])

    def test_exact_p99_and_five_percent_boundaries(self):
        self.assertEqual(rank(list(range(100,0,-1))),99)
        self.assertTrue(same_rank(100,105))
        self.assertTrue(same_rank(100,95))
        self.assertFalse(same_rank(100,106))
        self.assertFalse(same_rank(100,94))

    def test_cpu_aggregate_cannot_mask_one_member(self):
        issued = {a:Counter(dict.fromkeys(PROCESS,1800)) for a in "AB"}
        issued["B"]["member/0"] = 2300
        drain = {a:Counter() for a in "AB"}
        result = cpu_report(issued,drain)
        self.assertTrue(result["aggregate_passed"])
        self.assertFalse(result["every_process_passed"])
        self.assertFalse(result["by_process"]["member/0"]["passed"])

    def test_no_cost_cpu_reachability(self):
        self.assertTrue(cpu_ok(352,352))
        self.assertFalse(cpu_ok(351,351))
        self.assertTrue(cpu_ok(532,568))
        self.assertFalse(cpu_ok(532,569))
        self.assertFalse(cpu_ok(32,0))

    def test_truncated_arm_refuses_ranking(self):
        values = {a:{0:[(10,9)]*16500,1:[(10,9)]*16324,2:[(10,9)]*16328} for a in "AB"}
        self.assertEqual(totals_ranks(values)["all"]["reply_from_sdk"]["count"],49152)
        values["B"][2].pop()
        with self.assertRaisesRegex(ValueError,"denominator"):
            totals_ranks(values)

    def test_only_one_candidate_binary(self):
        spec = self.fixture()
        self.assertEqual(len(list(register(spec,False))),9)
        spec["cases"][-1]["server_sha256"] = "e"*64
        with self.assertRaisesRegex(ValueError,"one observer build"):
            list(register(spec,False))

    def test_wrong_order_in_pre_registration_is_rejected(self):
        spec = self.fixture()
        spec["cases"][-1]["order"] = ORDERS[1]
        with self.assertRaisesRegex(ValueError,"counterbalanced"):
            list(register(spec,False))

    def test_unissued_off_on_after_offoff_failure_is_valid(self):
        cases = self.fixture()["cases"]
        rows = [dict(x,status="technical_stop" if x["mode"] != "off_on" else "unissued") for x in cases]
        report = campaign(rows,False)
        self.assertEqual(report["off_off_passed"],0)
        self.assertEqual(report["off_on_started"],0)
        rows[-1]["status"] = "technical_stop"
        with self.assertRaisesRegex(ValueError,"without prior"):
            campaign(rows,False)

    def test_rejects_outer_and_internal_tampering(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temporary:
            runs = Path(temporary)
            self.assertIsNone(load_archive(runs,"case"))
            outer, archive = runs/"case.json",runs/"case.tar.gz"
            stamp = dict(tag="case")
            receipt = json.dumps(stamp).encode()
            good_hash = hashlib.sha256(receipt).hexdigest()
            for good in (True,False):
                with tarfile.open(archive, "w:gz") as pkg:
                    for name, body in {"receipt.json":receipt,"SHA256SUMS":
                                       f"{good_hash if good else '0'*64}  receipt.json\n".encode()}.items():
                        member = tarfile.TarInfo(name)
                        member.size = len(body)
                        pkg.addfile(member,io.BytesIO(body))
                saved = dict(receipt=stamp, files=2,bytes=archive.stat().st_size,
                             sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
                outer.write_text(json.dumps(saved),encoding="utf-8")
                if good:
                    self.assertEqual(load_archive(runs,"case")[1]["receipt.json"],stamp)
                    saved["bytes"] += 1
                    outer.write_text(json.dumps(saved),encoding="utf-8")
                    with self.assertRaisesRegex(ValueError,"outer"):
                        load_archive(runs,"case")
                else:
                    with self.assertRaisesRegex(ValueError,"internal"):
                        load_archive(runs,"case")


if __name__ == "__main__":
    unittest.main()
