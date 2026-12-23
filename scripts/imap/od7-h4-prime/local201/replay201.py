"""Reproduce the §201 results without a server or GET issuance."""
import csv
import json
from pathlib import Path
import sys

import audit201
import ledger201
import control201 as ctrl
from audit201 import require, c1

BASE = ctrl.BASE


ATTEMPT = BASE / "attempt-01"
SOURCE = "9357b1a4dc37a96037077717a59a6ab32ed2b8454a29de09dacfc17e28c51b93"
REGISTRATION = "d21f342abbdaff02af480736ae9a02a4e00d3645ab7ad56cb1e0dd67820f39cd"


def identities():
    cfg = c1.read(ATTEMPT / "registration.json")
    require(ctrl.sha(ATTEMPT / "source.json") == SOURCE and
            ctrl.sha(ATTEMPT / "registration.json") == REGISTRATION, "unexpected run")
    frozen = c1.read(BASE / "coordinator/prelaunch.json")
    require(cfg["sources"] == ctrl.identity(), "runtime source drift")
    require(frozen["binaries"] == {p.name: ctrl.sha(p) for p in (BASE / "bin").iterdir()} ==
            {ctrl.BIN.name: cfg["fixture_sha256"], ctrl.SERVER.name: cfg["server_sha256"]}, "build drift")
    for path, digest in frozen["inputs"].items():
        require(ctrl.sha(Path(path)) == digest, f"source drift {path}")


def table(out, name, rows):
    if not rows:
        return
    with (out / name).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def change(first, second):
    return 100 * (second-first) / first if first else None


def tables(result, out):
    groups, ticks, times, pairs = [], [], [], []
    for row in result["blocks"]:
        i = row["index"]
        for label, ns in row["timing"].items():
            if label.startswith("init_") and i > 1:
                continue
            times.append(dict(block=i, interval=label, ns=ns))
        for role, values in row["ticks"].items():
            for metric, count in values["process_delta"].items():
                ticks.append(dict(block=i, role=role, field=metric, process=count,
                                  threads=values["observed_thread_delta"][metric],
                                  difference=values["process_minus_threads"][metric],
                                  before_skew_ns=values["before_sample_skew_ns"],
                                  after_skew_ns=values["after_sample_skew_ns"]))
        for group, counters in row["groups"].items():
            for metric, info in counters["metrics"].items():
                groups.append(dict(block=i, group=group, metric=metric, **info))
                if i % 2:
                    continue
                prev = result["blocks"][i-2]
                base = prev["groups"][group]["metrics"][metric]
                pairs.append(dict(pair=f"{i-1}-{i}", group=group, metric=metric,
                                  p99_pct=change(prev["p99_ns"], row["p99_ns"]),
                                  per_get_pct=change(base["per_get"], info["per_get"]),
                                  per_second_pct=change(base["per_second"], info["per_second"])))
    table(out, "cpu.csv", groups)
    table(out, "ticks.csv", ticks)
    table(out, "timing.csv", times)
    table(out, "directions.csv", pairs)
    summary = {k: v for k, v in result.items() if k != "blocks"}
    summary["blocks"] = [{k: v for k, v in r.items() if k not in ("groups", "ticks")} for r in result["blocks"]]
    return summary


