"""Scoped H4 prime diagnostics. Use one immutable folder per registration."""

import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import traceback

import compose

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import od7_h4_ax42 as parent
import od7_verify_h4_ax42 as check
from od7_h4_ax42 import need, file_sha, load, digest, create_file, json_bytes, utc

ROOT = HERE.parents[2]
PROTOCOL = ROOT / "docs/testing/imap/0.75/od7-local-160/PROTOCOL.md"
DEFAULT = ROOT / "target/od7-pipeline-075/section-160"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
ORDERS = ["ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"]
MIB = 1024**2


def mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def read(path):
    return load(path.read_bytes())


def save(path, obj):
    create_file(path, json_bytes(obj))


def roster(scope, build_sha, phase):
    attempts = []

    def add(kind, stage, variant, generator, order, replicate=1):
        short = stage == "calibration"
        control = kind == "noop"
        name = f"{stage}-{variant.lower()}-{generator}-{replicate}"
        record = dict(schema_version=1 if control else 2, attempt_id=name, group=stage+"-"+generator,
                      slot=len(attempts), scope=scope, kind=kind, stage=stage, order=order, replicate=replicate,
                      operations_per_block=1024 if short else 12288, warmup_operations=271 if short else 1024,
                      protocol_sha256=compose.PROTOCOL, build_receipt_sha256=build_sha, profile="plain",
                      network={"kind":"private_netns"}, control={"pacer_cpu":4}, requires_gates=[],
                      arm_a=dict(generator=generator,marked=False),
                      arm_b=dict(generator=generator,marked=not control and stage!="aa"))
        if not control:
            record.update(quickack_variant=variant, map_sha256=MAP)
        attempts.append(record)

    if phase == "calibration":
        add("noop","calibration","timer","linux","ABBA")
        for v in "EBACD":
            for g in ("linux","c1"):
                add("owner_get","calibration",v,g,"ABBA")
    elif phase == "observation":
        for i, sequence in enumerate(("ABCDE", "EDCBA")):
            for v in sequence:
                for g in ("linux", "c1"):
                    add("owner_get","observation",v,g,ORDERS[i],i+1)
    elif phase == "aa":
        for i, order in enumerate(ORDERS):
            for v in ("ABCDE" if i in (0,3) else "EDCBA"):
                for g in ("linux", "c1"):
                    add("owner_get","aa",v,g,order,i+1)
    else:
        raise ValueError("unrecognized H4 prime phase")
    return attempts


def anchors(work):
    files = [HERE / n for n in ("campaign.py", "compose.py", "registration.py")]
    files += [HERE.parent / n for n in parent.CHECKER_FILES]
    files += [work / "tester/verify_prime.py", PROTOCOL]
    return {p.name:file_sha(p) for p in files}


def verify_probes(work):
    rows = (work / "scheduler-control-01/stdout.log").read_text("utf8").splitlines()
    samples = [load(s[2:].encode()) for s in rows if s.startswith("0 {")]
    need([s["cpu"] for s in samples] == [1,2,3,4] and
         all(s["runtime_ns"] > 0 and s["runnable_wait_ns"] > 1_000_000 and s["slices"] > 0
             and s["interval_ns"] == 350_000_000 for s in samples), "scheduler calibration missing")
    need(file_sha(PROTOCOL) == compose.PROTOCOL, "protocol was modified")


def plan_budget(phase, admission):
    if phase == "calibration":
        return dict(ext4_peak_bytes=128*MIB, drain_reserve_bytes=32*MIB,
                    local_peak_bytes=512*MIB,max_seconds=180,drain_seconds=12)
    need(admission is not None, "full measurements require calibration")
    proof = read(admission)
    need(proof["admitted"] is True and proof["protocol_sha256"] == compose.PROTOCOL, "calibration not admitted")
    parent.validate_budget(proof["budget"])
    return proof["budget"]


