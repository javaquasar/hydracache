"""Audit the local quarter-rate campaign from sealed receipts.

Portions of the phase and case census follow the archived §170 reader. Quarter-rate
expectations, schedule hashes and startup checks are derived separately.
"""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import tarfile

LOCAL = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LOCAL / "observer/verify"))
sys.path.insert(0, str(LOCAL / "audit"))
from check_controls import (
    BLOCK, HEX, MAP, PHASES, by_id, campaign, check, cpu_report, digest, load_archive as load_sealed_archive,
    quickack, rank, read, resources, roster_binding, runtime_map, totals_ranks,
)
from check_trace import audit as trace_audit
from historical_schedule import SLOT, compact, rust_block, verified_previous
from local_audit import map_digest

FULL = 1745.185762579507
RATE = FULL / 4
MODES = ["baseline"] + ["off_off"] * 4 + ["off_on"] * 4
OFF_ORDERS = ["ABBABAAB", "BAABABBA"] * 2
ORDERS = [OFF_ORDERS[0]] + OFF_ORDERS + OFF_ORDERS[::-1]
TAGS = [f"q{i:02d}-{mode.replace('_', '-')}" for i, mode in enumerate(MODES)]


AUTHORITY = "evidence/quarter-authority.json"


def load_archive(runs, tag):
    archive = load_sealed_archive(runs, tag)
    if archive and AUTHORITY in archive[2]:
        expected = archive[2][AUTHORITY]
        with tarfile.open(runs/(tag+".tar.gz"), "r:gz") as reader:
            member = reader.getmember(AUTHORITY)
            check(member.size <= 16_384, "oversized authority receipt")
            with reader.extractfile(member) as stream:
                raw = stream.read()
        check(hashlib.sha256(raw).hexdigest() == expected, "authority differs from checked member")
        archive[1][AUTHORITY] = json.loads(raw)
    return archive


def deadline_ns(index):
    """Match the Rust conversion of a floating-point seconds quotient to ns."""
    return round(Fraction.from_float(index / RATE) * 1_000_000_000)


