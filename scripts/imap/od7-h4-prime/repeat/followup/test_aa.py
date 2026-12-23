"""Offline sequencing and arithmetic checks for the §161 A/A driver."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aa


def pair_report(*eligible):
    rows, comparisons = [], []
    for cell in eligible:
        for replicate, profiles in ((1, ("plain", "instrumented")), (2, ("instrumented", "plain"))):
            positions = [len(rows), len(rows) + 1]
            for profile, slot in zip(profiles, positions, strict=True):
                rows.append(dict(cell=cell, replicate=replicate, profile=profile, status="verified",
                                 slot=slot, attempt=f"test-{slot}", seal_sha256="1"*64,
                                 analysis_sha256="2"*64, archive_sha256="3"*64))
            comparisons.append(dict(cell=cell, replicate=replicate, positions=positions,
                                    arms={"A": {"passed": True}, "B": {"passed": True}}))
    return dict(step="pair", complete=True, rows=rows, comparisons=comparisons, blocked={},
                eligible=list(eligible), qualification=False)


class SchedulerTests(unittest.TestCase):
    def test_only_cells_with_full_pair_admission_enter_each_round(self):
        chosen = ("b-linux-both", "d-c1-both")
        decisions = aa.decisions_from_pair(pair_report(*chosen))
        outline, specs = aa.prospective("raa-01-p", decisions, "1"*64)
        self.assertEqual(len(outline), 20)
        self.assertEqual([x["cell"] for x in specs], [*chosen, *reversed(chosen), *reversed(chosen), *chosen])
        self.assertEqual([x["order"] for x in specs], [x for x in aa.ORDERS for _ in chosen])
        self.assertEqual([x["slot"] for x in specs], list(range(8)))
        self.assertTrue(all(x["sensors"] == "off" and x["arm_a"] == x["arm_b"] == {
            "marked": False, "generator": x["cell"].split("-")[1]} for x in specs))
        self.assertEqual({x["operations_per_block"] for x in specs if x["cell"] == chosen[0]}, {12_288})
        self.assertEqual({x["operations_per_block"] for x in specs if x["cell"] == chosen[1]}, {16_384})
        self.assertEqual(sum(r["slot"] is None for r in outline), 12)

    def test_rejects_missing_mirror_wrong_build_kind_and_failed_comparison(self):
        for change in (
                lambda row: row.update(step="plain"),
                lambda row: row.update(complete=False),
                lambda row: row.update(qualification=True),
                lambda row: row["rows"].pop(),
                lambda row: row["rows"][3].update(status="not_admitted"),
                lambda row: row["comparisons"][1]["arms"]["B"].update(passed=False),
                lambda row: row["comparisons"][1].update(positions=[1, 2]),
                lambda row: row["rows"][2].update(profile="plain")):
            report = pair_report("e-linux-both")
            change(report)
            with self.assertRaises(ValueError):
                aa.decisions_from_pair(report)

    def test_plan_without_predecessor_cannot_be_prepared(self):
        path = Path.cwd()
        preview = aa.make(path, "raa-01", None)
        self.assertTrue(preview["preview"])
        self.assertEqual(len(preview["positions"]), 20)
        self.assertIsNone(preview["profile"])
        self.assertTrue(all(r["slot"] is None for r in preview["positions"]))
        with self.assertRaisesRegex(ValueError, "current closed P/I"):
            aa.prepare(path, preview)

    def test_existing_repeat_launcher_accepts_both_unmarked_denominators(self):
        from control import private_module

        build = {"synthetic": True}
        build_sha = aa.c.digest(aa.c.json_bytes(build))
        decisions = aa.decisions_from_pair(pair_report("b-linux-both", "d-c1-both"))
        _, specs = aa.prospective("raa-01-p", decisions, build_sha)
        profile = dict(profile="plain", scope="raa-01-p", phase="aa", attempts=specs, scratch=1024**3,
                       budget=dict(ext4_peak_bytes=256*1024**2, drain_reserve_bytes=64*1024**2,
                                   local_peak_bytes=2048*1024**2, max_seconds=600, drain_seconds=30))
        launch = aa.runner(dict(profile=profile, program_sha256=aa.sha(aa.SELF)))
        code = launch.compose.compose().decode()
        module = private_module("_synthetic_aa", aa.SELF, code)
        for row in specs:
            module.prime_inputs(row, profile["scope"], build)
        row = dict(specs[1], operations_per_block=12_288)
        with self.assertRaisesRegex(ValueError, "unregistered repeat measure"):
            module.prime_inputs(row, profile["scope"], build)
        row = dict(specs[1], arm_b={"marked": True, "generator": "c1"})
        with self.assertRaisesRegex(ValueError, "unregistered repeat measure"):
            module.prime_inputs(row, profile["scope"], build)

    def test_zero_admitted_cells_do_not_register_native_traffic(self):
        report = pair_report()
        decisions = aa.decisions_from_pair(report)
        outline, specs = aa.prospective("no-admission-p", decisions, None)
        self.assertEqual(specs, [])
        self.assertTrue(all(row["status"] == "withheld" and row["reason"] for row in outline))
        with tempfile.TemporaryDirectory(dir=self.work) as temp:
            path = Path(temp)
            plan = dict(scope="zero", previous="pair", preview=False, profile=None, positions=outline)
            with patch.object(aa, "make", return_value=plan), patch.object(aa, "runner") as native:
                aa.prepare(path, plan)
                result = aa.run(path.resolve(), "zero")
                self.assertEqual(result["eligible"], [])
                self.assertEqual(len(result["rows"]), 20)
                native.assert_not_called()

    work = aa.seq.WORK / "aa-dev"


class GateTests(unittest.TestCase):
    counts = dict(all=65_536, follower_slot_0=22_000, follower_slot_1=21_768)

    def metrics(self):
        return {population: {clock: dict(a_p99_ns=1000, b_p99_ns=1050, count_per_arm=counts,
                                         within_5_percent=True) for clock in aa.CLOCKS}
                for population, counts in self.counts.items()}

    def test_integer_threshold_checks_all_six(self):
        point = self.metrics()
        self.assertEqual(len(aa.six_checks(point, self.counts)), 6)
        self.assertTrue(all(aa.six_checks(point, self.counts).values()))
        point["follower_slot_1"]["reply_from_sdk"].update(b_p99_ns=1051, within_5_percent=False)
        failed = [name for name, result in aa.six_checks(point, self.counts).items() if not result]
        self.assertEqual(failed, ["follower_slot_1/reply_from_sdk"])

    def test_wrong_counts_missing_clock_empty_base_or_copied_flags_rejected(self):
        for change in (
                lambda x: x.pop("follower_slot_0"),
                lambda x: x["all"].pop("reply_from_sdk"),
                lambda x: x["follower_slot_1"]["reply_from_sdk"].update(count_per_arm=21_767),
                lambda x: x["all"]["reply_from_sdk"].update(a_p99_ns=0),
                lambda x: x["all"]["reply_from_sdk"].update(b_p99_ns=1051)):
            point = self.metrics()
            change(point)
            with self.assertRaises(ValueError):
                aa.six_checks(point, self.counts)

    def test_owner_populations_are_reconstructed_for_both_registered_arms(self):
        spec = {"order": aa.ORDERS[0], "operations_per_block": 16_384}
        reference = {"leader_slot": 2, "plans": {
            f"block-{index:03}-measurement": {"k_histogram_by_endpoint": [
                {"1": 5499}, {"2": 5441}, {"3": 5441},
            ]} for index in range(8)
        }}
        self.assertEqual(aa.expected_counts(reference, spec), self.counts)
        changed = deepcopy(reference)
        changed["plans"]["block-000-measurement"]["k_histogram_by_endpoint"] = [{"1": 5498}, {"2": 5442}, {"3": 5441}]
        with self.assertRaisesRegex(ValueError, "owner-arm populations"):
            aa.expected_counts(changed, spec)


class LocalLaunch:
    def __init__(self, path, specs, joined, fail, technical):
        self.path, self.specs, self.joined = path, specs, joined
        self.fail, self.technical = fail, technical
        self.registered_slot = None

    def launch(self, work, scope, start, stop):
        assert self.path.name == scope and self.registered_slot == start == stop
        self.joined.append(start)
        name = self.specs[start]["attempt_id"]
        folder = self.path / "attempts" / name
        folder.mkdir()
        (folder / "test-receipt.txt").write_text(name, encoding="utf-8")
        if start == self.technical:
            raise OSError("synthetic capture failure")
        return 3 if start == self.fail else 0


class SequenceTests(unittest.TestCase):
    def fake_run(self, fail=None, technical=None, mutate=None):
        directory = SchedulerTests.work
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            work = Path(temp).resolve()
            out = work / "raa-01"
            out.mkdir()
            aa.save(out / "registered.json", {"test": True})
            launch = work / "raa-01-p"
            (launch / "attempts").mkdir(parents=True)
            decisions = aa.decisions_from_pair(pair_report("b-linux-both", "d-c1-both"))
            positions, specs = aa.prospective(launch.name, decisions, "4"*64)
            plan = dict(scope=out.name, previous="paired", positions=positions)
            issued = []
            active = LocalLaunch(launch, specs, issued, fail, technical)

            def result(directory, folder, spec):
                self.assertEqual(folder.name, (folder / "test-receipt.txt").read_text())
                self.assertTrue((folder / "repeat-seal.json").is_file())
                slot = spec["slot"]
                report = dict(started_utc=f"2026-12-17T00:00:{slot:02}+00:00",
                              finished_utc=f"2026-12-17T00:00:{slot:02}+00:00")
                return report, dict(slot=slot, cell=spec["cell"],
                                    status="not_admitted" if slot == fail else "verified")

            with patch.object(aa, "unchanged"), patch.object(aa.seq, "bind_attempt", return_value={"proof": True}), \
                    patch.object(aa, "checked_result", side_effect=result):
                emitted = aa.evaluate(work, out, plan, active, launch, specs, issue=True)
                self.assertEqual(emitted, aa.evaluate(work, out, plan, active, launch, specs))
                if mutate:
                    mutate(launch, specs)
                    with self.assertRaises(ValueError):
                        aa.evaluate(work, out, plan, active, launch, specs)
                return issued, emitted

    def test_first_p99_failure_only_stops_that_cell(self):
        issued, report = self.fake_run(fail=0)
        self.assertEqual(issued, [0, 1, 2, 4, 7])
        self.assertEqual(report["eligible"], ["d-c1-both"])
        self.assertEqual(report["blocked"], {"b-linux-both": "aa-b-linux-1"})
        self.assertEqual(sum(x["outcome"]["status"] == "unissued" for x in report["rows"] if x["outcome"]), 3)

    def test_technical_issue_preserved_and_all_future_rows_withheld(self):
        issued, report = self.fake_run(technical=1)
        self.assertEqual(issued, [0, 1])
        self.assertEqual(report["eligible"], [])
        self.assertEqual(report["technical_stop"]["slot"], 1)
        self.assertIn("test-receipt.txt", report["technical_stop"]["preserved"])
        self.assertEqual(sum(x["outcome"]["status"] == "unissued" for x in report["rows"] if x["outcome"]), 6)

    def test_rejects_replaced_unissued_or_rewritten_technical_output(self):
        def replace(launch, specs):
            folder = launch / "attempts" / specs[3]["attempt_id"]
            (folder / "test-receipt.txt").write_text("duplicate")
        self.fake_run(fail=0, mutate=replace)

        def rewrite(launch, specs):
            folder = launch / "attempts" / specs[1]["attempt_id"]
            (folder / "test-receipt.txt").write_text("rewritten")
        self.fake_run(technical=1, mutate=rewrite)


if __name__ == "__main__":
    SchedulerTests.work.mkdir(exist_ok=True)
    unittest.main()
