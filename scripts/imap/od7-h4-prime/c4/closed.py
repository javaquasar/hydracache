"""Calibrate, register and audit the conditional H4′ C4 diagnostic."""
import argparse
from pathlib import Path
import sys
import types

import fixture_install
import freeze
import reader

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import aa_campaign as aa
import campaign as c
import profile_campaign as profile
from comparison import policy_comparison as compare

SHORT = "calibration"
FULL = "policy_comparison"
SIZES = (128, 4096)
MIB = 1024**2
FOLLOWUP = c.PROTOCOL.with_name("FOLLOWUP.md")


def schedule(scope, stage, digest):
    c.need(c.parent.ID.fullmatch(scope) and stage in (SHORT, FULL), "C4 scope or stage")
    rows = []
    rounds = [[(128, "AB"), (4096, "BA")]]
    if stage == FULL:
        rounds.append([(4096, "AB"), (128, "BA")])
    for n, configs in enumerate(rounds):
        order = "ABBA" if stage == SHORT else ("ABBABAAB", "BAABABBA")[n]
        for size, policies in configs:
            for policy in policies:
                arm = dict(generator="c4", marked=False)
                row = dict(schema_version=2, attempt_id=f"c4-{policy.lower()}-{size}-{n+1}", slot=len(rows),
                           arm_a=arm, arm_b=arm, scope=scope, kind="owner_get", stage=stage, order=order,
                           replicate=n+1, payload_bytes=size, group=f"c4-{size}",
                           operations_per_block=1024 if stage == SHORT else 12288,
                           warmup_operations=271 if stage == SHORT else 1024, quickack_variant=policy,
                           map_sha256=c.MAP, protocol_sha256=c.compose.PROTOCOL, build_receipt_sha256=digest,
                           control=dict(pacer_cpu=4), profile="plain", network=dict(kind="private_netns"), requires_gates=[])
                reader.c4_registration(row, stage)
                rows.append(row)
    return rows


class ClosedCompose:
    PROTOCOL = c.compose.PROTOCOL

    def __init__(self, scope, rows, forecast):
        c.need(rows and rows == schedule(scope, rows[0]["stage"], rows[0]["build_receipt_sha256"]),
               "unregistered C4 roster")
        source = aa.AACompose(scope, rows, forecast).compose().decode("utf8")
        for old, new in (
                ('            stop.wait(1)', '            stop.wait(0.1)'),
                ('spec["stage"] == "aa" and spec["kind"] == "owner_get"',
                 'spec["stage"] in ("calibration", "policy_comparison") and spec["kind"] == "owner_get"'),
                ('spec["stage"] in ("calibration", "observation", "aa")',
                 'spec["stage"] in ("calibration", "policy_comparison")'),
                ('generator in ("linux", "c1")', 'generator == "c4" and spec["payload_bytes"] in (128,4096)'),
                ('"marked": spec["kind"] == "owner_get" and spec["stage"] != "aa"', '"marked": False'),
                ('spec["quickack_variant"] in set("ABCDE")', 'spec["quickack_variant"] in ("A","B")'),
                ('"warmup_operations","operations_per_block")}', '"warmup_operations","operations_per_block","payload_bytes")}'),
                ('config.update(schema_version=2, quickack_variant=attempt["quickack_variant"])',
                 'config.update(schema_version=2, quickack_variant=attempt["quickack_variant"], payload_bytes=attempt["payload_bytes"])'),
                ('and len(obj["plans"]) == 2 * len(spec["order"])',
                 'and obj["payload_bytes"] == spec["payload_bytes"] and len(obj["plans"]) == 2 * len(spec["order"])')):
            source = compare.edit_once(source, old, new)
        self.content = source.replace("A/A ", "C4 ").encode("utf8")
        compile(self.content, "c4_controller.py", "exec")

    def compose(self):
        return self.content


def check_reference(reference, spec, build):
    c.check_reference(reference, spec, build)
    n = reader.c4_registration(spec, spec["stage"])
    c.need(reference["payload_bytes"] == n and len(reference["blocks"]) == 2*len(spec["order"]),
           "C4 reference has wrong size or block count")
    for block in reference["blocks"]:
        dispatch = block["dispatch"]
        c.need(dispatch["payload_bytes"] == n and dispatch["load_source"] == "closed_replenishment"
               and dispatch["mode"] == "closed" and dispatch["limit"] == 4 and dispatch["rate"] is None,
               "C4 registered load differs")


