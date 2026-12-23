"""Independently join per-ID evidence, process counters and cleanup for a §176h position."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176g.independent_aa import (calibration, read, sha, need, MAP, RATE, MEASURED, WARMUP,
                                      ARMS, PHASES, process_cpu, cpu_by_arm, summarize, order_stats)
from order176h.transition import STAGE, NAMES


def expected_order(name):
    need(name in NAMES, "outside comparison stage")
    return "ABBABAAB" if name in NAMES[:2] else "BAABABBA"


def inspect_blocks(data, order):
    evidence = data / "evidence"
    run = read(evidence / "run.json")
    need(run["stage"] == "policy_comparison" and run["order"] == order and run["rate"] == RATE
         and run["observation_sensors"] == "off" and run["network_kind"] == "private_netns"
         and run["quickack_variant"] == "E" and run["map_sha256"] == MAP and run["seed"] == 75007
         and run["payload_bytes"] == 128 and run["partitions"] == 271
         and run["paced_in_flight_limit"] == 1024 and run["warmup_operations"] == WARMUP
         and run["operations_per_block"] == MEASURED, "run is outside the registered full E/Linux comparison design")
    plan = read(evidence / "plan.json")
    warmup = read(evidence / "warmup-plan.json")
    need(len(plan["slots"]) == MEASURED and len(warmup["slots"]) == WARMUP, "phase plan has wrong volume")
    plans = dict(measurement=plan, warmup=warmup)
    hashes = {key: sha(evidence / file) for key, file in
                                (("plan_sha256", "plan.json"), ("warmup_plan_sha256", "warmup-plan.json"))}
    series = {arm: [] for arm in ARMS}
    phases = []
    for i, arm in enumerate(order):
        block = read(evidence / f"block-{i:03}.json")
        need(block["index"] == i and block["arm"] == arm and block["passed"] is True
             and block["issue"] is None and block["write_counters_unchanged"] is True
             and all(block[k] == v for k, v in hashes.items()), "block identity, plan, or outcome differs")
        for phase in PHASES:
            raw = block[phase]
            n = WARMUP if phase == "warmup" else MEASURED
            samples, times = calibration.joined_phase(raw, plans[phase], n, RATE)
            rows = sorted(raw["phase"]["attempts"], key=lambda row: row["id"])
            if phase == "measurement":
                need(times["within_one_percent"] and times["counts"] == [4125, 4081, 4082],
                     "per-block measured route volumes or release rate differ")
                series[arm].extend(samples)
            phases.append(dict(block=i, arm=arm, phase=phase, **times, ordering=order_stats(rows),
                               cpu=process_cpu(raw, run), completed_per_second=n*calibration.SECOND/raw["phase"]["elapsed_ns"]))
    return phases, summarize(series)


def state_stop(position, reason, **receipts):
    return dict(position=position, technical_result="STOP", status="invalid", reason=reason,
                can_advance=False, qualification=False,
                authorization_granted_by_reader=False, p99_ns=None, denominator=None, gates=None, **receipts)


def verify_cleanup(report, folder, transfer, pending_file=None, pending_sha256=None, cleanup_sha256=None):
    cleanup_path = folder / "journal" / "journal-disposal.json"
    if not cleanup_path.exists():
        need(pending_file is pending_sha256 is cleanup_sha256 is None, "cleanup evidence missing")
        return report
    need(pending_file is not None, "closed read requires the pre-cleanup acceptance report")
    pending = calibration.accepted_report(pending_file, pending_sha256)
    need(pending == report, "archive replay does not exactly reproduce pending acceptance")
    need(sha(cleanup_path) == cleanup_sha256, "cleanup requires the matching external SHA-256 pin")
    cleanup = calibration.cleanup(folder, transfer)
    need(cleanup["removal_confirmed"] is True, "cleanup did not close the verified transfer")
    return report | dict(cleanup=cleanup, cleanup_utc=read(cleanup_path)["utc"], can_advance=True,
                         reason="reader-and-cleanup-pass",
                         pending_report_sha256=pending_sha256)


def check_attempt(scope, name, pin_file, frozen, *, pin_sha256, pending_file=None,
                  pending_sha256=None, cleanup_sha256=None, source=None):
    order = expected_order(name)
    pin = calibration.accepted_report(pin_file, pin_sha256)
    need(pin["position"] == name, "external pin belongs to another position")
    if source is None:
        source = scope.parent.parent / "section-176f" / "source-01"
    source_info = calibration.source_receipts(source, pin["overlay_sha256"])
    folder = scope / "attempts" / name
    data = folder / "archive" / "data"
    transfer, _, size = calibration.raw_transfer(folder, pin["export_receipt_sha256"])
    stage = scope / "registration.json"
    reference = scope / "references" / (name + ".json")
    need(sha(stage) == pin["stage_registration_sha256"] and sha(reference) == pin["reference_sha256"],
         "stage registration or reference differs from issued pin")
    registration = read(stage)
    registered = [x for x in registration["attempts"] if x["attempt_id"] == name]
    need(len(registered) == 1 and transfer["scope"] == scope.name == registration["scope"]
         and registered[0]["reference_sha256"] == pin["reference_sha256"], "raw scope or registration differs")
    need(scope.name == STAGE and registered[0]["stage"] == "policy_comparison"
         and registered[0]["slot"] == 10 + NAMES.index(name) and registered[0]["order"] == order
         and [s["attempt_id"] for s in registration["attempts"]] == list(NAMES), "wrong order, slot or phase")
    outer = read(data / "attempt-receipt.json")
    need(outer["attempt"] == registered[0] and outer["registration_sha256"] == pin["stage_registration_sha256"]
         and outer["build_receipt_sha256"] == pin["build_receipt_sha256"], "outer receipt differs from registration")
    issue = data / "evidence" / "order176e-issue.json"
    raw_issue = read(issue)
    need(sha(issue) == sha(data / "order176e-consumed.json") and raw_issue["build"] == pin["build"]
         and raw_issue["position"] == name and raw_issue["authority_sha256"] == pin["authority_sha256"]
         and raw_issue["synthetic"] is False and raw_issue["issued"] is True, "native issue or one-use marker differs")
    need(read(data / "evidence" / "owners-reference.json") == {"reference": read(reference), "sha256": sha(reference)},
         "preserved native reference differs")
    view = calibration.load_reader().position(data, pin, frozen)
    if view["status"] != "complete" or view["technical_result"] != "PASS":
        need(view["p99_ns"] is None, "incomplete outcome emitted statistics")
        return state_stop(name, "working reader rejected executed position", working_reader=view,
                          archive_sha256=transfer["archive_sha256"], transfer_manifest_sha256=transfer["manifest_sha256"])
    need(view["reader_validated"] is True and view["final_boundary_accepted"] is True
         and view["first_execution_error"] is None and view["controller_stop_reason"] is None
         and view["blocks_attempted"] == 8 and view["cpu_windows"] == 16 and not view["cpu_failed_windows"],
         "working reader omitted complete execution, resources or final boundary")
    stdout = (data / "harness.stdout.log").read_text(encoding="utf-8")
    need(stdout.count(calibration.RUNTIME_MARKER) == 1, "runtime worker marker absent or repeated")
    phases, statistics = inspect_blocks(data, order)
    need(all(view[k] == statistics[k] for k in ("p99_ns", "denominator", "rank")),
         "working reader disagrees with joined actual IDs or percentile ranks")
    measured_peaks, coverage = calibration.raw_resources(data, phases, size)
    elapsed = calibration.elapsed_ns(outer)
    drain = max(p["drain_ns"] for p in phases)
    need(elapsed == view["elapsed_ns"] <= 600 * calibration.SECOND and drain == view["drain_ns"] <= 30 * calibration.SECOND
         and measured_peaks == {k: view["peaks"][k] for k in measured_peaks},
         "duration, drain or storage do not satisfy the verified limits")
    s2 = read(data / "stand-s2" / "gate" / "roster.json")
    report = dict(position=name, variant=name.split("-", 2)[2], block_order=order, status="complete",
                  technical_result="PASS", diagnostic_only=True, qualification=False,
                  authorization_granted_by_reader=False, can_advance=False,
                  reason="cleanup-pending", cleanup=dict(state="pending", removal_confirmed=False), cleanup_utc=None,
                  elapsed_ns=elapsed, drain_ns=drain, peaks=measured_peaks, storage_coverage=coverage,
                  phases=phases, cpu_by_arm=cpu_by_arm(phases), blocks_attempted=8,
                  s2_id=s2["id"], s2_child_incarnations=[[m["pid"], m["start"]] for m in s2["members"]],
                  scope=transfer["scope"], session=transfer["session"], build=pin["build"],
                  archive_sha256=transfer["archive_sha256"], transfer_manifest_sha256=transfer["manifest_sha256"],
                  external_pin_sha256=pin_sha256, build_receipt_sha256=pin["build_receipt_sha256"],
                  stage_registration_sha256=pin["stage_registration_sha256"], reference_sha256=pin["reference_sha256"],
                  authority_sha256=pin["authority_sha256"], native_issue_sha256=sha(issue),
                  started_utc=outer["started_utc"], finished_utc=outer["finished_utc"],
                  calibration_source=source_info, observed_runtime_marker=calibration.RUNTIME_MARKER, **statistics)
    return verify_cleanup(report, folder, transfer, pending_file, pending_sha256, cleanup_sha256)
