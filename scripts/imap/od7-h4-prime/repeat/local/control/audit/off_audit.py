"""Recompute off/off rank, resource, and roster checks from primary trial archives."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "audit"))
from local_audit import check, members, read, map_digest
from historical_schedule import check_reference


CASES = (
    ("u01-off-forward", "ABBABAAB", False), ("u02-off-reverse", "BAABABBA", False),
    ("u03-off-forward", "ABBABAAB", False), ("u04-off-reverse", "BAABABBA", False),
    ("v01-plain-forward", "ABBABAAB", False), ("v02-probe-forward", "ABBABAAB", True),
    ("v03-probe-reverse", "BAABABBA", True), ("v04-plain-reverse", "BAABABBA", False),
)
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
BINARY = {
    "harness_sha256": "5edb1ea5c3aa79006575166e42c45139aed46f986f0fa3fe6041e1254d5fd446",
    "daemon_sha256": "99a7062bc75cc4238694e1309af14dac3b2d8771b3baa5b060aa5cfccceb0c9a",
}
OVERLAY = "f6f73771f68dda825af77b65b1c88ebdf81f1149ff8968e5940186e4722382fd"
POPS = [("all", 49152), ("follower_slot_0", 16500), ("follower_slot_1", 16324)]
PHASES = [("warmup", 1024), ("measurement", 12288)]
METRICS = ("reply_from_schedule", "reply_from_sdk")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stats(values):
    check(values, "no observations")
    return sorted(values)[-(-99*len(values)//100)-1]


def rank_pass(a, b):
    return a > 0 and 20*abs(b-a) <= a


def cpu_pass(a, b):
    return a > 32 and 5*(b+32) <= 6*(a-32)


def ticks(window, roster):
    snapshots = window["resources"]
    check(set(snapshots) == {"before", "window_end", "after"}, "missing CPU boundary")
    deltas = {}
    for i, role in enumerate(roster):
        samples = [snapshots[key][i] for key in ("before", "window_end", "after")]
        check(all(r["process"] == role for r in samples)
              and all(a["read_end_mono_ns"] <= b["read_begin_mono_ns"]
                      for a,b in zip(samples,samples[1:])), "CPU incarnation or boundary changed")
        points = [r["usage"]["Ok"] for r in samples]
        check(len({p["start_ticks"] for p in points}) == 1, "PID reuse in CPU evidence")
        pairs = [(p["user_ticks"],p["system_ticks"]) for p in points]
        check(all(a <= b and c <= d
                  for (a,c),(b,d) in zip(pairs,pairs[1:])), "CPU counters went backwards")
        key = f"{role['role']}/{role['slot']}"
        check(key not in deltas, "duplicate CPU role")
        deltas[key] = sum(pairs[-1])-sum(pairs[0])
    check(set(deltas) == {"generator/None", "member/0", "member/1", "member/2"}, "wrong CPU roster")
    return deltas


def phase(window, slot_rows, processing):
    ops = window["phase"]["attempts"]
    check(window["passed"] and window["stop_reason"] is None and window["phase"]["first_failure_id"] is None,
          "expected complete phase")
    check(window["timer"]["error"] is None and window["timer"]["producer_terminal"] == "completed"
          and window["timer"]["thread"]["affinity"] == [4], "wrong timer completion")
    count = len(ops)
    check(count == len(slot_rows) == window["phase"]["planned"], "wrong operation count")
    ids = {x["id"] for x in ops}
    check(ids == set(range(count)), "missing operation ID")
    for field in ("releases", "reaps"):
        check(len(window[field]) == count and {x["id"] for x in window[field]} == ids,
              "incomplete operation release or reap")
    for op in ops:
        ident = op["id"]
        nominal = slot_rows[ident]
        p = op["primary"]
        slot = op["owner_slot"]
        check(op["issue"] is None and p["issue"] is None and nominal["id"] == ident
              and nominal["endpoint"] == nominal["owner"] == slot == op["endpoint_slot"],
              "unexpected off/off outcome")
        check(op["scheduled_ns"] <= op["released_ns"] <= p["start_ns"] <= p["reply_ns"] <= op["done_ns"],
              "clock order is inverted")
        if processing is not None:
            processing[slot].append((p["reply_ns"]-op["scheduled_ns"], p["reply_ns"]-p["start_ns"]))


def exact_ranks(times):
    result = {}
    for slot, (label, n) in zip((None,0,1),POPS,strict=True):
        counts = {arm:[v for a,g in times[arm].items() if slot is None or a==slot for v in g]
                  for arm in "AB"}
        check(all(len(x)==n for x in counts.values()), "rank count differs")
        result[label] = {}
        for i, name in enumerate(METRICS):
            a,b = [stats([x[i] for x in counts[arm]]) for arm in "AB"]
            result[label][name] = dict(count=n,a_ns=a,b_ns=b,passed=rank_pass(a,b))
    return result


def compare(pair_a, pair_b):
    output = {}
    for arm in "ab":
        values = {f"{p}/{m}": {"plain_ns": ranks[arm+"_ns"],
                  "probe_ns": pair_b["ranks"][p][m][arm+"_ns"],
                  "passed": rank_pass(ranks[arm+"_ns"], pair_b["ranks"][p][m][arm+"_ns"])}
                  for p,pop in pair_a["ranks"].items() for m,ranks in pop.items()}
        a,b = [sum(row["cpu"][arm.upper()].values()) for row in (pair_a,pair_b)]
        output[arm.upper()] = dict(cpu=[a,b],cpu_pass=cpu_pass(a,b),ranks=values)
    return output


def scheduler_audit(observer, stamp, proof, run):
    period = observer["period_ns"]
    check(period == 100_000_000 and observer["clock"] == "CLOCK_MONOTONIC"
          and observer["affinity"] == [0] and observer["hz"] == run["clk_tck"]
          and observer["probe_sha256"] == stamp["probe_sha256"] and "error" not in observer,
          "sampler configuration differs")
    roster = [tuple(row) for row in observer["roster"]]
    check(len(roster) == len(set(roster)) == 4 and [x[0] for x in roster] ==
          [row["pid"] for row in run["processes"]] and observer["grid"] == proof["after"],
          "sampler roster differs from fixture")
    points = observer["samples"]
    check(len(points) >= 2, "short sampler record")
    previous = None
    skipped = 0
    largest_gap = 0
    missing, ended = 0,0
    samples_used = []
    for row in points:
        target, begin, end = [row[k] for k in ("target_ns","begin_ns","end_ns")]
        check(proof["monotonic_ns"] <= target <= begin <= end and
              row["observer_ns"] <= observer["thread_cpu_ns"], "sample times or CPU differ")
        if previous is not None:
            gap = target-previous["target_ns"]
            check(gap >= period and gap % period == 0 and begin >= previous["end_ns"]
                  and row["observer_ns"] >= previous["observer_ns"], "scheduler clock regression")
            skipped += gap//period-1
            largest_gap = max(largest_gap, begin-previous["begin_ns"])
        check(set(row["pressure_us"]) == {"some", "full"} and "cpu" in row["cpu_ticks"],
              "host aggregate counters missing")
        check(len(row["processes"]) == 4, "scheduler process count differs")
        last = begin
        for expected, p in zip(roster,row["processes"],strict=True):
            check(p["pid"] == expected[0] and last <= p["begin_ns"] <= p["end_ns"] <= end,
                  "sample does not match process roster or times")
            last = p["end_ns"]
            if p.get("ended"):
                ended += 1
            else:
                check(p["process"]["start_ticks"] == expected[1], "observer PID reuse")
            missing += len(p["missing"])
            check(len({t["tid"] for t in p["tasks"]}) == len(p["tasks"]),
                  "duplicate task in scheduler sample")
        samples_used.append((begin,end))
        previous = row
    # A slow final scan may cross additional scheduled starts before the sampler stops.
    final_skips = max(0,(previous["end_ns"]-previous["target_ns"]-1)//period)
    check(skipped+final_skips == observer["skipped"], "observer skipped-slot accounting")
    return dict(observed=len(points),skipped=observer["skipped"],max_spacing_ns=largest_gap,
                max_sample_ns=max(b-a for a,b in samples_used),missing_task_reads=missing,
                process_exits=ended,observer_cpu_ns=observer["thread_cpu_ns"]), samples_used


def partial(data, verdict):
    results = []
    counters = Counter()
    for i in range(verdict["attempted_blocks"]):
        block = read(data,f"evidence/block-{i:03}.json")
        for period, length in PHASES:
            window = block.get(period)
            if not isinstance(window,dict) or not window.get("phase"):
                continue
            phase_row = window["phase"]
            ops = {op["id"]:op for op in phase_row["attempts"]}
            releases = {row["id"]:row for row in window["releases"]}
            reaps = {row["id"]:row for row in window["reaps"]}
            check(phase_row["planned"] == length and len(ops) == len(phase_row["attempts"])
                  and len(releases) == len(window["releases"]) and len(reaps) == len(window["reaps"])
                  and ops.keys() == releases.keys() and reaps.keys() <= ops.keys(),
                  "partial window issued/reap census")
            seq = [r["sequence"] for r in [*releases.values(), *reaps.values()]]
            check(len(set(seq)) == len(seq), "duplicate partial coordination order")
            ok = {ident for ident, op in ops.items() if op["issue"] is None
                  and op["primary"]["issue"] is None and op["primary"]["reply_ns"] is not None}
            check(ok <= reaps.keys(), "drain lost a successful operation")
            counters[period] += len(ok)
            failure_id = phase_row["first_failure_id"]
            row = dict(block=i,phase=period,planned=length,successful=len(ok),
                       issued=len(releases),reaped=len(reaps),first_refused_id=failure_id,
                       passed=window["passed"],reason=window["stop_reason"])
            results.append(row)
            if failure_id is None or failure_id not in ops:
                continue
            failed = ops[failure_id]
            row["issue"] = failed["issue"] or failed["primary"]["issue"]
            if row["issue"] != {"kind":"in_flight_limit","limit":1024}:
                continue
            reject = releases[failure_id]
            cutoff = reject["ticket_receive_ns"]
            active = [ops[ident] for ident, reap in reaps.items()
                      if releases[ident]["sequence"] < reject["sequence"] < reap["sequence"]]
            check(failed["permit_ns"] is None and len(active) == window["active_at_window_end"] == 1024
                  and len(releases) == len(reaps)+1 and ok == reaps.keys()
                  and cutoff <= window["window_end_ns"], "liquidation after queue stop differs")
            states = {"before_worker":Counter(),"worker_before_sdk":Counter(),
                      "awaiting_reply":Counter(),"answered_before_done":Counter(),
                      "done_before_reap":Counter()}
            for op in active:
                s = op["owner_slot"]
                p = op["primary"]
                check(op["permit_ns"] <= cutoff and op["permit_ns"] <= op["worker_start_ns"]
                      <= p["start_ns"] <= p["reply_ns"] <= op["done_ns"]
                      <= reaps[op["id"]]["reaped_ns"], "invalid in-flight clock order")
                if cutoff < op["worker_start_ns"]:
                    states["before_worker"][s] += 1
                elif cutoff < p["start_ns"]:
                    states["worker_before_sdk"][s] += 1
                elif cutoff < p["reply_ns"]:
                    states["awaiting_reply"][s] += 1
                elif cutoff < op["done_ns"]:
                    states["answered_before_done"][s] += 1
                else:
                    states["done_before_reap"][s] += 1
            row.update(queue_by_slot={key:[counts[i] for i in range(3)] for key, counts in states.items()},
                       cutoff_ns=cutoff, drain_ns=max(r["reaped_ns"] for r in reaps.values())-window["window_end_ns"])
    return dict(blocks=verdict["attempted_blocks"],successful=dict(counters),windows=results)


def measure_sample_coverage(data, spans, block_count):
    coverage = []
    for i in range(block_count):
        block = read(data,f"evidence/block-{i:03}.json")
        window = block.get("measurement")
        if not isinstance(window,dict) or not window.get("clock"):
            continue
        start = window["clock"]["start_mono_ns"]
        end = start+window["window_end_ns"]
        coverage.append(dict(block=i, samples_inside=sum(start <= a <= b <= end for a,b in spans),
                             samples_intersect=sum(a <= end and b >= start for a,b in spans)))
    return coverage


def archive_report(work, previous, case, registration):
    tag, order, probe = case
    archive = work / "runs" / (tag+".tar.gz")
    side = work / "runs" / (tag+".json")
    if not archive.exists():
        check(not side.exists(), "sidecar without primary archive")
        return {"tag":tag, "status":"unissued"}
    data, files = members(archive)
    sidecar = json.loads(side.read_bytes())
    stamp = read(data,"receipt.json")
    checksum = digest(archive)
    check(sidecar["receipt"] == stamp and sidecar["sha256"] == checksum
          and sidecar["bytes"] == archive.stat().st_size and sidecar["files"] == files+1, "sidecar mismatch")
    check(stamp["tag"] == tag and stamp["order"] == order and stamp["build"] == "buffer03"
          and stamp["mode"] == "legacy" and stamp["mask"] == "off" and stamp["shape"] == "full"
          and stamp["scope"] == "local_loopback" and stamp["qualification"] is False
          and not stamp["buffer_faults"] and stamp["overlay_sha256"] == OVERLAY and
          {"harness_sha256":stamp["harness_sha256"],"daemon_sha256":stamp["server_sha256"]} == BINARY,
          "wrong registration or runtime binary")
    check(stamp["runner_sha256"] == registration["runner_sha256"]
          and datetime.fromisoformat(registration["registered"]) <= datetime.fromisoformat(stamp["started"])
          <= datetime.fromisoformat(stamp["finished"]), "wrong runner pin or registration time")
    with tarfile.open(archive, "r:gz") as pkg:
        scheduler = "control/scheduler-163.json" in pkg.getnames()
        check(scheduler == probe or (probe and stamp["exit_code"] != 0), "unexpected scheduler sampling state")
        observer = json.load(pkg.extractfile("control/scheduler-163.json")) if scheduler else None
    result = dict(tag=tag, order=order, probe=probe, probe_archived=scheduler, archive_sha256=checksum,
                  files=files, started=stamp["started"], finished=stamp["finished"])
    config = read(data,"config.json")
    check(config["network"] == {"kind":"local_loopback"}
          and config["order"] == order and config["stage"] == "aa"
          and config["observation_sensors"] == "off"
          and config["arm_a"] == config["arm_b"] == {"generator":"linux","marked":False},
          "config differs from off/off")
    ref = read(data,"reference.json")
    check(ref["build"] == BINARY and ref["map_sha256"] == map_digest(ref) == MAP and ref["leader_slot"] == 2,
          "reference identity mismatch")
    spans = []
    if observer is not None:
        check(stamp["probe_sha256"] == digest(Path(__file__).resolve().parents[1] / "probe.py"),
              "unknown probe SHA")
        if "evidence/run.json" in data and "control/placement_ready.json" in data:
            result["sampler"], spans = scheduler_audit(observer,stamp,
                read(data,"control/placement_ready.json"),read(data,"evidence/run.json"))
        else:
            result["sampler"] = dict(verification="not_configured_before_stop",
                                     observed=len(observer.get("samples",[])), error=observer.get("error"))
    if stamp["exit_code"] != 0:
        if "evidence/verdict.json" in data:
            verdict = read(data,"evidence/verdict.json")
            check(not verdict["passed"], "partial with positive verdict")
            result["partial"] = partial(data,verdict)
            if spans:
                result["sampler"]["measurement_blocks"] = measure_sample_coverage(
                    data,spans,verdict["attempted_blocks"])
        result["status"] = "technical_stop"
        return result
    check(stamp["native_exit"] == 0 and stamp["placement_handshakes"] == 2
          and stamp["min_space"] >= 64*1024**2, "exit, placement or free space differs")
    for key in ("placement_ready.json","placement_post_ready.json"):
        proof = read(data,"control/"+key)
        check(proof["ok"] and proof["buffer_mode_by_slot"] == ["0"]*3
              and [x["mask"] for x in proof["after"]] == [[1],[2],[3]],
              "confirmed placement or recorder mode differs")
    run = read(data,"evidence/run.json")
    verdict = read(data,"evidence/verdict.json")
    check(verdict["passed"] and verdict["attempted_blocks"] == verdict["planned_blocks"] == 8
          and run["network_kind"] == "local_loopback" and run["paced_in_flight_limit"] == 1024
          and run["payload_bytes"] == 128 and run["rate"] == 1745.185762579507,
          "unexpected reached runtime")
    schedule = read(data, "evidence/plan.json")["slots"]
    result["reference_binding"] = check_reference(ref, previous, "off", order, "full", schedule)
    if spans:
        result["sampler"]["measurement_blocks"] = measure_sample_coverage(data,spans,8)
    times = {arm:{slot:[] for slot in range(3)} for arm in "AB"}
    cpu = {arm:Counter() for arm in "AB"}
    for i, arm in enumerate(order):
        block = read(data, f"evidence/block-{i:03}.json")
        check(block["passed"] and block["index"] == i and block["arm"] == arm and not block["marked"]
              and block["server_marks"] is None and block["placement_stable"],
              "unexpected non-off or incomplete block")
        for period, length in PHASES:
            phase(block[period], schedule[:length], times[arm] if period == "measurement" else None)
        cpu[arm].update(ticks(block["measurement"], run["processes"]))
    for slot in range(3):
        check(data[f"raw/member-{slot}/od7-read-trace.tsv"] == b"", "off procedure emitted server marks")
    ranks = exact_ranks(times)
    cpu_totals = [sum(cpu[arm].values()) for arm in "AB"]
    n_pct = sum(metric["passed"] for x in ranks.values() for metric in x.values())
    result.update(ranks=ranks,cpu=cpu,cpu_totals=cpu_totals,cpu_pass=cpu_pass(*cpu_totals),
                  p99_passed=n_pct,successful_measured=98304,successful_warmup=8192,
                  status="verified" if n_pct == 6 and cpu_pass(*cpu_totals) else "not_admitted")
    return result


def audit(work, previous):
    expected = []
    regs, pins = {}, {}
    local = Path(__file__).resolve().parents[2]
    protocols = work.parents[2] / "docs/testing/imap/0.75/od7-local-163/PROTOCOL.md"
    for period in ("primary","supplement"):
        register = work / f"registration-{period}.json"
        registration = json.loads(register.read_bytes())
        pins[period] = digest(register)
        check(registration["map_sha256"] == MAP and registration["qualification"] is False
              and registration["replacement"] is False and registration["capacity"] == 1024
              and registration["protocol_sha256"] == digest(protocols)
              and registration["runner_sha256"] == digest(local / "run.py")
              and registration["historical_schedule_sha256"] == digest(local / "audit/historical_schedule.py")
              and registration["local_audit_sha256"] == digest(local / "audit/local_audit.py"),
              "pinned protocol or controller changed")
        for r in registration["cases"]:
            check(type(r["probe"]) is bool and r["build"] == "buffer03"
                  and r["overlay_sha256"] == OVERLAY and r["harness_sha256"] == BINARY["harness_sha256"]
                  and r["server_sha256"] == BINARY["daemon_sha256"], "wrong registered build")
            expected.append((r["tag"],r["order"],r["probe"]))
            regs[r["tag"]] = registration
    check(tuple(expected) == CASES, "registered cases differ from protocol")
    rows = [archive_report(work,previous,c,regs[c[0]]) for c in CASES]
    closes = [row for row in rows if "finished" in row]
    check(all(a["finished"] <= b["started"] for a,b in zip(closes,closes[1:])),
          "chronological overlap or reordering")
    lookup = {row["tag"]:row for row in rows}
    pairs = {}
    for name,i,j in (("forward",4,5),("reverse",7,6)):
        a,b = [lookup[CASES[k][0]] for k in (i,j)]
        if "ranks" in a and "ranks" in b:
            pairs[name] = compare(a,b)
    return dict(scope="local_loopback",qualification=False,rows=rows,probe_pairs=pairs,registration_sha256=pins)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work",type=Path)
    cli.add_argument("historical",type=Path)
    cli.add_argument("--out",type=Path,required=True)
    args = cli.parse_args()
    result = audit(args.work,args.historical)
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(result,file,indent=2,sort_keys=True,ensure_ascii=False)
        file.write("\n")
    for row in result["rows"]:
        print(row["tag"],row["status"],row.get("p99_passed"),row.get("cpu_totals"))
