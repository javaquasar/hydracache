"""Archive models for the independent §199 audit. No process or workload launch."""

from pathlib import Path
import copy
import json
import shutil
import tempfile
import unittest

import audit199 as audit
from anchors197 import digest, write
from edges197 import signature
from model197 import sample

MS = 1_000_000
FIXTURE = audit.REPO / "target/od7-pipeline-075/section-195/attempt-01/evidence"
PAST = audit.c1.read(FIXTURE / "block-001/c1-off/h6-block.json")["connections_before"]


def event(request, pin, a, z):
    request = json.dumps(request)
    return dict(request=request, response=json.dumps(dict(ok=True, sha256=pin, started_ns=a,
                finished_ns=z, request_sha256=digest(request.encode()))), sent_ns=a - 100, ack_ns=z + 100)


def journal(path, events):
    return write(path, dict(schema_version=1, events=events, error=None))


def snapshot(ctx, side, epoch):
    item = sample(ctx, side)
    raw = item["snapshot"]
    raw["process_ticks"] = {}
    for role, process in raw["processes"].items():
        raw["process_ticks"][role] = dict(start_ticks=process["start_ticks"], user_ticks=epoch + 2,
                                          system_ticks=epoch, sampled_ns=raw["finished_ns"])
        for task in process["tasks"]:
            for f in audit.FIELDS:
                task[f] = epoch if f != "runqueue_wait_ns" else 0
    return item


def stamp(rows, time):
    records = copy.deepcopy(rows)
    for row in records:
        row["sampled_mono_ns"] = time
        row["grid_thread"]["observed_mono_ns"] = 50 * MS
    return records


