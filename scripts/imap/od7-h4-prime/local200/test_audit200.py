"""Offline §200 cases using a historical C1 ledger and modeled observer records."""

from pathlib import Path
import copy
import shutil
import subprocess
import sys
import tempfile
import unittest

import audit200 as a
from control import manifest
from edges197 import FIELDS
from model197 import sample
from test_audit199 import event

ARCHIVE = Path("target/od7-pipeline-075/section-195/attempt-01")
TESTER = Path("target/od7-pipeline-075/section-200/tester")
MS = a.MS


def replace(path, value):
    path.unlink(missing_ok=True)
    return a.write(path, value)


def transfer(attempt):
    source = replace(attempt / "source.json", dict(series_sha256=None, files={
        k: manifest(attempt / k) for k in ("diag", "evidence")}))
    replace(attempt / "export.json", dict(series_sha256=None, verified=True, source_sha256=source))


def snapshot(ctx, side, nth, timestamp):
    mode = dict(ctx, bridge_ns=timestamp + 6 * MS, drain_ns=timestamp - MS)
    receipt = sample(mode, side)
    raw = receipt["snapshot"]
    raw["helper"] = dict(pid=900001, start_ticks=99, allowed_cpus=[1, 7])
    raw["process_ticks"] = {
        role: dict(start_ticks=p["start_ticks"], user_ticks=nth, system_ticks=nth,
                   sampled_ns=raw["finished_ns"]) for role, p in raw["processes"].items()
    }
    for p in raw["processes"].values():
        for t in p["tasks"]:
            for f in FIELDS:
                t[f] = nth
    return receipt


