from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import driver as stand

c = stand.ctl
g = stand.bridge
READY_SHA = "e" * 64
SCHED_SHA = "f" * 64
PROBES = dict(readiness_sha256=READY_SHA, scheduler_sha256=SCHED_SHA)
MOCK_BUILD = {"test": True}
BUDGET = g.TEST_BUDGET
SCRATCH = 1024**3


class StandDriver(unittest.TestCase):
    def setUp(self):
        artifact_dir = c.ROOT / "target/od7-pipeline-075/section-175/developer"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=artifact_dir)
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        build_pin = g.base.c.digest(g.base.c.json_bytes(MOCK_BUILD))
        self.calibration = c.make_plan("clean-175", c.file_sha(g.PROTOCOL), build_pin, g.pins())
        self.admission = self.work / "calibration.json"
        c._write(self.admission, dict(admitted=True, protocol_sha256=self.calibration["protocol_sha256"],
                                     build_receipt_sha256=build_pin, budget=BUDGET, scratch=SCRATCH))
        self.plan = c.make_plan("clean-175", c.file_sha(g.PROTOCOL), build_pin, g.pins(), c.file_sha(self.admission))

    def make(self, phase):
        if phase == "calibration":
            return stand.make_runner(self.calibration, phase, BUDGET, SCRATCH, **PROBES)
        return stand.make_runner(self.plan, phase, BUDGET, SCRATCH, admission=self.admission, **PROBES)

    def test_scoped_launcher_input_and_private_reader(self):
        for phase, first, n in (("calibration", 0, 4), ("aa", 0, 16), ("policy_comparison", 16, 8)):
            active = self.make(phase)
            workspace = self.calibration if phase == "calibration" else self.plan
            raw = active.compose.compose()
            scope = g.phase_scope(workspace["scope"], phase)
            private = g.base.private_module("clean_test", stand.HERE / "driver.py", raw.decode())
            self.assertEqual(private.PRIME_SHA, self.plan["protocol_sha256"])
            self.assertEqual(active.compose.PROTOCOL, private.PRIME_SHA)
            self.assertEqual(len(private.REPEAT_ROWS), n)
            self.assertEqual(private.REPEAT_ROWS[0]["slot"], first)
            self.assertEqual(("stop.wait(0.1)" in raw.decode()), phase == "calibration")
            for row in private.REPEAT_ROWS:
                active.repeat_reader.validate_spec(row, phase)
                private.prime_inputs(row, scope, MOCK_BUILD)
                for bad in (dict(row, sensors="sdk"), dict(row, quickack_variant="A"),
                            dict(row, arm_b=dict(row["arm_b"], marked=True)),
                            dict(row, operations_per_block=row["operations_per_block"] + 1)):
                    with self.assertRaises(ValueError):
                        private.prime_inputs(bad, scope, MOCK_BUILD)

    def test_reject_stale_admission_and_wrong_reserve(self):
        with self.assertRaisesRegex(ValueError, "missing or changed"):
            stand.make_runner(self.plan, "aa", BUDGET, SCRATCH, **PROBES)
        self.admission.write_bytes(self.admission.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "missing or changed"):
            self.make("aa")
        with self.assertRaisesRegex(ValueError, "drain reserve"):
            stand.make_runner(self.calibration, "calibration", BUDGET | {"drain_reserve_bytes": 1},
                              SCRATCH, **PROBES)

    def test_fresh_probes_drive_native_admission(self):
        readiness = self.work / stand.READY
        scheduler = self.work / stand.SCHEDULER
        for path in (readiness, scheduler):
            path.parent.mkdir()
        (self.work / stand.READY_OUTPUT).write_text("{}\n", encoding="utf-8")
        c._write(readiness, {"ready": True, "qualification": False,
                             "sha256": c.file_sha(self.work / stand.READY_OUTPUT)})
        content = "".join(f'0 {{"cpu":{i},"runtime_ns":5000,"runnable_wait_ns":2000000,"slices":2,'
                          '"interval_ns":350000000}\n' for i in [1, 2, 3, 4])
        scheduler.write_text(content, encoding="utf-8")
        pins = dict(readiness_sha256=c.file_sha(readiness), scheduler_sha256=c.file_sha(scheduler))
        actor = stand.make_runner(self.calibration, "calibration", BUDGET, SCRATCH, **pins)
        actor.verify_probes(self.work)
        self.assertEqual(actor.anchors(self.work)["clean_campaign_plan_sha256"], self.calibration["plan_sha256"])
        scheduler.write_text(content + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stand probes changed"):
            actor.verify_probes(self.work)

    def good(self, phase="policy_comparison"):
        return dict(qualification=False, sensors="off", status="verified",
                    comparison=dict(equivalence_required=phase=="aa"),
                    network=dict(effective_emulated_round_trip_ns=199936), traffic=dict(block_counts=[7]),
                    blocks=[dict(sensor_coverage=dict(sdk_by_slot=None, server_by_slot=None))])

    def test_only_aa_miss_can_be_nontechnical(self):
        aa = self.good("aa")
        aa["status"] = "not_admitted"
        self.assertEqual(stand._checked_status(aa, "aa"), 3)
        bad = deepcopy(aa)
        bad["comparison"]["equivalence_required"] = False
        with self.assertRaisesRegex(ValueError, "unclassified"):
            stand._checked_status(bad, "calibration")
        bad = aa | {"prime_stops": ["issued rate"]}
        with self.assertRaisesRegex(ValueError, "technical"):
            stand._checked_status(bad, "aa")
        bad = aa | {"traffic": {"block_counts": [0]}}
        with self.assertRaisesRegex(ValueError, "network"):
            stand._checked_status(bad, "aa")

    def test_dispatch_one_local_index(self):
        scope = g.phase_scope(self.plan["scope"], "policy_comparison")
        out = self.work / scope
        rows = [r | {"reference_sha256": "0"*64} for r in g.specs(self.plan, "policy_comparison")]
        target = out / "attempts" / rows[0]["attempt_id"]
        mock = Mock()
        mock.checked_plan.return_value = out, {}, {"attempts": rows}, {}
        def launch(work, scope, start, stop):
            self.assertEqual((mock.registered_slot, start, stop), (0, 0, 0))
            target.mkdir(parents=True)
            c._write(target / "analysis.json", self.good())
            return 0
        mock.launch.side_effect = launch
        with patch.object(stand, "make_runner", return_value=mock), \
             patch.object(stand.sequence, "bind_attempt", return_value={"sealed": True}):
            for bad in (True, 16):
                with self.assertRaisesRegex(ValueError, "invalid index"):
                    stand.run_one(self.work, self.plan, "policy_comparison", BUDGET, SCRATCH, index=bad, **PROBES)
            self.assertEqual(stand.run_one(self.work, self.plan, "policy_comparison", BUDGET, SCRATCH,
                                           index=0, **PROBES), 0)
            with self.assertRaisesRegex(ValueError, "directory already exists"):
                stand.run_one(self.work, self.plan, "policy_comparison", BUDGET, SCRATCH, index=0, **PROBES)
        mock.launch.assert_called_once_with(self.work, scope, 0, 0)
        self.assertEqual(c._read(target / "repeat-seal.json"), {"sealed": True})


if __name__ == "__main__":
    unittest.main()