def model(attempt, *, change=None):
    attempt.mkdir()
    evidence, diag = attempt / "evidence", attempt / "diag"
    evidence.mkdir()
    diag.mkdir()
    for name in ("commands", "i5-native", "cpu-198"):
        (evidence / name).mkdir()
    for name in ("grid.json", "placement.json", "role.json"):
        shutil.copyfile(FIXTURE / name, evidence / name)
    grid = audit.c1.read(evidence / "grid.json")
    placement = audit.c1.read(evidence / "placement.json")
    roster = audit.roster_for(placement, grid)
    (evidence / "fixture.log").write_text(f"running 1 test\ntest {audit.TEST} ... ok\n"
                                         "test result: ok. 1 passed; 0 failed; 0 ignored;\n")
    (evidence / "connect-194.jsonl").write_text("".join(
        json.dumps(dict(slot=m["slot"], pid=m["pid"], connection_generation=m["connection_generation"],
                        registration_sha256=grid["registration_sha256"], attempt=1, accepted=True,
                        error_code=None, start_mono_ns=50*MS, finish_mono_ns=60*MS)) + "\n"
        for m in grid["members"]
    ))
    for name in ("reserve.csv", "reserve-diag.csv"):
        (evidence / name).write_text(f"{60*MS},{64*1024**2}\n")
    write(attempt / "exit.json", dict(pid=roster["client"]["pid"], fixture=0, placement=0))
    limits = dict(max_sweep_ns=1000 * MS, max_extra_ns=2000 * MS)
    binding = dict(kind="diagnostic", position="aa", index=1, leader=2, term=1,
                   registration_sha256=grid["registration_sha256"], map_sha256=audit.c1.R11,
                   fixture_sha256=signature("fixture"), plan_sha256=signature("plan"),
                   boot_sha256=signature("boot"), clock="CLOCK_MONOTONIC", time_namespace="time:[199]",
                   roster=roster)
    config = dict(s2=True, scope="idle199", timeout_ms=5000, repeats=8, reserve_mib=64, placement="C",
                  leader=2, term=1, clock=binding["clock"], map_sha256=audit.c1.R11,
                  order=["before", "idle", "after", "flush"],
                  argv=["model", audit.TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"],
                  idle_ms=1000, lead_ms=20, release_eligible=False, issued=0, limits=limits,
                  helper_sha256=signature("helper"), server_sha256=grid["build_sha256"],
                  **{k: binding[k] for k in ("fixture_sha256", "plan_sha256", "boot_sha256")})
    reg = write(attempt / "registration.json", config)
    shutil.copyfile(attempt / "registration.json", evidence / "idle-registration.json")
    cpu = evidence / "cpu-198"
    raw = snapshot(dict(binding=binding, bridge_ns=100 * MS), "before", 1)["snapshot"]
    pin = write(cpu / "preflight.json", raw)
    init = event(dict(op="init", index=0, binding=binding, limits=limits), pin,
                 raw["started_ns"], raw["finished_ns"])
    index = {"init.json": journal(cpu / "init.json", [init])}
    blocks = []

    def at(t):
        return dict(leader=2, term=1, epoch=grid["epoch"], map_sha256=audit.c1.R11,
                    value_triggers=[0, 0, 0], observed_ns=t)

    for i in audit.INDICES:
        folder = cpu / f"{i:03}"
        pair = folder / "pair"
        pair.mkdir(parents=True)
        b = 2000 * MS * i
        start = b + audit.LEAD
        drain = start + audit.IDLE
        ctx = dict(binding=dict(binding, index=i), scope="idle199", issued=0, connected_ns=b-10*MS,
                   bridge_ns=b, start_ns=start, drain_ns=drain, gate_ns=drain+10*MS,
                   after_ns=drain+11*MS, **limits)
        before = snapshot(ctx, "before", i * 2)
        after = snapshot(ctx, "after", i * 2 + 1)
        block = dict(index=i, connections_before=stamp(PAST, ctx["connected_ns"]),
                     connections_after=stamp(PAST, ctx["after_ns"]), role_before=at(b-11*MS),
                     role_after=at(ctx["after_ns"]+MS))
        if i == 3 and change is not None:
            change(ctx, before, after, block)
        files = [("context.json", ctx), ("before.json", before), ("after.json", after)]
        pins = {name: write(pair / name, item) for name, item in files}
        pin = write(pair / "manifest.json", pins)
        events = []
        for side, snap in (("before", before), ("after", after)):
            s = snap["snapshot"]
            events.append(event(dict(op=side, index=i), pins[f"{side}.json"],
                                s["started_ns"], s["finished_ns"]))
        f = drain+14*MS
        events.append(event(dict(op="flush", index=i, context=ctx), pin, f, f+MS))
        name = f"{i:03}/controller.json"
        index[name] = journal(cpu / name, events)
        write(folder / "pair-timing.json", dict(schema_version=1, scope="idle199", manifest_sha256=pin,
                                                started_ns=f+100, finished_ns=f+MS-100))
        write(folder / "sockets.json", block)
        blocks.append(block)
    index_pin = write(cpu / "idle-index.json", index)
    write(evidence / "idle199.json", dict(schema_version=1, scope="idle199", issued=0, warmup=0, preload=0,
          release_eligible=False, registration_sha256=grid["registration_sha256"], input_sha256=reg,
          fixture_sha256=config["fixture_sha256"], server_sha256=config["server_sha256"],
          idle_index_sha256=index_pin, blocks=blocks, initial=at(90*MS), helper_stop_started_ns=f+2*MS,
          helper_stop_finished_ns=f+3*MS, helper_stop_ns=MS))
    source = write(attempt / "source.json", dict(series_sha256=None, files={
                   k: audit.manifest(attempt / k) for k in ("evidence", "diag")}))
    write(attempt / "export.json", dict(verified=True, source_sha256=source, series_sha256=None))


class Audit199Tests(unittest.TestCase):
    def setUp(self):
        folder = audit.REPO / "target/od7-pipeline-075/section-199/tester"
        folder.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(self.temp.cleanup)
        self.attempt = Path(self.temp.name) / "attempt-01"

    def test_eight_pairs_with_stationary_wait_and_exact_idle_boundary(self):
        model(self.attempt)
        result = audit.audit(self.attempt)
        self.assertEqual(len(result["pairs"]), 8)
        self.assertEqual(result["maximum_ns"]["observed_idle_ns"], audit.IDLE)
        self.assertEqual(result["maximum_ns"]["before_sweep_ns"], 5*MS)
        self.assertEqual(result["maximum_ns"]["pair_write_ns"], MS-200)
        for row in result["pairs"]:
            wait = row["groups"]["member-0/grid"]["metrics"]["runqueue_wait_ns"]
            self.assertEqual(wait, dict(observed_delta=0, available=2, stationary=2, unavailable=0, disappeared=0))
            self.assertEqual(row["process_tick_comparison"]["member-0"]["process_minus_threads"]["user_ticks"], -2)
        self.assertIsNone(result["aa_passed"])
        self.assertFalse(result["new_load_admitted"])

    def test_lost_transferred_file(self):
        model(self.attempt)
        (self.attempt / "evidence/cpu-198/003/pair/after.json").unlink()
        with self.assertRaisesRegex(ValueError, "transfer inventory"):
            audit.audit(self.attempt)

    def test_counter_reset_against_rehashed_receipt(self):
        def changed(ctx, before, after, block):
            after["snapshot"]["processes"]["client"]["tasks"][0]["timeslices"] = 0

        model(self.attempt, change=changed)
        with self.assertRaisesRegex(ValueError, "counter regressed"):
            audit.audit(self.attempt)

    def test_grid_mask_change_against_rehashed_receipt(self):
        def changed(ctx, before, after, block):
            after["snapshot"]["processes"]["member-0"]["tasks"][1]["allowed_cpus"] = [7]

        model(self.attempt, change=changed)
        with self.assertRaisesRegex(ValueError, "grid task"):
            audit.audit(self.attempt)

    def test_one_ns_short_idle_against_rehashed_context(self):
        def changed(ctx, before, after, block):
            ctx["drain_ns"] -= 1

        model(self.attempt, change=changed)
        with self.assertRaisesRegex(ValueError, "invalid idle fences"):
            audit.audit(self.attempt)

    def test_role_change_against_rehashed_evidence(self):
        def changed(ctx, before, after, block):
            block["role_after"]["term"] = 2

        model(self.attempt, change=changed)
        with self.assertRaisesRegex(ValueError, "role, value trigger"):
            audit.audit(self.attempt)

    def test_process_tick_regression_against_rehashed_receipt(self):
        def changed(ctx, before, after, block):
            after["snapshot"]["process_ticks"]["client"]["user_ticks"] = 0

        model(self.attempt, change=changed)
        with self.assertRaisesRegex(ValueError, "process-wide ticks regressed"):
            audit.audit(self.attempt)


if __name__ == "__main__":
    unittest.main()