def measure(base, candidate):
    c.need(base["payload_bytes"] == candidate["payload_bytes"] in SIZES, "different C4 sizes")
    out = {}
    for population in ("all", "follower_slot_0", "follower_slot_1"):
        for clock in ("reply_from_schedule", "reply_from_sdk"):
            key = population+"/"+clock
            a = base["six_p99"][population][clock]
            b = candidate["six_p99"][population][clock]
            count = a["count_per_arm"]
            c.need(count == b["count_per_arm"] > 0 and (population != "all" or count == 49152), "C4 population")
            out[key] = {}
            for label in "ab":
                before, after = a[label+"_p99_ns"], b[label+"_p99_ns"]
                c.need(before > 0 and after > 0, "missing C4 rank")
                applied = key == "all/reply_from_schedule"
                out[key][label] = dict(base_ns=before, candidate_ns=after, delta_ns=after-before, count=count,
                                       passed=(20*(after-before) <= before) if applied else None)
    return dict(p99=out, passed=all(v["passed"] for v in out["all/reply_from_schedule"].values()))

def fixture_proof(work, label):
    path = work/("source-"+label)
    build, source, digest = c.check.verify_build(work/("transfer-"+label)/"data")
    plain = c.read(work/"source-plain-01/source-lock.json")
    c.need(c.file_sha(work/"source-plain-01/source-lock.json") == freeze.SOURCE and
           source == c.read(path/"source-lock.json") and source["archive_sha256"] == c.file_sha(path/"source.tar.gz")
           and source["parent_source_lock_sha256"] == freeze.SOURCE
           and source["diagnostic"] == dict(h4_prime_c4=True, protocol_sha256=c.compose.PROTOCOL,
             overlay_sha256=c.file_sha(path/fixture_install.RECEIPT), installer_sha256=c.file_sha(Path(fixture_install.__file__)))
           and build["session"] == (work/"session-c4.txt").read_text().strip(), "wrong diagnostic build")
    delta = {name for name, old in plain["files"].items() if old != source["files"].get(name)}
    receipt = c.read(path/fixture_install.RECEIPT)
    c.need(source["files"].keys() == plain["files"].keys() and delta == set(source["overlays"])
           == set(receipt["input_sha256"]) == set(receipt["output_sha256"]) and len(delta) == 4 and
           all(name.startswith(freeze.SUPPORT) and name.endswith(".rs") and
               plain["files"][name]["sha256"] == receipt["input_sha256"][name] and
               source["files"][name]["sha256"] == receipt["output_sha256"][name] for name in delta),
           "non-fixture changes in C4")
    return digest


def forecasts(rows):
    if not rows:
        return dict(tmpfs_forecast_per_run=512*MIB,
                    budget=dict(ext4_peak_bytes=256*MIB, drain_reserve_bytes=64*MIB, local_peak_bytes=1024*MIB,
                                max_seconds=240, drain_seconds=30))
    c.need(len(rows) == 4 and [(r["payload_bytes"], r["policy"]) for r in rows] ==
           [(128, "A"), (128, "B"), (4096, "B"), (4096, "A")], "C4 requires four short controls")
    # A full attempt has 24 times as many measured GETs. Preload stays at
    # 271 keys per process. Reserve two projected copies plus local recovery.
    raw = max(row["raw_bytes"] for row in rows)
    ext = max(row["storage"]["maximum_ext4_consumed_bytes"] for row in rows)
    tmp = max(row["storage"]["retained_tmpfs_allocated_bytes"] for row in rows)
    budget = dict(ext4_peak_bytes=max(256*MIB, aa.round_up(ext*4)), drain_reserve_bytes=64*MIB,
                  local_peak_bytes=max(1536*MIB, aa.round_up(6*24*raw)), max_seconds=600, drain_seconds=30)
    scratch = max(512*MIB, aa.round_up(2*24*tmp))
    c.parent.validate_budget(budget)
    c.need(all(r["storage"]["minimum_ext4_free_bytes"] >=
               c.parent.FLOOR+budget["ext4_peak_bytes"]+budget["drain_reserve_bytes"] and
               r["storage"]["minimum_tmpfs_free_bytes"] >= c.parent.SCRATCH_FLOOR+scratch for r in rows),
           "C4 forecast exceeds space observed in calibration")
    return dict(tmpfs_forecast_per_run=scratch, budget=budget, measured_peaks=dict(raw=raw, ext4=ext, scratch=tmp))