def prepare(work, scope, label, phase, admission):
    need(parent.ID.fullmatch(scope) and parent.ID.fullmatch(label), "invalid execution identity")
    verify_probes(work)
    build, source, build_sha = check.verify_build(work / ("transfer-"+label) / "data")
    need(build["session"] == (work/"session.txt").read_text().strip(), "wrong build session")
    out = work / scope
    out.mkdir()
    create_file(out/"controller.py", compose.compose())
    hx = mod("prime", out/"controller.py")
    budget = plan_budget(phase, admission)
    parent.validate_budget(budget)
    spec = roster(scope, build_sha, phase)
    for row in spec:
        hx.prime_inputs(row, scope, build)
    meta = dict(phase=phase, scope=scope, build=build, checks=anchors(work), budget=budget, sha256=file_sha(out/"controller.py"),
                attempts=spec, registered_utc=utc(), qualification=False,
                prior_admission_sha256=file_sha(admission) if admission else None)
    if admission:
        need(read(admission)["build_receipt_sha256"] == build_sha, "calibration build differs")
        create_file(out/"prior-admission.json", admission.read_bytes())
    save(out/"plan.json", meta)
    common = dict(session=build["session"], scope=scope, build=build)
    raw = hx.remote_call(out/"preflight", dict(common,action="preflight"))
    create_file(out/"preflight.json",raw)
    saved = check.verify_launcher_preflight(raw,build,source,build_sha)
    need(saved["scope"] == scope, "wrong preflight")
    save(out/"launcher-check.json",saved)
    request = dict(common,action="prime-register",protocol_sha256=compose.PROTOCOL,
                   preflight_sha256=digest(raw), attempts=spec, budget=budget)
    response = hx.load(hx.remote_call(out/"register",request))
    reg = response["registration"]
    need(reg["scope"] == scope and reg["preflight_sha256"] == digest(raw) and reg["budget"] == budget and
         reg["controller_sha256"] == meta["sha256"] and reg["protocol_sha256"] == compose.PROTOCOL and
         reg["qualified"] is False, "registration binding")
    refdir = out/"references"
    refdir.mkdir()
    for before, after in zip(spec, reg["attempts"], strict=True):
        if before["kind"] == "noop":
            need(before == after, "timer registration")
            continue
        name = before["attempt_id"]
        row = response["references"][name]
        data = row["reference"].encode()
        need(after == dict(before,reference_sha256=digest(data)), "unexpected registration")
        check_reference(load(data), after, build)
        create_file(refdir/(name+".json"), data)
    save(out/"registration.json",reg)
    save(out/"seal.json",dict(plan_sha256=file_sha(out/"plan.json"),registration_sha256=file_sha(out/"registration.json"),
                             preflight_sha256=file_sha(out/"preflight.json"),utc=utc()))
    (out/"attempts").mkdir()
    print("sealed", scope, len(spec), file_sha(out/"seal.json"), flush=True)


def check_reference(reference, spec, build):
    policy = spec["quickack_variant"]
    need(reference["schema_version"] == 2 and reference["quickack_variant"] == policy and
         reference["leader_slot"] == 2 and reference["map_sha256"] == MAP and
         reference["build"] == {key:build["binaries"][name]["sha256"] for key,name in
                                (("harness_sha256",parent.HARNESS),("daemon_sha256",parent.SERVER))},
         "wrong reference build, owner map or policy")
    expected = []
    for i, label in enumerate(spec["order"]):
        for phase in ("warmup","measurement"):
            name = f"block-{i:03}-{phase}"
            block = reference["blocks"][len(expected)]
            expected.append(name)
            dispatch = block["dispatch"]
            arm = spec["arm_"+label.lower()]
            need(block["name"] == name and block["count"] == spec["warmup_operations" if phase == "warmup" else "operations_per_block"]
                 and dispatch["arm"] == arm and dispatch["label"] == label and dispatch["stage"] == spec["stage"]
                 and dispatch["grid_cpus"] == ["1","2","3"] and dispatch["pacer_cpu"] == 4
                 and dispatch["namespace_isolated"] is True and
                 dispatch["sdk_request_stages_observed"] == (arm["marked"] and phase == "measurement"), "plan drift")
    need(set(reference["plans"]) == set(expected), "registration missing warmup or measured plan")


