"""Bind the clean §174 diagnostic protocol to a fresh §175 stand registration.

The campaign driver supplies the next admitted phase index. This module handles
one unchanged registered position at a time and uses the existing transport,
placement, storage and archive checks.
"""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import bridge
import controller as ctl
import sequence


LABEL = "plain-175"
READY = Path("readiness-01/checked.json")
READY_OUTPUT = READY.with_name("stdout.jsonl")
SCHEDULER = Path("scheduler-control-01/stdout.log")
need = ctl.need


def _check_probes(work, readiness_sha256, scheduler_sha256):
    receipt = work / READY
    output = work / READY_OUTPUT
    scheduler = work / SCHEDULER
    need(ctl.file_sha(receipt) == readiness_sha256 and
         ctl.file_sha(scheduler) == scheduler_sha256, "fresh stand probes changed")
    checked = ctl._read(receipt)
    need(checked["ready"] is True and checked["qualification"] is False
         and checked["sha256"] == ctl.file_sha(output), "stand readiness not verified")


def _check_admission(plan, phase, budget, scratch, admission):
    if phase == "calibration":
        need(admission is None and plan["calibration_sha256"] is None,
             "calibration must use its own unadmitted plan")
        return
    need(admission is not None and ctl.is_sha(plan["calibration_sha256"]) and
         ctl.file_sha(admission) == plan["calibration_sha256"],
         "missing or changed calibration admission")
    checked = ctl._read(admission)
    need(checked["admitted"] is True and checked.get("qualification", False) is False
         and checked["protocol_sha256"] == plan["protocol_sha256"]
         and checked["build_receipt_sha256"] == plan["build_sha256"]
         and checked["budget"] == budget and checked["scratch"] == scratch,
         "calibration scope, build or forecast differs")


def make_runner(plan, phase, budget, scratch, *, readiness_sha256, scheduler_sha256, admission=None):
    """Build the phase adapter without network access."""
    need(all(ctl.is_sha(pin) for pin in (readiness_sha256, scheduler_sha256)),
         "stand requires source hashes for fresh probes")
    need(budget["drain_reserve_bytes"] >= 64 * 1024**2, "insufficient drain reserve")
    if admission is not None:
        admission = Path(admission)
    _check_admission(plan, phase, budget, scratch, admission)
    raw, rows = bridge.compose(plan, phase, budget, scratch)
    scope = bridge.phase_scope(plan["scope"], phase)
    profile = dict(profile="plain", phase=phase, scope=scope, attempts=rows,
                   budget=deepcopy(budget), scratch=scratch, build_receipt_sha256=plan["build_sha256"])
    _, adapter = bridge.clean_modules()
    active = adapter.runner(profile)
    protocol_hash = plan["protocol_sha256"]
    active.compose = SimpleNamespace(PROTOCOL=protocol_hash, compose=lambda: raw.encode("utf-8"))

    verify_native = active.verify_probes

    def verify_probes(work):
        _check_probes(work, readiness_sha256, scheduler_sha256)
        _check_admission(plan, phase, budget, scratch, admission)
        verify_native(work)

    active.verify_probes = verify_probes
    driver_hash = ctl.file_sha(Path(__file__))
    program_pins = deepcopy(plan["sources"])
    plan_hash = plan["plan_sha256"]
    phase_hash = ctl.digest(profile)

    def anchors(work):
        bridge.check_plan(plan)
        need(plan_hash == plan["plan_sha256"] and ctl.file_sha(Path(__file__)) == driver_hash,
             "stand driver or campaign plan changed")
        verify_probes(work)
        return program_pins | {
            "clean_driver_sha256": driver_hash,
            "clean_campaign_plan_sha256": plan_hash,
            "clean_phase_sha256": phase_hash,
            "readiness_sha256": readiness_sha256,
            "scheduler_sha256": scheduler_sha256,
        }

    active.anchors = anchors
    return active


def prepare(work, plan, phase, budget, scratch, *, readiness_sha256, scheduler_sha256, admission=None):
    """Prepare and seal one phase with the registered stand build."""
    work = Path(work)
    if admission is not None:
        admission = Path(admission)
    active = make_runner(plan, phase, budget, scratch, readiness_sha256=readiness_sha256,
                         scheduler_sha256=scheduler_sha256, admission=admission)
    scope = bridge.phase_scope(plan["scope"], phase)
    active.prepare(work, scope, LABEL, phase, admission)
    out, _, _, _ = active.checked_plan(work, scope)
    return out


def _checked_status(report, phase):
    need(report["qualification"] is False and report["sensors"] == "off"
         and not report.get("prime_stops"), "technical stop in clean measurement")
    need(report["network"]["effective_emulated_round_trip_ns"] == 199936
         and all(report["traffic"]["block_counts"]) and
         len(report["traffic"]["block_counts"]) == len(report["blocks"]) and
         all(row["sensor_coverage"] == {"sdk_by_slot": None, "server_by_slot": None}
             for row in report["blocks"]), "incomplete network or clean evidence")
    status = report["status"]
    need((report["comparison"]["equivalence_required"] is (phase == "aa"))
         and (status == "verified" or (phase == "aa" and status == "not_admitted")),
         "unclassified clean measurement outcome")
    return 0 if status == "verified" else 3


def run_one(work, plan, phase, budget, scratch, *, index, readiness_sha256, scheduler_sha256,
            admission=None):
    """Run one phase-local index from the outer campaign's checked sequence."""
    work = Path(work)
    active = make_runner(plan, phase, budget, scratch, readiness_sha256=readiness_sha256,
                         scheduler_sha256=scheduler_sha256, admission=admission)
    scope = bridge.phase_scope(plan["scope"], phase)
    out, _, registration, _ = active.checked_plan(work, scope)
    rows = registration["attempts"]
    need(type(index) is int and 0 <= index < len(rows), "invalid index in scoped registration")
    expected = bridge.specs(plan, phase)[index]
    spec = rows[index]
    need(ctl.is_sha(spec.get("reference_sha256")) and
         dict(expected, reference_sha256=spec["reference_sha256"]) == spec,
         "registered position differs from the clean plan")
    folder = out / "attempts" / spec["attempt_id"]
    need(not folder.exists(), "registered attempt directory already exists")
    active.registered_slot = index
    result = active.launch(work, scope, index, index)
    report = ctl._read(folder / "analysis.json")
    expected_result = _checked_status(report, phase)
    need(result == expected_result, "launcher status and verified outcome disagree")
    ctl._write(folder / "repeat-seal.json", sequence.bind_attempt(folder, spec))
    return result
