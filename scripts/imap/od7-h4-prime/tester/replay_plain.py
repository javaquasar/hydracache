"""Replay completed plain attempts from sealed gzip evidence, with digest-keyed caching."""
import argparse
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from statistics import mean
import sys
import tarfile
import tempfile

import verify_prime as audit

if not __debug__:
    raise RuntimeError("run without -O")

def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

def save(path, data):
    with path.open("xb") as stream:
        stream.write(canonical(data) + b"\n")

def expand(archive, temporary, transfer):
    """Expand regular portable members only. The reader subsequently verifies both seals."""
    data = temporary / "data"
    data.mkdir()
    with tarfile.open(archive, "r|gz") as packed:
        seen = set()
        size = 0
        for member in packed:
            name = PurePosixPath(member.name)
            assert name.parts and name.as_posix() == member.name and not name.is_absolute()
            assert all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
                       and not part.endswith(".") and part.split(".")[0].upper() not in
                       {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}
                       for part in name.parts), member.name
            folded = member.name.casefold()
            assert member.isfile() and folded not in seen and member.size >= 0
            seen.add(folded)
            size += member.size
            assert size <= 3 * 1024**3 and len(seen) <= transfer["files_checked"] + 1
            target = data.joinpath(*name.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                shutil.copyfileobj(packed.extractfile(member), stream)
    assert len(seen) == transfer["files_checked"] + 1

def verify_traffic(data, evidence, intervals):
    initial = audit.read(evidence, "network-active.json")
    final = audit.read(evidence, "network-after.json")["active"]
    audit.pair.verify_netem_filters(initial, [18525, 26211, 24747], "primary traffic")
    delay = audit.pair.netem_readback(initial, "primary traffic")["reported_ns"]
    assert delay == 99968
    def shape(rows):
        return [tuple(row.get(key) for key in ("kind","handle","parent","root","options")) for row in rows]
    last_time = 0
    last_packets = 0
    coverage = [0] * len(intervals)
    samples = 0
    for line in (data / "namespace-traffic.jsonl").read_bytes().splitlines():
        row = audit.pair.read_json(line)
        assert "read_error" not in row
        lo, hi = row["monotonic_before_ns"], row["monotonic_after_ns"]
        assert last_time <= lo <= hi
        last_time = hi
        if lo < initial["sample_mono_ns"] or hi > final["sample_mono_ns"]:
            continue
        assert shape(row["qdisc"]) == shape(initial["qdisc"])
        filters = row["filters"]
        assert set(filters) == {"root","1:"} and filters["1:"] == initial["filters"]
        assert all(item["parent"] == "1:" for item in filters["root"])
        assert [{k:v for k,v in item.items() if k != "parent"} for item in filters["root"]] == initial["filters"]
        netem, = [entry for entry in row["qdisc"] if entry["kind"] == "netem"]
        assert last_packets <= netem["packets"] and netem["drops"] == 0
        last_packets = netem["packets"]
        samples += 1
        for index,(begin,end) in enumerate(intervals):
            if begin <= lo <= hi <= end:
                coverage[index] += 1
    assert all(coverage), coverage
    return {"one_way_ns":delay,"filters":6,"zero_drops":True,"active_samples":samples,
            "samples_in_each_measurement":coverage}

def reduce_raw(campaign, name, data, spec, reference):
    evidence = data / "evidence"
    run = audit.read(evidence, "run.json")
    plan = audit.read(evidence, "plan.json")["slots"]
    gaps = [None] * len(plan)
    successors = {}
    for row in reversed(plan):
        assert row["owner"] == row["endpoint"]
        endpoint, i = row["endpoint"], row["id"]
        if endpoint in successors:
            gaps[i] = successors[endpoint] - i
        successors[endpoint] = i
    arms = {"A": [], "B": []}
    clocks = {"A": Counter(), "B": Counter()}
    quickack = {"A": Counter(), "B": Counter()}
    blocks = []
    intervals = []
    rate = run["rate"]
    for index, arm in enumerate(spec["order"]):
        block = audit.read(evidence, f"block-{index:03}.json")
        raw = block["measurement"]
        rows = raw["phase"]["attempts"]
        start = raw["clock"]["start_mono_ns"]
        intervals.append((start, start + raw["window_end_ns"]))
        marks = raw["transport"]
        count = spec["operations_per_block"]
        assert block["passed"] and block["write_counters_unchanged"] and len(rows) == count
        assert len({row["id"] for row in rows}) == count
        generations = [(member["slot"], member["connection_generation"]) for member in run["members"]]
        poll = {}
        if block["marked"]:
            mark_rows = marks["rows"]
            actual = audit.read(evidence, f"owners-block-{index:03}-measurement-poll-successors.json")
            for group in generations:
                group_rows = sorted((row for row in actual["rows"] if (row["endpoint"], row["generation"]) == group),
                                    key=lambda row: row["poll_ns"])
                assert group_rows and len({row["poll_ns"] for row in group_rows}) == len(group_rows)
                for i, row in enumerate(group_rows):
                    nxt = group_rows[i+1]["id"] if i+1 < len(group_rows) else None
                    assert row["successor_id"] == nxt and row["poll_ns"] == mark_rows[row["id"]]["grpc_request_stream_poll_ns"]
                    poll[row["id"]] = None if nxt is None else nxt - row["id"]
            assert len(poll) == count
        else:
            assert marks is None
        for row in rows:
            i = row["id"]
            assert row["endpoint_slot"] == row["owner_slot"] == plan[i]["endpoint"]
            assert row["issue"] is None and row["primary"]["issue"] is None
            delay = row["primary"]["reply_ns"] - row["scheduled_ns"]
            arms[arm].append((delay, index, i, gaps[i], poll.get(i)))
        witness = audit.read(evidence, f"quickack-block-{index:03}-measurement.json")
        for slot in witness["slots"]:
            for trigger, final in slot["after"].items():
                for counter, value in final.items():
                    quickack[arm][trigger + "_" + counter] += value - slot["before"][trigger][counter]
        raw_ticks = 0
        before, after = (raw["resources"][phase] for phase in ("before", "after"))
        assert len(before) == len(after) == 4
        for a, b in zip(before, after):
            first, last = a["usage"]["Ok"], b["usage"]["Ok"]
            assert a["process"] == b["process"] and first["start_ticks"] == last["start_ticks"]
            raw_ticks += sum(last[key] - first[key] for key in ("system_ticks","user_ticks"))
        time = raw["phase"]["elapsed_ns"]
        rate_actual = (count*1e9 / (max(row["released_ns"] for row in rows) + 1e9 / rate)
                       if spec["arm_a"]["generator"] == "linux" else None)
        clocks[arm].update(cpu_ticks=raw_ticks, measurement_elapsed_ns=time)
        cpu = audit.read(evidence, f"cpu-block-{index:03}-measurement.json")
        limits = cpu["boundaries"]
        reactor_wait = [limits["after"]["reactors"][i]["Ok"]["schedstat"]["delay_ns"] -
                        limits["before"]["reactors"][i]["Ok"]["schedstat"]["delay_ns"] for i in range(3)]
        blocks.append({"index":index, "arm":arm, "rate":rate_actual, "cpu_ticks":raw_ticks,
                       "elapsed_ns":time, "drain_ns":time-raw["window_end_ns"],
                       "peak_active":raw["phase"]["peak_active"], "reactor_wait_ns":reactor_wait,
                       "release_lag_p99_ns":audit.nearest_rank_p99([row["released_ns"]-row["scheduled_ns"] for row in rows])})

    def fit(rows, col):
        values = [(row[col], row[0]/1000) for row in rows if row[col] is not None]
        k_min, k_max = min(x for x, _ in values), max(x for x, _ in values)
        mx, my = map(mean, zip(*values))
        xx = sum((x-mx)**2 for x, _ in values)
        slope = sum((x-mx)*(y-my) for x,y in values) / xx
        return {"finite":len(values), "terminal":len(rows)-len(values),"k_range":[k_min,k_max],
                "slope_us_per_slot":slope, "rmse_us":(sum((y-my-slope*(x-mx))**2 for x,y in values)/len(values))**0.5}

    arm_report = {}
    for arm, rows in arms.items():
        ordered = sorted(rows)
        assert len(rows) == 49152
        tail = ordered[48661:]
        p99 = ordered[48660][0]
        arm_report[arm] = {
            "planned_k": ({"all":fit(rows,3), "tail":fit(tail,3)} if run["arm_a"]["generator"] == "linux" else None),
            "quickack": dict(quickack[arm]),
            "terminal_gt_40ms": sum(row[0] > 40_000_000 and row[3] is None for row in rows),
            "slow_ids": [{"block":row[1],"id":row[2],"ns":row[0],"scheduled_k":row[3],"poll_k":row[4]}
                         for row in rows if row[0] > 40_000_000],
            "p99_ties":sum(row[0] == p99 for row in rows),
            "all_id_k_sha256":audit.sha(canonical([[row[1],row[2],row[3],row[4]] for row in rows])),
            "tail_id_k_sha256":audit.sha(canonical([[row[1],row[2],row[3],row[4]] for row in tail])),
            "changed_id_k":[{"block":row[1],"id":row[2],"planned":row[3],"poll":row[4]}
                            for row in rows if arm=="B" and row[3]!=row[4]],
            "p999_ns":ordered[(999*len(rows)+999)//1000-1][0],
            "p9999_ns":ordered[(9999*len(rows)+9999)//10000-1][0],
            "observed_poll_k": ({"all":fit(rows,4), "tail":fit(tail,4),
                                 "changed_successors":sum(row[3]!=row[4] for row in rows),
                                 "negative_k":sum(row[4] is not None and row[4]<0 for row in rows)}
                                if arm=="B" and run["arm_a"]["generator"]=="linux" else None),
            "p99_ns":p99, "ties_across_cut":tail[0][0]==p99, "tail_count":len(tail),
            "count_gt_40ms":sum(row[0]>40_000_000 for row in rows), "cpu_ticks":clocks[arm]["cpu_ticks"],
            "cpu_ns_per_get":clocks[arm]["cpu_ticks"]*1e9/run["clk_tck"]/len(rows),
        }
    p99 = audit.six_p99(lambda n: audit.read(evidence,n), spec, reference["leader_slot"])
    a_ticks, b_ticks = (clocks[arm]["cpu_ticks"] for arm in "AB")
    resources = [json.loads(line) for line in (data/"resources.jsonl").read_text().splitlines()] + [audit.read(data,"storage-final.json")]
    pressure = {}
    duration = resources[-1]["monotonic_ns"] - resources[0]["monotonic_ns"]
    for resource in ("cpu","memory","io"):
        totals = [dict(re.findall(r"^(some|full) .*?total=(\d+)$", row["pressure"][resource], re.MULTILINE))
                  for row in resources]
        pressure[resource] = {}
        for kind in ("some","full"):
            values = [int(x[kind]) for x in totals]
            assert values == sorted(values)
            pressure[resource][kind] = {"total_delta_us": values[-1]-values[0],
                                        "pct_of_elapsed": 100000 * (values[-1]-values[0]) / duration}
    summary = {
        "scope":campaign.name,"attempt":name,"blocks":blocks,"arms":arm_report,"six_p99":p99,
        "p99_passes":sum(value["within_5_percent"] for scope in p99.values() for value in scope.values()),
        "cpu_growth_pct":100*(b_ticks-a_ticks)/a_ticks,
        "psi":pressure,"pressure_elapsed_ns":duration,
        "ext4_min":min(x["ext4_free_bytes"] for x in resources),
        "tmpfs_min":min(x["tmpfs_free_bytes"] for x in resources),
        "min_ext4_forecast_margin":min(x["ext4_free_bytes"]-x["ext4_minimum_free"] for x in resources),
    }
    summary["traffic"] = verify_traffic(data, evidence, intervals)
    return summary

def decision(reduced, spec):
    a,b = (reduced["arms"][arm]["cpu_ticks"] for arm in "AB")
    failed_p99 = [f"{group}/{clock}" for group,clocks in reduced["six_p99"].items()
                  for clock,row in clocks.items() if not row["within_5_percent"]]
    stops = []
    if any(row["rate"] is not None and abs(row["rate"]/audit.pair.RATE-1) > .01 for row in reduced["blocks"]):
        stops.append("evidence_or_rate")
    if failed_p99:
        stops.append("markers_p99")
    upper = 100*((b+32)/(a-32)-1) if a > 32 else None
    if a <= 32 or 5*(b+32) > 6*(a-32):
        stops.append("markers_cpu" if 5*b > 6*a else "cpu_resolution")
    slopes = {}
    for arm,row in reduced["arms"].items():
        if any(row["quickack"].get(trigger+"_"+key,0)
               for trigger in ("value","window_update") for key in ("failures","unbound")):
            stops.append("option_error_"+arm)
        if spec["arm_a"]["generator"] == "linux" and spec["quickack_variant"] in "CE":
            for metric,label in (("all","k_all"),("tail","k_tail")):
                estimate = row["planned_k"][metric]["slope_us_per_slot"]
                passed = estimate is not None and abs(estimate) <= 500000/audit.pair.RATE
                slopes[f"{arm}/{label}"] = passed
                if not passed:
                    stops.append(f"slope_{arm}_{label}")
    if spec["arm_a"]["generator"] == "c1" and spec["quickack_variant"] in "DE":
        if reduced["arms"]["B"]["quickack"]["window_update_successes"] < 10:
            stops.append("insufficient_control_reads")
    return {"passed":not stops,"stops":stops,"failed_p99":failed_p99,"cpu_rounding_ticks_per_arm":32,
            "cpu_growth_upper_pct":upper,"slopes":slopes,"wire_classification":"not_observed"}


def compare_official(row, reduced, spec, analysis, gate_function):
    assert row["archive_sha256"] == reduced["inputs"]["archive"]
    assert row["analysis_sha256"] == reduced["inputs"]["official_analysis"]
    assert row["reference_sha256"] == reduced["inputs"]["reference"]
    assert row["within_five"] == reduced["p99_passes"]
    assert row["measured"] == reduced["measured"] and row["warmup"] == reduced["warmup"]
    assert row["cpu_windows"] == reduced["cpu_windows"]
    assert analysis["manifest_sha256"] == reduced["native_manifest"]
    for field in ("one_way_ns","filters"):
        assert analysis["traffic"][field] == reduced["traffic"][field]
    assert len(analysis["traffic"]["samples"]) == reduced["traffic"]["active_samples"]
    for scope,clocks in reduced["six_p99"].items():
        for clock,value in clocks.items():
            official = row["six"][scope][clock]
            assert all(value[key] == official[key] for key in ("a_p99_ns","b_p99_ns","count_per_arm"))
    for arm,metrics in reduced["arms"].items():
        official = row["arms"][arm]
        for field in ("cpu_ticks","p99_ns","p999_ns","p9999_ns","p99_ties","ties_across_cut"):
            assert metrics[field] == official[field], (arm,field)
        assert metrics["count_gt_40ms"] == official["over_40ms"]
        assert metrics["quickack"] == official["quickack"]
        if metrics["planned_k"] is not None:
            for field, key in (("all","k_all"),("tail","k_tail")):
                independently = metrics["planned_k"][field]
                fitted = official[key]
                assert all(independently[field] == fitted[field] for field in ("finite","terminal"))
                assert abs(independently["slope_us_per_slot"]-fitted["slope_us"]) < 1e-8
        if metrics["observed_poll_k"] is not None:
            assert metrics["observed_poll_k"]["changed_successors"] == official["changed_poll_successors"]
    for block, observed in zip(reduced["blocks"], row["rates"], strict=True):
        assert block["rate"] == observed
    assert gate_function(row) == decision(reduced, spec)


def run(args):
    campaign = args.campaign.resolve(strict=True)
    tester = Path(__file__).resolve().parent
    destination = args.output.resolve()
    assert destination.is_relative_to(tester), "write output inside tester/"
    cache = tester / "replay-plain-cache"
    cache.mkdir(exist_ok=True)
    project = tester.parents[3]
    sources = project / "scripts/imap"
    sys.path.insert(0,str(sources/"od7-h4-prime"))
    import decision as official_decision

    plan = audit.read(campaign,"plan.json")
    reg = audit.read(campaign,"registration.json")
    seal = audit.read(campaign,"seal.json")
    sha = audit.pair.file_sha
    assert plan["scope"] == reg["scope"] == campaign.name and plan["phase"] == "observation"
    for label in ("plan","registration","preflight"):
        assert seal[label+"_sha256"] == sha(campaign/(label+".json"))
    protocol = project / "docs/testing/imap/0.75/od7-local-160/PROTOCOL.md"
    assert reg["protocol_sha256"] == sha(protocol)
    assert reg["controller_sha256"] == plan["sha256"] == sha(campaign/"controller.py")
    build = plan["build"]
    assert len(reg["attempts"]) == 20
    assert plan["qualification"] is reg["qualified"] is False
    replay_code = {path.name:sha(path) for path in
                   [Path(__file__),tester/"verify_prime.py",sources/"od7_verify_h4_ax42.py",
                    sources/"od7_verify_h4.py",sources/"od7_verify_h32.py",sources/"od7_verify_h33.py",
                    sources/"od7_verify_fixture.py"]}
    for name,digest in replay_code.items():
        if name != Path(__file__).name:
            assert plan["checks"][name] == digest, f"checker differs from registered version: {name}"
    official_code = {name:sha(sources/"od7-h4-prime"/name) for name in ("analyse.py","decision.py")}
    lock_dir = campaign.parent/"frozen-analysis"
    if (lock_dir/"lock.json").is_file():
        lock = audit.read(lock_dir,"lock.json")
        if lock["registration"] == seal["registration_sha256"]:
            assert lock["sha256"] == official_code["analyse.py"] and lock["protocol"] == reg["protocol_sha256"]
    report = {}
    for registered,spec in zip(plan["attempts"],reg["attempts"],strict=True):
        name = spec["attempt_id"]
        assert re.fullmatch(r"observation-[a-e]-(linux|c1)-[12]",name)
        if args.attempt and name not in args.attempt:
            continue
        attempt = campaign/"attempts"/name
        old_archive = attempt/"archive"
        journal_path = attempt/"journal/journal-disposal.json"
        if not journal_path.is_file():
            report[name] = {"status":"stopped" if (attempt/"failure.log").exists() else
                            "pending" if attempt.is_dir() else "unissued"}
            continue
        journal = audit.read(journal_path.parent,journal_path.name)
        assert journal["journal_removed"] is True and journal["attempt_id"] == name
        assert journal["scope"] == campaign.name and journal["session"] == build["session"]
        transfer = audit.read(old_archive,"verified-transfer.json")
        archive = audit.pair.safe_member(old_archive,"evidence.tar.gz")
        digest = sha(archive)
        assert digest == transfer["archive_sha256"]
        assert journal["transfer_manifest_sha256"] == transfer["manifest_sha256"]
        reference = audit.pair.safe_member(campaign/"references",name+".json")
        assert sha(reference) == spec["reference_sha256"] and registered|{"reference_sha256":sha(reference)} == spec
        assert spec["profile"] == "plain" and spec["stage"] == "observation"
        audit.binding(reference,spec,"observation",build)
        official = audit.read(attempt,"analysis.json")
        inputs = {"archive":digest,"transfer":sha(old_archive/"verified-transfer.json"),"journal":sha(journal_path),
                  "registration":seal["registration_sha256"],"reference":sha(reference),"protocol":sha(protocol),
                  "build":spec["build_receipt_sha256"],"official_analysis":sha(attempt/"analysis.json"),
                  "receipt":sha(attempt/"attempt-receipt.json"),"code":replay_code}
        tag = audit.sha(canonical(inputs))
        record = cache/(tag+".json")
        if record.is_file() and not args.no_cache:
            saved = audit.read(cache,record.name)
            assert saved["result"]["inputs"] == inputs and saved["sha256"] == audit.sha(canonical(saved["result"]))
            reduced = saved["result"]
        else:
            with tempfile.TemporaryDirectory(prefix="replay-",dir=cache) as directory:
                temp = Path(directory)
                shutil.copyfile(archive,temp/"evidence.tar.gz")
                shutil.copyfile(old_archive/"verified-transfer.json",temp/"verified-transfer.json")
                expand(temp/"evidence.tar.gz",temp,transfer)
                base = audit.verify_attempt(reference,spec,"observation",temp,build)
                assert base["status"] == "verified" and len(base["cpu_windows"]) == 16
                data = temp/"data"
                receipt = audit.read(data,"attempt-receipt.json")
                assert receipt == audit.read(attempt,"attempt-receipt.json")
                assert receipt["registration_sha256"] == seal["registration_sha256"]
                reduced = reduce_raw(campaign,name,data,spec,audit.read(reference.parent,reference.name))
                reduced.update(inputs=inputs,native_manifest=base["manifest_sha256"],cpu_windows=len(base["cpu_windows"]),
                               measured=98304,warmup=8192,mode=spec["arm_a"]["generator"],policy=spec["quickack_variant"])
                if not record.exists():
                    save(record,{"result":reduced,"sha256":audit.sha(canonical(reduced))})
        official_row = campaign.parent/"reduction"/campaign.name/(name+".json")
        if official_row.is_file():
            compare_official(audit.read(official_row.parent,official_row.name),reduced,spec,official,official_decision.gate)
            comparison = "matched"
        else:
            comparison = "pending"
        outcome = decision(reduced,spec)
        report[name] = reduced|{"gate":outcome,"official_comparison":comparison}
        print(name,reduced["p99_passes"],outcome["cpu_growth_upper_pct"],outcome["stops"],comparison,flush=True)
    if args.attempt:
        assert set(args.attempt) == set(report), "unknown attempt selection"
    drift = {}
    for policy in "abcde":
        for generator in ("linux","c1"):
            names = [f"observation-{policy}-{generator}-{index}" for index in (1,2)]
            first,second = (report.get(name,{}) for name in names)
            if "six_p99" in first and "six_p99" in second:
                drift[f"{policy}/{generator}"] = {
                    scope:{field:{arm:second["six_p99"][scope][field][f"{arm}_p99_ns"]-
                                      first["six_p99"][scope][field][f"{arm}_p99_ns"] for arm in "ab"}
                           for field in first["six_p99"][scope]} for scope in first["six_p99"]}
    save(destination,{"attempts":report,"matched_arm_drift_ns_without_inferred_threshold":drift,
                      "official_code_sha256":official_code,"qualification":False})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--attempt",action="append")
    parser.add_argument("--no-cache",action="store_true")
    run(parser.parse_args())