def plan_from_history(source, order):
    reference, slots, tag, digest_hex = source
    check(order in OFF_ORDERS and len(slots) == 12288 and
          len(reference["blocks"]) == len(reference["plans"]) == 16, "historical schedule shape")
    ordered = [{key: slot[key] for key in SLOT} for slot in slots]
    windows = []
    for idx, spec in enumerate(reference["blocks"]):
        old = rust_block(spec)
        name = old["name"]
        count = (1024, 12288)[idx % 2]
        check(old["dispatch"]["label"] == order[idx // 2] and
              old["dispatch"]["rate"] == FULL and old["count"] == count, "historical schedule profile")
        window_slots = ordered[:count]
        previous = reference["plans"][name]
        check(hashlib.sha256(compact([old, window_slots])).hexdigest() == previous["schedule_sha256"],
              "historical plan digest")
        new = deepcopy(old)
        new["dispatch"].update(rate=RATE, namespace_isolated=False, observation_sensors="off",
                               stage="aa", server_request_events_observed=False,
                               sdk_request_stages_observed=False)
        new["dispatch"]["arm"]["marked"] = False
        sha256 = hashlib.sha256(compact([rust_block(new), window_slots])).hexdigest()
        windows.append(dict(name=name, dispatch=new, expected=dict(previous, schedule_sha256=sha256),
                            final_ns=deadline_ns(count - 1)))
    return dict(reference=reference, slots=slots, historical_attempt=tag, historical_sha256=digest_hex,
                windows=windows)


def bind_reference(prior, actual):
    reference = prior["reference"]
    check(all(actual[key] == reference[key] for key in ("owners","roster","cpu","quickack_variant",
                                                         "leader_slot","map_sha256","schema_version"))
          and actual["leader_slot"] == 2 and actual["map_sha256"] == map_digest(actual) == MAP,
          "owners reference changed")
    rows = prior["windows"]
    check(len(actual["blocks"]) == len(actual["plans"]) == 16, "quarter schedule shape")
    for row, block in zip(rows, actual["blocks"], strict=True):
        check(block == row["dispatch"] and actual["plans"][row["name"]] == row["expected"],
              f"quarter schedule differs {row['name']}")
    return {row["name"]:row["expected"]["schedule_sha256"] for row in rows}


def owner_state(docs, label):
    entry = docs.get(f"evidence/owners-{label}.json", {})
    snap = entry.get("observation", {}).get("Ok", {})
    placement = snap.get("placement") or {}
    leader = placement.get("leader") or {}
    members = placement.get("members", [])
    slot = next((i for i, member in enumerate(members) if member["node_id"] == leader.get("node_id")), None)
    return dict(leader_slot=snap.get("leader_slot"), elected_slot=slot, term=leader.get("term"),
                expected_members=len(members), passed=entry.get("passed"))


def confirm_startup_identity(docs):
    for label in ("initial", "stable", "before-preload"):
        state = owner_state(docs, label)
        check(state == dict(leader_slot=2,elected_slot=2,term=1,expected_members=3,passed=True),
              f"leader/term at {label}")
    check(docs[AUTHORITY] == dict(expected_leader=2,expected_term=1,observed_term=1,passed=True),
          "quarter authority receipt")


def startup_outcome(docs, receipt):
    check(receipt["exit_code"] != 0 and "evidence/preload.json" not in docs,
          "early stop contains preload or advertises success")
    states = {label:owner_state(docs,label) for label in ("initial","stable","before-preload")
              if f"evidence/owners-{label}.json" in docs}
    authority = docs.get(AUTHORITY)
    if authority is not None:
        term = states.get("before-preload", {}).get("term")
        check(type(term) is int and term != 1 and authority ==
              dict(expected_leader=2,expected_term=1,observed_term=term,passed=False),
              "early term refusal lacks matching owner evidence")
    status = "startup_stop"
    if authority is not None:
        status = "term_mismatch"
    elif any(x["leader_slot"] in (0,1) for x in states.values()):
        status = "leader_mismatch"
    elif (docs.get("evidence/verdict.json", {}).get("error") or "").startswith(
            ("members disagree on authority:", "stale or changed term, epoch")):
        status = "authority_disagreement"
    if receipt.get("issue") == "diagnostic timeout":
        status = "timeout"
    return dict(status=status,startup_states=states,authority=authority)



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
        target = deadline_ns(ident)
        emit = r["producer_release_ns"]
        start, reply = p["start_ns"], p["reply_ns"]
        check(due == target and origin+due == r["deadline_mono_ns"] and
              origin+emit == r["producer_release_mono_ns"] and r["ticket_receive_ns"]+hi >= emit >= due,
              "pacer or release differs")
        check((r["wake_kind"] == "slept" and r["decision_mono_ns"] < r["deadline_mono_ns"]
              <= r["wake_mono_ns"] <= r["producer_release_mono_ns"])
              or (r["wake_kind"] == "already_due" and r["wake_mono_ns"] is None
              and r["deadline_mono_ns"] <= r["decision_mono_ns"] <= r["producer_release_mono_ns"]),
              "pacer wake or deadline order")
        check(r["decision_ns"] == max(0,r["decision_mono_ns"]-origin) and
              r["wake_ns"] == (max(0,r["wake_mono_ns"]-origin) if r["wake_kind"] == "slept" else None),
              "phase-relative timer clocks")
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


def check_runtime_affinity(native, window, roster):
    boundaries = native["boundaries"]
    check(set(boundaries) == {"before","window_end","after"}, "missing placement boundary")
    incarnations = []
    for edge in ("before","window_end","after"):
        pin = boundaries[edge]
        reactors = [entry["Ok"] for entry in pin["reactors"]]
        check([entry["pid"] for entry in reactors] == [entry["pid"] for entry in roster[1:]]
              and [entry["affinity"] for entry in reactors] == ["1","2","3"], "reactor placement")
        timer = pin["timer"]["Ok"]
        check(timer["affinity"] == "4" and timer["pid"] == roster[0]["pid"] and
              timer["tid"] == window["timer"]["thread"]["tid"], "timer placement")
        incarnations.append([(entry["tid"],entry["start_ticks"]) for entry in reactors+[timer]])
    check(all(incarnation == incarnations[0] for incarnation in incarnations), "thread identity changed")


def case_report(archive, spec, registered, prior):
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
    check(stamp["observer"] == mode and stamp["registration_sha256"] == spec["registration_sha256"]
          and stamp["overlay_sha256"] == spec["overlay_sha256"] and stamp["build"] == spec["build"]
          and hashes["runner.py.txt"] == spec["runner_sha256"], "case registration, runner or overlay pin")
    check(stamp["timeout_s"] == 360 and stamp["rate"] == RATE and stamp["rate_percent"] == 25,
          "receipt watchdog or rate")
    if stamp.get("native_started"):
        elapsed = stamp["controller_elapsed_s"]
        check(type(elapsed) in (float,int) and 0 <= elapsed < float("inf") and
              (stamp.get("issue") != "diagnostic timeout" or elapsed >= 360), "controller duration or stop")
        result["controller_elapsed_s"] = elapsed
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
    check(ref["build"] == {"harness_sha256":stamp["harness_sha256"], "daemon_sha256":stamp["server_sha256"]}, "native build differs")
    result["schedule_proof"] = bind_reference(prior, ref)
    verdict = docs.get("evidence/verdict.json")
    blocks = sorted(f for f in docs if BLOCK.fullmatch(f))
    complete = stamp["exit_code"] == 0
    check(verdict is None or verdict["attempted_blocks"] == len(blocks) and verdict["planned_blocks"] == 8,
          "verdict and raw block count differ")
    result["native_error"] = verdict.get("error") if verdict else None
    run = docs.get("evidence/run.json")
    if run is None or "evidence/preload.json" not in docs:
        check(not complete and not blocks and not any(n.startswith("evidence/cpu-block-") for n in docs),
              "startup stop with issued work")
        return dict(result, **startup_outcome(docs, stamp))
    check(all(run.get(k) == v for k,v in standard.items()) and
          run["network_kind"] == "local_loopback" and run["rate"] == RATE and run["map_sha256"] == MAP
          and run["qualification"] is False and run["payload_bytes"] == 128 and run["partitions"] == 271
          and run["paced_in_flight_limit"] == 1024 and run["clk_tck"] == 100, "runtime profile")
    check(run["reference_sha256"] == hashes["reference.json"], "run reference binding")
    plan = docs["evidence/plan.json"]
    schedule = plan["slots"]
    check(schedule == prior["slots"], "historical routes changed")
    preload = docs["evidence/preload.json"]
    check(preload["issue"] is None and preload["operations"] == 271 and
          HEX.fullmatch(preload["value_sha256"]), "preload")
    roster, placed = roster_binding(run, docs, complete)
    result["placement_receipts"] = placed
    result["owner_map"] = runtime_map(docs, hashes, ref, run, blocks, complete)
    check(not result["owner_map"]["problems"], "runtime owner or leader proof")
    confirm_startup_identity(docs)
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
            if row["passed"] or window["timer"].get("thread"):
                check_runtime_affinity(native_cpu, window, roster)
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
        status = "timeout" if stamp.get("issue") == "diagnostic timeout" else "technical_stop"
        if status != "timeout" and result["windows"]:
            final = result["windows"][-1]
            first = final["first_failure"]
            if first is not None and first in final["refused_at_limit"] and final["peak"] == 1024:
                status = "capacity_stop"
        return dict(result,status=status)
    check(len(blocks) == 8 and len(result["windows"]) == 16 and
          all(w["passed"] for w in result["windows"]) and verdict["passed"] and
          stamp["native_exit"] == 0 and stamp["min_space"] >= 64*1024**2, "short run advertised complete")
    ranks = totals_ranks(timings)
    cpu = cpu_report(issued,drained)
    p99 = sum(x["passed"] for pop in ranks.values() for x in pop.values())
    result.update(ranks=ranks,p99_passed=p99,cpu=cpu,
                  status="verified" if p99 == 6 and cpu["every_process_passed"] and
                  cpu["aggregate_passed"] and not result["owner_map"]["problems"] else "not_admitted")
    return result


def expected_timing():
    sequence = "".join(f"{deadline_ns(n)}\n" for n in range(12288)).encode("ascii")
    return dict(schedule_ns=8*(deadline_ns(1023)+deadline_ns(12287)),
                measurement_deadlines_sha256=hashlib.sha256(sequence).hexdigest(),
                formula="round(Fraction.from_float(id / rate) * 10**9)")


def bind_registration(reg, histories):
    check(reg["section"] == 172 and reg["scope"] == "local_loopback" and
          reg["qualification"] is False and reg["timeout_s"] == 360 and
          reg["rate_percent"] == 25 and reg["rate"] == RATE and reg["map_sha256"] == MAP and
          reg["leader"] == 2 and reg["term"] == 1 and reg["cpu"] == [1,2,3] and reg["pacer"] == 4 and
          reg["cap"] == 1024 and reg["generator"] == "linux" and reg["mask"] == "off" and
          reg["hz"] == 100 and reg["value_bytes"] == 128 and
          HEX.fullmatch(reg["protocol_sha256"]) and HEX.fullmatch(reg["runner_sha256"]) and
          reg["baseline_comparison"] == ["q01-off-off","q03-off-off"] and
          reg["timing"] == expected_timing(),
          "registration profile or watchdog")
    cases = reg["cases"]
    check([(r["tag"],r["mode"],r["order"]) for r in cases] == list(zip(TAGS,MODES,ORDERS)),
          "registration roster or order")
    variants = []
    for case in cases:
        check(case["build"] == ("obs01" if case["mode"] == "baseline" else "obs02"),
              "registration build")
        pins = tuple(case[key] for key in ("overlay_sha256","server_sha256","harness_sha256"))
        check(all(HEX.fullmatch(pin) for pin in pins), "invalid binary or overlay digest")
        variants.append(pins)
        proof = {w["name"]:w["expected"]["schedule_sha256"] for w in histories[case["order"]]["windows"]}
        check(case["schedules"] == proof, f"wrong registered schedules for {case['tag']}")
    check(len(set(variants[1:])) == 1 and all(a != b for a,b in zip(variants[0],variants[1])),
          "expected two frozen variants")


def has_complete_on_proofs(window):
    coverage = window.get("owner_coverage", {})
    per_slot = coverage.get("successes_by_slot", {})
    seen = coverage.get("successful_contexts_seen_by_slot", {})
    proofs = coverage.get("decisive_proofs", {})
    return (coverage.get("count_match") is True and coverage.get("id_binding", {}).get("complete") is True and
            not any(coverage.get("missing_or_ambiguous_proofs", {}).values()) and
            set(per_slot) == {0,1,2} and per_slot == seen == proofs)


def valid_observation(row):
    trace = row.get("observer", {})
    if row["mode"] == "baseline":
        return trace.get("verified_baseline_absence") is True
    windows = trace.get("windows", [])
    return trace.get("status") == "complete" and len(windows) == 8 and all(
        w["index"] == i and w["arm"] == row["order"][i] and w["measurement_present"] and
        bool(w["on"]) == (row["mode"] == "off_on" and w["arm"] == "B") and
        sorted(m["slot"] for m in w["members"]) == [0,1,2] and
        all(m["dropped"] == 0 and
            ((m["written"] == m["attempted"] if w["on"] else
              m["written"] == m["attempted"] == 0)) for m in w["members"])
        and (not w["on"] or has_complete_on_proofs(w))
        for i,w in enumerate(windows))


def full_status(row):
    return (row.get("status") == "verified" and len(row["windows"]) == 16 and
            all(w["passed"] for w in row["windows"]) and valid_observation(row))


def campaign_report(rows, reg_pin):
    result = campaign(rows, False)
    baseline = rows[0]
    matches = {}
    for cross in result["baseline_disabled"]:
        tag = cross["diagnostic_disabled"]
        candidate = next(r for r in rows if r["tag"] == tag)
        matches[tag] = dict(passed=cross["status"] == "passed" and full_status(baseline)
                            and full_status(candidate), baseline_sha256=baseline.get("archive_sha256"),
                            archive_sha256=candidate.get("archive_sha256"), detail=cross)
    check(set(matches) == {"q01-off-off","q03-off-off"}, "missing same-order comparison")
    admissible = (full_status(baseline) and all(full_status(r) for r in rows[1:5])
                  and all(m["passed"] for m in matches.values()))
    check(admissible or all(r["status"] == "unissued" for r in rows[5:]),
          "premature OFF/ON before approved baseline and controls")
    result.update(registration_sha256=reg_pin,baseline_matches=matches, controls_admissible=admissible)
    return result


def emit(path, result):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, sort_keys=True, indent=2)
        stream.write("\n")


