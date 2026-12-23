"""Independently verify the local OD-7 full- and half-rate campaigns."""
import argparse
from collections import Counter
from datetime import datetime
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

LOCAL = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LOCAL / "audit"))
sys.path.insert(0, str(LOCAL / "control"))
from blocks import analyze_phase, clock_bridge, validate_value
from historical_schedule import compact, rust_block, SLOT, verified_previous
from local_audit import check, map_boundary, map_digest
from audit.off_audit import cpu_pass, exact_ranks


MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
RATE = 1745.185762579507
ORDERS = ("ABBABAAB", "BAABABBA")
CASES = (
    ("r01-full-forward", 100, ORDERS[0]), ("r02-half-forward", 50, ORDERS[0]),
    ("r03-half-reverse", 50, ORDERS[1]), ("r04-full-reverse", 100, ORDERS[1]),
    ("r05-half-forward", 50, ORDERS[0]), ("r06-full-forward", 100, ORDERS[0]),
    ("r07-full-reverse", 100, ORDERS[1]), ("r08-half-reverse", 50, ORDERS[1]),
)
PHASES = (("warmup", 1024), ("measurement", 12288))
HEX = re.compile(r"[0-9a-f]{64}")
BLOCK = re.compile(r"evidence/block-([0-9]{3})\.json")


def sha(body):
    return hashlib.sha256(body).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def target_rate(percent):
    check(type(percent) is int and percent in (100, 50), "unknown rate profile")
    return RATE if percent == 100 else RATE / 2