def checked_plan(work, scope):
    need(parent.ID.fullmatch(scope), "invalid execution identity")
    out = work / scope
    verify_probes(work)
    seal = read(out/"seal.json")
    for name in ("registration", "plan", "preflight"):
        need(file_sha(out/(name+".json")) == seal[name+"_sha256"], "changed seal: " + name)
    plan = read(out/"plan.json")
    reg = read(out/"registration.json")
    need(scope == reg["scope"] == plan["scope"] and plan["checks"] == anchors(work)
         and plan["sha256"] == file_sha(out/"controller.py") == digest(compose.compose())
         and plan["budget"] == reg["budget"] and not plan["qualification"], "inputs changed after registration")
    need(reg["protocol_sha256"] == compose.PROTOCOL and reg["controller_sha256"] == plan["sha256"] and
         reg["preflight_sha256"] == seal["preflight_sha256"] and reg["qualified"] is False, "registration seal")
    build = plan["build"]
    expected = roster(scope, digest(json_bytes(build)), plan["phase"])
    need(expected == plan["attempts"], "planned schedule changed")
    for raw, spec in zip(expected, reg["attempts"], strict=True):
        if raw["kind"] == "noop":
            need(raw == spec, "timer control changed")
        else:
            ref = out/"references"/(spec["attempt_id"]+".json")
            need(spec == dict(raw,reference_sha256=file_sha(ref)), "changed external reference")
            check_reference(read(ref), spec, build)
    return out, plan, reg, seal


def check_traffic(data, evidence, spec):
    """Match live snapshots to the separately verified native qdisc and both filter views."""
    initial = read(evidence/"network-active.json")
    final = read(evidence/"network-after.json")["active"]
    name = spec["attempt_id"]
    ports = [18525, 26211, 24747]
    check.verify_netem_filters(initial, ports, name)
    delay = check.netem_readback(initial, name)["reported_ns"]
    need(delay == 99968, "unexpected effective one-way delay")
    blocks = [read(evidence/f"block-{index:03}.json")["measurement"] for index in range(len(spec["order"]))]
    intervals = [(b["clock"]["start_mono_ns"], b["clock"]["start_mono_ns"] + b["window_end_ns"]) for b in blocks]
    recorded = []
    previous = 0

    def shape(rows):
        return [{k:r.get(k) for k in ("kind","handle","parent","root","options")} for r in rows]

    for raw in (data/"namespace-traffic.jsonl").read_bytes().splitlines():
        row = load(raw)
        need("read_error" not in row, "traffic monitor lost a sample")
        start, end = row["monotonic_before_ns"], row["monotonic_after_ns"]
        check.phase_clock([previous, start, end], name)
        previous = end
        if start < initial["sample_mono_ns"] or end > final["sample_mono_ns"]:
            continue
        need(shape(row["qdisc"]) == shape(initial["qdisc"]), "traffic control changed during run")
        filters = row["filters"]
        need(set(filters) == {"root","1:"} and filters["1:"] == initial["filters"] and
             all(x["parent"] == "1:" for x in filters["root"]) and
             [{k:v for k,v in x.items() if k != "parent"} for x in filters["root"]] == initial["filters"],
             "six directed filters changed during run")
        netem, = [q for q in row["qdisc"] if q["kind"] == "netem"]
        need(netem["drops"] == 0 and (not recorded or netem["packets"] >= recorded[-1]["packets"]),
             "network drop or packet regression")
        recorded.append(dict(start_ns=start, end_ns=end, packets=netem["packets"],
                             in_block=next((i for i,(lo,hi) in enumerate(intervals) if lo <= start <= end <= hi), None)))
    need(any(x["in_block"] is not None for x in recorded), "no live observation inside a measured window")
    return dict(one_way_ns=delay, filters=6, samples=recorded)


def rate_from_releases(rows):
    return len(rows) * 1e9 / (max(r["released_ns"] for r in rows) + 1e9 / check.RATE)