def runner(work, spec):
    path = Path(c.__file__)
    module = types.ModuleType("closed_campaign")
    module.__file__ = str(path)
    source = path.read_text("utf8")
    source = compare.edit_once(source, '(work/"session.txt").read_text().strip()',
                               '(work/"session-c4.txt").read_text().strip()')
    source = compare.edit_once(source, 'verify = mod("audit_prime",work/"tester/verify_prime.py")',
                               'verify = c4_reader')
    source = compare.edit_once(source,'exported = hx.local_fetch(folder/"archive",identity)',
                               'exported = hx.local_fetch(folder/"archive",identity | '
                               '{"byte_limit": budget["local_peak_bytes"] // 3})')
    source = compare.edit_once(source, '        prior = out/"attempts"/row["attempt_id"]',
                               '        prior = out/"attempts"/row["attempt_id"]\n'
                               '        if (prior/"unissued.json").is_file():\n'
                               '            continue  # Validated in the ordered joint ledger before issue.')
    module.c4_reader = reader
    exec(compile(source, str(path), "exec"), vars(module))
    module.compose = ClosedCompose(spec["scope"], spec["attempts"], spec["forecast"])
    module.check_reference = check_reference
    module.plan_budget = lambda phase, admission: spec["forecast"]["budget"]
    module.roster = lambda scope, digest, phase: schedule(scope, phase, digest)
    inputs = [Path(p.__file__) for p in (fixture_install, reader, freeze, compare, profile, aa)]
    inputs += [Path(__file__), FOLLOWUP, aa.DECISIONS, reader.PRIME]
    module.anchors = lambda p: c.anchors(p) | {"c4/"+f.name:c.file_sha(f) for f in inputs} | {
        "closed-plan.json":c.digest(c.json_bytes(spec))}
    native = module.audit

    def audit(work, out, build, item, folder):
        result = native(work, out, build, item, folder)
        c.need(result["status"] == "verified" and not result.get("prime_stops")
               and result["payload_bytes"] == item["payload_bytes"]
               and all(block["peak_active"] == 4 for block in result["prime_blocks"]), "failed C4 run")
        live = {r["in_block"] for r in result["traffic"]["samples"] if r["in_block"] is not None}
        c.need(live == set(range(len(item["order"]))), "missing live C4 traffic evidence")
        result["cpu_ticks_by_arm"] = profile.cpu_by_arm(result, item)
        c.save(folder/"closed-analysis-seal.json", aa.analysis_seal(
            folder, item, c.file_sha(out/"registration.json"), build["session"], c.digest(c.json_bytes(result)),
            result["export_manifest_sha256"]))
        return result

    module.audit = audit
    return module


def short_digest(work, name, label, build_sha, eligibility):
    plan = c.read(work/name/"closed-plan.json")
    expected = dict(schema_version=1, scope=name, stage=SHORT, label=label, build_receipt_sha256=build_sha,
                    qualification=False, eligibility=eligibility, calibration=None, prior_sha256=None,
                    attempts=schedule(name, SHORT, build_sha), forecast=forecasts([]))
    c.need(plan == expected, "expected separate C4 calibration with the same build and admission")
    obj = summarize(work, plan)
    c.need(obj["completed"] and len(obj["attempts"]) == 4, "incomplete C4 calibration")
    return obj


def plan_for(work, scope, label, stage, calibration):
    c.need(stage in (SHORT, FULL) and (stage == SHORT) == (calibration is None), "wrong C4 phase")
    c.need(c.parent.ID.fullmatch(scope) and c.parent.ID.fullmatch(label) and label.startswith("c4-")
           and (calibration is None or c.parent.ID.fullmatch(calibration)), "wrong C4 labels")
    eligibility = compare.aa_proof(work)
    c.need(eligibility["contrasts"] == [["A","B"]] and eligibility["qualification"] is False
           and eligibility["build_receipt_sha256"] == freeze.BASE and
           eligibility["followup_sha256"] == c.file_sha(FOLLOWUP), "C4 requires both 4/4 A/A")
    build_sha = fixture_proof(work, label)
    prior = None
    if calibration:
        prior = short_digest(work, calibration, label, build_sha, eligibility)
    rows = schedule(scope, stage, build_sha)
    return dict(schema_version=1, scope=scope, stage=stage, label=label, build_receipt_sha256=build_sha,
                qualification=False, eligibility=eligibility, calibration=calibration,
                prior_sha256=c.digest(c.json_bytes(prior)) if prior else None,
                attempts=rows, forecast=forecasts(prior["attempts"] if prior else []))