def model(attempt):
    evidence, diag = attempt / "evidence", attempt / "diag"
    evidence.mkdir(parents=True)
    diag.mkdir()
    original = ARCHIVE / "evidence"
    summary = a.c1.read(original / "h6-series.json")
    for name in set(summary["base_files"]) | {"placement.json", "reserve.csv", "reserve-diag.csv"}:
        out = evidence / name
        out.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(original / name, out)
    for name in ("h4-native-seal.json", "local-h6-seal.json", "local-h6-block-001.json",
                 "window-001-measurement.json", "h4-gate-001.json", "h4-gate-002.json",
                 *(f"h4-member-{i}.tsv" for i in a.c1.SLOTS)):
        shutil.copyfile(ARCHIVE / "diag" / name, diag / name)
    native = a.c1.read(diag / "h4-native-seal.json")
    for row in native["files"]:
        row["last_ack"]["epoch"] = 2
    replace(diag / "h4-native-seal.json", native)

    folder = shutil.copytree(original / "block-001", evidence / "block-001") / "c1-off"
    block = a.c1.read(folder / "h6-block.json")
    block["position"] = a.SCOPE
    ref = dict(summary["blocks"][0], sha256=replace(folder / "h6-block.json", block))
    replace(folder.parent / "result.json", ref)
    grid = a.c1.read(evidence / "grid.json")
    placement = a.c1.read(evidence / "placement.json")
    roster = a.roster_for(placement, grid)
    (evidence / "fixture.log").write_text(f"running 1 test\ntest {a.TEST} ... ok\n"
                                         "test result: ok. 1 passed; 0 failed; 0 ignored;\n")
    a.write(attempt / "exit.json", dict(pid=roster["client"]["pid"], fixture=0, placement=0))

    window = a.c1.read(diag / "window-001-measurement.json")
    boot = a.digest((window["clock_identity"]["boot_id"] + "\n").encode("ascii"))
    state_before = a.c1.read(folder / "state-before.json")["started_ns"]
    drain = window["drain_completed_observed_mono_ns"]
    gate = a.c1.read(diag / "h4-gate-002.json")
    gate["request_started_mono_ns"] = drain + 7 * MS
    replace(diag / "h4-gate-002.json", gate)
    helper = a.signature("model helper")
    config = dict(schema_version=1, scope=a.SCOPE, s2=True, blocks=["OFF"], position=a.SCOPE,
                  leader=2, term=1, map_sha256=a.c1.R11, seed=75007, value_bytes=128, placement="C",
                  reserve_mib=64, timeout_ms=5000, limits=a.LIMITS, thresholds_ms=a.THRESHOLDS,
                  release_eligible=False, fixture_sha256=summary["fixture_sha256"], boot_sha256=boot,
                  server_sha256=summary["build_sha256"], plan_sha256=block["plan_sha256"],
                  helper_sha256=helper, clock="CLOCK_MONOTONIC", lead_ms=20, warmup_s=2, window_s=30,
                  sources={"local200/loaded200.py": helper},
                  environment={"OD7_200_MODE": a.SCOPE},
                  argv=["model fixture", a.TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"])
    reg = a.write(attempt / "registration.json", config)
    a.write(attempt / "started.json", dict(input_sha256=reg, utc_ns=1))
    shutil.copyfile(attempt / "registration.json", evidence / "cpu200-registration.json")
    summary.update(position=a.SCOPE, aa_passed=None, blocks=[ref], input_sha256=reg, helper_pid=900001,
                   diag_files={k: v[1] for k, v in manifest(diag).items()})
    phase = a.c1.read(folder / "phase.json")
    _, issue = a.samples(phase)
    ctx = a.fixture_context(diag, summary, block, grid, roster, issue, config)
    cpu = evidence / "cpu-198"
    pair = cpu / "001/pair"
    pair.mkdir(parents=True)
    stamps = dict(preflight=state_before - 80 * MS, prepared=state_before - 10 * MS,
                  before=ctx["bridge_ns"] - 19 * MS, after=drain + MS)
    snaps = {name: snapshot(ctx, "after" if name == "after" else "before", n, timestamp)
             for n, (name, timestamp) in enumerate(stamps.items(), 1)}
    for side, time in (("initial", stamps["preflight"] - MS), ("prepared", stamps["prepared"] - MS)):
        rows = [dict(row, sampled_mono_ns=time) for row in block["connections_before"]]
        summary[f"{side}_connections_sha256"] = a.write(evidence / f"cpu200-{side}-connections.json", rows)
    return cpu, ctx, snaps, summary


def seal(attempt, cpu, ctx, snaps, summary, *, change=None):
    before_path, after_path = (cpu / f"001/pair/{side}.json" for side in ("before", "after"))
    pins = dict(zip(("before.json", "after.json"),
                    (replace(path, snaps[side]) for path, side in ((before_path, "before"), (after_path, "after")))))
    pins["context.json"] = replace(cpu / "001/pair/context.json", ctx)
    manifest_pin = replace(cpu / "001/pair/manifest.json", pins)
    init = dict(op="init", index=0, binding=ctx["binding"], limits=a.LIMITS)
    events = {}
    for stage, req in (("preflight", init), ("prepared", dict(op="prepared", index=1)),
                       ("before", dict(op="before", index=1)), ("after", dict(op="after", index=1))):
        raw = snaps[stage]["snapshot"]
        pin = (pins[f"{stage}.json"] if stage in ("before", "after")
               else replace(cpu / f"{stage}.json", raw))
        events[stage] = event(req, pin, raw["started_ns"], raw["finished_ns"])
    events["preflight"]["launch_ns"] = events["preflight"]["sent_ns"] - 20 * MS
    f = ctx["after_ns"] + 15 * MS
    events["flush"] = event(dict(op="flush", index=1, context=ctx), manifest_pin, f, f + MS)
    replace(cpu / "001/pair-timing.json", dict(schema_version=1, scope="loaded200", manifest_sha256=manifest_pin,
                                               started_ns=f + 100, finished_ns=f + MS - 100))
    if change:
        change(events)
    items = {
        "init.json": [events["preflight"]] if "preflight" in events else [],
        "prepared-controller.json": [events["prepared"]] if "prepared" in events else [],
        "001/controller.json": [events[k] for k in ("before", "after", "flush") if k in events],
    }
    index = {name: replace(cpu / name, dict(schema_version=1, events=rows, error=None))
             for name, rows in items.items()}
    summary["cpu200_index_sha256"] = replace(cpu / "calibration-index.json", index)
    replace(attempt / "evidence/calibration200.json", summary)
    transfer(attempt)


class AuditCalibration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TESTER.mkdir(parents=True, exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(dir=TESTER, prefix="models-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.attempt = cls.root / "attempt-01"
        cls.cpu, cls.ctx, cls.snapshots, cls.summary = model(cls.attempt)

    def setUp(self):
        self.snap = copy.deepcopy(self.snapshots)
        self.calibration = copy.deepcopy(self.summary)

    def sync(self, change=None):
        seal(self.attempt, self.cpu, self.ctx, self.snap, self.calibration, change=change)

    def test_complete_cli_and_independent_denominators(self):
        self.sync()
        out = self.root / "cli-output"
        proc = subprocess.run([sys.executable, "-B", str(a.HERE / "audit200.py"), str(self.attempt), str(out)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = a.c1.read(out / "audit.json")
        self.assertTrue(report["valid"])
        self.assertEqual(report["issue"]["issued"], sum(report["issue"][k] for k in ("warm", "scored", "drained")))
        self.assertEqual(report["blocks"], 1)
        self.assertEqual(report["helper"]["allowed_cpus"], [1, 7])
        self.assertEqual(report["placement_program_cpu"], [7])
        self.assertEqual(report["p99_crosscheck_ns"], a.c1.read(ARCHIVE / "evidence/h6-series.json")["blocks"][0]["p99_ns"])
        self.assertIsNone(report["aa_passed"])
        self.assertFalse(report["new_load_admitted"])
        self.assertNotEqual(a.main([str(self.attempt), str(out)]), 0)

    def test_mismatched_hash(self):
        self.sync()
        with (self.cpu / "preflight.json").open("ab") as out:
            out.write(b" ")
        transfer(self.attempt)
        with self.assertRaisesRegex(ValueError, "hash mismatch preflight"):
            a.audit(self.attempt)

    def test_unready_observer(self):
        self.sync(lambda events: events.pop("preflight"))
        with self.assertRaisesRegex(ValueError, "incomplete controller journal"):
            a.audit(self.attempt)

    def test_vanished_event(self):
        self.sync(lambda events: events.pop("after"))
        with self.assertRaisesRegex(ValueError, "incomplete controller journal"):
            a.audit(self.attempt)

    def test_moved_thread(self):
        self.snap["prepared"]["snapshot"]["processes"]["member-0"]["tasks"][1]["start_ticks"] += 1
        self.sync()
        with self.assertRaisesRegex(ValueError, "grid task"):
            a.audit(self.attempt)

    def test_helper_mask_changed(self):
        self.snap["after"]["snapshot"]["helper"]["allowed_cpus"] = [7]
        self.sync()
        with self.assertRaisesRegex(ValueError, "helper identity or mask changed"):
            a.audit(self.attempt)

    def test_stationary_required_counter(self):
        self.snap["after"]["snapshot"]["processes"]["client"]["tasks"][0]["runqueue_wait_ns"] = 3
        self.sync()
        with self.assertRaisesRegex(ValueError, "stationary required group"):
            a.audit(self.attempt)

    def test_launch_budget_inclusive_and_one_ns_over(self):
        self.sync(lambda e: e["preflight"].update(launch_ns=e["preflight"]["ack_ns"] - 1000 * MS))
        self.assertEqual(a.audit(self.attempt)["timing"]["init_launch_ack_ns"], 1000 * MS)
        self.sync(lambda e: e["preflight"].update(launch_ns=e["preflight"]["ack_ns"] - 1000 * MS - 1))
        with self.assertRaisesRegex(ValueError, "init launch-to-ACK exceeds"):
            a.audit(self.attempt)

    def test_flush_budget_inclusive_and_one_ns_over(self):
        self.sync(lambda e: e["flush"].update(ack_ns=e["flush"]["sent_ns"] + 10 * MS))
        self.assertEqual(a.audit(self.attempt)["timing"]["flush_ack_ns"], 10 * MS)
        self.sync(lambda e: e["flush"].update(ack_ns=e["flush"]["sent_ns"] + 10 * MS + 1))
        with self.assertRaisesRegex(ValueError, "flush ACK exceeds"):
            a.audit(self.attempt)

    def test_unavailable_required_counter(self):
        self.snap["before"]["snapshot"]["processes"]["client"]["tasks"][0]["timeslices"] = None
        self.sync()
        with self.assertRaisesRegex(ValueError, "missing counters"):
            a.audit(self.attempt)

    def test_process_counter_cannot_regress(self):
        self.snap["after"]["snapshot"]["process_ticks"]["client"]["system_ticks"] = 0
        self.sync()
        with self.assertRaisesRegex(ValueError, "process-wide ticks regressed"):
            a.audit(self.attempt)

    def test_before_ack_budget_inclusive_and_one_ns_over(self):
        def set_ack(events, extra):
            row = events["before"]
            row["sent_ns"] = row["ack_ns"] - 20 * MS - extra
        self.sync(lambda events: set_ack(events, 0))
        self.assertEqual(a.audit(self.attempt)["timing"]["before_ack_ns"], 20 * MS)
        self.sync(lambda events: set_ack(events, 1))
        with self.assertRaisesRegex(ValueError, "before ACK exceeds"):
            a.audit(self.attempt)

    def test_second_block(self):
        self.calibration["blocks"] = self.calibration["blocks"] * 2
        self.sync()
        with self.assertRaisesRegex(ValueError, "one OFF block required"):
            a.audit(self.attempt)


if __name__ == "__main__":
    unittest.main(verbosity=2)