def bind(new, previous, order, percent, slots=None):
    """Match the independent §161 source with the explicitly allowed transforms."""
    old, historical_slots, ident, history = previous
    check(order in ORDERS, "wrong order")
    requested = target_rate(percent)
    check(old["map_sha256"] == new["map_sha256"] == map_digest(old) == map_digest(new) == MAP,
          "map does not match historical placement")
    check(all(old[key] == new[key] for key in ("leader_slot", "owners", "roster", "cpu", "quickack_variant")),
          "map, CPU, roster or policy changed")
    if slots is not None:
        check(slots == historical_slots, "measured slot list differs")
    rows = [{key: slot[key] for key in SLOT} for slot in historical_slots]
    check(len(rows) == 12288 and len(old["blocks"]) == len(new["blocks"]) == 16,
          "wrong full workload denominator")
    bindings = []
    for i, (prior, actual) in enumerate(zip(old["blocks"], new["blocks"], strict=True)):
        prior, actual = rust_block(prior), rust_block(actual)
        period, count = PHASES[i % 2]
        check(prior["dispatch"]["label"] == order[i//2] and prior["count"] == count,
              "unregistered block order or length")
        check(prior["dispatch"]["rate"] == RATE, "historical rate changed")
        dispatch = dict(prior["dispatch"], arm=dict(prior["dispatch"]["arm"], marked=False),
                        namespace_isolated=False, sdk_request_stages_observed=False,
                        server_request_events_observed=False, observation_sensors="off",
                        stage="aa", rate=requested)
        expected = dict(prior, dispatch=dispatch)
        check(actual == expected, "unregistered rate, order or fixture field")
        name = actual["name"]
        before, after = old["plans"][name], new["plans"][name]
        keys = set(before) - {"schedule_sha256"}
        check(set(before) == set(after) and all(before[key] == after[key] for key in keys),
              "keys, endpoints or connection schedule changed")
        prior_hash, current_hash = [sha(compact([block, rows[:count]])) for block in (prior, actual)]
        check(prior_hash == before["schedule_sha256"] and current_hash == after["schedule_sha256"],
              "scheduled window digest differs")
        bindings.append(dict(name=name, period=period, count=count, rate=requested,
                             previous=prior_hash, sha256=current_hash))
    return dict(historical_attempt=ident, historical_archive_sha256=history, windows=bindings)


def load(path):
    with tarfile.open(path, "r|gz") as archive:
        data, folded = {}, set()
        for item in archive:
            parts = item.name.split("/")
            check(item.isfile() and item.size <= 256 * 1024**2 and
                  all(part not in ("", ".", "..") for part in parts) and
                  "\\" not in item.name and ":" not in item.name and item.name.casefold() not in folded,
                  "unsafe or duplicate archive member")
            folded.add(item.name.casefold())
            with archive.extractfile(item) as source:
                body = source.read()
            check(len(body) == item.size, "truncated archive member")
            data[item.name] = body
    declared = {}
    for line in data.pop("SHA256SUMS").decode().splitlines():
        digest, name = line.split("  ", 1)
        check(HEX.fullmatch(digest) and name not in declared, "invalid internal checksum row")
        declared[name] = digest
    hashes = {name: sha(body) for name, body in data.items()}
    check(declared == hashes, "internal checksums or archive membership")
    if "evidence/manifest.json" in data:
        manifest = document(data, "evidence/manifest.json")["files"]
        native = {n.removeprefix("evidence/"): digest for n,digest in hashes.items()
                  if n.startswith("evidence/") and n != "evidence/manifest.json"}
        check(manifest == native, "native manifest mismatch")
    return data


def document(data, name):
    return json.loads(data[name])


def checked_deadlines(window, percent):
    requested = target_rate(percent)
    clock = window["clock"]
    origin = clock["start_mono_ns"]
    ops = window["phase"]["attempts"]
    releases = {item["id"]: item for item in window["releases"]}
    check(len(releases) == len(window["releases"]) == len(ops) and
          set(releases) == {op["id"] for op in ops} == set(range(len(ops))), "release sequence ID gap")
    bridge = clock_bridge(clock, releases)
    residual = 0.0
    for op in ops:
        ident = op["id"]
        due = op["scheduled_ns"]
        phase_error = abs(due - ident / requested * 1e9)
        residual = max(residual, phase_error)
        r = releases[ident]
        deadline, decision, wake, emitted = [r[k] for k in (
            "deadline_mono_ns", "decision_mono_ns", "wake_mono_ns", "producer_release_mono_ns")]
        expected = round(Fraction.from_float(ident / requested) * 1_000_000_000)
        check(due == expected and deadline == origin + due, "actual deadline does not match registered rate")
        asleep = (r["wake_kind"] == "slept" and wake is not None and
                  decision < deadline <= wake <= emitted and r["wake_ns"] == max(0,wake-origin))
        already_due = (r["wake_kind"] == "already_due" and wake is None and r["wake_ns"] is None
                       and deadline <= decision <= emitted)
        check((asleep or already_due) and r["decision_ns"] == max(0, decision-origin),
              "timer decision or actual release evidence")
    return dict(deadlines=len(ops), max_rounding_error_ns=residual, reference_origin=bridge,
                span_first_last_emission_ns=(releases[len(ops)-1]["producer_release_ns"] -
                    releases[0]["producer_release_ns"]) if ops else None)


def cpu_windows(window, roster):
    result = {}
    for i, role in enumerate(roster):
        samples = [window["resources"][edge][i] for edge in ("before", "window_end", "after")]
        check(all(row["process"] == role for row in samples) and
              all(a["read_end_mono_ns"] <= b["read_begin_mono_ns"] for a,b in zip(samples,samples[1:])),
              "CPU role or boundary")
        values = [entry["usage"]["Ok"] for entry in samples]
        check(len({row["start_ticks"] for row in values}) == 1, "CPU process incarnation")
        for a,b in zip(values, values[1:]):
            check(all(a[key] <= b[key] for key in ("user_ticks","system_ticks")), "CPU counter regressed")
        result[f"{role['role']}/{role['slot']}"] = sum(values[-1][k]-values[0][k] for k in ("user_ticks","system_ticks"))
    check(set(result) == {"generator/None", "member/0", "member/1", "member/2"}, "CPU denominator")
    return result


def inspect_phase(window, schedule, percent, wanted, value, roster, admitted_times):
    check(window["phase"]["planned"] == wanted and window["transport"] is None, "wrong phase shape or SDK marks enabled")
    timing = checked_deadlines(window, percent)
    phase = analyze_phase(window)
    check(window["timer"]["error"] is None and window["timer"]["thread"]["affinity"] == [4],
          "timer execution or affinity failed")
    if window["passed"]:
        check(window["stop_reason"] is None and window["timer"]["producer_terminal"] == "completed" and
              timing["deadlines"] == phase["successful"] == wanted and not phase["failures"],
              "incomplete phase advertised complete")
    for op in window["phase"]["attempts"]:
        ident = op["id"]
        check(0 <= ident < wanted and schedule[ident]["id"] == ident, "slot id outside window")
        if op["issue"] is None and op["primary"]["issue"] is None:
            slot = op["owner_slot"]
            check(slot == op["endpoint_slot"] == schedule[ident]["owner"] == schedule[ident]["endpoint"] and
                  op["observed_value_sha256"] == value and op["restore"] is None,
                  "wrong endpoint or observed value")
            if admitted_times is not None and window["passed"]:
                primary = op["primary"]
                admitted_times[slot].append((primary["reply_ns"]-op["scheduled_ns"], primary["reply_ns"]-primary["start_ns"]))
    issue_ns, total_ns = phase["window_end_ns"], phase["drain_end_ns"]
    return dict(timing, successful=phase["successful"], failed=phase["failures"], released=phase["released"],
                reaped=phase["reaped"], peak=phase["peak_active"], issue_ns=issue_ns,
                drain_ns=total_ns-issue_ns, cpu_ticks=cpu_windows(window, roster), passed=window["passed"])


def check_run(run, config, percent, key):
    invariant = {"order": config["order"], "kind":"owner_get", "quickack_variant":"E",
                 "observation_sensors":"off","stage":"aa","operations_per_block":12288,
                 "warmup_operations":1024,"arm_a":{"generator":"linux","marked":False},
                 "arm_b":{"generator":"linux","marked":False}}
    check(all(config[k] == v and run[k] == v for k,v in invariant.items()) and
          config["network"] == {"kind":"local_loopback"} and config["control"]["pacer_cpu"] == 4 and
          run["network_kind"] == "local_loopback" and run["qualification"] is False and
          run["map_sha256"] == MAP and run["rate"] == target_rate(percent) and
          run["reference_sha256"] == key and run["clk_tck"] == 100 and
          run["local_experiment"] == 164 and run["rate_percent"] == percent and
          run["paced_in_flight_limit"] == 1024 and run["payload_bytes"] == 128 and run["partitions"] == 271,
          "run declaration disagrees with registered rate or fixed configuration")


def inspect(data, percent, order, key, historical, status):
    reference, verdict = (document(data, name) for name in ("reference.json","evidence/verdict.json"))
    check(verdict["passed"] == status and verdict["reference_sha256"] == key and
          verdict["map_sha256"] == MAP and verdict["rate_percent"] == percent and verdict["planned_blocks"] == len(order),
          "native verdict differs")
    blocks = sorted(name for name in data if BLOCK.fullmatch(name))
    check(len(blocks) == verdict["attempted_blocks"] <= 8 and
          (not status or len(blocks) == 8), "missing or extra blocks")
    if "evidence/run.json" not in data:
        check(not status and not blocks, "runtime evidence missing")
        result = dict(windows=[], observed_rate=None, binding=bind(reference,historical,order,percent),
                      status="startup_stop", error=verdict["error"])
        if verdict["error"] == "local rate diagnostic expected stable election term 1":
            observed = [map_boundary(document(data,f"evidence/owners-{edge}.json"),
                                     reference,key,edge,[])["placement"] for edge in ("initial","stable")]
            check(observed[0] == observed[1] and observed[1]["leader"]["term"] > 1 and
                  "evidence/preload.json" not in data and "evidence/plan.json" not in data,
                  "stable term rejection history")
            result["startup_term"] = observed[1]["leader"]["term"]
        return result
    run, config = (document(data, name) for name in ("evidence/run.json","config.json"))
    check(config["order"] == order, "different order")
    check_run(run, config, percent, key)
    schedule = document(data, "evidence/plan.json")["slots"]
    result = {"binding":bind(reference,historical,order,percent,schedule), "observed_rate":run["rate"], "windows":[]}
    roster = run["processes"]
    member_pids = [x["pid"] for x in roster if x["role"] == "member"]
    preload = document(data,"evidence/preload.json")
    check(preload["issue"] is None and preload["operations"] == 271 and
          HEX.fullmatch(preload["value_sha256"]), "preload evidence")
    boundaries = dict(initial=[], stable=[], **{"before-preload":reference["plans"], "final":reference["plans"]})
    for i in range(len(blocks)):
        prefix = f"block-{i:03}"
        usual = [f"{prefix}-warmup",f"{prefix}-measurement"]
        for phase in ("before", "before-issue", "after"):
            boundaries[f"{prefix}-{phase}"] = usual[1:] if phase == "before-issue" else usual
    initial = None
    for boundary, names in boundaries.items():
        name = f"evidence/owners-{boundary}.json"
        if name not in data:
            check(not status and boundary not in ("initial","stable","before-preload"), "missing map boundary")
            continue
        row = document(data,name)
        observed = map_boundary(row,reference,key,boundary,names)
        actual = observed["placement"]
        if initial is None:
            initial = actual
        check(actual == initial and actual["leader"]["term"] == 1 and
              row["member_pids"] == member_pids, "map, roster or term drift")
    for phase in ("placement_ready", "placement_post_ready"):
        if not status and f"control/{phase}.json" not in data:
            continue
        proof = document(data, f"control/{phase}.json")
        check(proof["ok"] and proof["buffer_mode_by_slot"] == ["0"]*3 and
              [row["pid"] for row in proof["after"]] == member_pids and
              [row["mask"] for row in proof["after"]] == [[1],[2],[3]], "mode or runtime affinity")
    check(all(not data[f"raw/member-{slot}/od7-read-trace.tsv"] for slot in range(3)), "server marks emitted")
    times = {arm:{slot:[] for slot in range(3)} for arm in "AB"}
    cpu = {arm:Counter() for arm in "AB"}
    for i, path in enumerate(blocks):
        block = document(data,path)
        arm = order[i]
        check(path == f"evidence/block-{i:03}.json" and block["index"] == i and block["arm"] == arm and
              not block["marked"] and block["server_marks"] is None and block["generator"] == "linux" and
              (block["passed"] or (not status and i == len(blocks)-1)), "unexpected block or observation")
        for period, count in PHASES:
            window = block[period]
            if not isinstance(window, dict) or not window.get("phase"):
                check(not status and i == len(blocks)-1, "missing expected phase")
                continue
            row = inspect_phase(window,schedule,percent,count,preload["value_sha256"],roster,
                                times[arm] if status and period == "measurement" else None)
            quickack = document(data,f"evidence/quickack-block-{i:03}-{period}.json")
            groups = {str(slot):{"count":sum(x["owner_slot"] == slot and x["issue"] is None and
                                     x["primary"]["issue"] is None for x in window["phase"]["attempts"])}
                      for slot in range(3)}
            value = validate_value(quickack, {"groups":groups})
            check(value["value_matches_observed"], "Value count differs from actual successes")
            row.update(block=i, arm=arm, phase=period, quickack=value)
            result["windows"].append(row)
            if status and period == "measurement":
                cpu[arm].update(row["cpu_ticks"])
        if status:
            check(block["passed"] and block["placement_stable"] and block["write_counters_unchanged"],
                  "block contract failed")
    if status:
        check(len(result["windows"]) == 16, "incomplete campaign passed")
        ranks = exact_ranks(times)
        totals = [sum(cpu[arm].values()) for arm in "AB"]
        passed = sum(v["passed"] for group in ranks.values() for v in group.values())
        cpu_ok = cpu_pass(*totals)
        result.update(ranks=ranks, cpu=cpu, cpu_totals=totals, p99_passed=passed, cpu_pass=cpu_ok,
                      status="verified" if passed == 6 and cpu_ok else "not_admitted")
    return result


def audit_case(work, historical, spec, registration, reg_pin):
    tag = spec["tag"]
    report = dict(tag=tag, order=spec["order"], rate_percent=spec["rate_percent"],
                  profile=spec["profile"], status="technical_stop")
    p, side = work/"runs"/(tag+".tar.gz"), work/"runs"/(tag+".json")
    if not p.is_file():
        check(not side.exists(), "orphan sidecar")
        return dict(report,status="unissued")
    data = load(p)
    sidecar = json.loads(side.read_bytes())
    stamp = document(data,"receipt.json")
    pin = file_sha(p)
    check(sidecar == {"receipt":stamp,"bytes":p.stat().st_size,"files":len(data)+1,"sha256":pin},
          "outer archive checksum, byte count or receipt")
    check(all(stamp[k] == spec[k] for k in ("tag","order","rate_percent","profile")) and
          stamp["build"] == "rate01" and stamp["family"] == "buffer" and stamp["mode"] == "legacy" and
          stamp["shape"] == "full" and stamp["mask"] == "off" and not stamp["barrier"] and
          stamp["scope"] == "local_loopback" and stamp["qualification"] is False and
          stamp["registration_sha256"] == reg_pin and not stamp["buffer_faults"] and
          (stamp.get("min_space", 0) >= 64*1024**2 or "evidence/run.json" not in data), "wrong run context")
    check(all(stamp[k] == registration[k] for k in ("runner_sha256","harness_sha256","server_sha256","overlay_sha256"))
          and sha(data["runner.py.txt"]) == registration["runner_sha256"],
          "wrong controller or binary digest")
    check(datetime.fromisoformat(registration["registered"]) <= datetime.fromisoformat(stamp["started"]) <=
          datetime.fromisoformat(stamp["finished"]), "registration timestamp or chronology")
    report.update(archive_sha256=pin, files=len(data)+1, started=stamp["started"], finished=stamp["finished"])
    complete = stamp["exit_code"] == 0
    if "evidence/verdict.json" not in data:
        check(not complete and not any(BLOCK.fullmatch(n) for n in data), "unsealed native evidence")
        return dict(report,status="controller_stop",observed_rate=None)
    check((not complete or (stamp["native_exit"] == 0 and stamp["placement_handshakes"] == 2)) and
          stamp["registration_exit"] == 0, "controller or native exit")
    check(document(data,"launch.json")["env"]["HC_OD7_RATE_PERCENT"] == str(spec["rate_percent"]),
          "operating rate environment")
    key = sha(data["reference.json"])
    ref = document(data,"reference.json")
    check(key == spec["reference_sha256"] and ref["build"] == {
        "harness_sha256":registration["harness_sha256"],"daemon_sha256":registration["server_sha256"]},
          "wrong native reference or build")
    verdict = document(data,"evidence/verdict.json")
    if verdict["reference_sha256"] is None:
        check(not complete and verdict["passed"] is False and verdict["attempted_blocks"] == 0 and
              verdict["rate_percent"] == spec["rate_percent"] and "evidence/run.json" not in data and
              "evidence/plan.json" not in data and not any(BLOCK.fullmatch(n) for n in data),
              "unbound verdict claimed workload")
        return dict(report,status="startup_stop",error=verdict["error"],observed_rate=None,
                    binding=bind(ref,historical,spec["order"],spec["rate_percent"]))
    stamped = document(data,"evidence/owners-reference.json")
    check(stamped["sha256"] == key and stamped["reference"] == ref, "wrong native reference copy")
    report.update(inspect(data,spec["rate_percent"],spec["order"],key,historical,complete))
    return report


def audit(work, previous, registration_path):
    reg_bytes = registration_path.read_bytes()
    registration = json.loads(reg_bytes)
    check(registration["map_sha256"] == MAP and all(HEX.fullmatch(registration[k]) for k in
          ("runner_sha256","harness_sha256","server_sha256","overlay_sha256")), "missing build or registration pins")
    cases = registration["cases"]
    check(tuple((x["tag"], x["rate_percent"], x["order"]) for x in cases) == CASES and
          all(type(x["rate_percent"]) is int and HEX.fullmatch(x["reference_sha256"]) and
              x["profile"] == f"rate-{x['rate_percent']}-{x['tag'].rsplit('-',1)[1]}" for x in cases),
          "unexpected campaign order, rate profile or reference pin")
    historical = {order:verified_previous(previous,"off",order,"full") for order in ORDERS}
    reg_pin = sha(reg_bytes)
    result = [audit_case(work,historical[x["order"]],x,registration,reg_pin) for x in cases]
    time_order = [x for x in result if "started" in x]
    check(all(datetime.fromisoformat(a["finished"]) <= datetime.fromisoformat(b["started"])
              for a,b in zip(time_order,time_order[1:])), "campaign overlap or reordering")
    verdicts = {str(level):dict(Counter(x["status"] for x in result if x["rate_percent"] == level)) for level in (100,50)}
    return dict(rows=result, statuses=verdicts, qualification=False, registration_sha256=reg_pin,
                original_control_admitted=verdicts["100"].get("verified",0) == 4)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work",type=Path)
    cli.add_argument("historical",type=Path)
    cli.add_argument("--out",type=Path,required=True)
    cli.add_argument("--registration",type=Path)
    args = cli.parse_args()
    result = audit(args.work,args.historical,args.registration or args.work/"registration.json")
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result,out,sort_keys=True,indent=2,ensure_ascii=False)
        out.write("\n")
    for row in result["rows"]:
        print(row["tag"],row["status"],row.get("p99_passed"),row.get("cpu_totals"))


if __name__ == "__main__":
    main()