def verify_plan(work, scope):
    spec = c.read(work/scope/"closed-plan.json")
    c.need(spec["scope"] == scope and spec == plan_for(work, scope, spec["label"], spec["stage"], spec["calibration"]),
           "C4 plan or eligibility changed")
    return spec

def retain(out, row, seal, session):
    folder = out/"attempts"/row["attempt_id"]
    result = c.read(folder/"analysis.json")
    transfer = aa.bound_attempt(folder, row, seal["registration_sha256"], session, result)
    c.need(c.read(folder/"closed-analysis-seal.json") == aa.analysis_seal(
        folder, row, seal["registration_sha256"], session, c.file_sha(folder/"analysis.json"), transfer["manifest_sha256"])
        and result["status"] == "verified" and result["payload_bytes"] == row["payload_bytes"]
        and not result.get("prime_stops"), "C4 analysis changed")
    files = c.read(folder/"archive/data/export-receipt.json")["files"]
    summary = dict(attempt=row["attempt_id"], policy=row["quickack_variant"], payload_bytes=row["payload_bytes"],
                   replicate=row["replicate"], status="verified", measured=sum(b["n"] for b in result["prime_blocks"]),
                   warmup=len(row["order"])*row["warmup_operations"], storage=result["storage"],
                   raw_bytes=sum(x["bytes"] for x in files.values()), analysis_sha256=c.file_sha(folder/"analysis.json"),
                   archive_sha256=transfer["archive_sha256"], export_sha256=transfer["manifest_sha256"],
                   network_samples=len(result["traffic"]["samples"]), cpu_windows=len(result["cpu_windows"]),
                   cpu_ticks=result["cpu_ticks_by_arm"], six_p99=result["six_p99"],
                   drain_ns=[x["measurement"]["drain_ns"] for x in result["blocks"]])
    return result, summary


def unissued(spec, reason):
    return dict(attempt=spec["attempt_id"], status="unissued", payload_bytes=spec["payload_bytes"],
                policy=spec["quickack_variant"], replicate=spec["replicate"], dependency=reason)


def summarize(work, spec, until=None):
    engine = runner(work, spec)
    out, plan, reg, seal = engine.checked_plan(work, spec["scope"])
    c.need(c.read(out/"closed-plan.json") == spec and spec["attempts"] == plan["attempts"]
           and plan["build"]["session"] == (work/"session-c4.txt").read_text().strip()
           and spec["stage"] == plan["phase"] and spec["qualification"] is False, "C4 registration differs")
    rows = reg["attempts"]
    end = len(rows) if until is None else until
    c.need(0 <= end <= len(rows), "wrong C4 prefix")
    attempts, comparisons = [], []
    stopped, two = {}, {}
    previous = None
    for i, row in enumerate(rows[:end]):
        folder = out/"attempts"/row["attempt_id"]
        size = row["payload_bytes"]
        if str(size) in stopped:
            expected = unissued(row, stopped[str(size)])
            c.need({x.name for x in folder.iterdir()} == {"unissued.json"} and
                   c.read(folder/"unissued.json") == expected, "replaced a C4 stop")
            attempts.append(expected)
            continue
        result, record = retain(out, row, seal, plan["build"]["session"])
        if previous is not None:
            compare.chronology(previous, result)
        previous = result
        attempts.append(record)
        if spec["stage"] == SHORT:
            continue
        two[row["quickack_variant"]] = result
        if i % 2:
            c.need(rows[i-1]["payload_bytes"] == size and rows[i-1]["order"] == row["order"] and
                   set(two) == {"A", "B"}, "unmatched C4 policies")
            delta = measure(two["A"], two["B"])
            comparisons.append(dict(payload_bytes=size, replicate=row["replicate"], positions=[i-1,i], **delta))
            if not delta["passed"]:
                stopped[str(size)] = i
            two.clear()
    c.need({x.name for x in (out/"attempts").iterdir()} == {r["attempt_id"] for r in rows[:end]},
           "missing, partial, duplicated or out-of-order C4 attempt")
    return dict(scope=spec["scope"], stage=spec["stage"], qualification=False, completed=end == len(rows),
                seal_sha256=c.file_sha(out/"seal.json"), attempts=attempts, results=comparisons, stopped=stopped)


