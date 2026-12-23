"""Verify the frozen local §176c trial. This reader cannot issue an attempt."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import tarfile

DOC = Path("docs/testing/imap/0.75")
ROOT = Path("target/od7-pipeline-075")
MATRIX = DOC / "od7-local-176a/tables/matrix.csv"
ORDER = DOC / "od7-local-176/tables/order.csv"
BASE = ROOT / "section-175c/source-s2-175c/source.tar.gz"
SOURCE = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PLAN_SEAL = "32c5070a1b678dbc05cbd0157dbee2633cfeeee7aba1c836741bd16e32b45a17"
OVERLAY = "4a5503d26de21e3883f8a5faf82dc402b45233682969b66ae43568cc0d3b2822"
TRIAL = "eeab8dcae514466250317498cf88a4e1727ad3e7473e2b2723ef68f6f124f2c4"
OLD_REFS = "373c735680b50a9055a537f874eeece55c5b8f1d2c173ad203b157bc1811fd0c"
SCOPE = "local_scripted_transitions"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
ARM = {"generator": "linux", "marked": False}
STAMP = dict(schema_version=2, quickack_variant="E", reference_sha256="scripted-local-input", map_sha256=MAP)
SIM = dict(scope=SCOPE, simulated=True, slots=[0, 1, 2])
WARM = "local control: warmup returned a failed phase"
ISSUE = "local control: before-issue admission rejected"
MEASURE = "local control: measurement returned a failed phase"
AFTER = "local control: after-block admission rejected"
FINAL = "local control: final admission rejected"
CLEANUP = "local control: cleanup failed"
# Faults are specified independently of verdict.json and of the Rust summary.
CONTROLS = {
    "before-issue-late": ("comparison-1-cap4", 2, [ISSUE]),
    "warmup-and-before-issue": ("aa-2-original", 1, [WARM, ISSUE, CLEANUP]),
    "measurement-failure": ("comparison-2-original", 1, [MEASURE]),
    "after-block-failure": ("comparison-2-cap4", 2, [AFTER]),
    "final-failure": ("calibration-1-cap4", 3, [FINAL]),
    "cleanup-failure": ("calibration-1-original", 3, [CLEANUP]),
    "legacy-complete": ("calibration-1-original", 3, []),
    "legacy-before-issue": ("calibration-1-original", 1, [ISSUE]),
}


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique(items):
    result = dict(items)
    need(len(result) == len(items), "duplicate JSON field")
    return result


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def same(a, b, label):
    need(encode(a) == encode(b), label)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def exact_files(path, expected, except_name):
    observed = {}
    for p in path.rglob("*"):
        need(not p.is_symlink(), "linked evidence")
        if p.is_file() and p != path / except_name:
            observed[p.relative_to(path).as_posix()] = sha(p)
    same(observed, expected, f"inventory or hash {path.name}")


def load_case(folder):
    seal = read(folder / "manifest.json")
    exact_files(folder, seal["files"], "manifest.json")
    return {name: read(folder / name) for name in seal["files"]}


TOOLS = {"order176b": ("install.py", "local.rs", "order.rs"), "order176c": ("cycle.rs", "install.py")}
CONTROL = ["79e9175f7575663432608a5af7a86097fc13c6b48f4168f165703c736ce3dc78",
           "acb3b39c326652499fbf5d8b01a376db9a6043bbe0de1e032f8e3ce154cc29a5"]


def check_tools(folder):
    source = Path(__file__).resolve().parent.parent
    expected = {f"{group}/{name}": sha(source / group / name)
                for group, files in TOOLS.items() for name in files}
    exact_files(folder, expected, ".")


def check_control(file, binary):
    hashes = [line.split()[0] for line in file.read_text().splitlines()]
    same(hashes, CONTROL, "control pins")
    need(binary["daemon_sha256"] == hashes[0] and binary["harness_sha256"] != hashes[1], "control mismatch")


def successful_call(folder, stem, test):
    need((folder / f"{stem}.exit").read_text().strip() == "0", "registration exit")
    log = (folder / f"{stem}.log").read_text().splitlines()
    need(log.count("running 1 test") == 1 and log.count(f"test {test} ... ok") == 1
         and sum(s.startswith("test result: ok. 1 passed; 0 failed; 0 ignored;") for s in log) == 1,
         "registration log")


def check_legacy(directory):
    successful_call(directory, "register", "od7_fixed_owners_register")
    successful_call(directory, "admit", "imap_od7::h4_ax42::order176b::tests::od7_order176b_reference_admission")


def build_receipt(stage):
    build = stage / "rust01"
    trial = stage / "trial-01"
    sums = trial / "SHA256SUMS"
    need(sha(sums) == TRIAL, "trial pins")
    raw = sums.read_text(encoding="utf-8").splitlines()
    expected = {line[68:]: line[:64] for line in raw if line[64:68] == "  ./"}
    need(len(expected) == len(raw) == 1125, "invalid trial ledger")
    exact_files(trial, expected, sums.name)
    need(sha(BASE) == SOURCE and sha(build / "od7-order176c.json") == OVERLAY, "source or overlay")
    overlay = read(build / "od7-order176c.json")
    need(overlay["source_sha256"] == SOURCE and overlay["execution_authorized"] is False, "wrong source")
    need(overlay["runner_base_sha256"] == overlay["runner_reverse_expanded_sha256"], "include expansion")
    check_tools(build / "tools")
    binary = {}
    with tarfile.open(build / "binaries.tar.gz") as tar:
        for member in tar:
            need(member.isfile() and member.name in ("hydracache-server", "deps/hc2_daemon_process-c8a73ea1215faf80"),
                 "binary roster")
            key = "daemon_sha256" if member.name == "hydracache-server" else "harness_sha256"
            need(key not in binary, "duplicate binary")
            binary[key] = hashlib.file_digest(tar.extractfile(member), "sha256").hexdigest()
    registration = read(trial / "registration/summary.json")
    same(binary, registration["build"], "registered binaries")
    check_control(stage / "control.sha256", binary)
    need([line.split()[0] for line in (build / "binaries.sha256").read_text().splitlines()]
         == [binary["harness_sha256"], binary["daemon_sha256"]], "build list")
    return dict(source=SOURCE, overlay=OVERLAY, build=binary, phase=overlay["phase"],
                execute=overlay["execute"], includes=overlay["fragments"])


def plans(stage):
    export = stage / "rust01/export"
    need(sha(export / "manifest.json") == PLAN_SEAL, "plan index")
    exact_files(export, read(export / "manifest.json")["files"], "manifest.json")
    positions = read(export / "positions.json")
    need(positions["contract_applications"] == 208 and positions["execution_authorized"] is False, "plan scope")
    mapping = read(export / "order.json")
    values = read(export / "plans.json")
    rows = positions["positions"]
    with MATRIX.open(encoding="utf-8", newline="") as src:
        grid = list(csv.DictReader(src))
    need(len(grid) == len(rows) == len(set(r["position"] for r in rows)) == 14, "position coverage")
    for p, spec in zip(rows, grid, strict=True):
        shape = dict(position=spec["position"], variant=spec["variant"], phase=spec["phase"],
                     traversal=int(spec["traversal"]), block_order=spec["block_order"],
                     warmup=int(spec["warmup"]), measured=int(spec["measured"]))
        same({k: p[k] for k in shape}, shape, "matrix order")
        same(p["binding"], dict(matrix_sha256=sha(MATRIX), ordinal_sha256=sha(ORDER),
             position=shape, source_sha256=SOURCE, schema_version=1, diagnostic_only=True,
             qualification=False), "position binding")
        schedule = mapping["measurement"][p["plans"]["measurement_sha256"]]
        forward, reverse = schedule["original_by_ordinal"], schedule["ordinal_by_original"]
        need(len(forward) == len(reverse) == p["measured"] and
             all(0 <= j < len(forward) and reverse[j] == i for i, j in enumerate(forward)), "ordinal inverse")
        warm = mapping["warmup"][str(p["warmup"])]
        same(warm, schedule["scheduled_ns"][:p["warmup"]], "warmup deadlines")
        p["mapping_sha256"] = digest(dict(measurement=schedule, warmup=warm))
    return {p["position"]: p for p in rows}, values


def native(ref, p, build, legacy):
    need(ref["quickack_variant"] == "E" and ref["map_sha256"] == MAP and ref["leader_slot"] == 2, "map")
    same(ref["build"], build, "binary mismatch")
    same(ref["cpu"], dict(harness="0-7", members=["0-7"] * 3, grid=["1", "2", "3"]), "CPU placement")
    if legacy:
        need("order176b" not in ref, "legacy binding")
    else:
        same(ref["order176b"], p["binding"], "stale binding")
    phases = [b[name] for b in p["blocks"] for name in ("warmup", "measurement")]
    same(ref["blocks"], [x["block"] for x in phases], "registered block sequence")
    same(ref["plans"], {x["block"]["name"]: x["contract"] for x in phases}, "registered schedules")


def check_cycle(files, p, case, placement):
    """Match the independent expected state transitions, including post-block vetoes."""
    pos, stop, faults = CONTROLS.get(case, (p["position"], len(p["blocks"]) - 1, []))
    legacy = case.startswith("legacy-")
    need(pos == p["position"] and (case in CONTROLS or case == pos), "case identity")
    stage = "policy_comparison" if p["phase"] == "comparison" else p["phase"]
    planned = p["plans"].copy()
    if legacy:
        planned["warmup_sha256"] = planned["measurement_sha256"]
    used, events = set(), []

    def take(name):
        used.add(name)
        need(name in files, f"missing {name}")
        return files[name]

    def log(kind, data=None):
        events.append(dict(event=kind, data=data, sequence=len(events)))

    same(take("scope.json"), dict(scope=SCOPE, case=case, legacy=legacy, position=pos,
         diagnostic_only=True, execution_authorized=False, actual_io=False, qualification=False,
         warmup_plan_sha256=planned["warmup_sha256"], measurement_plan_sha256=planned["measurement_sha256"]),
         "plan or scope mismatch")
    run = take("run.json")
    header = dict(kind="owner_get", stage=stage, order=p["block_order"], arm_a=ARM, arm_b=ARM,
                  warmup_operations=p["warmup"], operations_per_block=p["measured"], seed=75007,
                  partitions=271, payload_bytes=128, paced_in_flight_limit=1024, rate=1745.185762579507,
                  observation_sensors="off", network_kind="private_netns", processes=[], **STAMP)
    if legacy:
        need("order176b" not in run, "selected binding in old run")
    else:
        header.update(order176b=p["binding"], diagnostic_only=True, qualification=False)
    same({k: run.get(k) for k in header}, header, "run identity")
    channels = [dict(block=x[k]["block"], contract=x[k]["contract"], plan_sha256=planned[k+"_sha256"])
                for x in p["blocks"] for k in ("warmup", "measurement")]

    def boundary(label, subset, reason=None):
        log("admission", dict(label=label, passed=reason is None, issue=reason, plans=len(subset)))
        same(take(f"owners-{label}.json"), dict(scope=SCOPE, label=label, phases=subset,
             passed=reason is None, issue=reason), "admission " + label)

    def call(i, name, reason=None):
        count = p["warmup" if name == "warmup" else "measured"]
        val = dict(scope=SCOPE, synthetic=True, index=i, phase=name, passed=reason is None, issue=reason,
                   declared_count=count, plan_slot_count=p["measured"] if legacy else count,
                   plan_sha256=planned[name+"_sha256"], generator="linux", sensors="off", pacer_cpu=4)
        same(take(f"owners-block-{i:03}-{name}-poll-successors.json"), val | STAMP, "phase stamp")
        log(name, val)
        return val

    epoch = placement["leader"]["epoch"]
    ready = {"Ok": [dict(status=200, scope=SCOPE, imap=dict(reason="ready", epoch=epoch),
                         consensus=dict(quorum_ok=True, members=3, voters=3, voter_ids=[0, 1, 2], epoch=epoch))] * 3}
    attempted = 0
    for i, block in enumerate(p["blocks"][:stop + 1]):
        name = f"block-{i:03}"
        phases = channels[2*i:2*i+2]
        current = faults if i == stop else []
        boundary(name + "-before", phases)
        log("placement")
        log("write-counters")
        log("readiness")
        warm = call(i, "warmup", WARM if WARM in current else None)
        boundary(name + "-before-issue", phases[1:], ISSUE if ISSUE in current else None)
        if legacy and ISSUE in current:
            break
        log("readiness")
        measured = None
        if ISSUE not in current and WARM not in current:
            measured = call(i, "measurement", MEASURE if MEASURE in current else None)
        log("write-counters")
        log("readiness")
        log("placement")
        data = take(name + ".json")
        issue = next((error for error in current if error in (WARM, ISSUE, MEASURE)), None)
        fields = dict(index=i, arm=block["label"], generator="linux", marked=False, schema_version=1,
                      plan_sha256=planned["measurement_sha256"], warmup_count=p["warmup"],
                      warmup=warm, measurement=measured, issue=issue, passed=issue is None,
                      readiness=dict(before=ready, at_window=ready, after=ready),
                      placement=dict(before={"Ok": placement}, after={"Ok": placement}),
                      server_off={"Ok": dict(enabled=False, scope=SCOPE)}, server_marks=None,
                      write_counters=dict(before={"Ok": [0]*3}, after={"Ok": [0]*3}),
                      placement_stable=True, write_counters_unchanged=True)
        if not legacy:
            fields.update(order176b=p["binding"], warmup_plan_sha256=planned["warmup_sha256"])
        free = {name: data[name] for name in ("free_root_bytes", "free_evidence_bytes")}
        need(free["free_root_bytes"] >= 68 * 2**20 and
             free["free_evidence_bytes"] >= (len(p["blocks"]) - i) * (p["measured"] + p["warmup"]) * 4096 + 8 * 2**20,
             "free space")
        same(data, fields | free, "block content " + name)
        attempted += 1
        boundary(name + "-after", phases, AFTER if AFTER in current else None)

    log("after-placement", SIM)
    for path in ("placement-after.json", "placement-threads-after.json"):
        same(take(path), SIM, "final placement")
    boundary("final", channels, FINAL if FINAL in faults else None)
    clean = CLEANUP not in faults
    log("cleanup", {"passed": clean})
    same(take("cleanup-local.json"), dict(passed=clean, issue=None if clean else CLEANUP, scope=SCOPE),
         "cleanup status")
    same(take("events.json"), events, "event order or phase count")
    error = faults[0] if faults else None
    if not legacy and error in (WARM, ISSUE, MEASURE):
        error = f"diagnostic stopped after incomplete block {stop}"
    same(take("verdict.json"), dict(**STAMP, kind="owner_get", stage=stage, planned_blocks=len(p["blocks"]),
         attempted_blocks=attempted, passed=not faults, error=error, private_roots_retained=True),
         "final verdict or stop")
    need(used == set(files), "unexpected evidence or extra block")
    outcome = dict(case=case, position=pos, legacy=legacy, blocks=attempted, passed=not faults, error=error)
    return dict(**outcome, warmups=sum(e["event"] == "warmup" for e in events),
                measurements=sum(e["event"] == "measurement" for e in events),
                errors=faults, owner_checks=sum(e["event"] == "admission" for e in events),
                last_block_passed=take(f"block-{attempted - 1:03}.json")["passed"])


def validate_admission(reg, name, refpath, accepted):
    directory = reg / "admissions" / name
    need(int((directory / "test.exit").read_text()) == (0 if accepted else 101), "admission exit")
    filename = "owners-reference.json" if accepted else "owners-reference-rejected.json"
    receipt = read(directory / "evidence" / filename)
    need(receipt["sha256"] == sha(refpath), "admission for different input")
    if accepted:
        same(receipt["reference"], read(refpath), "admission witness")
    else:
        need(receipt["error"] == "preregistered build or harness CPU affinity differs", "admission reason")


def replay(stage):
    trial, legacy = stage / "trial-01", stage / "legacy-01"
    reg, cycles = trial / "registration", trial / "cycles"
    build = build_receipt(stage)
    by_name, data = plans(stage)
    need(sha(legacy / "summary.json") == OLD_REFS, "unselected reference index")
    unselected = {x["name"]: x for x in read(legacy / "summary.json")}
    need(len(unselected) == 7, "legacy registrations")
    for group, expected in (("controls", CONTROLS), ("matrix", by_name)):
        need({p.name for p in (cycles / group).iterdir()} == set(expected), "missing or extra position")
    prior = ROOT / "section-176b/registration-01"
    validate_admission(reg, "previous-binary", prior / "aa-2-original/reference.json", False)
    validate_admission(reg, "cpu-only", reg / "bad-cpu.json", False)
    validate_admission(reg, "daemon-only", reg / "bad-daemon.json", False)
    validate_admission(reg, "legacy", reg / "legacy/reference.json", True)
    manifest_rows, matrix, controls = [], [], []
    for index, (name, p) in enumerate(by_name.items(), 1):
        refpath = reg / name / "reference.json"
        ref = read(refpath)
        successful_call(refpath.parent, "test", "od7_fixed_owners_register")
        native(ref, p, build["build"], False)
        validate_admission(reg, name, refpath, True)
        same(read(prior / name / "reference.json") | {"build": build["build"]}, ref, "registration drift")
        if p["variant"] == "original":
            old = "calibration-e-linux" if p["phase"] == "calibration" else f"{p['phase']}-e-linux-{p['traversal']}"
            path = legacy / old / "reference.json"
            check_legacy(path.parent)
            need(sha(path) == unselected[old]["reference_sha256"], "old registrar output")
            same(read(legacy / old / "admission/owners-reference.json"),
                 dict(reference=read(path), sha256=sha(path)), "legacy admission")
            native(read(path), p, build["build"], True)
        folder = cycles / "matrix" / name
        matrix.append(check_cycle(load_case(folder), p, name, data[p["plans"]["measurement_sha256"]]["placement"]))
        record = dict(index=index, identity=p["binding"], build=build["build"], overlay=OVERLAY, plans=p["plans"],
                      both_maps_and_deadlines_sha256=p["mapping_sha256"], reference_sha256=sha(refpath),
                      placement_spec=ref["cpu"], map_sha256=ref["map_sha256"],
                      admission_sha256=sha(reg / "admissions" / name / "evidence/owners-reference.json"),
                      cycle_manifest_sha256=sha(folder / "manifest.json"), actual_io=False,
                      issued=False, qualification=False)
        manifest_rows.append(dict(**record, binding_sha256=digest(record)))
    for case, (pos, _, _) in CONTROLS.items():
        p = by_name[pos]
        controls.append(check_cycle(load_case(cycles / "controls" / case), p, case,
                                    data[p["plans"]["measurement_sha256"]]["placement"]))
    summary = read(cycles / "summary.json")
    for key, items in (("matrix", matrix), ("controls", controls)):
        same(summary[key], [{k: row[k] for k in ("case", "position", "legacy", "blocks", "passed", "error")}
                            for row in items], "cycle summary " + key)
    need(summary["scope"] == SCOPE and summary["diagnostic_only"] is True and
         summary["execution_authorized"] is summary["qualification"] is False, "scope promotion")
    need(summary["matrix_positions"] == len(matrix) == 14 and
         summary["complete_blocks"] == sum(x["blocks"] for x in matrix) == 104, "matrix accounting")
    return dict(result="LOCAL_TRANSITIONS_VERIFIED", scope=SCOPE, actual_io=False,
                execution_authorized=False, issued=False, qualification=False, build=build,
                registration_rows=manifest_rows, matrix=matrix, controls=controls)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    evidence = replay(args.stage)
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(evidence, out, sort_keys=True, indent=2)
        out.write("\n")
    print(evidence["result"], len(evidence["matrix"]), "positions,", len(evidence["controls"]), "controls")
