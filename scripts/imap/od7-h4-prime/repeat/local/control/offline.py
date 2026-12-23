"""One-command offline replay of the §163 local-only experiment, with compact outputs."""
import argparse
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import statistics
import sys

import blocks
from blocks import require
import resources
import service
import subprocess
from startup.replay import replay
from audit.queue_bound import reconcile
import historical_schedule
import local_audit


HISTORY = ("t01-off-legacy", "t02-off-buffered", "t15-off-buffered",
           "t16-off-legacy", "t03-sdk-legacy", "t12-server-legacy")
METRICS = ("reply_from_schedule", "reply_from_sdk")
GROUPS = ("all", "follower_slot_0", "follower_slot_1")


def emit(p, content):
    with p.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(content, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def summary(run, trial):
    result = dict(tag=run["tag"], order=run["order"], archive_sha256=run["archive_sha256"],
                  status=trial["status"], blocks=len(run["blocks"]), mask=run["mask"],
                  full_blocks=sum(x["native_passed"] for x in run["blocks"]))
    require(trial["archive_sha256"] == run["archive_sha256"], "trial digest")
    for period in blocks.PHASES:
        phases = [b["phases"][period] for b in run["blocks"] if period in b["phases"]]
        for g in phases:
            require(g["quickack"]["value_matches_observed"] and g["reaped"] == g["successful"],
                    "unbalanced Value or reaps")
        result[period] = sum(g["successful"] for g in phases)
    if run["exit"] == 0:
        require(len(run["blocks"]) == result["full_blocks"] == 8 and
                result["measurement"] == 98304 and result["warmup"] == 8192, "short run")
        for key in ("six_p99", "cpu_ticks", "marker_p99_pass", "cpu_within_20_percent"):
            result[key] = trial[key]
        result["ranks_passed"] = sum(row["within_5_percent"] for pop in trial["six_p99"].values()
                                     for row in pop.values())
        result["cpu_sum"] = {key: sum(val.values()) for key, val in trial["cpu_ticks"].items()}
        return result
    failed = run["blocks"][-1]
    require(trial["status"] == "technical_stop" and result["full_blocks"] == len(run["blocks"])-1,
            "unexpected partial evidence")
    last = failed["phases"]["measurement"]
    refusal, = last["failures"]
    q = refusal["queue"]
    require(refusal["kind"] == "in_flight_limit" and refusal["limit"] == q["occupants"] == 1024
            and not refusal["admitted"] and last["released"] == last["successful"]+1
            and last["successful"] == refusal["id"] and sum(q["stages"].values()) == 1024,
            "unaccounted refusal")
    result["stop"] = dict(index=failed["index"], refused_id=refusal["id"], stages=q["stages"],
                          stages_by_slot=q["stages_by_slot"], active_by_slot=q["active_by_slot"],
                          age_max_ns=q["age_max_ns"], cutoff_ns=q["at_ns"], drain_ns=q["drain_from_window_end_ns"],
                          sustained_since_ns={k:v["sustained_since_ns"] for k,v in q["thresholds"].items()},
                          replies_by_slot=last["quickack"]["observed_by_slot"],
                          issue_gap_ns=last["reply_gap_during_issuing"]["elapsed_ns"])
    return result


def line(tag, row, phase):
    all_ops = phase["all"]
    p = all_ops["p99"]
    result = dict(tag=tag, block=row["index"], arm=row["arm"], phase=row["phase"],
                  complete=phase["native_passed"], count=phase["successful"], peak=phase["peak_active"],
                  active_at_end=phase["active_at_window_end"], start_mono_ns=row["start_mono_ns"],
                  issue_ns=row["window_end_ns"], drain_ns=row["drain_end_ns"]-row["window_end_ns"],
                  rank_id=p["id"], rank_slot=p["slot"], rank_ns=p["total_ns"],
                  rank_timer_lag_ns=p["producer_lag_ns"], rank_pre_sdk_ns=p["before_sdk_ns"],
                  rank_sdk_ns=p["sdk_ns"], rank_reap_ns=p["reap_ns"]-p["reply_ns"],
                  above_rank=all_ops["above_rank_count"], sdk_majority=all_ops["above_rank_sdk_majority"],
                  missing="|".join(row["missing"]))
    for i, count in enumerate(all_ops["above_rank_by_slot"]):
        result[f"slot{i}_tail"] = count
        result[f"slot{i}_rank_ns"] = phase["groups"][str(i)]["p99"]["total_ns"]
    for role, process in row["process"].items():
        for interval in ("issue", "drain", "total"):
            result[f"{role}_{interval}_ticks"] = sum(process[interval].values())
    for key in ("grid0", "grid1", "grid2", "timer"):
        thread = row["scheduler"].get(key)
        for period in ("issue", "drain"):
            for name in ("runtime_ns", "delay_ns"):
                result[f"{key}_{period}_{name}"] = thread[period][name] if thread else None
    return result


def comparison(plain, probe):
    result = dict(plain=plain["tag"], probe=probe["tag"], order=plain["order"])
    require(plain["order"] == probe["order"], "different arm order")
    if "stop" in plain or "stop" in probe:
        return dict(result, status="incomplete")
    for arm in "AB":
        a, b = [v["cpu_sum"][arm] for v in (plain, probe)]
        ranks = []
        for population in GROUPS:
            for metric in METRICS:
                x, y = [v["six_p99"][population][metric][arm.lower()+"_p99_ns"] for v in (plain, probe)]
                ranks.append(dict(population=population, metric=metric, plain=x, probe=y,
                                  passed=x > 0 and 20*abs(y-x) <= x))
        result[arm] = dict(ranks=ranks, cpu_plain=a, cpu_probe=b, cpu_pass=a>32 and 5*(b+32)<=6*(a-32))
    return dict(result, status="compared")


def describe(rows):
    # Descriptive only. No replacement for any arm-level percentile or control.
    rows = [r for r in rows if r["phase"] == "measurement" and r["complete"]]
    result = dict(full_windows=len(rows), tail=sum(x["above_rank"] for x in rows),
                  sdk_majority=sum(x["sdk_majority"] for x in rows),
                  slot_tail=[sum(x[f"slot{i}_tail"] for x in rows) for i in range(3)])
    if len(rows) < 3:
        return result
    def ranks(seq):
        return [sum((v<k)+0.5*(v==k) for v in seq) for k in seq]
    def rho(a, b):
        if None in b or len(set(b)) < 2 or len(set(a)) < 2:
            return None
        return round(statistics.correlation(ranks(a), ranks(b)), 5)
    keys = ["peak", "rank_pre_sdk_ns", "rank_timer_lag_ns", "rank_sdk_ns"]
    keys.extend(key for key in rows[0] if key.endswith(("_total_ticks", "_issue_delay_ns")))
    result["rank_ns_spearman"] = {key:rho([x["rank_ns"] for x in rows], [x[key] for x in rows])
                                  for key in keys}
    return result


def main(root, dest):
    dest.mkdir(parents=True)
    target = root/"target/od7-pipeline-075"
    current, old, source = [target/f"section-{n}" for n in (163, 162, 161)]
    base = Path(__file__).resolve().parent
    public = root/"docs/testing/imap/0.75/od7-local-163"
    tags = list(HISTORY)
    end = None
    probe_pin = read(current/"probe-pin.json")
    require(digest(base/"probe.py") == probe_pin["sha256"], "observer SHA")
    for kind in ("primary", "supplement", "startup", "term"):
        reg = read(current/f"registration-{kind}.json")
        require(reg["runner_sha256"] == digest(base.parent/"run.py") and
                reg["protocol_sha256"] == digest(public/"PROTOCOL.md") and
                reg["local_audit_sha256"] == digest(base.parent/"audit/local_audit.py") and
                reg["historical_schedule_sha256"] == digest(base.parent/"audit/historical_schedule.py"),
                "protocol or reader drift")
        for spec in reg.get("cases", reg.get("startup_cases")):
            tag = spec["tag"]
            rec = read(current/"runs"/(tag+".json"))["receipt"]
            started = datetime.fromisoformat(rec["started"])
            require(started >= datetime.fromisoformat(reg["registered"]) and
                    (not end or started >= end), "order or missing preregistration")
            end = datetime.fromisoformat(rec["finished"])
            require(end >= started and rec["min_space"] >= reg["floor"]
                    and rec["runner_sha256"] == reg["runner_sha256"] and all(
                        rec[key] == spec[key] for key in ("build","server_sha256","harness_sha256","overlay_sha256")),
                    "executable pair, runner or floor")
            if "cases" in reg:
                require(rec["order"] == spec["order"] and rec["mode"] == "legacy" and
                        rec["mask"] == "off" and not rec["barrier"] and rec["placement_handshakes"] == 2,
                        "off control binding")
                require(rec.get("probe_sha256") == (probe_pin["sha256"] if spec["probe"] else None),
                        "observer choice")
                tags.append(tag)
    require(len(tags) == len(set(tags)) == 14, "cases")
    rows, results, demand, evidence = [], [], [], []
    for tag in tags:
        print(tag, flush=True)
        folder = (old if tag in HISTORY else current)/"runs"
        path = folder/(tag+".tar.gz")
        blocks_run = blocks.audit_run(folder, tag)
        emit(dest/(tag+"-blocks.json"), blocks_run)
        timed = resources.analyze(path, blocks_run)
        emit(dest/(tag+"-resources.json"), timed)
        trial = local_audit.attempt(path)
        emit(dest/(tag+"-audit.json"), trial)
        result = summary(blocks_run, trial)
        if tag not in HISTORY:
            body, _ = local_audit.members(path)
            binding = historical_schedule.check_reference(local_audit.read(body, "reference.json"), source,
                        "off", trial["order"], "full", local_audit.read(body, "evidence/plan.json")["slots"])
            emit(dest/(tag+"-binding.json"), binding)
            result["registered_windows"] = len(binding["window_comparisons"])
        demand.append(service.analyze(result, folder))
        for r in timed["phases"]:
            if "sampled" in r and "slices" in r["sampled"]:
                series = r["sampled"].pop("slices")
                r["sampled"]["pressure_some_us"] = sum(s["cpu_pressure_some_us"] for s in series)
        evidence.append(timed)
        result["probe"] = timed["probe"]
        results.append(result)
        for r in timed["phases"]:
            phase = blocks_run["blocks"][r["index"]]["phases"][r["phase"]]
            rows.append(line(tag, r, phase))
        if "stop" not in result:
            for arm in "AB":
                total = sum(row[role+"_total_ticks"] for row in rows for role in resources.ROLES
                            if row["tag"] == tag and row["arm"] == arm and row["phase"] == "measurement")
                require(total == result["cpu_sum"][arm], "CPU census differs")
    with (dest/"windows.csv").open("x", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    groups = {"old_off":tags[:4], "primary":tags[6:10], "supplement":tags[10:]}
    stats = {k:describe([x for x in rows if x["tag"] in members]) for k,members in groups.items()}
    emit(dest/"off.json", dict(runs=results, descriptive=stats, qualification=False,
                               observer=[comparison(results[10], results[11]), comparison(results[13],results[12])]))
    emit(dest/"service.json", demand)
    emit(dest/"resources.json", evidence)
    emit(dest/"t12.json", reconcile(old/"runs/t12-server-legacy.tar.gz"))
    subprocess.run([sys.executable, "-B", "-X", "utf8", base/"audit/lanes.py", old/"runs/t12-server-legacy.tar.gz",
                    "--out", dest/"lanes-detail.json"], check=True, stdout=subprocess.DEVNULL)
    lanes = read(dest/"lanes-detail.json")
    for slot, times in zip(lanes["slots"], demand[5]["server"][-1]["slots"], strict=True):
        require(slot["duration_sum_ns"] == times["dispatch_ns"] and slot["successful"] == times["n"]
                and slot["slot"] == times["slot"], "serial demand check")
    emit(dest/"lanes.json", lanes)
    startup = replay(current/"runs", [current/"registration-startup.json",current/"registration-term.json"])
    require(len(startup["rows"]) == 17 and
            all(r["outcome"] not in ("evidence_incomplete", "unissued") for r in startup["rows"]),
            "missing startup evidence")
    emit(dest/"startup.json", startup)
    subprocess.run([sys.executable, "-B", "-X", "utf8", current/"start-dev/startup_timeline.py",
                    current, dest/"startup.json", base/"startup", dest/"timeline.json"], check=True,
                   stdout=subprocess.DEVNULL)
    subprocess.run([sys.executable, "-B", "-X", "utf8", base/"audit/off_audit.py",
                    current, source, "--out", dest/"independent.json"], check=True,
                   stdout=subprocess.DEVNULL)
    for check, actual in (("timeline.json","start-dev/timeline-real-01.json"),
                          ("independent.json","tester/off-audit-01.json"), ("lanes.json","tester/t12-lanes-02.json"),
                          ("t12.json","tester/t12-queue-03.json"), ("startup.json","start-dev/replay-real-01.json")):
        require(read(dest/check) == read(current/actual), "independent replay differs: "+check)
    for name in ("windows.csv","off.json","t12.json","startup.json","timeline.json",
                 "service.json","lanes.json","resources.json"):
        if (public/name).exists():
            require(digest(dest/name) == digest(public/name), "published file differs: "+name)
        print(name, digest(dest/name))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("fresh_output", type=Path)
    args = cli.parse_args()
    main(args.root, args.fresh_output)
