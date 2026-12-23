"""Offline replay of the §199 idle experiment. Does not launch Linux processes."""
import argparse
import csv
from pathlib import Path
import subprocess
import sys
import tempfile
import shutil

from audit199 import HERE, audit, c1, pinned, require, digest, write
from control199 import identity, SERVER_PIN, PLAN
from idle199 import import_idle_pair, signature

DATA = Path("target/od7-pipeline-075/section-199")
LEGACY = DATA / "attempt-01"
SOURCE1 = "e61efa65f24192e53ce4f9fb932e343be4f0dcd1cae51dcc13cc8b8da516bde6"
FIXTURE1 = "31c70a324cee07dbaae1c75f937b63aa17572cc77de4bf00c04b6724c0a33e70"


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def real_controls(attempt, source_pin, fixture_pin, binaries, check_name):
    evidence = attempt / "evidence"
    report = audit(attempt)
    cfg = report["settings"]
    require(report["source_sha256"] == source_pin and cfg["sources"] == identity(), "input drift")
    require(cfg["plan_sha256"] == PLAN and cfg["fixture_sha256"] == fixture_pin
            and cfg["server_sha256"] == SERVER_PIN and cfg["helper_sha256"] == cfg["sources"]["local199/idle199.py"],
            "registration pins")
    for name, pin in (("hydracache-server", SERVER_PIN), ("hc2_daemon_process-9b868ee8c1e2c32f", fixture_pin)):
        require(digest((DATA / binaries / name).read_bytes()) == pin, "binary drift")
    check = c1.read(DATA / "coordinator" / check_name)
    require(check["source_sha256"] == source_pin and check["empty"] == ["commands", "i5-native"]
            and check["diag_transfer_empty"] is True, "source directory evidence")
    if attempt != LEGACY:
        guards = dict.fromkeys(("plan","driver_preload","planned_preload","warmup","snapshot","block","dispatch"), 0)
        require(signature(c1.read(evidence / "idle199.json")["guards"]) == signature(guards)
                and signature(check["guards"]) == signature(guards), "workload guard triggered")
    grid = c1.read(evidence / "grid.json")
    placed = c1.read(evidence / "placement.json")
    members = c1.verify_connect(evidence, grid, placed["prepared_mono_ns"])
    for slot, member in members.items():
        ready = c1.read(evidence / "results" / f"ready-{slot}.json")
        require(ready == member["s2_listener"] == dict(slot=slot, pid=member["pid"],
                registration_sha256=grid["registration_sha256"]), "S2 listener or ready")
        require(member["quickack_variant"] == "E", "SDK policy")
    require(sorted(p.name for p in (evidence / "results").iterdir()) == check["results"]
            == [f"ready-{i}.json" for i in range(3)], "non-ready result")
    cpu = evidence / "cpu-198"
    for pair in report["pairs"]:
        folder = cpu / f"{pair['index']:03}"
        flush = c1.read(folder / "controller.json")["events"][2]
        pin = c1.parse(flush["response"].encode())["sha256"]
        ctx = c1.parse(flush["request"].encode())["context"]
        import_idle_pair(folder / "pair", pin, signature(ctx))
        require(all(g["matches_historical_grid"] for k, g in pair["groups"].items()
                    if k.endswith("/grid")), "historical masks differ")
    return report


def lost_receipt(attempt):
    with tempfile.TemporaryDirectory(dir=DATA) as name:
        copy = Path(name) / "attempt"
        missing = attempt / "evidence/cpu-198/004/pair"

        def skip(folder, names):
            return ["after.json"] if Path(folder) == missing else []

        shutil.copytree(attempt, copy, ignore=skip)
        require(not (copy / "evidence/cpu-198/004/pair/after.json").exists(), "loss model")
        try:
            audit(copy)
        except ValueError as exc:
            require("transfer inventory" in str(exc), "unexpected failure")
            return str(exc)
        raise ValueError("lost receipt accepted")


def derive(report, out, attempt):
    timing, counters, ticks = [], [], []
    for p in report["pairs"]:
        i = p["index"]
        timing.append(dict(pair=i, **p["timing"]))
        for group, values in p["groups"].items():
            for field, info in values["metrics"].items():
                counters.append(dict(pair=i, group=group, counter=field, **info))
        for role, values in p["process_tick_comparison"].items():
            a = sum(values["process_delta"].values())
            b = sum(values["observed_thread_delta"].values())
            ticks.append(dict(pair=i, role=role, process_ticks=a, thread_ticks=b, difference=a-b,
                              before_skew_ns=values["before_sample_skew_ns"],
                              after_skew_ns=values["after_sample_skew_ns"]))
    table(out / "timing.csv", timing)
    table(out / "counters.csv", counters)
    table(out / "ticks.csv", ticks)
    summary = {k: report[k] for k in ("coverage", "issued", "aa_passed", "source_sha256", "idle_index_sha256",
               "release_eligible", "new_load_admitted", "p99", "maximum_ns", "preflight_sweep_ns",
               "preflight_ack_ns", "helper_stop_ns", "proposed_limits_ns")}
    summary.update(fixture_sha256=report["settings"]["fixture_sha256"], server_sha256=SERVER_PIN, section=199,
                   registration_sha256=digest((attempt / "registration.json").read_bytes()),
                   idle_pairs=len(timing), rejected_loss=lost_receipt(attempt),
                   min_ns={k:min(r[k] for r in timing) for k in report["maximum_ns"]},
                   ticks_nonmatching=sum(r["difference"] != 0 for r in ticks),
                   max_abs_tick_difference=max(abs(r["difference"]) for r in ticks),
                   max_skew_ns=max(max(r["before_skew_ns"], r["after_skew_ns"]) for r in ticks),
                   stationary_wait_groups=[[r["pair"],r["group"]] for r in counters
                                           if r["counter"] == "runqueue_wait_ns" and r["observed_delta"] == 0])
    write(out / "verification.json", summary)
    print("Verified", len(timing), "idle pairs,", len(counters), "group metrics,", len(ticks),
          "process/thread comparisons. Lost receipt rejected. No GET, A/A or release verdict.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    out = parser.parse_args().out
    out.mkdir()
    with (out / "tests.log").open("xb") as log:
        subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-v", "-s", HERE],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    for attempt, pin, binary, folder, check in (
        (LEGACY, SOURCE1, FIXTURE1, "bin", "source-check.json"),
        (DATA / "attempt-02", "92b979791b330027aa36fb250147d855ccc32517ca24fe594946650ff57fe19d", "12633e2ea2e95cdb7618398ba7b6e96914f47758ce75b1c029b7ac5a51a6c684", "bin-02", "source-check-02.json"),
    ):
        result = out / attempt.name
        result.mkdir()
        derive(real_controls(attempt, pin, binary, folder, check), result, attempt)


if __name__ == "__main__":
    main()
