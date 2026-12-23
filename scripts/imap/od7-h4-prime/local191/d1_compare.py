"""Reconcile D1 scheduling counters, paired controls and unchanged admission."""
import argparse
import json
from pathlib import Path
from statistics import median
import sys


HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "local190"))
sys.path.insert(0, str(HERE / "local189"))
from d1_review import FIXED_PROFILE, append_arm, check, load, sha, summarize, tail, verify_sequential


def scheduler(directory, receipt):
    raw = load(directory / "rows.json")
    measurement = tail(raw["rows"])
    check(sha(directory / "rows.json") == receipt["rows_sha256"]
          and raw["pid"] == receipt["pid"]
          and measurement["observed_p99_ns"] == receipt["p99_ns"], "wrong raw rows")
    row = load(directory / "scheduler.json")
    # wait4 reports the child's two CPU counters in microseconds. The inherited
    # receipt takes the difference of two separately rounded cumulative counters.
    check(row["pid"] == receipt["pid"] and row["code"] == 0 and not row["timed_out"]
          and row["runtime_ns"] >= raw["wall_ns"] and abs(row["user_ns"] + row["system_ns"]
          - receipt["cpu_ns_per_sample_process_inclusive"] * receipt["samples"]) < 2001, "wait4 provenance")
    check(min(row[k] for k in ("voluntary", "involuntary", "user_ns", "system_ns")) >= 0, "counter")
    tasks = row["task_observations"]
    check(row["sampled"] or not tasks, "unexpected task observation")
    check(all(a["monotonic_ns"] < b["monotonic_ns"] for a, b in zip(tasks, tasks[1:])), "task clock")
    work = [t for snapshot in tasks for t in snapshot["tasks"] if t["comm"].startswith("measure_static")]
    check(all(t["affinity"] == str(receipt["cpu"]) and len(t["schedstat"]) == 3 for t in work)
          and len({t["tid"] for t in work}) <= 1, "task different from recorded target")
    check(all(all(x <= y for x, y in zip(l, r))
              for key in ("switches", "schedstat")
              for l, r in zip([t[key] for t in work], [t[key] for t in work[1:]])), "thread counters")
    return dict(p99_ns=receipt["p99_ns"], lag_ns=measurement["issue_lag_p99_ns"],
                dispatch_ns=measurement["dispatch_p99_ns"], pid=receipt["pid"], cpu=receipt["cpu"],
                sampled=row["sampled"], snapshots=len(tasks), worker_snapshots=len(work),
                worker_switch_delta=[y-x for x,y in zip(work[0]["switches"],work[-1]["switches"])] if work else None,
                worker_schedstat_delta=dict(zip(("running_ns", "waiting_ns", "timeslices"),
                    [y-x for x,y in zip(work[0]["schedstat"],work[-1]["schedstat"])])) if work else None,
                runtime_ns=row["runtime_ns"], involuntary=row["involuntary"], voluntary=row["voluntary"],
                cpu_per_sample_ns=receipt["cpu_ns_per_sample_process_inclusive"])


