"""Independent offline reader for OD-7 historical and order176e receipts."""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
DOC = Path("docs/testing/imap/0.75")
HISTORY_INDEX = DOC / "od7-local-175d/tables/positions.csv"
POPS = ("all", "F0", "F1", "L2")
CLOCKS = ("schedule", "sdk")
ARMS = ("A", "B")
PHASES = ("warmup", "measurement")
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def import_file(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive_c = import_file("_od7_176e_archived_c", HERE.parent / "order176c/witness.py")
archived_get = import_file("_od7_176e_archived_d", HERE.parent / "order176d/reader.py")
sha, read, write = archived_get.sha, archived_get.read, archived_get.write
need, safe = archived_get.need, archived_get.safe
RATE, LIMIT = archived_get.RATE, archived_get.LIMIT


def nanos_since(earlier, later):
    delta = datetime.fromisoformat(later) - datetime.fromisoformat(earlier)
    ns = ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000
    need(ns > 0, "execution receipt UTC interval is not positive")
    return ns


def nearest_rank(samples):
    need(samples and all(type(x) is int and x > 0 for x in samples), "empty or invalid p99 population")
    rank = (99 * len(samples) + 99) // 100
    return sorted(samples)[rank - 1], rank


def measured_samples(raw):
    for row in raw["phase"]["attempts"]:
        if row["issue"] is None and row["primary"]["issue"] is None and row["primary"]["start_ns"] is not None:
            reply = row["primary"]["reply_ns"]
            sdk = row["primary"]["start_ns"]
            schedule = row["scheduled_ns"]
            yield row["owner_slot"], reply - schedule, reply - sdk


class Ranks:
    def __init__(self):
        self.populations = {a: {p: {c: [] for c in CLOCKS} for p in POPS} for a in ARMS}

    def add(self, arm, raw):
        need(arm in ARMS and raw["passed"] is True, "incomplete phase cannot supply p99")
        count = 0
        for owner, schedule, sdk in measured_samples(raw):
            need(type(owner) is int and 0 <= owner <= 2 and 0 < sdk <= schedule, "invalid response timing")
            for pop in ("all", POPS[owner + 1]):
                self.populations[arm][pop]["schedule"].append(schedule)
                self.populations[arm][pop]["sdk"].append(sdk)
            count += 1
        need(count == raw["phase"]["planned"], "p99 coverage differs from completed measured volume")

    def summarize(self):
        p99, ns, ranks = {}, {}, {}
        for arm, pops in self.populations.items():
            p99[arm], ns[arm], ranks[arm] = {}, {}, {}
            for pop, clocks in pops.items():
                p99[arm][pop], ranks[arm][pop] = {}, {}
                need(len(clocks["schedule"]) == len(clocks["sdk"]), "p99 clock denominators differ")
                ns[arm][pop] = len(clocks["schedule"])
                for clock, samples in clocks.items():
                    p99[arm][pop][clock], ranks[arm][pop][clock] = nearest_rank(samples)
        need(ns["A"] == ns["B"], "asymmetric arm populations")
        return dict(p99_ns=p99, denominator=ns, rank=ranks)


def block_window(raw, arm, index, phase):
    end = raw["window_end_ns"]
    elapsed = raw["phase"]["elapsed_ns"]
    need(type(end) is type(elapsed) is int and 0 <= end <= elapsed, "invalid measured window or drain")
    start = raw["clock"]["start_mono_ns"]
    need(positive_int(start), "missing absolute phase start")
    return dict(block=index, arm=arm, phase=phase, elapsed_ns=elapsed, drain_ns=elapsed - end,
                start_mono_ns=start, drained_mono_ns=start + elapsed,
                window_ns=end, attempted=raw["phase"]["planned"], reaped=len(raw["reaps"]),
                active_at_close=raw["active_at_window_end"])


def verify_storage_samples(rows, final, windows=()):
    # storage-final is padding/cleanup evidence and cannot substitute for in-run monitoring.
    need(bool(rows), "missing observed in-run filesystem samples")
    needed = ("ext4_free_bytes", "tmpfs_free_bytes", "ext4_used_since_start", "ext4_minimum_free", "monotonic_ns")
    stamps = []
    for row in [*rows, final]:
        need(all(type(row[k]) is int and row[k] >= 0 for k in needed), "missing observed filesystem sample")
        need(row["ext4_free_bytes"] >= row["ext4_minimum_free"] >= 64 * 1024**2,
             "observed persistent filesystem fell below required free space")
        stamps.append(row["monotonic_ns"])
    need(stamps[0] > 0 and all(a < b for a, b in zip(stamps[:-1], stamps[1:-1])) and stamps[-2] <= stamps[-1],
         "filesystem monitor sample clock is not chronological")
    if stamps[-2] == stamps[-1]:
        need(all(rows[-1][k] == final[k] for k in needed), "final sample differs at the same timestamp")
    inside_run = [t for t in stamps[:-1] if t < stamps[-1]]
    need(bool(inside_run), "filesystem journal contains only the final sample")
    coverage = []
    for w in windows:
        start, end = w["start_mono_ns"], w["drained_mono_ns"]
        need(inside_run[0] <= start <= end <= stamps[-1], "storage monitor did not bracket a phase")
        observed = sum(start <= t <= end for t in inside_run)
        need(observed or not w["reaped"], "no in-run filesystem sample for an executed phase")
        coverage.append(dict(block=w["block"], phase=w["phase"], samples=observed))
    return coverage


def observed_storage(data, export, previous=None, windows=()):
    rows = [json.loads(row) for row in (data / "resources.jsonl").read_bytes().splitlines()]
    final = read(data / "storage-final.json")
    coverage = verify_storage_samples(rows, final, windows)
    rows.append(final)
    payload = export["files"]
    need(all(type(v["bytes"]) is int and v["bytes"] >= 0 for v in payload.values()), "invalid exported member length")
    return dict(
        raw=sum(v["bytes"] for v in payload.values()),
        temp=final["retained_tmpfs_allocated_bytes"],
        persistent=max(r["ext4_used_since_start"] for r in rows),
        free=min(r["ext4_free_bytes"] for r in rows),
        mem=min(r["tmpfs_free_bytes"] for r in rows),
        raw_exported_bytes=sum(v["bytes"] for v in payload.values()),
        raw_native_bytes=sum(v["bytes"] for k, v in payload.items() if k.startswith("evidence/")),
        maximum_persistent_consumed_bytes=max(r["ext4_used_since_start"] for r in rows),
        minimum_persistent_free_bytes=min(r["ext4_free_bytes"] for r in rows),
        minimum_temporary_free_bytes=min(r["tmpfs_free_bytes"] for r in rows),
        retained_persistent_bytes=final["retained_ext4_allocated_bytes"],
        retained_temporary_bytes=final["retained_tmpfs_allocated_bytes"],
        local_archive_bytes=previous.stat().st_size if previous is not None else None,
        peak_process_memory_bytes=None,
        maximum_temporary_consumed_bytes=None,
        storage_sample_count=len(rows),
        nonfinal_samples_by_phase=coverage,
    )


def compare_prior(ranks, case):
    cross = read(case / "crosscheck.json")
    signed = cross["primary"]["ranks"] if cross["primary"] is not None else None
    independently = cross["independent"]["ranks"]
    role = dict(all="all", F0="follower_slot_0", F1="follower_slot_1")
    clocks = dict(schedule="reply_from_schedule", sdk="reply_from_sdk")
    for arm in ARMS:
        for local, prior in role.items():
            for clock, prior_clock in clocks.items():
                actual = ranks["p99_ns"][arm][local][clock]
                need(actual == independently[arm][prior][prior_clock]
                     and (signed is None or actual == signed[arm][prior][prior_clock]),
                     "p99 differs from historical reports")


def old_attempt(case, spec, technical):
    data = case / "archive/data"
    evidence = data / "evidence"
    manifest = read(evidence / "manifest.json")
    need(sha(evidence / "manifest.json") == technical["native_manifest_sha256"],
         "historical measurement manifest differs")
    export = read(data / "export-receipt.json")
    plan = read(evidence / "plan.json")
    need(len(plan["slots"]) == spec["operations_per_block"], "historical measured plan differs")
    windows = []
    ranks = Ranks()
    for i, arm in enumerate(spec["order"]):
        name = f"block-{i:03}.json"
        need(sha(evidence / name) == manifest["files"][name], "historical measured block digest differs")
        block = read(evidence / name)
        need(block["index"] == i and block["arm"] == arm and block["passed"] is True, "incomplete historic block")
        for p in PHASES:
            raw = block[p]
            size = spec["warmup_operations"] if p == "warmup" else spec["operations_per_block"]
            check_plan = plan | {"slots": plan["slots"][:size]}
            archived_get.phase_outcome(raw, check_plan, archived_get.deadlines(size), require_full=True)
            windows.append(block_window(raw, arm, i, p))
        ranks.add(arm, block["measurement"])
    results = ranks.summarize()
    compare_prior(results, case)
    receipt = read(data / "attempt-receipt.json")
    return dict(attempt=spec["attempt_id"], elapsed_ns=nanos_since(receipt["started_utc"], receipt["finished_utc"]),
                drain_ns=max(w["drain_ns"] for w in windows), windows=windows,
                peaks=observed_storage(data, export, case / "archive/evidence.tar.gz", windows),
                technical_result="PASS", historical_only=True, can_close_position=False,
                status="complete", observed_build=spec["build_receipt_sha256"], **results)


def history(work, register):
    evidence = archive_c.replay(work.resolve(strict=True), register)
    rows = []
    for tech, group in zip(evidence["historical_attempts"], archive_c.STAGES, strict=True):
        stage = work / group
        n = tech["attempt"]
        spec, = [s for s in read(stage / "registration.json")["attempts"] if s["attempt_id"] == n]
        rows.append(old_attempt(stage / "attempts" / n, spec, tech))
        print(n, "integer p99 A/B x all/F0/F1/L2 x 2 clocks", flush=True)
    return dict(technical=evidence, archived_only=True, can_close_position=False, qualification=False, rows=rows)


ISSUE_SCOPE = "order176e-s2-diagnostic"
PIN_FIELDS = {"schema", "position", "matrix_sha256", "source_sha256", "overlay_sha256", "build",
              "config_sha256", "reference_sha256", "registration_sha256", "build_receipt_sha256",
              "authority_sha256", "export_receipt_sha256", "issue_sha256", "stage_registration_sha256"}


def positive_int(n):
    return type(n) is int and n > 0


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def require_pinned(pinned):
    need(set(pinned) == PIN_FIELDS and pinned["schema"] == "od7-176e-reader-v1"
         and isinstance(pinned["position"], str) and pinned["position"]
         and set(pinned["build"]) == {"harness_sha256", "daemon_sha256"}
         and all(is_digest(h) for h in pinned["build"].values())
         and all(is_digest(pinned[k]) for k in PIN_FIELDS if k.endswith("_sha256")),
         "unrecognized external reader pins")


def native_only(obj, label):
    need(not any(k in obj for k in ("actual_io", "dispatch_scope", "observation_source"))
         and obj.get("synthetic", False) is False and obj.get("local_loopback", False) is False
         and obj.get("scope") not in {"local_registered_model", "local_scripted_transitions"}
         and obj.get("network") != "model", f"{label}: model or planned-only evidence")


def verify_transfer(data, pinned):
    """Authorize reading one set of byte-pinned data files. Record no launch or admission."""
    require_pinned(pinned)
    evidence = data / "evidence"
    issue_path = evidence / "order176e-issue.json"
    if not issue_path.is_file():
        for path in (data / "preflight.json", evidence / "preflight.json", evidence / "scope.json", evidence / "run.json"):
            if path.is_file():
                native_only(read(path), path.name)
        raise archived_get.Refused("order176e issue receipt required; legacy archive cannot fill new position")
    issue = read(issue_path)
    native_only(issue, "issue")
    expected = {k: v for k, v in pinned.items() if k not in ("schema", "export_receipt_sha256", "build_receipt_sha256", "stage_registration_sha256")}
    need(issue == (expected | dict(schema_version=1, scope=ISSUE_SCOPE, mode="issued-s2", diagnostic_only=True,
                                 qualification=False, synthetic=False, issued=True, plans=issue["plans"]))
         and issue["issued"] is True and issue["qualification"] is False
         and set(issue["plans"]) == {"measurement_sha256", "warmup_sha256"}
         and all(is_digest(h) for h in issue["plans"].values()), "issued identity or authority differs")
    export_file = data / "export-receipt.json"
    need(sha(export_file) == pinned["export_receipt_sha256"], "transfer export receipt superseded")
    export = read(export_file)
    need(export["schema_version"] == 1 and export["area"] == "attempts" and export["key"] == pinned["position"],
         "transfer does not name this attempt")
    pins = {}
    for rel, item in export["files"].items():
        target = safe(data, rel)
        need(target.is_file() and set(item) == {"bytes", "sha256"} and type(item["bytes"]) is int
             and item["bytes"] == target.stat().st_size, "transfer member size differs")
        pins[rel] = item["sha256"]
    archived_get.verify_hashes(data, pins, {"export-receipt.json"})
    need((data / "order176e-consumed.json").read_bytes() == issue_path.read_bytes(),
         "native issue and consumed marker differ")
    native = read(evidence / "manifest.json")
    subfiles = {n.removeprefix("evidence/"): h for n, h in pins.items()
                if n.startswith("evidence/") and n != "evidence/manifest.json"}
    need(native["schema_version"] == 1 and native["files"] == subfiles, "native manifest mismatch")
    need(pins["config.json"] == pinned["config_sha256"], "configuration bytes differ from issued pin")
    return issue, export


def native_binding(data, pinned, issue, selected):
    plan = selected["doc"]
    binding = plan["binding"]
    pos = binding["position"]
    ref = read(data / "evidence/owners-reference.json")
    need(ref["sha256"] == pinned["reference_sha256"], "native accepted reference differs from issued SHA")
    ref = ref["reference"]
    archived_get.reference_binding(ref, selected, pinned["build"])
    phase = pos["phase"]
    stage = "policy_comparison" if phase == "comparison" else phase
    cfg = read(data / "config.json")
    need(cfg["schema_version"] == 2 and cfg["stage"] == stage and cfg["kind"] == "owner_get"
         and cfg["order"] == pos["block_order"] and cfg["arm_a"] == cfg["arm_b"] == {"generator": "linux", "marked": False}
         and cfg["observation_sensors"] == "off" and cfg["quickack_variant"] == "E"
         and cfg["warmup_operations"] == pos["warmup"] and cfg["operations_per_block"] == pos["measured"]
         and cfg["network"]["kind"] == "private_netns" and cfg["control"]["pacer_cpu"] == 4,
         "issued configuration differs from selected matrix slot")
    evidence = data / "evidence"
    run = read(evidence / "run.json")
    native_only(run, "run")
    need(run["order176b"] == binding and run["diagnostic_only"] is True and run["qualification"] is False
         and run["network_kind"] == "private_netns" and run["paced_in_flight_limit"] == LIMIT and run["rate"] == RATE
         and run["reference_sha256"] == pinned["reference_sha256"] and run["map_sha256"] == MAP
         and all(run[k] == cfg[k] for k in ("stage", "kind", "arm_a", "arm_b", "order", "quickack_variant",
                                           "warmup_operations", "operations_per_block", "observation_sensors")),
         "native run is not bound to the issued position")
    exported = read(evidence / "order176b.json")
    need(exported["binding"] == binding and exported["mapping"] == selected["mapping"]
         and exported["plans"] == plan["plans"] == issue["plans"]
         and exported["diagnostic_only"] is True and exported["qualification"] is False,
         "native ID map, deadlines or separately issued plans differ")
    for p, name in (("warmup", "warmup-plan.json"), ("measurement", "plan.json")):
        need(sha(evidence / name) == plan["plans"][p + "_sha256"] and read(evidence / name) == selected["plans"][p],
             "unexpected plan bytes or cap4 leaked into the separate original warmup")
    return cfg, ref, run


def archived_manifest_get(data, evidence=False):
    base = data / "evidence" if evidence else data
    def get(label):
        path = safe(base, label)
        need(path.is_file() and not path.is_symlink(), f"missing actual receipt: {label}")
        obj = read(path)
        if isinstance(obj, dict):
            native_only(obj, label)
        return obj
    return get


def check_rejected_prefix(raw, plan, due, separate_failure=None):
    """Retain a partial or externally stopped phase after joining its actual dispatcher and reaps."""
    need(raw["passed"] is False and raw["transport"] is None and "request_identities" not in raw,
         "partial phase cannot pass or masquerade as an uninstrumented phase")
    named = raw["phase"]
    attempts = sorted(named["attempts"], key=lambda a: a["id"])
    slots = plan["slots"]
    releases = raw["releases"]
    reaps = raw["reaps"]
    need(named["planned"] == len(slots) == len(due) and len(attempts) <= len(slots)
         and [a["id"] for a in attempts] == [r["id"] for r in releases] == list(range(len(attempts))),
         "partial phase gap, duplicate or wrong plan")
    permitted = {a["id"] for a in attempts if a["permit_ns"] is not None}
    by_id = {r["id"]: r for r in reaps}
    need(set(by_id) == permitted and len(reaps) == len(by_id),
         "partial phase missing a reaped admitted item")
    combined = sorted([(r["sequence"], True, r) for r in releases] + [(r["sequence"], False, r) for r in reaps],
                      key=lambda x: x[0])
    need([v[0] for v in combined] == list(range(len(combined))), "partial dispatch chronology has missing events")
    active = set()
    depth = 0
    denied = []
    issues = []
    for _, release, r in combined:
        i = r["id"]
        a = attempts[i]
        if release:
            if i in permitted:
                need(len(active) < LIMIT, "partial phase exceeded inflight limit")
                depth = max(depth, len(active) + 1)
                active.add(i)
            else:
                need(a["issue"] is not None and a["primary"]["start_ns"] is None and a["primary"]["reply_ns"] is None
                     and a["done_ns"] is None, "refused GET has hidden execution")
                if a["issue"].get("kind") == "in_flight_limit":
                    need(len(active) == a["issue"]["limit"] == LIMIT, "claimed cap not observed during partial phase")
                denied.append(i)
        else:
            need(i in active, "partial phase completion preceded admission")
            active.remove(i)
    need(not active and depth == named["peak_active"], "partial phase did not drain")
    clock = raw["clock"]["start_mono_ns"]
    for a, ticket in zip(attempts, releases, strict=True):
        i = a["id"]
        need(a["scheduled_ns"] == ticket["deadline_mono_ns"] - clock == due[i]
             and due[i] <= ticket["producer_release_ns"] <= ticket["ticket_receive_ns"] <= a["released_ns"],
             "partial phase absolute release differs")
        call = a["primary"]
        if a["issue"] is not None or call["issue"] is not None:
            issues.append(i)
        if i not in permitted:
            continue
        need(a["owner_slot"] == a["endpoint_slot"] == slots[i]["owner"] == slots[i]["endpoint"]
             and a["restore"] is None and "read_key_sha256" not in a,
             "partial phase route, key instrumentation or restoration differs")
        clocks = [a["released_ns"], a["permit_ns"]]
        clocks.extend(x for x in (a.get("worker_start_ns"), a.get("key_ready_ns"), call["start_ns"],
                                  call["reply_ns"], a["done_ns"]) if x is not None)
        clocks.extend((by_id[i]["reaped_ns"], named["elapsed_ns"]))
        need(all(type(t) is int and t >= 0 for t in clocks) and clocks == sorted(clocks),
             "partial phase response clock differs")
        if call["issue"] is None and a["issue"] is None:
            need(a["observed_value_sha256"] == archived_get.VALUE and call["start_ns"] is not None
                 and call["reply_ns"] is not None, "missing successful GET or wrong response")
    terminal = named["first_failure_id"]
    need(terminal is None or terminal in issues, "first failure not represented by raw IDs")
    need(raw["stop_reason"] is not None or terminal is not None or issues or raw["timer"]["error"] is not None
         or (isinstance(separate_failure, str) and separate_failure),
         "partial phase without any recorded stop cause")
    need(raw["timer"]["thread"]["affinity"] == [4], "partial phase timing CPU differs")
    cutoff = raw["window_end_ns"]
    open_count = sum(r["reaped_ns"] > cutoff for r in reaps)
    need(open_count == raw["active_at_window_end"], "partial phase window close and completions differ")
    return dict(planned=len(slots), attempted=len(attempts), admitted=len(permitted), reaped=len(reaps),
                first_failure_id=terminal, failures=issues, nonadmitted=denied, reaped_after_window=open_count,
                stop_reason=raw["stop_reason"], timer_terminal=raw["timer"]["producer_terminal"], separate_failure=separate_failure)


def stamp_check(row, pinned, name):
    native_only(row, name)
    need(row["schema_version"] == 2 and row["reference_sha256"] == pinned["reference_sha256"]
         and row["map_sha256"] == MAP and row["quickack_variant"] == "E", f"{name}: native stamp differs")


def owner_record(raw, label, wanted, pin, ref, plan, roster, history):
    stamp_check(raw, pin, label)
    need(raw["boundary"] == label and type(raw["passed"]) is bool
         and (raw["error"] is None) is raw["passed"] and raw["adapter_variants"] == ["E"] * 3
         and raw["harness_pid"] == roster["parent"]
         and raw["member_pids"] == [r["pid"] for r in roster["members"]],
         f"{label}: stale position or owner boundary outcome")
    expected = {p["block"]["name"]: {"Ok": p["contract"]} for p in wanted}
    if raw["passed"]:
        need(raw["plans"] == expected and set(raw["observation"]) == set(raw["runtime"]) == {"Ok"},
             f"{label}: wrong plan contracts or missing runtime witnesses")
        observed = raw["observation"]["Ok"]
        need(observed["placement"] == plan["placement"] and observed["leader_slot"] == ref["leader_slot"] == 2
             and observed["placement"]["leader"]["term"] == 1 and observed["owners"] == ref["owners"]
             and len(observed["pages"]) == 3, f"{label}: owner map or incarnation differs")
        runtime = raw["runtime"]["Ok"]
        need(runtime == ref["cpu"], f"{label}: runtime CPU differs from native admission")
        for slot, page in enumerate(observed["pages"]):
            sequence = page["sequence"]
            need(type(sequence) is int and sequence >= history[slot] and page["conflicts"] == 0,
                 f"{label}: owner page sequence or conflict")
            history[slot] = sequence
            for role in ("primary", "backup"):
                need(sorted(page[role]) == [j for j, pair in enumerate(ref["owners"]) if pair[role] == slot],
                     f"{label}: owner pages disagree with registered pairs")
    else:
        need(isinstance(raw["error"], str) and raw["error"] and raw["plans"].keys() <= expected.keys(),
             f"{label}: missing real partial cause")
    return raw["passed"]


def verify_launch_binding(data, pinned):
    launched = read(data / "harness-command.json")["argv"]
    need(launched.count("env") == 1, "harness environment separator differs")
    i = launched.index("env")
    need(launched[i + 1] == "-i", "harness did not clear parent environment")
    pairs = [part.split("=", 1) for part in launched[i+2:-6]]
    need(all(len(pair) == 2 for pair in pairs), "non-environment arguments in launch receipt")
    env = dict(pairs)
    need(len(env) == len(pairs) and env.get("HC_OD7_ORDER176B_POSITION") == pinned["position"],
         "native launch position or unique environment differs")
    for field in ("authority", "registration", "issue"):
        key = "HC_OD7_ORDER176E_" + field.upper()
        need(env.get(key + "_SHA256") == pinned[field + "_sha256"] and env.get(key, "").startswith("/"),
             f"native launch {field} digest differs")
    need(env.get("HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG") ==
         env.get("HYDRACACHE_OD7_H4_AX42_CONFIG") and
         env.get("HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG", "").startswith("/") and
         env.get("HC_OD7_STAND_S2_DIR", "").startswith("/"), "native launch config or S2 path differs")


def verify_resource_views(data, selected, run, cfg, complete, expected_test="imap_od7::h4_ax42::order176e::od7_order176e_s2_issued"):
    external = archived_manifest_get(data)
    get = archived_manifest_get(data, evidence=True)
    s2 = archive_c.prior
    stand = {p.relative_to(data).as_posix() for p in (data / "stand-s2").rglob("*") if p.is_file()}
    roster = s2.check_gate(external, stand)
    for name in get("s2-admission.json")["proofs"]:
        need(sha(safe(data, f"s2/{name}")) == sha(safe(data, f"stand-s2/gate/{name}")),
             "native gate disagrees with exported S2 proof")
    s2.check_boundaries({n: safe(data, n).read_bytes() for n in stand if n.endswith(".log")}, external, roster)
    s2.check_placement(external, roster)
    receiver = archive_c.adapter.bridge.clean_modules()[0]
    pair, prime = receiver.private_readers()
    ns = external("namespace.json")
    ns_final = external("namespace-final.json")
    receipt = external("attempt-receipt.json")
    need(ns["interfaces"] == ["lo"] and ns["host_inode"] != ns["private_inode"]
         and ns["private_inode"] == receipt["netns_inode"] == cfg["network"]["namespace_inode"]
         and ns["host_inode"] == cfg["network"]["host_namespace_inode"]
         and ns["uid"] == receipt["uid"] and receipt["host_qdisc_unchanged"] is True
         and receipt["host_qdisc_before"] == receipt["host_qdisc_after"]
         and [r["kind"] for r in ns_final["qdisc"]] == ["noqueue"]
         and isinstance(ns_final["filters"], dict) and ns_final["filters"] == {"root": []}
         and receipt["placement_before"] is receipt["placement_after"] is True,
         "observed namespace, placement or cleanup differs")
    launches = external("harness-command.json")["argv"]
    need(len(launches) >= 6 and launches[-5:] == ["--ignored", "--exact", expected_test, "--nocapture", "--test-threads=1"]
         and re.fullmatch(r"hc2_daemon_process-[a-f0-9]{16}", launches[-6].rsplit("/", 1)[-1]) is not None,
         "issued run did not execute the selected native target")
    method = pair.verify_network_evidence(get, run, selected["doc"]["position"])
    need(method["private_inode"] == ns["private_inode"] and method["host_inode"] == ns["host_inode"]
         and method["effective_emulated_round_trip_ns"] == 199936, "actual namespace or netem path differs")
    request = get("placement-admission.json")
    grid = pair.verify_placement_transfer(data, request, ns, selected["doc"]["position"])
    attestation = pair.grid_attestations(get("placement-threads-admission.json"), "initial CPU attestation")
    final = pair.grid_attestations(get("placement-threads-after.json"), "closing CPU attestation")
    if complete:
        traffic = archive_c.adapter.bridge.base.require_windows(
            data, data / "evidence", {"attempt_id": selected["doc"]["position"], "order": run["order"]})
        need(len(traffic["block_counts"]) == len(run["order"]), "no real network measurement for a block")
    else:
        # A first pre-issue stop can have no measured window. There must still be a real network monitor.
        samples = [json.loads(l) for l in (data / "namespace-traffic.jsonl").read_bytes().splitlines()]
        last = 0
        for sample in samples:
            a = sample["monotonic_before_ns"]
            b = sample["monotonic_after_ns"]
            need(type(a) is type(b) is int and last <= a <= b and "read_error" not in sample,
                 "network monitor chronology differs")
            last = b
        need(bool(samples), "missing actual namespace monitor")
        traffic = None
    return dict(roster=roster, cpu=(prime, grid, attestation, final), traffic=traffic, receipt=receipt)


def verify_preload(preload, measurement_sha, admission_begin):
    need(preload["issue"] is None and type(preload["operations"]) is int and preload["operations"] == 271
         and preload["outside_window"] is True and preload["plan_sha256"] == measurement_sha
         and preload["value_sha256"] == archived_get.VALUE and positive_int(preload["started_mono_ns"])
         and positive_int(preload["finished_mono_ns"]) and positive_int(admission_begin)
         and preload["started_mono_ns"] <= preload["finished_mono_ns"] <= admission_begin,
         "actual preload is incomplete, inside the phase, or bound to another plan")


def observed_cpu(data, states, run, env, pin, measurement_sha=None):
    get = archived_manifest_get(data, evidence=True)
    prime, grid, att, final = env["cpu"]
    admission = get("cpu-admission.json")
    stamp_check(admission, pin, "cpu-admission")
    need(admission["passed"] is True and admission["issue"] is None, "CPU admission failed")
    previous, end = prime.cpu_boundary(admission["boundary"], grid, None, max(att["sampled_mono_ns"]), "CPU admission")
    verify_preload(get("preload.json"), measurement_sha or sha(data / "evidence/plan.json"),
                   admission["boundary"]["read_begin_mono_ns"])
    count = 0
    stopped = []
    for index, phase, raw in states:
        label = f"cpu-block-{index:03}-{phase}.json"
        cur = get(label)
        stamp_check(cur, pin, label)
        need(type(cur["passed"]) is bool and (cur["issue"] is None) is cur["passed"] and cur["block_index"] == index
             and cur["phase"] == phase and cur["generator"] == "linux"
             and cur["clock"] == raw["clock"] and cur["elapsed_ns"] == raw["phase"]["elapsed_ns"]
             and cur["window_end_ns"] == raw["window_end_ns"], "actual CPU sample belongs to another window")
        if not cur["passed"]:
            need(raw["passed"] is False and isinstance(cur["issue"], str) and cur["issue"],
                 "unsubstantiated CPU phase failure")
            stopped.append(dict(block=index, phase=phase, issue=cur["issue"],
                                sha256=sha(data / "evidence" / label)))
            continue
        samples = cur["boundaries"]
        timer = (run["processes"][0]["pid"], raw["timer"]["thread"]["tid"])
        for name in ("before", "window_end", "after"):
            next_rows, end = prime.cpu_boundary(samples[name], grid, timer, end, label)
            for before, after in zip(previous, next_rows):
                prime.counter_delta(before, after, label)
            previous = next_rows
        previous = previous[:3]
        bridged = raw["clock"]
        lo = bridged["bridge_before_ns"] + bridged["start_lead_ns"]
        need(samples["before"]["read_end_mono_ns"] <= bridged["bridge_before_ns"]
             and lo + raw["window_end_ns"] <= samples["window_end"]["read_begin_mono_ns"]
             and lo + raw["phase"]["elapsed_ns"] <= samples["after"]["read_begin_mono_ns"],
             "CPU boundaries fail to bracket the phase")
        count += 1
    need(end <= min(final["sampled_mono_ns"]), "CPU window beyond final incarnation sample")
    return dict(verified=count, failed=stopped)


def end_disposition(verdict, attempt):
    complete = verdict["passed"]
    need(type(complete) is bool and (verdict["error"] is None if complete else
         isinstance(verdict["error"], str) and verdict["error"].strip()), "native verdict without terminal reason")
    external = attempt["stop_reason"]
    need(type(attempt["exit_code"]) is int and attempt["exit_code"] == (0 if complete else 101)
         and attempt["status"] == ("completed" if complete else "failed")
         and (external is None if complete else external is None or
              (isinstance(external, str) and external.strip())), "external execution disposition differs")
    return "complete" if complete else "partial"


def before_issue_first_error(block, fact, warm_ack, warm_cpu):
    need(block["measurement"] is None and block["passed"] is False and isinstance(fact, str) and fact,
         "failed before-issue gate issued measurement or did not record a cause")
    earlier = (f'CPU evidence in warmup: {warm_cpu["issue"]}' if warm_cpu["passed"] is False else
               "QUICKACK did not reconcile with fixed owner GETs and variant" if warm_ack["passed"] is False else None)
    if block["warmup"]["passed"] is True or earlier is not None:
        need(block["issue"] == (earlier or fact), "lost or replaced first failure at before-issue")
    else:
        need(isinstance(block["issue"], str) and block["issue"], "lost earlier failure on rejected gate")
    return dict(first_block_issue=block["issue"], before_issue_error=fact)


def outcome_statistics(complete, measurements):
    return measurements.summarize() if complete else dict(p99_ns=None, denominator=None, rank=None)


def position(data, pinned, frozen):
    issue, export = verify_transfer(data, pinned)
    archived = archived_get.series_inputs(frozen)
    need(pinned["position"] in archived, "issued position absent from frozen matrix")
    selected = archived[pinned["position"]]
    binding = selected["doc"]["binding"]
    need(pinned["matrix_sha256"] == binding["matrix_sha256"]
         and pinned["source_sha256"] == binding["source_sha256"], "issued matrix or source differs")
    config, ref, run = native_binding(data, pinned, issue, selected)
    get = archived_manifest_get(data, evidence=True)
    verdict = get("verdict.json")
    stamp_check(verdict, pinned, "verdict")
    complete = verdict["passed"]
    n = verdict["attempted_blocks"]
    order = config["order"]
    need(type(complete) is bool and type(n) is int and 0 <= n <= len(order)
         and verdict["planned_blocks"] == len(order) and verdict["stage"] == run["stage"]
         and verdict["kind"] == run["kind"] and (verdict["error"] is None) is complete
         and (not complete or n == len(order)), "reported final state masks incomplete work")
    attempt_end = read(data / "attempt-receipt.json")
    need(attempt_end["build_receipt_sha256"] == pinned["build_receipt_sha256"]
         and attempt_end["registration_sha256"] == pinned["stage_registration_sha256"]
         and attempt_end["order176e_registration_sha256"] == pinned["registration_sha256"]
         and attempt_end["attempt"]["attempt_id"] == pinned["position"]
         and all(attempt_end["attempt"][k] == config[k] for k in ("stage", "kind", "arm_a", "arm_b", "order",
                                                                "quickack_variant", "warmup_operations", "operations_per_block"))
         and attempt_end["attempt"]["reference_sha256"] == pinned["reference_sha256"],
         "external receipt scope or build differs")
    disposition = end_disposition(verdict, attempt_end)
    need(sorted((data / "evidence").glob("block-*.json")) ==
         [data / "evidence" / f"block-{j:03}.json" for j in range(n)], "missing block or progressed after stop")
    verify_launch_binding(data, pinned)
    env = verify_resource_views(data, selected, run, config, complete)
    phases = selected["doc"]["blocks"]
    all_phases = [b[p] for b in phases for p in PHASES]
    owner_history = [0, 0, 0]
    plan = selected["plans"]["measurement"]
    placement = plan["placement"]

    def owner(label, items):
        return owner_record(get(f"owners-{label}.json"), label, items, pinned, ref, plan, env["roster"], owner_history)

    for label, items in (("initial", []), ("stable", []), ("before-preload", all_phases)):
        need(owner(label, items), f"native startup boundary {label} failed")
    outcomes = []
    measurements = Ranks()
    windows = []
    actual_work = []
    for i, arm in enumerate(order[:n]):
        expected = phases[i]
        label = f"block-{i:03}"
        phases_here = [expected[p] for p in PHASES]
        block = get(label + ".json")
        need(block["index"] == i and block["arm"] == arm == expected["label"] and block["generator"] == "linux"
             and block["marked"] is False and block["order176b"] == binding and block["server_marks"] is None
             and block["plan_sha256"] == issue["plans"]["measurement_sha256"]
             and block["warmup_plan_sha256"] == issue["plans"]["warmup_sha256"]
             and block["warmup_count"] == config["warmup_operations"] and type(block["passed"]) is bool,
             "block label/order, scope or phase identity differs")
        need(type(block["free_root_bytes"]) is int and type(block["free_evidence_bytes"]) is int and
             block["free_root_bytes"] >= 68 * (1024**2) and
             block["free_evidence_bytes"] >= (len(order)-i)*(config["warmup_operations"]
                 + config["operations_per_block"])*4096 + 8*(1024**2),
             "observed native evidence storage fell below registered floor")
        before = owner(f"{label}-before", phases_here)
        gate = owner(f"{label}-before-issue", [expected["measurement"]])
        fault = get(f"owners-{label}-before-issue.json")["error"]
        if not gate:
            need(i == n - 1 and not complete and block["passed"] is False
                 and block["measurement"] is None and (data / "evidence" / f"cpu-{label}-measurement.json").exists() is False
                 and (data / "evidence" / f"quickack-{label}-measurement.json").exists() is False,
                 "failed before-issue gate issued or advanced measurement")
            if block["warmup"] is not None:
                warm_ack = get(f"quickack-{label}-warmup.json")
                warm_cpu = get(f"cpu-{label}-warmup.json")
                before_issue_first_error(block, fault, warm_ack, warm_cpu)
        if not before:
            need(block["warmup"] is block["measurement"] is None, "failed first boundary performed work")
        progress = {}
        for tag in PHASES:
            raw = block[tag]
            if raw is None:
                need(not complete and block["passed"] is False, "complete block missing a phase")
                progress[tag] = None
                continue
            actual_work.append((i, tag, raw))
            phase_plan = selected["plans"][tag]
            offsets = selected["mapping"]["scheduled_ns" if tag == "measurement" else "warmup_scheduled_ns"]
            ack = get(f"quickack-{label}-{tag}.json")
            if raw["passed"] is True:
                stats = archived_get.phase_outcome(raw, phase_plan, offsets, require_full=True)
                if ack["passed"] is True:
                    archived_get.quickack(ack, pinned["reference_sha256"], stats, phase_plan)
                else:
                    stamp_check(ack, pinned, f"QUICKACK {label}/{tag}")
                    need(not complete and block["passed"] is False and ack["passed"] is False
                         and isinstance(block["issue"], str), "failed QUICKACK does not have a STOP disposition")
                progress[tag] = stats
            else:
                cpu = get(f"cpu-{label}-{tag}.json")
                separate = None
                if cpu["passed"] is False:
                    stamp_check(cpu, pinned, f"CPU {label}/{tag}")
                    separate = f'CPU evidence in {tag}: {cpu["issue"]}'
                    need(isinstance(cpu["issue"], str) and cpu["issue"] and block["issue"] == separate,
                         "separate CPU error does not match the first failure")
                stats = check_rejected_prefix(raw, phase_plan, offsets, separate)
                stamp_check(ack, pinned, f"QUICKACK {label}/{tag}")
                if ack["passed"] is True:
                    need(separate is not None and stats["admitted"] == stats["planned"] and not stats["failures"],
                         "partial phase received unsubstantiated positive full-volume QUICKACK")
                    full = archived_get.phase_outcome(raw | {"passed": True}, phase_plan, offsets, require_full=True)
                    archived_get.quickack(ack, pinned["reference_sha256"], full, phase_plan)
                else:
                    need(ack["passed"] is False, "invalid QUICKACK disposition")
                progress[tag] = stats
            windows.append(block_window(raw, arm, i, tag))
        after = owner(f"{label}-after", phases_here)
        if i < n - 1 or complete:
            need(before and gate and after and block["passed"] is True and block["issue"] is None
                 and block["placement_stable"] is block["write_counters_unchanged"] is True
                 and block["placement"] == {"before": {"Ok": placement}, "after": {"Ok": placement}}
                 and block["server_off"]["Ok"]["unchanged"] is True
                 and block["warmup"]["passed"] is block["measurement"]["passed"] is True,
                 "invalid successful block or progress after technical stop")
            epoch = placement["leader"]["epoch"]
            archive_c.check_readiness(block, epoch)
        if complete:
            measurements.add(arm, block["measurement"])
        outcomes.append(dict(block=i, warmup=progress["warmup"], measurement=progress["measurement"],
                             first_block_issue=block["issue"], before_issue_error=fault,
                             before_accepted=before, measurement_accepted=gate, after_accepted=after))
    final = owner("final", all_phases)
    if complete:
        need(final, "failed final owner boundary prevents complete outcome")
    cpu = observed_cpu(data, actual_work, run, env, pinned, issue["plans"]["measurement_sha256"])
    need(not complete or not cpu["failed"], "successful verdict has a CPU attestation failure")
    peak = observed_storage(data, export, windows=windows)
    statistics = outcome_statistics(complete, measurements)
    return dict(position=pinned["position"], technical_result="PASS" if complete else "STOP",
                status=disposition, blocks_attempted=n, blocks=outcomes,
                elapsed_ns=nanos_since(attempt_end["started_utc"], attempt_end["finished_utc"]),
                drain_ns=max((x["drain_ns"] for x in windows), default=0), windows=windows, peaks=peak,
                cpu_windows=cpu["verified"], cpu_failed_windows=cpu["failed"], final_boundary_accepted=final,
                first_execution_error=verdict["error"], controller_stop_reason=attempt_end["stop_reason"],
                native_manifest_sha256=sha(data / "evidence/manifest.json"),
                export_receipt_sha256=pinned["export_receipt_sha256"],
                actual_issue_sha256=sha(data / "evidence/order176e-issue.json"),
                reader_validated=True, authorization_granted_by_reader=False, qualification=False, **statistics)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    old = commands.add_parser("history")
    old.add_argument("work", type=Path)
    old.add_argument("output", type=Path)
    old.add_argument("--historical-index", type=Path, default=HISTORY_INDEX)
    new = commands.add_parser("position")
    new.add_argument("data", type=Path)
    new.add_argument("pinned", type=Path)
    new.add_argument("frozen", type=Path)
    new.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "history":
        write(args.output, history(args.work, args.historical_index))
    else:
        write(args.output, position(args.data, read(args.pinned), args.frozen))
