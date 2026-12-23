"""Offline contract checks for the §174 scheduler and comparison audit."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import controller as c


def sha(value):
    return c.digest(str(value))


def plan(calibrated=True):
    return c.make_plan("clean-local", sha("protocol"), sha("build"), {"source.py": sha("source")},
                       sha("calibration") if calibrated else None)


def attempt(registration, slot, a=1000, b=None, failure=None, origin="simulated"):
    if b is None:
        b = a
    row = registration["slots"][slot]
    ranks = None if failure else {
        arm: {pop: dict(reply_from_sdk=value, reply_from_schedule=value + 10) for pop in c.POPS}
        for arm, value in zip(c.ARMS, (a, b), strict=True)
    }
    rare = None
    if row["mode"] == "c1" and not failure:
        rare = {arm: dict(sdk_n=65536, sdk_ge_25_ms=11, sdk_ge_40_ms=2, sdk_p9999_ns=30_000_000)
                for arm in c.ARMS}
    return c.record(registration, slot, sha(("archive", slot)), ranks, failure,
                    rare=rare, origin=origin)


class Controller(unittest.TestCase):
    def setUp(self):
        self.plan = plan()

    def evaluate(self, records, trusted=None):
        return c.evaluate(self.plan, records, trusted_records=trusted)

    def test_roster_and_initial_status(self):
        rows = self.plan["slots"]
        self.assertEqual(len(rows), 24)
        self.assertEqual([x["slot"] for x in rows], list(range(24)))
        self.assertEqual(len({x["attempt_id"] for x in rows}), 24)
        for policy, mode in c.CELLS:
            rounds = [x for x in rows if (x["policy"], x["mode"], x["phase"]) == (policy, mode, "aa")]
            self.assertEqual([x["order"] for x in rounds], list(c.ORDERS))
            self.assertTrue(all(x["ops"] == (16384 if mode == "c1" else 12288) for x in rounds))
        self.assertEqual([x["policy"] for x in rows[16:]], list("BEEBBEEB"))
        self.assertEqual([x["order"] for x in rows[16:20]], ["ABBABAAB"]*2+["BAABABBA"]*2)
        self.assertEqual(self.plan["workload"]["seed"], 75007)
        self.assertEqual(self.plan["workload"]["leader_slot"], 2)
        self.assertEqual(self.plan["workload"]["payload_bytes"], 128)
        self.assertEqual(self.plan["workload"]["nominal_rtt_us"], 200)
        result = self.evaluate([])
        self.assertEqual(result["next_offline_slot"], 0)
        self.assertEqual([x["status"] for x in result["attempts"][16:]], ["awaiting_aa"]*8)
        self.assertFalse(result["execution_authorized"])

    def test_signed_contrasts_and_both_orders(self):
        results = [attempt(self.plan, i) for i in range(16)]
        for row in self.plan["slots"][16:]:
            a, b = (2000, 2300) if row["policy"] == "B" else (500, 3000)
            results.append(attempt(self.plan, row["slot"], a, b))
        verdict = self.evaluate(results)
        self.assertEqual(verdict["comparison_complete"], dict(linux=True, c1=True))
        self.assertEqual(len(verdict["effects"]), 4)
        self.assertTrue(all(x["passed"] == 4 and not x["failed"] for x in verdict["aa"].values()))
        self.assertEqual([x["process_order"] for x in verdict["effects"]], [["B", "E"], ["E", "B"]]*2)
        for contrast in verdict["effects"]:
            self.assertEqual(len(contrast["p99"]["A"]), 6)
            self.assertEqual(len(contrast["p99"]["B"]), 6)
            metric = "all/reply_from_sdk"
            self.assertEqual(contrast["p99"]["A"][metric], dict(baseline_ns=2000, candidate_ns=500,
                                                               delta_ns=-1500))
            self.assertEqual(contrast["p99"]["B"][metric]["delta_ns"], 700)
        self.assertFalse(verdict["qualification"])

    def test_pair_is_not_complete_from_one_order(self):
        results = [attempt(self.plan, i) for i in range(18)]
        verdict = self.evaluate(results)
        self.assertEqual(len(verdict["effects"]), 1)
        self.assertFalse(verdict["comparison_complete"]["linux"])
        self.assertEqual(verdict["next_offline_slot"], 18)

    def test_exact_five_percent_bound_is_inclusive(self):
        for value in (1050, 950):
            with self.subTest(value=value):
                verdict = self.evaluate([attempt(self.plan, 0, 1000, value)])
                self.assertEqual(verdict["attempts"][0]["status"], "passed")
        for value in (1051, 949):
            with self.subTest(value=value):
                verdict = self.evaluate([attempt(self.plan, 0, 1000, value)])
                self.assertEqual(verdict["attempts"][0]["status"], "aa_miss")

    def test_one_follower_clock_blocks_one_mode(self):
        result = attempt(self.plan, 0)
        result["ranks"]["B"]["follower_slot_1"]["reply_from_schedule"] = 1061
        passed_slots = [x["slot"] for x in self.plan["slots"][1:16]
                        if (x["policy"], x["mode"]) != ("B", "linux")]
        records = [result, *(attempt(self.plan, i) for i in passed_slots)]
        verdict = self.evaluate(records)
        metrics = verdict["attempts"][0]["p99"]
        self.assertEqual(sum(m["within_5_percent"] for m in metrics.values()), 5)
        self.assertEqual([x["status"] for x in verdict["attempts"][16:20]], ["withheld"]*4)
        self.assertEqual(verdict["next_offline_slot"], 20)
        with self.assertRaisesRegex(ValueError, "wrong slot"):
            self.evaluate([*records, attempt(self.plan, 16)])
        verdict = self.evaluate([*records, *(attempt(self.plan, i) for i in range(20, 24))])
        self.assertEqual(verdict["comparison_complete"], dict(linux=False, c1=True))

    def test_technical_stop_survives_and_prevents_later_result(self):
        failure = attempt(self.plan, 1, failure="scope evidence not exported")
        verdict = self.evaluate([attempt(self.plan, 0), failure])
        self.assertEqual(verdict["technical_stop"], failure["row"]["attempt_id"])
        self.assertEqual(verdict["attempts"][1]["reason"], "scope evidence not exported")
        self.assertTrue(all(x["status"] == "withheld" for x in verdict["attempts"][2:]))
        self.assertIsNone(verdict["next_offline_slot"])
        with self.assertRaisesRegex(ValueError, "after stop"):
            self.evaluate([attempt(self.plan, 0), failure, attempt(self.plan, 2)])
        late = self.evaluate([*(attempt(self.plan, i) for i in range(17)),
                              attempt(self.plan, 17, failure="fixture terminated")])
        self.assertFalse(late["comparison_complete"]["linux"])
        self.assertFalse(late["effects"])

    def test_comparison_stop_preserves_completed_pairs_by_mode(self):
        complete = [attempt(self.plan, i) for i in range(24)]
        for failing_index, directions in ((19, 1), (20, 2)):
            with self.subTest(failing_index=failing_index):
                failed = attempt(self.plan, failing_index, failure="measurement archive incomplete")
                verdict = self.evaluate([*complete[:failing_index], failed])
                self.assertEqual(len(verdict["effects"]), directions)
                self.assertEqual(verdict["comparison_complete"], dict(linux=directions == 2, c1=False))
                self.assertEqual(verdict["technical_stop"], failed["row"]["attempt_id"])
                self.assertIsNone(verdict["next_offline_slot"])
                self.assertTrue(all(x["status"] == "withheld"
                                    for x in verdict["attempts"][failing_index + 1:]))

    def test_missing_reordered_wrong_binding_and_reused_archive(self):
        first, second = [attempt(self.plan, i) for i in (0, 1)]
        for records in ([second], [second, first], [first, first], [first, attempt(self.plan, 16)]):
            with self.subTest(records=records), self.assertRaisesRegex(ValueError, "wrong slot"):
                self.evaluate(records)
        self.assertEqual(self.evaluate([first])["next_offline_slot"], 1)
        copied = deepcopy(second)
        copied["archive_sha256"] = first["archive_sha256"]
        with self.assertRaisesRegex(ValueError, "archive reused"):
            self.evaluate([first, copied])
        for key, value in (("slot", False), ("mode", "c1"), ("sensors", "sdk"), ("order", "BAABABBA"),
                           ("policy", "E"), ("warmup", 100), ("ops", 16384)):
            with self.subTest(key=key):
                altered = deepcopy(first)
                altered["row"][key] = value
                with self.assertRaisesRegex(ValueError, "wrong slot"):
                    self.evaluate([altered])
        altered = deepcopy(first)
        altered["plan_sha256"] = sha("other-plan")
        with self.assertRaisesRegex(ValueError, "wrong slot"):
            self.evaluate([altered])

    def test_plan_cannot_be_resealed_after_changing_roster(self):
        for section, key, value in (("workload", "leader_slot", 0), ("workload", "seed", 7),
                                     ("workload", "map_sha256", sha("other-map"))):
            changed = deepcopy(self.plan)
            changed[section][key] = value
            changed["plan_sha256"] = c.digest({k: v for k, v in changed.items() if k != "plan_sha256"})
            with self.assertRaisesRegex(ValueError, "deterministic roster"):
                c.evaluate(changed, [])
        changed = deepcopy(self.plan)
        changed["build_sha256"] = sha("other-build")
        with self.assertRaisesRegex(ValueError, "deterministic roster"):
            c.evaluate(changed, [])

    def test_archival_receipts_require_trusted_index_and_calibration(self):
        report = attempt(self.plan, 0, origin="archive")
        index = {report["row"]["attempt_id"]: c.digest(report)}
        self.assertEqual(self.evaluate([report], index)["attempts"][0]["status"], "passed")
        self.assertEqual(self.evaluate([report], index)["origin"], "archive")
        self.assertFalse(self.evaluate([report], index)["execution_authorized"])
        with self.assertRaisesRegex(ValueError, "trusted archive index"):
            self.evaluate([report])
        with self.assertRaisesRegex(ValueError, "archival|archive replay needs pinned calibration"):
            uncalibrated = plan(False)
            item = attempt(uncalibrated, 0, origin="archive")
            c.evaluate(uncalibrated, [item], {item["row"]["attempt_id"]: c.digest(item)})
        with self.assertRaisesRegex(ValueError, "cannot be mixed"):
            self.evaluate([report, attempt(self.plan, 1)])
        with self.assertRaisesRegex(ValueError, "cannot be mixed"):
            self.evaluate([attempt(self.plan, 0), attempt(self.plan, 1, origin="archive")])
        altered = deepcopy(report)
        altered["ranks"]["B"]["all"]["reply_from_schedule"] += 1
        with self.assertRaisesRegex(ValueError, "verified archive index"):
            self.evaluate([altered], index)
        with self.assertRaisesRegex(ValueError, "verified archive index"):
            self.evaluate([report], {"incorrect-id": c.digest(report)})

    def test_incomplete_measurement_fails(self):
        for path in (("A",), ("B", "follower_slot_0"), ("A", "all", "reply_from_sdk")):
            item = attempt(self.plan, 0)
            mapping = item["ranks"]
            for field in path[:-1]:
                mapping = mapping[field]
            del mapping[path[-1]]
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.evaluate([item])
        item = attempt(self.plan, 0)
        item["ranks"]["A"]["all"]["reply_from_sdk"] = True
        with self.assertRaisesRegex(ValueError, "p99"):
            self.evaluate([item])
        item = attempt(self.plan, 0)
        item["ranks"]["A"]["all"]["reply_from_sdk"] = 1011
        with self.assertRaisesRegex(ValueError, "out of order"):
            self.evaluate([item])

    def test_c1_pauses_must_have_exact_population_and_coherent_ranks(self):
        rows = [attempt(self.plan, i) for i in range(3)]
        self.assertEqual(self.evaluate(rows)["attempts"][2]["rare"]["A"]["sdk_n"], 65536)
        for field, value in (("sdk_n", 49152), ("sdk_ge_40_ms", 12), ("sdk_ge_25_ms", 6),
                             ("sdk_p9999_ns", 40_000_000), ("sdk_p9999_ns", 999)):
            items = deepcopy(rows)
            items[2]["rare"]["A"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.evaluate(items)
        rows[2]["rare"] = None
        with self.assertRaisesRegex(ValueError, "C1 pause summaries"):
            self.evaluate(rows)

    def test_c1_p99_and_inclusive_pause_counts_agree_at_nearest_rank(self):
        for threshold, field, p9999 in ((25_000_000, "sdk_ge_25_ms", 30_000_000),
                                        (40_000_000, "sdk_ge_40_ms", 45_000_000)):
            for p99, count, accepted in ((threshold - 1, 655, True), (threshold, 656, True),
                                         (threshold, 655, False), (threshold - 1, 656, False)):
                with self.subTest(threshold=threshold, p99=p99, count=count):
                    # 65,536 - ceil(0.99 * 65,536) = 655 positions above the p99 rank.
                    records = [attempt(self.plan, i) for i in range(3)]
                    c1 = records[2]
                    c1["ranks"]["A"]["all"] = dict(reply_from_sdk=p99, reply_from_schedule=p99 + 10)
                    rare = c1["rare"]["A"]
                    rare.update(sdk_ge_25_ms=656, sdk_p9999_ns=p9999)
                    rare[field] = count
                    if accepted:
                        self.assertEqual(self.evaluate(records)["attempts"][2]["status"], "aa_miss")
                    else:
                        with self.assertRaisesRegex(ValueError, "C1 p99 and counts disagree"):
                            self.evaluate(records)

    def test_duplicate_keys_and_write_once(self):
        with tempfile.TemporaryDirectory(dir=c.ROOT) as work:
            dest = Path(work) / "output.json"
            c._write(dest, self.plan)
            self.assertEqual(c._read(dest), self.plan)
            with self.assertRaises(FileExistsError):
                c._write(dest, self.plan)
            dest.write_text('{"scope":"a","scope":"b"}')
            with self.assertRaisesRegex(ValueError, "duplicate JSON"):
                c._read(dest)

    def test_evaluate_cli_anchors_index_and_plan(self):
        with tempfile.TemporaryDirectory(dir=c.ROOT) as work:
            folder = Path(work)
            item = attempt(self.plan, 0, origin="archive")
            index = {item["row"]["attempt_id"]: c.digest(item)}
            for name, value in (("plan", self.plan), ("records", [item]), ("index", index)):
                c._write(folder / name, value)
            cli = [sys.executable, "-B", str(c.HERE), "evaluate", str(folder / "plan"),
                   str(folder / "records"), "--trusted-index", str(folder / "index")]
            result = subprocess.run(cli, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)
            result = subprocess.run(
                [*cli, "--expected-plan-sha256", self.plan["plan_sha256"],
                 "--expected-index-sha256", c.file_sha(folder / "index")],
                capture_output=True, check=True,
            )
            self.assertEqual(json.loads(result.stdout)["attempts"][0]["status"], "passed")


if __name__ == "__main__":
    unittest.main()
