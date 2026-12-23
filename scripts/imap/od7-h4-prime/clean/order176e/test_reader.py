"""Independent checks on genuine historical windows and dry-only rejection controls."""
import argparse
from copy import deepcopy
from pathlib import Path
from unittest import mock

import reader
from reader import (
    PHASES, Ranks, archived_get, check_rejected_prefix, observed_cpu, observed_storage,
    owner_record, read, sha, verify_resource_views, verify_transfer, write,
)


def refused(label, expected, call, results):
    try:
        call()
    except archived_get.Refused as error:
        if expected not in str(error):
            raise AssertionError(f"{label}: bad refusal: {error}") from error
        results[label] = str(error)
        print(label, "REJECTED", str(error), flush=True)
    else:
        raise AssertionError(f"{label}: expected refusal")


def controls(historical, previous, model, output, dry=None, preflights=None):
    results = {}
    snapshots = []
    observed_cpu_stop = None
    normal = [("calibration-e-linux", "cal"), ("comparison-e-linux-1", "be")]
    for case, group in normal:
        path = historical / f"s2-175c-{group}" / "attempts" / case / "archive/data"
        config = read(path / "config.json")
        get = lambda n: read(path / "evidence" / n)
        run = get("run.json")
        selected = {"doc": {"position": case}}
        ref = get("owners-reference.json")["reference"]
        plan = get("plan.json")
        env = verify_resource_views(path, selected, run, config, True, "od7_h4_ax42_pair")
        owners = [0, 0, 0]
        stamps = {"reference_sha256": run["reference_sha256"]}
        for boundary in ("initial", "stable", "before-preload"):
            name = f"owners-{boundary}.json"
            raw = get(name)
            wanted = [dict(block=r, contract=ref["plans"][r["name"]])
                      for r in ref["blocks"] if r["name"] in raw["plans"]]
            assert owner_record(raw, boundary, wanted, stamps, ref, plan, env["roster"], owners)
        windows = []
        ranks = Ranks()
        for i, arm in enumerate(run["order"]):
            block = get(f"block-{i:03}.json")
            for p in PHASES:
                windows.append((i, p, block[p]))
            for tag in ("before", "before-issue", "after"):
                boundary = f"block-{i:03}-{tag}"
                wanted = [dict(block=r, contract=ref["plans"][r["name"]]) for r in ref["blocks"]
                          if r["name"].startswith(f"block-{i:03}-") and
                          (tag != "before-issue" or not r["prefix"])]
                assert owner_record(get(f"owners-{boundary}.json"), boundary, wanted, stamps, ref, plan,
                                    env["roster"], owners)
            ranks.add(arm, block["measurement"])
        all_phases = [dict(block=r, contract=ref["plans"][r["name"]]) for r in ref["blocks"]]
        assert owner_record(get("owners-final.json"), "final", all_phases, stamps, ref, plan, env["roster"], owners)
        cpu = observed_cpu(path, windows, run, env, stamps)
        assert not cpu["failed"]
        clocks = cpu["verified"]
        monitored = [reader.block_window(w, run["order"][i], i, ph) for i, ph, w in windows]
        peaks = observed_storage(path, read(path / "export-receipt.json"), windows=monitored)
        assert len(peaks["nonfinal_samples_by_phase"]) == clocks and all(w["samples"] > 0 for w in peaks["nonfinal_samples_by_phase"])
        if group == "cal":
            local_get = reader.archived_manifest_get
            def mutated_load(data, evidence=False):
                original = local_get(data, evidence)
                def value(name):
                    item = original(name)
                    if evidence and name == "cpu-block-000-warmup.json":
                        return item | {"passed": False, "issue": "reactor readback failed"}
                    return item
                return value
            i, ph, w = windows[0]
            with mock.patch.object(reader, "archived_manifest_get", mutated_load):
                observed_cpu_stop = observed_cpu(path, [(i, ph, w | {"passed": False})], run, env, stamps)
            assert observed_cpu_stop["verified"] == 0 and len(observed_cpu_stop["failed"]) == 1
            assert observed_cpu_stop["failed"][0]["issue"] == "reactor readback failed"
        snapshots.append(dict(case=case, environment_verified=True, real_cpu_windows=clocks, peaks=peaks,
                              **ranks.summarize()))
        print(case, "real environment components verified", clocks, flush=True)
        for tag, field, value, reason in (
            ("term", "term", 2, "owner map"),
            ("epoch", "epoch", 2, "owner map"),
        ):
            label = "block-000-before-issue"
            raw = get(f"owners-{label}.json")
            raw["observation"]["Ok"]["placement"]["leader"][field] = value
            item, = [dict(block=r, contract=ref["plans"][r["name"]]) for r in ref["blocks"]
                     if r["name"] == "block-000-measurement"]
            refused(case + "-" + tag, reason, lambda: owner_record(
                raw, label, [item], stamps, ref, plan, env["roster"], [0, 0, 0]), results)
    pin = dict(schema="od7-176e-reader-v1", position="calibration-1-original",
               build={"daemon_sha256": "0"*64, "harness_sha256": "f"*64})
    pin.update({k: "a"*64 for k in reader.PIN_FIELDS if k.endswith("_sha256")})
    for case, group in normal:
        path = historical / f"s2-175c-{group}" / "attempts" / case / "archive/data"
        refused(case + "-legacy-as-new", "legacy archive cannot fill new position",
                lambda: verify_transfer(path, pin), results)
    refused("176d-model-as-new", "model or planned-only", lambda: verify_transfer(model, pin), results)
    if dry is not None:
        for name in ("original-complete", "cap4-complete", "original-partial", "cap4-partial"):
            p = dry / name / "data"
            assert (p / "order176e-consumed.json").read_bytes() == (p / "evidence/order176e-issue.json").read_bytes()
            refused("dry-export-" + name, "model or planned-only", lambda: verify_transfer(p, pin), results)
    if preflights is not None:
        preflight = sorted(preflights.glob("*/export/preflight.json"))
        assert len(preflight) == 14
        for marker in preflight:
            refused("preflight-" + marker.parents[1].name, "model or planned-only",
                    lambda: verify_transfer(marker.parent, pin), results)
    old = previous / "rust02"
    refusal_windows = []
    for series, root in (("first", old), ("isolated", old / "isolated")):
        for folder in sorted(root.glob("local-*")):
            rp = folder / "evidence/measurement.json"
            raw = read(rp)
            if raw["passed"]:
                continue
            archived_get.sha_manifest(folder)
            er = folder / "evidence"
            order = read(er / "order176b.json")
            plan = read(er / "plan.json")
            due = order["mapping"]["scheduled_ns"]
            outcome = check_rejected_prefix(raw, plan, due)
            assert outcome["reaped"] == outcome["admitted"] and len(outcome["nonadmitted"]) == 1
            assert outcome["reaped_after_window"] == 1024
            refusal_windows.append(dict(series=series, position=folder.name, phase_sha256=sha(rp), **outcome))
    assert len(refusal_windows) == 18
    first = old / "local-04-aa-1-cap4/evidence"
    raw = read(first / "measurement.json")
    plan = read(first / "plan.json")
    times = read(first / "order176b.json")["mapping"]["scheduled_ns"]
    for name, change, reason in (
        ("partial-missing-completion", lambda x: x["reaps"].pop(), "missing a reaped"),
        ("partial-clock-tamper", lambda x: x["releases"][5].update(deadline_mono_ns=0), "absolute release"),
        ("partial-forged-status", lambda x: x.update(passed=True), "partial phase cannot pass"),
        ("partial-forged-cpu", lambda x: x["timer"]["thread"].update(affinity=[1]), "timing CPU"),
        ("refused-id-with-sdk", lambda x: x["phase"]["attempts"][-1]["primary"].update(start_ns=1),
         "refused GET has hidden execution"),
    ):
        changed = deepcopy(raw)
        change(changed)
        refused(name, reason, lambda: check_rejected_prefix(changed, plan, times), results)
    # A real successful warmup is used as input to pure failure-disposition controls.
    # No new issued bundle or counterfeit working receipt is created by these tests.
    before_root = previous / "rust02/local-01-calibration-1-original/evidence"
    warm = read(before_root / "warmup.json")
    warm_plan = read(before_root / "warmup-plan.json")
    warm_schedule = read(before_root / "order176b.json")["mapping"]["warmup_scheduled_ns"]
    error = "owner map changed before issue"
    final_fault = dict(passed=False, error="diagnostic stopped after incomplete block 0")
    outer = dict(status="failed", exit_code=101, stop_reason=None)
    disposition = reader.end_disposition(final_fault, outer)
    causes = reader.before_issue_first_error(dict(warmup=warm, measurement=None, passed=False, issue=error),
                                             error, {"passed": True}, {"passed": True})
    assert causes == {"first_block_issue": error, "before_issue_error": error}
    assert disposition == "partial" and reader.outcome_statistics(False, Ranks()) == {
        "p99_ns": None, "denominator": None, "rank": None}
    refused("successful-run-with-controller-stop", "external execution disposition differs",
            lambda: reader.end_disposition({"passed": True, "error": None},
                                           {"status": "completed", "exit_code": 0, "stop_reason": "stop"}), results)
    refused("failed-run-no-native-cause", "native verdict without terminal reason",
            lambda: reader.end_disposition({"passed": False, "error": None}, outer), results)
    cpu = {"passed": False, "issue": "reactor readback failed"}
    cpu_error = "CPU evidence in warmup: reactor readback failed"
    failed = warm | {"passed": False}
    prefix = check_rejected_prefix(failed, warm_plan, warm_schedule, cpu_error)
    assert prefix["admitted"] == prefix["reaped"] == 271 and not prefix["failures"]
    causes_cpu = reader.before_issue_first_error(dict(warmup=failed, measurement=None, passed=False, issue=cpu_error),
                                                 error, {"passed": True}, cpu)
    assert causes_cpu == {"first_block_issue": cpu_error, "before_issue_error": error}
    refused("first-error-replaced-by-later-admission", "lost or replaced first failure",
            lambda: reader.before_issue_first_error(
                dict(warmup=failed, measurement=None, passed=False, issue=error), error, {"passed": True}, cpu), results)
    refused("cpu-failure-carries-measurement", "failed before-issue gate issued", lambda:
            reader.before_issue_first_error(
                dict(warmup=failed, measurement=warm, passed=False, issue=cpu_error), error, {"passed": True}, cpu), results)

    orig = historical / "s2-175c-cal/attempts/calibration-e-linux/archive/data"
    preload = read(orig / "evidence/preload.json")
    admission_begin = read(orig / "evidence/cpu-admission.json")["boundary"]["read_begin_mono_ns"]
    measurement_sha = sha(orig / "evidence/plan.json")
    reader.verify_preload(preload, measurement_sha, admission_begin)
    for k, v in (("operations", 0), ("outside_window", False), ("issue", "preload failed"),
                 ("value_sha256", "0"*64), ("plan_sha256", "0"*64)):
        refused("preload-" + k, "actual preload is incomplete", lambda:
                reader.verify_preload(preload | {k: v}, measurement_sha, admission_begin), results)
    import json
    filesystem = [json.loads(row) for row in (orig / "resources.jsonl").read_bytes().splitlines()]
    storage_final = read(orig / "storage-final.json")
    reader.verify_storage_samples(filesystem, storage_final)
    refused("empty-runtime-resource-journal", "missing observed in-run filesystem samples",
            lambda: reader.verify_storage_samples([], storage_final), results)
    refused("only-final-runtime-resource-sample", "filesystem journal contains only the final sample",
            lambda: reader.verify_storage_samples(filesystem[-1:], storage_final), results)
    warm_real = read(orig / "evidence/block-000.json")["warmup"]
    monitored = reader.block_window(warm_real, "A", 0, "warmup")
    removed = [r for r in filesystem if not monitored["start_mono_ns"] <= r["monotonic_ns"] <= monitored["drained_mono_ns"]]
    refused("resource-hole-inside-executed-phase", "no in-run filesystem sample for an executed phase",
            lambda: reader.verify_storage_samples(removed, storage_final, [monitored]), results)
    refused("runtime-resource-floor", "observed persistent filesystem fell below",
            lambda: reader.verify_storage_samples([filesystem[0] | {"ext4_free_bytes": 1}, *filesystem[1:]], storage_final),
            results)
    for count, rank in ((1, 1), (100, 99), (101, 100), (2048, 2028), (49152, 48661)):
        assert reader.nearest_rank(list(range(1, count+1))) == (rank, rank)
    result = dict(status="PASS", historical_component_checks=snapshots, genuine_partial_first_blocks=refusal_windows,
                  rejected=results, rank_controls=5, fabricated_issued_position_inputs=0,
                  internal_failed_101_null=dict(status=disposition, causes=causes,
                                                metrics=reader.outcome_statistics(False, Ranks()),
                                                cpu_and_gate_causes=causes_cpu, cpu_observation_stop=observed_cpu_stop))
    write(output, result)
    print("verified historical partial phases", len(refusal_windows), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("historical", "section176b", "section176d_model_evidence", "output"):
        cli.add_argument(name, type=Path)
    cli.add_argument("--dry", type=Path)
    cli.add_argument("--preflights", type=Path)
    p = cli.parse_args()
    controls(p.historical, p.section176b, p.section176d_model_evidence, p.output, p.dry, p.preflights)
