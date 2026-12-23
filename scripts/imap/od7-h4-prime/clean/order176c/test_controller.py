"""Negative controls applied after decoding, plus an on-disk manifest check."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import controller as c


class Controller(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stage = c.ROOT / "section-176c"
        cls.trial = stage / "trial-01"
        cls.positions, cls.plans = c.plans(stage)
        cls.build = c.build_receipt(stage)["build"]
        cls.base = cls.trial / "cycles"

    def run_case(self, case, modify):
        if case in c.CONTROLS:
            group, name = "controls", c.CONTROLS[case][0]
        else:
            group, name = "matrix", case
        record = self.positions[name]
        files = c.load_case(self.base / group / case)
        placement = self.plans[record["plans"]["measurement_sha256"]]["placement"]
        c.check_cycle(files, record, case, placement)
        modify(files)
        with self.assertRaises((ValueError, KeyError)):
            c.check_cycle(files, record, case, placement)

    def test_inventory(self):
        with tempfile.TemporaryDirectory(dir=c.ROOT) as tmp:
            root = Path(tmp)
            data = root / "run.json"
            data.write_text("{}", encoding="utf-8")
            (root / "manifest.json").write_text(json.dumps({"files": {"run.json": c.sha(data)}}))
            self.assertEqual({"run.json": {}}, c.load_case(root))
            data.write_text('{"passed":true}')
            with self.assertRaisesRegex(ValueError, "inventory"):
                c.load_case(root)

    def test_build_evidence(self):
        stage = self.trial.parent
        with tempfile.TemporaryDirectory(dir=c.ROOT) as tmp:
            work = Path(tmp)
            tools = work / "tools"
            shutil.copytree(stage / "rust01/tools", tools)
            c.check_tools(tools)
            (tools / "order176c/install.py").unlink()
            with self.assertRaisesRegex(ValueError, "inventory"):
                c.check_tools(tools)
            pins = (stage / "control.sha256").read_text()
            changed = work / "control.sha256"
            changed.write_text(pins.replace(c.CONTROL[1], "0" + c.CONTROL[1][1:]))
            with self.assertRaisesRegex(ValueError, "control pins"):
                c.check_control(changed, self.build)

    def test_legacy_exit_and_test_count(self):
        original = self.trial.parent / "legacy-01/calibration-e-linux"
        with tempfile.TemporaryDirectory(dir=c.ROOT) as tmp:
            work = Path(tmp)
            for path in original.iterdir():
                if path.suffix in (".log", ".exit"):
                    shutil.copyfile(path, work / path.name)
            c.check_legacy(work)
            for stem in ("register", "admit"):
                for suffix, value in (("exit", "101"), ("log", "running 0 tests")):
                    path = work / f"{stem}.{suffix}"
                    path.write_text(value)
                    with self.assertRaisesRegex(ValueError, "registration"):
                        c.check_legacy(work)
                    shutil.copyfile(original / path.name, path)

    def test_registry(self):
        folder = self.trial / "registration"
        ref = c.read(folder / "aa-2-cap4/reference.json")
        pos = self.positions["aa-2-cap4"]
        c.native(ref, pos, self.build, False)
        other = c.read(folder / "aa-3-cap4/reference.json")
        with self.assertRaisesRegex(ValueError, "binding"):
            c.native(other, pos, self.build, False)
        for key in ("daemon_sha256", "harness_sha256"):
            broken = deepcopy(ref)
            broken["build"][key] = "0"*64
            with self.assertRaisesRegex(ValueError, "binary"):
                c.native(broken, pos, self.build, False)
        for field in ("grid", "members", "harness"):
            broken = deepcopy(ref)
            broken["cpu"][field] = ["0"]
            with self.assertRaisesRegex(ValueError, "CPU"):
                c.native(broken, pos, self.build, False)

    def test_incomplete_promotion(self):
        for case in c.CONTROLS:
            if case != "legacy-complete":
                with self.subTest(case=case):
                    self.run_case(case, lambda f: f["verdict.json"].update(passed=True, error=None))

    def test_omitted_and_substituted_boundary(self):
        for change in (
                lambda f: f.pop("owners-block-000-before-issue.json"),
                lambda f: f.pop("cleanup-local.json"),
                lambda f: f.pop("verdict.json"),
                lambda f: f.update({"block-008.json": f["block-000.json"]}),
                lambda f: f["scope.json"].update(actual_io=True),
                lambda f: f["run.json"]["order176b"]["position"].update(traversal=3),
                lambda f: f["run.json"].update(stage="calibration"),
                lambda f: f["run.json"].update(paced_in_flight_limit=1025),
                lambda f: f["block-000.json"].update(warmup_plan_sha256=f["block-000.json"]["plan_sha256"]),
                lambda f: f["block-000.json"]["placement"]["before"]["Ok"]["leader"].update(term=2),
                lambda f: f["block-000.json"]["readiness"]["at_window"]["Ok"][1].update(status=503),
                lambda f: f["block-000.json"]["write_counters"]["after"].update(Ok=[1, 0, 0]),
                lambda f: f["block-000.json"].update(free_root_bytes=64 * 2**20 - 1),
                lambda f: f["owners-block-001-before.json"]["phases"].reverse(),
                lambda f: f["owners-block-001-before-issue.json"]["phases"][0].update(plan_sha256="a"*64),
                lambda f: f["owners-final.json"].update(passed=False),
                lambda f: f["events.json"].pop(5)):
            self.run_case("aa-2-cap4", change)

    def test_between_phase_loss_or_resumption(self):
        for change in (
                lambda f: f["block-002.json"].update(warmup=None),
                lambda f: f["block-002.json"].update(measurement=f["block-001.json"]["measurement"]),
                lambda f: f["block-002.json"].update(passed=True, issue=None),
                lambda f: f["events.json"].insert(30, f["events.json"][7]),
                lambda f: f["owners-block-002-before-issue.json"].update(passed=True),
                lambda f: f["events.json"].pop()):
            self.run_case("before-issue-late", change)

    def test_secondary_errors_must_not_hide_the_first(self):
        self.run_case("warmup-and-before-issue", lambda f: f["block-001.json"].update(issue=c.ISSUE))
        self.run_case("warmup-and-before-issue", lambda f: f["cleanup-local.json"].update(passed=True))
        self.run_case("warmup-and-before-issue", lambda f: f["owners-block-001-before-issue.json"].update(issue=None))

    def test_legacy_has_own_shape(self):
        self.run_case("legacy-complete", lambda f: f["run.json"].update(order176b=None))
        self.run_case("legacy-before-issue", lambda f: f.update({"block-001.json": f["block-000.json"]}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
