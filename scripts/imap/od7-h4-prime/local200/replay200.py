"""Reproduce the §200 tables from saved files only. No cluster or traffic."""
import csv
import json
from pathlib import Path
import subprocess
import sys

import audit200
import control200 as ctrl
import loaded200 as obs

BASE = ctrl.BASE
ATTEMPT = BASE / "attempt-01"
CPU = ATTEMPT / "evidence/cpu-198"
SOURCE = "814fdc638483a44981e6aaee269ea4ac9be56acfb7e85165a9415cfefad761b5"
REGISTRATION = "3eaf8aa93f1790a06b074d821e452093b8f70f3795838b5e33f4fe18c7bd162e"
RUN_ID = "6d5be633963b3f221daade610a1f8400563f7f585de608c2a08c8454c6f46052"
require = obs.require


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=obs.unique, parse_constant=obs.bad_constant)


def table(out, name, rows):
    with (out / name).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def identities():
    cfg = read(ATTEMPT / "registration.json")
    require(ctrl.sha(ATTEMPT / "source.json") == SOURCE and
            ctrl.sha(ATTEMPT / "registration.json") == REGISTRATION, "unexpected run")
    frozen = read(BASE / "coordinator/prelaunch.json")
    require(cfg["sources"] == ctrl.identity(), "runtime source drift")
    require(frozen["binaries"] == {p.name: ctrl.sha(p) for p in (BASE / "bin").iterdir()} ==
            {ctrl.BIN.name: cfg["fixture_sha256"], ctrl.SERVER.name: cfg["server_sha256"]}, "build drift")
    for path, digest in frozen["inputs"].items():
        require(ctrl.sha(Path(path)) == digest, f"source drift {path}")
    return cfg


def profiles():
    final = read(CPU / "001/controller.json")["events"][-1]
    ctx = json.loads(final["request"])["context"]
    _, before, after = obs.import_loaded_pair(CPU / "001/pair", json.loads(final["response"])["sha256"],
                                             obs.signature(ctx))
    ref = obs.load_reference(ctrl.REFERENCE)
    require(ref == obs.load_reference(ATTEMPT / "evidence/reference199.json"), "reference mismatch")
    snapshots = dict(init=read(CPU / "preflight.json"), prepared=read(CPU / "prepared.json"),
                     before=before["snapshot"], after=after["snapshot"])
    counts = {}
    for phase, snap in snapshots.items():
        report = obs.compare_reference(ref, snap, phase)
        if phase in ("init", "prepared"):
            require(report == read(CPU / f"reference-{phase}.json"), "comparison drift")
        require(report["required_match"], "required profile changed")
        counts[phase] = {role: row["matches"] for role, row in report["roles"].items()}
    require(all(s["ticks_per_second"] == 100 for s in snapshots.values()), "different tick resolution")
    return counts, ctx


def replay(out):
    cfg = identities()
    report = audit200.audit(ATTEMPT)
    require(report == read(BASE / "audit-01/audit.json"), "original audit mismatch")
    matches, ctx = profiles()
    rows = []
    for metric, value in report["timing"].items():
        key = metric.removesuffix("_ns")
        if key.endswith("_ack"):
            limit = key.split("_")[0]
        elif key.endswith("_sweep"):
            limit = "sweep"
        else:
            limit = key
        ms = cfg["thresholds_ms"].get(limit, 20 if key == "before_bridge_gap" else None)
        require(ms is None or value <= ms * 1_000_000, "threshold exceeded")
        rows.append(dict(metric=metric, ns=value, limit_ms=ms))
    table(out, "timing.csv", rows)
    groups = []
    for role, row in report["groups"].items():
        for key, m in row["metrics"].items():
            require(m["available"] == row["current_thread_count"] and not m["disappeared"] and
                    not m["unavailable"], f"coverage {role} {key}")
            if row["mandatory"] and key in ("cpu_ns", "timeslices", "runqueue_wait_ns"):
                require(m["observed_delta"] > 0, f"no movement {role} {key}")
            groups.append(dict(group=role, mandatory=row["mandatory"], metric=key, **m))
    table(out, "groups.csv", groups)
    ticks = [dict(role=role, metric=metric, process=value, threads=t["observed_thread_delta"][metric],
                  difference=t["process_minus_threads"][metric], before_skew_ns=t["before_sample_skew_ns"],
                  after_skew_ns=t["after_sample_skew_ns"])
             for role, t in report["process_tick_comparison"].items()
             for metric, value in t["process_delta"].items()]
    table(out, "ticks.csv", ticks)
    summary = {k: v for k, v in report.items() if k not in ("groups", "binding", "helper")}
    require(report["binding"]["registration_sha256"] == RUN_ID, "grid run ID mismatch")
    summary.update(run_id=RUN_ID, registration_sha256=REGISTRATION, reference_profiles=matches,
                   helper_cpu=report["helper"]["allowed_cpus"], ticks_per_second=100,
                   drain_to_gate_request_ns=ctx["gate_ns"] - ctx["drain_ns"],
                   after_ack_to_gate_request_ns=ctx["gate_ns"] - read(CPU / "001/controller.json")["events"][1]["ack_ns"])
    (out / "verification.json").write_bytes((json.dumps(summary, indent=2, sort_keys=True) + "\n").encode())
    print(report["issue"], report["timing"])


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    directory.mkdir()
    with (directory / "models.log").open("xb") as log:
        subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-v", "-s", str(ctrl.HERE)],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    replay(directory)
