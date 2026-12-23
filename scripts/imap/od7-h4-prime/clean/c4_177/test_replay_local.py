"""Boundary checks for local population and history accounting. No deployment."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib

import matrix
import replay_local as replay


def grouped():
    tables = {"ranks": [], "cpu": []}
    for row in matrix.roster()[4:]:
        for arm in "AB":
            for role, count in zip(replay.ROLES, (49152, 16500, 16324, 16328)):
                value = 1050 if row.policy == "E" else 1000
                tables["ranks"].append(dict(position=row.attempt_id, arm=arm, role=role,
                                            schedule_ns=value, sdk_ns=900, count=count))
            for proc in replay.PROCESSES:
                tables["cpu"].append(dict(position=row.attempt_id, arm=arm, process=proc,
                                          count=49152, window_ticks=0 if row.policy=="B" else 1,
                                          ns_get=0 if row.policy=="B" else 1e7/49152, clk_tck=100))
    return tables


class ReplayTests(unittest.TestCase):
    def test_reverse_keeps_base_and_compares_every_arm(self):
        tables = grouped()
        groups, costs = replay.comparisons(matrix.roster(), tables)
        primary = [r for r in groups if r["within_local_bound"] != ""]
        self.assertEqual(len(primary), 8)
        self.assertEqual(len(groups), 64)
        self.assertEqual(len(costs), 40)
        self.assertEqual({r["run_order"] for r in primary}, {"BE","EB"})
        self.assertTrue(all(r["within_local_bound"] == 1 and r["delta_ns"] == 50 for r in primary))
        self.assertTrue(all(r["delta_pct"] == "" and r["delta_ns_get"] > 0 for r in costs))

    def test_one_ns_over_on_second_pass(self):
        tables = grouped()
        for v in tables["ranks"]:
            if v["position"]=="full-c4-e-128-2" and v["arm"]=="B" and v["role"]=="all":
                v["schedule_ns"] += 1
        groups, _ = replay.comparisons(matrix.roster(), tables)
        bad = [v for v in groups if v["within_local_bound"] == 0]
        self.assertEqual(len(bad),1)
        self.assertEqual((bad[0]["payload_bytes"],bad[0]["arm"],bad[0]["traversal"]), (128,"B",2))

    def test_invalid_units(self):
        tables = grouped()
        tables["cpu"][0]["clk_tck"] = 1000
        with self.assertRaisesRegex(ValueError, "CPU units"):
            replay.comparisons(matrix.roster(),tables)

    def test_open_endpoints_and_ties(self):
        def event(slot, start, reply):
            return dict(owner_slot=slot,primary=dict(start_ns=start,reply_ns=reply))
        events = [event(1,2,5), event(1,2,4),event(0,1,3),event(1,4,7),event(2,7,10)]
        self.assertEqual([x[1:] for x in replay.active_at_entry(events)], [
            (0,0,False),(1,0,True),(1,0,True),(1,1,False),(0,0,False)])

    def test_fifth_active_call(self):
        calls = [dict(owner_slot=0, primary=dict(start_ns=i,reply_ns=10)) for i in range(5)]
        with self.assertRaisesRegex(ValueError,"four SDK"):
            list(replay.active_at_entry(calls))

    def test_missing_extra_and_duplicate_witness(self):
        with TemporaryDirectory() as name:
            path = Path(name)
            folder = path/"files"
            folder.mkdir()
            (folder/"a").write_bytes(b"abc")
            sums = path/"list"
            row = hashlib.sha256(b"abc").hexdigest() + "  a\n"
            sums.write_text(row,encoding="utf-8")
            self.assertEqual(len(replay.manifest(folder,sums)),1)
            for s in ("", row*2):
                sums.write_text(s,encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"manifest"):
                    replay.manifest(folder,sums)
            sums.write_text(row,encoding="utf-8")
            (folder/"b").write_bytes(b"abc")
            with self.assertRaisesRegex(ValueError,"manifest"):
                replay.manifest(folder,sums)


if __name__=="__main__":
    unittest.main()