def prior_inputs(previous):
    return {order:plan_from_history(verified_previous(previous, "off", order, "full"), order)
            for order in set(ORDERS)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=Path("target/od7-pipeline-075/section-161"))
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--registration-only", action="store_true")
    args = parser.parse_args()
    check(not args.output.exists(), "overwrite forbidden")
    reg = read(args.registration)
    reg_pin = digest(args.registration)
    histories = prior_inputs(args.reference)
    bind_registration(reg, histories)
    if args.registration_only:
        emit(args.output, dict(registration_sha256=reg_pin,watchdog_s=360,rate=RATE,schedules_verified=144,
             schedules={order:[dict(name=w["name"],sha256=w["expected"]["schedule_sha256"],final_ns=w["final_ns"])
                               for w in prior["windows"]] for order,prior in sorted(histories.items())}))
        return 0
    check({n.name.removesuffix(".tar.gz") for n in args.runs.glob("*.tar.gz")} <= set(TAGS) and
          {n.stem for n in args.runs.glob("*.json")} <= set(TAGS), "unregistered attempt in runs")
    rows = []
    for case in reg["cases"]:
        tag, order, mode = (case[k] for k in ("tag","order","mode"))
        record = dict(tag=tag, order=order, mode=mode)
        archive = None
        try:
            archive = load_archive(args.runs, tag)
            if archive is None:
                rows.append(dict(record,status="unissued"))
                print(tag, "unissued", flush=True)
                continue
            spec = dict(case,registration_sha256=reg_pin,runner_sha256=reg["runner_sha256"])
            row = case_report(archive, spec, reg["registered"], histories[order])
            row["observer"] = trace_audit(args.runs, tag, mode, archive)
            if row["status"] == "verified" and not valid_observation(row):
                row["status"] = "observer_invalid"
        except (ValueError, KeyError, TypeError, OSError, tarfile.TarError) as exc:
            row = dict(record,status="audit_invalid", error=str(exc))
            if archive:
                row["archive_sha256"] = archive[0]
                stamp = archive[1]["receipt.json"]
                row.update(start=stamp.get("started"), end=stamp.get("finished"))
        rows.append(row)
        print(tag, row["status"], len(row.get("windows", [])), flush=True)
    try:
        result = campaign_report(rows, reg_pin)
    except ValueError as exc:
        emit(args.output, dict(registration_sha256=reg_pin, controls_admissible=False, rows=rows,
                              campaign_error=str(exc)))
        return 1
    emit(args.output, result)
    return int(any(r["status"] == "audit_invalid" for r in rows))


if __name__ == "__main__":
    sys.exit(main())