def run(work, scope, first, last):
    spec = verify_plan(work, scope)
    c.need(0 <= first <= last < len(spec["attempts"]), "C4 ordinal outside plan")
    engine = runner(work, spec)
    for i in range(first, last+1):
        before = summarize(work, spec, i)
        row = spec["attempts"][i]
        size = str(row["payload_bytes"])
        if size in before["stopped"]:
            folder = work/scope/"attempts"/row["attempt_id"]
            folder.mkdir()
            c.save(folder/"unissued.json", unissued(row, before["stopped"][size]))
            print("withheld", row["attempt_id"], flush=True)
        else:
            c.need(engine.launch(work, scope, i, i) == 0, "C4 technical stop")
    after = summarize(work, spec, last+1)
    print("C4 prefix", len(after["attempts"]), "stopped", after["stopped"], flush=True)
    return 3 if after["stopped"] else 0


def inventory(work, spec):
    """Report partial records without granting any subsequent admission."""
    engine = runner(work, spec)
    out, plan, reg, seal = engine.checked_plan(work, spec["scope"])
    session = plan["build"]["session"]
    states = []
    failed = False
    for row in reg["attempts"]:
        folder = out/"attempts"/row["attempt_id"]
        item = dict(attempt=row["attempt_id"], policy=row["quickack_variant"], payload_bytes=row["payload_bytes"])
        if not folder.exists():
            item["status"] = "unissued" if failed else "pending"
        elif (folder/"failure.log").is_file():
            failed = True
            item.update(status="technical_stop", failure_sha256=c.file_sha(folder/"failure.log"))
        elif (folder/"unissued.json").is_file():
            reason = c.read(folder/"unissued.json")
            c.need(reason == unissued(row, reason["dependency"]) and
                   {p.name for p in folder.iterdir()} == {"unissued.json"}, "conflicting C4 dispositions")
            item.update(status="unissued", dependency=reason["dependency"])
        elif (folder/"analysis.json").is_file() and (folder/"journal/journal-disposal.json").is_file():
            _, item = retain(out, row, seal, session)
        else:
            item["status"] = "pending_disposition"
            receipt = folder/"attempt-receipt.json"
            if receipt.is_file() and c.read(receipt)["status"] == "failed":
                item.update(status="technical_stop", receipt_sha256=c.file_sha(receipt))
                failed = True
        states.append(item)
    return dict(scope=spec["scope"], diagnostic_inventory=True, qualification=False, attempts=states)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--work", type=Path, default=c.DEFAULT)
    commands = parser.add_subparsers(dest="action", required=True)
    reg = commands.add_parser("prepare")
    reg.add_argument("--label", required=True)
    reg.add_argument("--stage", choices=(SHORT,FULL), required=True)
    reg.add_argument("--calibration")
    reg.add_argument("--offline", action="store_true")
    launch = commands.add_parser("run")
    launch.add_argument("first", type=int)
    launch.add_argument("last", type=int)
    commands.add_parser("results")
    commands.add_parser("status")
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    scope = args.scope
    c.need(__debug__ and c.parent.ID.fullmatch(scope), "invalid C4 scope")
    if args.action == "prepare":
        spec = plan_for(work, scope, args.label, args.stage, args.calibration)
        engine = runner(work, spec)
        if args.offline:
            sys.stdout.buffer.write(c.json_bytes(spec))
        else:
            out = work/scope
            c.need(not out.exists(), "used C4 scope")
            try:
                engine.prepare(work, scope, args.label, args.stage, None)
            finally:
                if out.is_dir():
                    c.save(out/"closed-plan.json", spec)
        return 0
    if args.action == "run":
        return run(work, scope, args.first, args.last)
    collect = inventory if args.action == "status" else summarize
    sys.stdout.buffer.write(c.json_bytes(collect(work, verify_plan(work, scope))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