def audit(work, out, build, spec, folder):
    name = spec["attempt_id"]
    archive = folder/"archive"
    data = archive/"data"
    receipt = read(folder/"attempt-receipt.json")
    need(receipt == read(data/"attempt-receipt.json") and receipt["attempt"] == spec and
         receipt["registration_sha256"] == file_sha(out/"registration.json") and
         receipt["build_receipt_sha256"] == spec["build_receipt_sha256"] and
         receipt["host_qdisc_unchanged"] is True, "execution binding")
    need(receipt["status"] == "completed" and receipt["exit_code"] == 0, "execution failed: " + str(receipt["stop_reason"]))
    evidence = data/"evidence"
    if spec["kind"] == "noop":
        need(read(data/"config.json")["network"]["kind"] == "private_netns", "non-private timer control")
        result = check.verify_pair(evidence, spec, file_sha(evidence/"manifest.json"))
    else:
        verify = mod("audit_prime",work/"tester/verify_prime.py")
        result = verify.verify_attempt(out/"references"/(name+".json"), spec, spec["stage"], archive, build)
    need(result["status"] in {"verified","not_admitted"} and not result["qualification"], "technical stop")
    result["storage"] = check.verify_storage(data, read(folder/"passport.json"), receipt, name)
    if spec["kind"] == "owner_get":
        result["traffic"] = check_traffic(data, evidence, spec)
    totals = []
    for i, label in enumerate(spec["order"]):
        block = read(evidence / f"block-{i:03}.json")
        measure = block["measurement"]
        rows = measure["phase"]["attempts"]
        n = len(rows)
        need(n == spec["operations_per_block"] and block["passed"], "incomplete measurement")
        rate = None
        if spec["arm_a"]["generator"] == "linux":
            rate = rate_from_releases(rows)
            if abs(rate/check.RATE - 1) > .01:
                result["status"] = "not_admitted"
                result.setdefault("prime_stops",[]).append(f"block {i} issued rate")
        totals.append(dict(block=i,label=label,n=n,issued_per_second=rate,peak_active=measure["phase"]["peak_active"]))
    result["prime_blocks"] = totals
    return result


def launch(work, scope, start, stop):
    out, plan, reg, seal = checked_plan(work, scope)
    hx = mod("prime", out/"controller.py")
    build = plan["build"]
    budget = plan["budget"]
    need(0 <= start <= stop < len(reg["attempts"]), "row interval")
    for row in reg["attempts"][:start]:
        prior = out/"attempts"/row["attempt_id"]
        need(read(prior/"analysis.json")["status"] == "verified" and
             read(prior/"journal/journal-disposal.json")["journal_removed"], "earlier row not accepted")
    for item in reg["attempts"][start:stop+1]:
        name = item["attempt_id"]
        print("starting", name, utc(), flush=True)
        folder = out/"attempts"/name
        folder.mkdir()
        common = dict(session=build["session"],scope=scope)
        try:
            need(shutil.disk_usage(folder).free >= budget["local_peak_bytes"] + parent.LOCAL_FLOOR,
                 "insufficient local storage")
            save(folder/"passport.json",dict(attempt=item,seal_sha256=file_sha(out/"seal.json"),utc=utc(),
                                             budget=budget,local_free_bytes=shutil.disk_usage(folder).free))
            request = dict(common,action="attempt",attempt=item,build=build,budget=budget,
                           protocol_sha256=compose.PROTOCOL, registration_sha256=seal["registration_sha256"])
            raw = hx.remote_call(folder/"launch", request)
            create_file(folder/"attempt-receipt.json",raw)
            identity = dict(common,area="attempts",key=name)
            exported = hx.local_fetch(folder/"archive",identity)
            report = audit(work,out,build,item,folder)
            save(folder/"analysis.json",report)
            need(file_sha(folder/"archive/data/export-receipt.json") == exported["manifest_sha256"] and
                 file_sha(folder/"archive/evidence.tar.gz") == exported["archive_sha256"],"transfer digest drift")
            cleanup = hx.remote_call(folder/"journal",dict(identity,action="cleanup-journal",
                                                           manifest_sha256=exported["manifest_sha256"]))
            create_file(folder/"journal/journal-disposal.json",cleanup)
            need(load(cleanup)["journal_removed"] is True, "journal cleanup incomplete")
            print("finished",name,report["status"],utc(), flush=True)
            if report["status"] != "verified":
                return 3
        except Exception:
            create_file(folder/"failure.log",traceback.format_exc().encode())
            raise
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=DEFAULT)
    parser.add_argument("--scope", required=True)
    sub = parser.add_subparsers(dest="action",required=True)
    prepare_arg = sub.add_parser("prepare")
    prepare_arg.add_argument("--build", required=True)
    prepare_arg.add_argument("--phase", choices=("calibration","observation","aa"), required=True)
    prepare_arg.add_argument("--admission", type=Path)
    run = sub.add_parser("run")
    run.add_argument("first", type=int)
    run.add_argument("last",type=int)
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    if args.action == "prepare":
        prepare(work,args.scope,args.build,args.phase,args.admission)
        return 0
    return launch(work,args.scope,args.first,args.last)


if __name__ == "__main__":
    sys.exit(main())
