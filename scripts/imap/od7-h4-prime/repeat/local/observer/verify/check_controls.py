"""Independently verify the §170 local observer campaign from sealed raw evidence."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import tarfile

HEX = re.compile(r"[a-f0-9]{64}")
TAG = re.compile(r"[a-z0-9][a-z0-9-]*")
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
RATE = 1745.185762579507
ORDERS = ("ABBABAAB", "BAABABBA")
HISTORICAL = (
    ("u01-off-forward", "9ee914cc5b9a511a27be7285041c3bc7cc2191cbe57eef96ec9e6702ff74654d"),
    ("u02-off-reverse", "6da0c44a6532634d5253864d16f02776a86e459fa006d90659b3f5d971d424a7"),
    ("u03-off-forward", "7da8475dd992bb387afd12ff15e70913cc4c1972f05215e58e60623eb66a6ce0"),
    ("u04-off-reverse", "d1831df8a699a32a73b63a019c1e75070691de2db867a44f0c9ac71afe0dc09f"),
)
BLOCK = re.compile(r"evidence/block-([0-9]{3})\.json")
CPU = re.compile(r"evidence/cpu-block-[0-9]{3}-(warmup|measurement)\.json")
QUICKACK = re.compile(r"evidence/quickack-block-[0-9]{3}-(warmup|measurement)\.json")
OWNER = re.compile(r"evidence/owners-[a-z0-9-]+\.json")
PROCESS = ("generator/None", "member/0", "member/1", "member/2")
PHASES = {"warmup": 1024, "measurement": 12288}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(file):
    with file.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def read(file):
    return json.loads(file.read_bytes())


def load_archive(runs, tag):
    check(TAG.fullmatch(tag), "invalid case tag")
    outer, archive = runs/(tag+".json"), runs/(tag+".tar.gz")
    check(outer.is_file() == archive.is_file(), "missing outer receipt or archive")
    if not archive.is_file():
        return None
    envelope = read(outer)
    pin = digest(archive)
    check(pin == envelope["sha256"] and archive.stat().st_size == envelope["bytes"], "outer hash or size")
    docs, hashes, used, raw_sizes = {}, {}, set(), {}
    wanted = {"receipt.json", "reference.json", "config.json", "evidence/manifest.json",
              "evidence/run.json", "evidence/verdict.json", "evidence/plan.json", "evidence/preload.json",
              "control/placement_ready.json", "control/placement_post_ready.json"}
    with tarfile.open(archive, "r|gz") as reader:
        for entry in reader:
            name = entry.name
            check(entry.isfile() and all(p not in ("", ".", "..") for p in name.split("/"))
                  and ":" not in name and "\\" not in name and name.casefold() not in used,
                  "nonregular, unsafe or duplicate member")
            used.add(name.casefold())
            with reader.extractfile(entry) as source:
                if name == "SHA256SUMS":
                    declared_text = source.read().decode("utf-8")
                elif any(p.fullmatch(name) for p in (BLOCK, CPU, OWNER, QUICKACK)) or name in wanted:
                    check(entry.size < 256*1024**2, "oversized JSON")
                    body = source.read()
                    docs[name] = json.loads(body)
                    hashes[name] = hashlib.sha256(body).hexdigest()
                else:
                    hashes[name] = hashlib.file_digest(source, "sha256").hexdigest()
                    raw_sizes[name] = entry.size
    check("SHA256SUMS" in used or "sha256sums" in used, "missing internal manifest")
    declared = {}
    for line in declared_text.splitlines():
        value, name = line.split("  ", 1)
        check(HEX.fullmatch(value) and name not in declared, "invalid manifest line")
        declared[name] = value
    check(declared == hashes and len(used) == envelope["files"], "internal archive hashes or membership")
    check(docs["receipt.json"] == envelope["receipt"] and docs["receipt.json"]["tag"] == tag, "inside receipt")
    if "evidence/manifest.json" in docs:
        evidence = {k.removeprefix("evidence/"): v for k, v in hashes.items()
                    if k.startswith("evidence/") and k != "evidence/manifest.json"}
        check(docs["evidence/manifest.json"]["files"] == evidence, "native manifest")
    return pin, docs, hashes, raw_sizes


def owners_projection(reference):
    return {k: reference[k] for k in ("roster", "cpu", "quickack_variant", "leader_slot",
                                     "owners", "map_sha256", "blocks", "plans")}


def historical_inputs(runs):
    old = {}
    for tag, pin in HISTORICAL[:2]:
        seen, docs, hashes, raw = load_archive(runs, tag)
        check(pin == seen, "changed §163 primary archive")
        order = docs["receipt.json"]["order"]
        old[order] = owners_projection(docs["reference.json"]), docs["evidence/plan.json"]["slots"]
    return old


def rank(values):
    return sorted(values)[(len(values)*99-1)//100]


def same_rank(a, b):
    return a > 0 and 20 * abs(b-a) <= a


def cpu_ok(a, b):
    return a > 32 and 5*(b+32) <= 6*(a-32)


def totals_ranks(timings):
    result = {}
    for label, slot, expected in (("all", None, 49152), ("follower_slot_0", 0, 16500),
                                  ("follower_slot_1", 1, 16324)):
        arms = [[x for s in slots if slot is None or s == slot for x in slots[s]] for slots in timings.values()]
        check(len(arms[0]) == len(arms[1]) == expected, "wrong rank denominator")
        result[label] = {}
        for j, field in enumerate(("reply_from_schedule", "reply_from_sdk")):
            a, b = [rank([point[j] for point in arm]) for arm in arms]
            result[label][field] = dict(count=expected, a_ns=a, b_ns=b, passed=same_rank(a, b))
    return result


def resources(window, roster, incarnations):
    order = ("before", "window_end", "after")
    readings = window["resources"]
    check(set(readings) == set(order) and all(len(readings[e]) == 4 for e in order), "CPU boundaries missing")
    issue, drain = {}, {}
    skew = []
    anchor = window["clock"]["start_mono_ns"]
    end = anchor + window["window_end_ns"]
    for index, key in enumerate(PROCESS):
        a,b,c = (readings[phase][index] for phase in order)
        check(a["process"] == b["process"] == c["process"] == roster[index] and
              a["read_begin_mono_ns"] <= a["read_end_mono_ns"] <= anchor <= end <=
              b["read_begin_mono_ns"] <= b["read_end_mono_ns"] <= c["read_begin_mono_ns"] <=
              c["read_end_mono_ns"], "wrong CPU role or time")
        points = [row["usage"]["Ok"] for row in (a,b,c)]
        inc = incarnations.setdefault(key, points[0]["start_ticks"])
        check(all(p["start_ticks"] == inc for p in points), "CPU PID incarnation")
        for field in ("user_ticks", "system_ticks"):
            counters = [p[field] for p in points]
            check(all(type(q) is int and q >= 0 for q in counters) and counters == sorted(counters),
                  "CPU counter invalid or regressed")
        issue[key] = sum(points[1][k]-points[0][k] for k in ("user_ticks", "system_ticks"))
        drain[key] = sum(points[2][k]-points[1][k] for k in ("user_ticks", "system_ticks"))
        skew.append([a["read_begin_mono_ns"]-anchor, a["read_end_mono_ns"]-anchor,
                     b["read_begin_mono_ns"]-end, b["read_end_mono_ns"]-end])
    return issue, drain, skew


def by_id(seq):
    index = {x["id"]: x for x in seq}
    check(len(index) == len(seq) and all(type(k) is int and k >= 0 for k in index), "duplicate or invalid ID")
    return index


def phase(window, period, schedule, value, roster, incarnations, timings):
    raw = window["phase"]
    planned = PHASES[period]
    check(raw["planned"] == planned and window["transport"] is None, "profile or public marks changed")
    ops, releases, reaps = [by_id(x) for x in (raw["attempts"], window["releases"], window["reaps"])]
    check(set(ops) == set(releases) == set(range(len(ops))) and len(ops) <= planned and reaps.keys() <= ops.keys(),
          "offered ID census or prefix")
    timer = window["timer"]
    if timer.get("thread"):
        check(timer["thread"]["affinity"] == [4], "timer affinity")
    clock = window["clock"]
    origin = clock["start_mono_ns"]
    lo, hi = [clock[f"bridge_{edge}_ns"]+clock["start_lead_ns"]-origin for edge in ("before","after")]
    check(lo <= 0 <= hi and hi + lo in (0,1), "clock bridge")
    owner_hist, failures, actions, observations = Counter(), {}, [], []
    for ident, op in ops.items():
        p, r = op["primary"], releases[ident]
        due = op["scheduled_ns"]
        target = round(ident*1_000_000_000/RATE)
        emit = r["producer_release_ns"]
        start, reply = p["start_ns"], p["reply_ns"]
        check(abs(due-target) <= 1 and origin+due == r["deadline_mono_ns"] and
              origin+emit == r["producer_release_mono_ns"] and r["ticket_receive_ns"]+hi >= emit >= due,
              "pacer or release differs")
        check((r["wake_kind"] == "slept" and r["decision_mono_ns"] < r["deadline_mono_ns"]
              <= r["wake_mono_ns"] <= r["producer_release_mono_ns"])
              or (r["wake_kind"] == "already_due" and r["wake_mono_ns"] is None
              and r["deadline_mono_ns"] <= r["decision_mono_ns"] <= r["producer_release_mono_ns"]),
              "pacer wake or deadline order")
        slot = op["owner_slot"]
        expected = schedule[ident]
        issued = op["permit_ns"]
        check(op["restore"] is None and expected["id"] == ident and
              expected["owner"] == expected["endpoint"], "operation plan changed")
        if issued is None:
            check(slot is None and op.get("endpoint_slot") is None, "refusal claims a route")
        else:
            check(slot == op["endpoint_slot"] == expected["owner"], "operation route changed")
        check((issued is not None) == (ident in reaps), "permit/drain mismatch")
        actions.append((r["sequence"], issued if issued is not None else op["released_ns"],
                        ident, "admit" if issued is not None else "refuse"))
        if issued is not None:
            actions.append((reaps[ident]["sequence"], reaps[ident]["reaped_ns"], ident, "reap"))
        issue = op["issue"] or p["issue"]
        if issue is not None:
            failures[ident] = issue
            continue
        check(issued is not None and r["ticket_receive_ns"] <= op["released_ns"] <= issued
              <= op["worker_start_ns"] <= start <= reply <= op["done_ns"] <= reaps[ident]["reaped_ns"]
              and op["observed_value_sha256"] == value, "successful response timeline or value")
        owner_hist[slot] += 1
        observations.append((slot, reply-due, reply-start, due, emit, reply, op["done_ns"]))
    ordered = sorted(actions)
    check([seq for seq,*_ in ordered] == list(range(len(actions))), "coordinator ordinal gap")
    check([ts for _,ts,*_ in ordered] == sorted(ts for _,ts,*_ in ordered), "coordinator time regression")
    pending, peak, stoppage = set(), 0, {}
    boundary = [0]
    for seq, ts, ident, action in ordered:
        if action == "admit":
            pending.add(ident)
        elif action == "reap":
            check(ident in pending, "reap before permit")
            pending.remove(ident)
        elif failures.get(ident) == {"kind":"in_flight_limit","limit":1024}:
            check(len(pending) == 1024, "claimed queue capacity")
            cutoff = releases[ident]["ticket_receive_ns"]
            slots = {key: Counter() for key in ("before_worker","before_sdk","waiting_reply","before_done","before_reap","unknown")}
            for held in pending:
                item = ops[held]
                clocks = [item["worker_start_ns"], item["primary"]["start_ns"],
                          item["primary"]["reply_ns"],item["done_ns"]]
                if not all(type(v) is int for v in clocks):
                    target_stage = "unknown"
                else:
                    target_stage = next((name for name, point in zip(slots,clocks) if cutoff < point), "before_reap")
                slots[target_stage][item["owner_slot"]] += 1
            stoppage[ident] = dict(cutoff_ns=cutoff, pending=slots)
        peak = max(peak,len(pending))
        if ts < window["window_end_ns"]:
            boundary[:] = [len(pending)]
        elif ts == window["window_end_ns"]:
            boundary.append(len(pending))
    check(not pending and peak == raw["peak_active"] and window["active_at_window_end"] in boundary,
          "queue counts or drain")
    count = len(observations)
    if window["passed"]:
        check(count == planned and not failures and window["stop_reason"] is None and
              raw["first_failure_id"] is None and timer["error"] is None and
              timer["producer_terminal"] == "completed" and timer.get("thread"),
              "incomplete window advertised complete")
        if timings is not None:
            for slot, total, sdk, *_ in observations:
                timings[slot].append((total,sdk))
    if raw["first_failure_id"] is not None:
        check(raw["first_failure_id"] in failures, "first failure absent from raw outcomes")
    issue_ticks, drain_ticks, skews = resources(window, roster, incarnations)
    lags = [emit-due for _,_,_,due,emit,_,_ in observations]
    replies = Counter(slot for slot, *_, reply, done in observations if reply <= window["window_end_ns"])
    completed = Counter(slot for slot, *_, done in observations if done <= window["window_end_ns"])
    per_slot = {}
    for label, slot in (("all",None),("slot_0",0),("slot_1",1),("slot_2",2)):
        t = [entry for entry in observations if slot is None or entry[0] == slot]
        per_slot[label] = dict(successes=len(t),
                               scheduled_reply_p99_ns=rank([s[1] for s in t]) if t else None,
                               sdk_reply_p99_ns=rank([s[2] for s in t]) if t else None)
    drain_end = max((x["reaped_ns"] for x in reaps.values()), default=0)
    return dict(passed=window["passed"], reason=window["stop_reason"],
                first_failure=raw["first_failure_id"], failures=failures, refused_at_limit=stoppage,
                planned=planned, successes=count, issued=len(ops), reaped=len(reaps), slots=owner_hist,
                replies_during_issue=replies, completed_during_issue=completed,
                descriptive_window_ranks=per_slot,
                peak=peak, active_at_end=window["active_at_window_end"],
                unissued=planned-len(ops), drain_ns=max(0,drain_end-window["window_end_ns"]),
                issue_ns=window["window_end_ns"], emitted_span_ns=(max(r["producer_release_ns"] for r in releases.values())-
                    min(r["producer_release_ns"] for r in releases.values())) if releases else None,
                successful_replies_per_issue_second=sum(replies.values())*1e9/window["window_end_ns"]
                    if window["window_end_ns"] else None,
                release_lag_p99_ns=rank(lags) if lags else None,
                tick_reads_relative_ns=skews, issue_ticks=issue_ticks, drain_ticks=drain_ticks)

def roster_binding(run, docs, complete):
    roster = run["processes"]
    check(tuple(f"{x['role']}/{x['slot']}" for x in roster) == PROCESS and
          len({x["pid"] for x in roster}) == 4, "PID roster")
    check([x["pid"] for x in run["members"]] == [x["pid"] for x in roster[1:]]
          and [x["connection_generation"] for x in run["members"]] == [75001,75002,75003]
          and all(x["loopback"] is True for x in run["members"]), "connection or member identity")
    places = []
    for edge in ("placement_ready", "placement_post_ready"):
        receipt = docs.get(f"control/{edge}.json")
        if receipt is None:
            check(not complete, "missing placement")
            continue
        after = receipt["after"]
        check(receipt["ok"] and [x["mask"] for x in after] == [[1],[2],[3]]
              and [x["pid"] for x in after] == [x["pid"] for x in roster[1:]]
              and receipt["buffer_mode_by_slot"] == ["0"]*3, "runtime placement")
        places.append([{k: x[k] for k in ("tid","pid","mask","start_ticks")} for x in after])
    check(not places or all(x == places[0] for x in places), "worker incarnation changed")
    return roster, len(places)


def runtime_map(docs, hashes, ref, run, blocks, complete):
    requested = {"initial": [], "stable": [], "before-preload": [], "final": list(ref["plans"])}
    for index,_ in enumerate(blocks):
        name = f"block-{index:03}"
        for suffix, expected in (("before", [name+"-warmup",name+"-measurement"]),
                                 ("before-issue",[name+"-measurement"]),
                                 ("after",[name+"-warmup",name+"-measurement"])):
            requested[f"{name}-{suffix}"] = expected
    requested["before-preload"] = [f"block-{i:03}-{phase}" for i in range(8) for phase in PHASES]
    pin = hashes["reference.json"]
    states, problems = [], []
    for boundary, names in requested.items():
        name = "evidence/owners-"+boundary+".json"
        data = docs.get(name)
        if data is None:
            if complete:
                problems.append(boundary+":missing")
            continue
        actual = data["observation"].get("Ok", {})
        placement = actual.get("placement", {})
        if not (data["passed"] and data["boundary"] == boundary and data["map_sha256"] == MAP
                and data["reference_sha256"] == run["reference_sha256"] == pin and data["adapter_variants"] == ["E"]*3
                and data["runtime"] == {"Ok":ref["cpu"]} and
                data["member_pids"] == [x["pid"] for x in run["members"]] and
                data["plans"] == {p:{"Ok":ref["plans"][p]} for p in names}
                and actual.get("owners") == ref["owners"] and actual.get("leader_slot") == 2):
            problems.append(boundary+":binding")
        if placement:
            states.append((boundary, placement["leader"]))
        elif complete:
            problems.append(boundary+":placement")
    if states:
        for boundary, leader in states:
            if leader["term"] != 1 or leader != states[0][1]:
                problems.append(boundary+":leader")
    return dict(boundaries=len(states), problems=problems, leader_terms=sorted(set(x["term"] for _,x in states)))


def cpu_report(issued, drained):
    by_process = {}
    for key in PROCESS:
        a,b = (issued[arm][key] for arm in "AB")
        by_process[key] = dict(issue_a_ticks=a, issue_b_ticks=b, passed=cpu_ok(a,b),
                               neutral_b_equals_a_passed=cpu_ok(a,a),
                               b_ceiling_ticks=6*(a-32)//5-32,
                               drain_a_ticks=drained["A"][key], drain_b_ticks=drained["B"][key])
    totals = [sum(issued[arm].values()) for arm in "AB"]
    return dict(by_process=by_process, total_issue_ticks=totals, aggregate_passed=cpu_ok(*totals),
                every_process_passed=all(x["passed"] for x in by_process.values()),
                min_a_if_b_equals_a=352,
                no_cost_threshold_failed=[k for k,x in by_process.items() if not x["neutral_b_equals_a_passed"]])


def quickack(receipt, row, name, schedule, reference):
    observed = {}
    check(receipt["reference_sha256"] == reference and receipt["map_sha256"] == MAP and
          receipt["window"] == name and receipt["quickack_variant"] == "E" and
          receipt["planned"] == row["planned"] and len(receipt["slots"]) == 3,
          "QuickACK receipt identity")
    target = Counter(r["owner"] for r in schedule[:row["planned"]])
    keys = {"attempts","successes","failures","skipped","unbound"}
    for arm in receipt["slots"]:
        slot = arm["slot"]
        check(slot not in observed and slot in target and arm["variant"] == "E" and
              arm["expected_values"] == target[slot], "QuickACK slot or expectation")
        before,after = (arm[x]["value"] for x in ("before","after"))
        check(set(before) == set(after) == keys, "QuickACK counter fields")
        delta = {name:after[name]-before[name] for name in sorted(keys)}
        actual = row["slots"][slot]
        check(delta == dict(attempts=actual,successes=actual,failures=0,skipped=0,unbound=0),
              "QuickACK value differs from successful replies")
        observed[slot] = delta
    check(not row["passed"] or receipt["passed"] and all(s["passed"] for s in receipt["slots"]),
          "QuickACK failed in complete window")
    return observed


def case_report(archive, spec, registered, prior, history=False):
    pin, docs, hashes, raw = archive
    stamp = docs["receipt.json"]
    key, order, mode = spec["tag"], spec["order"], spec["mode"]
    required = dict(scope="local_loopback", qualification=False, order=order, mask="off",
                    shape="full", mode="legacy", barrier=False, delays="0,0,0",
                    server_sha256=spec["server_sha256"], harness_sha256=spec["harness_sha256"],
                    runner_sha256=spec["runner_sha256"])
    check(all(stamp.get(k) == v for k,v in required.items()) and not stamp["buffer_faults"], "case receipt/profile")
    check(datetime.fromisoformat(registered) <= datetime.fromisoformat(stamp["started"]) <=
          datetime.fromisoformat(stamp["finished"]), "registration or case chronology")
    result = dict(tag=key, order=order, mode=mode, archive_sha256=pin, windows=[],
                  start=stamp["started"], end=stamp["finished"], exit_code=stamp["exit_code"],
                  controller_issue=stamp.get("issue"))
    if not history:
        check(stamp["observer"] == mode and stamp["registration_sha256"] == spec["registration_sha256"]
              and stamp["overlay_sha256"] == spec["overlay_sha256"] and stamp["build"] == spec["build"]
              and hashes["runner.py.txt"] == spec["runner_sha256"], "case registration, runner or overlay pin")
        if stamp.get("native_started"):
            check(stamp["writers"]["group_empty"] is True and
                  stamp["writers"]["exit_code"] == stamp["native_exit"], "writer seal")
    cfg, ref = docs.get("config.json"),docs.get("reference.json")
    standard = {"order": order, "kind":"owner_get", "quickack_variant":"E", "observation_sensors":"off",
                "stage":"aa", "operations_per_block":12288,"warmup_operations":1024,
                "arm_a":{"generator":"linux","marked":False}, "arm_b":{"generator":"linux","marked":False}}
    if cfg is None or ref is None:
        check(stamp["exit_code"] != 0 and not any(BLOCK.fullmatch(f) for f in docs) and
              "evidence/run.json" not in docs,"early registration failure advertised workload")
        return dict(result,status="startup_stop")
    check(all(cfg.get(k) == v for k,v in standard.items()) and cfg["control"]["pacer_cpu"] == 4
          and cfg["network"] == {"kind":"local_loopback"},"unregistered config")
    check(owners_projection(ref) == prior[order][0] and ref["build"] ==
          {"harness_sha256":stamp["harness_sha256"], "daemon_sha256":stamp["server_sha256"]}, "historical map or plan differs")
    verdict = docs.get("evidence/verdict.json")
    blocks = sorted(f for f in docs if BLOCK.fullmatch(f))
    complete = stamp["exit_code"] == 0
    check(verdict is None or verdict["attempted_blocks"] == len(blocks) and verdict["planned_blocks"] == 8,
          "verdict and raw block count differ")
    result["native_error"] = verdict.get("error") if verdict else None
    run = docs.get("evidence/run.json")
    if run is None:
        check(not complete and not blocks, "run receipt missing with issued work")
        return dict(result,status="startup_stop")
    check(all(run.get(k) == v for k,v in standard.items()) and
          run["network_kind"] == "local_loopback" and run["rate"] == RATE and run["map_sha256"] == MAP
          and run["qualification"] is False and run["payload_bytes"] == 128 and run["partitions"] == 271
          and run["paced_in_flight_limit"] == 1024 and run["clk_tck"] == 100, "runtime profile")
    check(run["reference_sha256"] == hashes["reference.json"], "run reference binding")
    plan = docs["evidence/plan.json"]
    schedule = plan["slots"]
    check(schedule == prior[order][1] and len(schedule) == 12288, "historical routes changed")
    preload = docs["evidence/preload.json"]
    check(preload["issue"] is None and preload["operations"] == 271 and
          HEX.fullmatch(preload["value_sha256"]), "preload")
    roster, placed = roster_binding(run, docs, complete)
    result["placement_receipts"] = placed
    result["owner_map"] = runtime_map(docs, hashes, ref, run, blocks, complete)
    check(all(raw.get(f"raw/member-{s}/od7-read-trace.tsv",None if complete else 0) == 0
              for s in range(3)), "legacy trace missing or marks emitted")
    timings = {a:{s:[] for s in range(3)} for a in "AB"}
    issued, drained = ({a:Counter() for a in "AB"} for _ in range(2))
    inc, off_offsets = {}, [0,0,0]
    for index,name in enumerate(blocks):
        b = docs[name]
        arm = order[index]
        check(name == f"evidence/block-{index:03}.json" and b["index"] == index and b["arm"] == arm and
              b["generator"] == "linux" and b["marked"] is False and b["server_marks"] is None and
              (b["passed"] or not complete and index == len(blocks)-1), "per-block order or marks")
        if b["passed"]:
            check(b["placement_stable"] and b["write_counters_unchanged"], "placement or writes changed")
            off = b["server_off"]["Ok"]
            check(off["unchanged"] is True and off["expected_total_file_bytes"] == off_offsets
                  and off["receipts"] == [dict(total_file_bytes=n,dropped=0,written=0) for n in off_offsets],
                  "legacy per-block off receipt")
        for period in PHASES:
            window = b.get(period)
            if not isinstance(window,dict) or not window.get("phase"):
                check(not complete and index == len(blocks)-1 and not b["passed"], "missing window")
                continue
            row = phase(window, period, schedule, preload["value_sha256"], roster, inc,
                        timings[arm] if period == "measurement" else None)
            native_cpu = docs[f"evidence/cpu-block-{index:03}-{period}.json"]
            check(native_cpu["block_index"] == index and native_cpu["phase"] == period and
                  native_cpu["clock"] == window["clock"] and native_cpu["window_end_ns"] == row["issue_ns"],
                  "independent CPU boundary receipt")
            phase_name = f"block-{index:03}-{period}"
            qa = docs.get(f"evidence/quickack-{phase_name}.json")
            if qa is not None:
                row["quickack_count"] = quickack(qa,row,phase_name,schedule,run["reference_sha256"])
            else:
                check(not row["passed"], "complete window missing QuickACK receipt")
            result["windows"].append(dict(block=index,phase=period,arm=arm,**row))
            if period == "measurement":
                issued[arm].update(row["issue_ticks"])
                drained[arm].update(row["drain_ticks"])
    if not complete:
        check(verdict is None or not verdict["passed"], "nonzero exit advertised complete")
        return dict(result,status="technical_stop")
    check(len(blocks) == 8 and len(result["windows"]) == 16 and
          all(w["passed"] for w in result["windows"]) and verdict["passed"] and
          stamp["native_exit"] == 0 and stamp["min_space"] >= 64*1024**2, "short run advertised complete")
    ranks = totals_ranks(timings)
    cpu = cpu_report(issued,drained)
    p99 = sum(x["passed"] for pop in ranks.values() for x in pop.values())
    result.update(ranks=ranks,p99_passed=p99,cpu=cpu,
                  status="verified" if p99 == 6 and cpu["every_process_passed"] and
                  cpu["aggregate_passed"] and not result["owner_map"]["problems"] else "not_admitted")
    if history:
        a,b = [sum(issued[arm].values())+sum(drained[arm].values()) for arm in "AB"]
        result["historical_cpu_with_drain"] = dict(a_ticks=a,b_ticks=b,passed=cpu_ok(a,b))
        result["historical_admitted"] = p99 == 6 and cpu_ok(a,b)
    return result

def roster_trace(docs, names):
    # The observer bit is counted from each sealed process receipt by verify_trace.
    # This file audits the original fixture and does not infer a process bit from arm labels.
    return sorted(name for name in names if name.startswith("observer/"))


def register(obj, history):
    check(HEX.fullmatch(obj["runner_sha256"]) and
          (obj.get("map_sha256", MAP) == MAP) and
          obj.get("qualification",False) is False, "registration pins")
    cases = obj["cases"]
    check(len({row["tag"] for row in cases}) == len(cases), "duplicate case tag")
    if history:
        check([c["tag"] for c in cases] == [tag for tag,_ in HISTORICAL], "historical cases")
    else:
        check([c["mode"] for c in cases] == ["baseline"]+["off_off"]*4+["off_on"]*4,
              "pre-register baseline, four OFF/OFF, four OFF/ON")
        check([c["order"] for c in cases[1:5]] == list(ORDERS)*2 and
              [c["order"] for c in cases[5:]] == list(reversed(ORDERS))*2, "order is not counterbalanced")
        pairs = {(r["harness_sha256"],r["server_sha256"]) for r in cases[1:]}
        check(len(pairs) == 1 and (cases[0]["harness_sha256"],cases[0]["server_sha256"]) not in pairs,
              "compare frozen baseline and one observer build")
    for row in cases:
        check(TAG.fullmatch(row["tag"]) and row["order"] in ORDERS and
              HEX.fullmatch(row["harness_sha256"]) and HEX.fullmatch(row["server_sha256"]), "case registration")
        yield dict(row,mode="off_off" if history else row["mode"],runner_sha256=obj["runner_sha256"])


def campaign(rows, history):
    off = [r for r in rows if r["mode"] == "off_off"]
    on = [r for r in rows if r["mode"] == "off_on"]
    clock = [r for r in rows if "start" in r]
    check(all(datetime.fromisoformat(x["end"]) <= datetime.fromisoformat(y["start"])
              for x,y in zip(clock,clock[1:])), "case execution order or overlap")
    pass_a = sum(r["status"] == "verified" for r in off)
    if not history:
        check(pass_a == 4 or all(r["status"] == "unissued" for r in on),
              "OFF/ON attempted without prior 4/4 fixture gate")
    cross = []
    if not history:
        origin = next(r for r in rows if r["mode"] == "baseline")
        for r in off:
            if r["order"] != origin["order"]:
                continue
            row = dict(baseline=origin["tag"],diagnostic_disabled=r["tag"])
            if "ranks" in origin and "ranks" in r:
                row["same_arm"] = {}
                for arm in "ab":
                    ranks = []
                    for pop, metrics in origin["ranks"].items():
                        for label, item in metrics.items():
                            a = item[arm+"_ns"]
                            b = r["ranks"][pop][label][arm+"_ns"]
                            ranks.append(dict(population=pop,metric=label,baseline_ns=a,disabled_ns=b,
                                              passed=same_rank(a,b)))
                    process = {}
                    for name in PROCESS:
                        a = origin["cpu"]["by_process"][name]["issue_"+arm+"_ticks"]
                        b = r["cpu"]["by_process"][name]["issue_"+arm+"_ticks"]
                        process[name] = dict(baseline_ticks=a,disabled_ticks=b,passed=cpu_ok(a,b))
                    a,b = [sum(x[name] for x in process.values()) for name in ("baseline_ticks","disabled_ticks")]
                    row["same_arm"][arm.upper()] = dict(ranks=ranks,cpu=process,
                       aggregate_cpu_passed=cpu_ok(a,b),
                       passed=all(x["passed"] for x in ranks+list(process.values())) and cpu_ok(a,b))
                row["status"] = "passed" if all(x["passed"] for x in row["same_arm"].values()) else "not_admitted"
            else:
                row["status"] = "not_comparable"
            cross.append(row)
    return dict(off_off_passed=pass_a,off_off_booked=len(off),off_on_passed=sum(r["status"] == "verified" for r in on),
                off_on_booked=len(on),off_on_started=sum(r["status"] != "unissued" for r in on),
                historical_gate=sum(bool(r.get("historical_admitted")) for r in off) if history else None,
                scope="native fixture controls",baseline_disabled=cross,rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs",type=Path,required=True)
    parser.add_argument("--reference-runs",type=Path,default=Path("target/od7-pipeline-075/section-163/runs"))
    parser.add_argument("--registration",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--historical",action="store_true")
    args = parser.parse_args()
    check(not args.output.exists(), "overwrite forbidden")
    obj = read(args.registration)
    pin = digest(args.registration)
    prior = historical_inputs(args.reference_runs)
    rows = []
    for case in register(obj,args.historical):
        archive = load_archive(args.runs,case["tag"])
        if archive is None:
            rows.append(dict(tag=case["tag"],order=case["order"],mode=case["mode"],status="unissued"))
            continue
        if args.historical:
            check(dict(HISTORICAL)[case["tag"]] == archive[0], "historical archive")
        case["registration_sha256"] = pin
        try:
            result = case_report(archive,case,obj["registered"],prior,args.historical)
        except (ValueError,KeyError,TypeError) as exc:
            raise ValueError(f"{case['tag']}: {exc}") from exc
        result["trace_files"] = roster_trace(archive[1],archive[2])
        if not args.historical:
            from check_trace import audit
            try:
                result["observer"] = audit(args.runs,case["tag"],case["mode"],archive)
                if result["observer"].get("status") == "invalid":
                    result["status"] = "observer_invalid"
            except (ValueError, KeyError) as exc:
                result["observer"] = {"status":"failed","error":str(exc)}
                if result["status"] in ("verified","not_admitted"):
                    result["status"] = "observer_invalid"
        rows.append(result)
        print(case["tag"],result["status"],len(result["windows"]),flush=True)
    result = campaign(rows,args.historical)
    result["registration_sha256"] = pin
    with args.output.open("x", encoding="utf-8",newline="\n") as stream:
        json.dump(result,stream,sort_keys=True,indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