def effects(out, ledger):
    def data(name):
        with (out / name).open(encoding="utf-8") as f:
            return list(csv.DictReader(f))

    cpu, seconds, slots = data("cpu.csv"), data("seconds.csv"), data("slots.csv")
    common = [r for r in data("common.csv") if r["selection"] == "series"]
    pauses = data("pauses.csv")
    ticks = data("ticks.csv")
    sums, comparisons = [], []
    for block in ledger["blocks"]:
        i = str(block["block"])
        rows = [r for r in cpu if r["block"] == i]

        def total(metric, field, role=""):
            return sum(float(r[field]) for r in rows if r["metric"] == metric and role in r["group"])

        counts = [int(r["count"]) for r in seconds if r["block"] == i and r["slot"] == "all"]
        require(len(counts) == 30 and sum(counts) == block["scored"], "scored second totals")
        active = total("cpu_ns", "per_get")
        waits = total("runqueue_wait_ns", "per_get")
        slices = total("timeslices", "per_get")
        stalls = [int(r["total_ns"]) for r in pauses if r["block"] == i]
        def tick_cost(field):
            return sum(int(r["process"]) for r in ticks if r["block"] == i and
                       r["field"] == field) * 10000 / block["issued"]

        user = tick_cost("user_ticks")
        system = tick_cost("system_ticks")
        sums.append(dict(user_us_per_get=user, system_us_per_get=system,
                         process_minus_sched_us_per_get=user + system - active/1000, block=i, p99_ns=block["p99_ns"], issued=block["issued"], scored=block["scored"],
                         cpu_us_per_get=active/1000, wait_us_per_get=waits/1000,
                         grid_wait_us_per_get=total("runqueue_wait_ns", "per_get", "/grid")/1000,
                         client_wait_us_per_get=total("runqueue_wait_ns", "per_get", "client")/1000,
                         cpu_ms_per_s=total("cpu_ns", "per_second")/1e6,
                         wait_ms_per_s=total("runqueue_wait_ns", "per_second")/1e6,
                         slices_per_get=slices, cpu_us_per_slice=active/slices/1000,
                         min_scored_s=min(counts), max_scored_s=max(counts), pauses=len(stalls),
                         pause_sum_ns=sum(stalls), pause_max_ns=max(stalls, default=0)))
    table(out, "totals.csv", sums)
    for pair in ledger["pairs"]:
        a, b = pair["first"], pair["second"]
        left, right = sums[a-1], sums[b-1]
        sign = 1 if pair["delta_pct"] > 0 else -1
        counts = [[int(r["count"]) for r in seconds if int(r["block"]) == i and r["slot"] == "all"]
                  for i in [a, b]]
        row = dict(pair=f"{a}-{b}", p99_pct=pair["delta_pct"], matched_pct=pair["matched"]["delta_pct"],
                   trimmed_pct=pair["matched_without_over5"]["delta_pct"],
                   seconds_slower_same_direction=sum(sign*(x-y)>0 for x, y in zip(*counts)),
                   matched_net_ns=pair["matched"]["net_ns"],
                   matched_call_ns=pair["matched"]["stage_delta_ns"]["call"])
        for key in ("user_us_per_get", "system_us_per_get", "cpu_us_per_get", "wait_us_per_get", "grid_wait_us_per_get", "client_wait_us_per_get",
                    "cpu_ms_per_s", "wait_ms_per_s", "slices_per_get", "cpu_us_per_slice"):
            row[key+"_pct"] = change(left[key], right[key])
        for prefix, samples in (("slot", slots), ("common", common)):
            for slot in ("all", "0", "1", "2"):
                values = {int(r["block"]): int(r["p99_ns"]) for r in samples if r["slot"] == slot}
                row[f"{prefix}_{slot}_pct"] = change(values[a], values[b])
        comparisons.append(row)
    table(out, "effects.csv", comparisons)


def replay(out):
    identities()
    ledger = ledger201.analyze(ATTEMPT, out)
    result = audit201.validate(ATTEMPT, ledger)
    summary = tables(result, out)
    effects(out, ledger)
    summary.update(registration_sha256=REGISTRATION, valid=True, release_eligible=False,
                   on_admitted=False, diagnostic_pairs_passed=ledger["passed"])
    (out / "verification.json").write_bytes((json.dumps(summary, indent=2, sort_keys=True) + "\n").encode())
    print("Validated", len(result["blocks"]), "OFF blocks. All within threshold:", ledger["passed"])


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    directory.mkdir()
    replay(directory)