def read_controls(root, protocol, repeat, attempts):
    checks = root / "controls"
    design = load(checks / "design.json")
    check(len(design) == 48, "control count")
    result = {}
    paths = []
    for group in range(0, len(design), 4):
        four = design[group:group+4]
        name, kind, _ = four[0]["path"].split("/")
        size = int(name.split("-")[0])
        label = name.split("-")[1]
        percent = repeat["fixed_profile"]["loads"][label]
        rate = repeat["cells"][name]["saturation_ops_per_sec"] * percent // 100
        cpu = protocol["cpu"]
        other = protocol["other_cpu"]
        choices = [(cpu, False), (other, False)] if kind == "placement" else [(cpu, False), (cpu, True)]
        check(kind in ("placement", "observer"), "control identity")
        order = choices + list(reversed(choices))
        if (size == 4096) ^ (label == "util_50"):
            order.reverse()
        records = []
        for i, (arm, (target, observed)) in enumerate(zip(four, order), 1):
            path = f"{name}/{kind}/{i}"
            paths.append(path)
            check(arm == dict(path=path, kind=kind, size=size, rate=rate, cpu=target, sampled=observed),
                  "wrong control design")
            directory = checks / path
            rec = load(directory / "receipt.json")
            check((rec["role"], rec["payload_bytes"], rec["offered_ops_per_sec"], rec["samples"], rec["warmup"])
                  == ("b74", size, rate, 25000, 4000), "unexpected control profile")
            append_arm(attempts, rec, {"cpu": target})
            sched = scheduler(directory, rec)
            check(sched["sampled"] == observed, "sample plan drift")
            records.append({**sched, "background_pct": rec["background_cpu_percent"]})
        pairs = []
        for pair in (records[:2], records[2:]):
            direct = [r for c in choices for r in pair if (r["cpu"], r["sampled"]) == c]
            first, second = direct
            pairs.append(dict(p99_ratio=second["p99_ns"] / first["p99_ns"],
                              lag_delta_ns=second["lag_ns"] - first["lag_ns"],
                              dispatch_delta_ns=second["dispatch_ns"] - first["dispatch_ns"],
                              involuntary_delta=second["involuntary"] - first["involuntary"]))
        result.setdefault(name, {})[kind] = dict(arms=records, effect=pairs, rate=rate)
    check(len(set(paths)) == 48 and set(result) == set(repeat["cells"])
          and all(set(x) == {"observer", "placement"} for x in result.values()), "missing controls")
    return result


def group_by_tail(arms):
    def group(rows):
        return {key: median(r[key] for r in rows) for key in
                ("p99_ns", "lag_ns", "dispatch_ns", "voluntary", "involuntary", "runtime_ns")}

    order = sorted(arms, key=lambda a: (a["p99_ns"], a["pid"]))
    return dict(lowest3=group(order[:3]), highest3=group(order[-3:]))


def report(root, previous):
    main = root / "local-d1-repeat"
    protocol = load(root / "protocol.json")
    end = load(root / "protocol-end.json")
    prior = load(previous)
    build = root / "build"
    manifest = load(build / "build.json")
    check(sha(build / "build.json") == prior["build_receipt_sha256"]
          and all(sha(build / name) == manifest["binaries"][name]["sha256"]
                  and sha(build / f"{name}-build.jsonl") == manifest["binaries"][name]["cargo_log_sha256"]
                  for name in ("b74", "static")), "frozen D1 binaries")
    repeat = summarize(main, True)
    check(repeat["fixed_profile"] == {key: prior[key] for key in FIXED_PROFILE}
          and repeat["build_receipt_sha256"] == prior["build_receipt_sha256"], "previous identity")
    observed = {}
    attempts = []
    for path in sorted(main.rglob("receipt.json")):
        row = load(path)
        key = path.parent.relative_to(main).as_posix()
        append_arm(attempts, row, {"cpu": protocol["cpu"]})
        observed[key] = scheduler(path.parent, row)
        check(not observed[key]["sampled"], "monitor active in principal series")
    check(len(observed) == repeat["distinct_processes"] == 150 and end["control_receipts"] == 48,
          "incomplete D1")
    analyses = {}
    for key in repeat["cells"]:
        prefix = f"primary/{key}/aa/"
        arms = [r for path, r in observed.items() if path.startswith(prefix)]
        check(len(arms) == 12, "invalid A/A set")
        analyses[key] = group_by_tail(arms)
    controls = read_controls(root, protocol, repeat, attempts)
    check(len({x[2] for x in attempts}) == len(attempts) == 198, "process identity")
    verify_sequential(attempts, protocol["clock_before"]["unix_ns"], end["clock_after"]["unix_ns"])
    return dict(main=repeat, environment=protocol["environment"], counters=observed,
                high_low=analyses, controls=controls, release_eligible=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("previous", type=Path)
    args = parser.parse_args()
    print(json.dumps(report(args.observations, args.previous), indent=2, allow_nan=False))
