"""Independent, offline checker for the two §176f calibration archives."""
import argparse
from bisect import bisect_left, insort
from fractions import Fraction
from datetime import datetime
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

HERE = Path(__file__).resolve().parent
ORIGINAL = "calibration-1-original"
CAP4 = "calibration-1-cap4"
ORDER = "ABBA"
MIB = 1024**2
SECOND = 10**9
COLUMNS = ("schedule", "sdk")
POPS = ("all", "F0", "F1", "L2")
PHASES = ("warmup", "measurement")
RUNTIME_MARKER = "OD7_CALIBRATION_RUNTIME multi_thread workers=4"
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"


class Rejected(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def decode(raw):
    def pairs(xs):
        obj = dict(xs)
        require(len(obj) == len(xs), "duplicate JSON member")
        return obj
    return json.loads(raw, object_pairs_hook=pairs)


def read(path):
    return decode(path.read_bytes())


def accepted_report(path, pinned_sha256):
    require(isinstance(pinned_sha256, str) and re.fullmatch(r"[a-f0-9]{64}", pinned_sha256) is not None,
            "accepted report requires an external SHA-256 pin")
    require(path.is_file() and not path.is_symlink(), "accepted report is missing or linked")
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == pinned_sha256, "accepted report differs from the external SHA-256 pin")
    return decode(raw)


def json_write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, sort_keys=True, indent=2)
        f.write("\n")


def sha(path):
    require(path.is_file() and not path.is_symlink(), "missing or linked preserved input")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def utc(raw):
    value = datetime.fromisoformat(raw)
    require(value.utcoffset() is not None, "UTC observation lacks time zone")
    return value


def elapsed_ns(receipt):
    value = utc(receipt["finished_utc"]) - utc(receipt["started_utc"])
    elapsed = ((value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds) * 1_000
    require(elapsed > 0, "controller elapsed time invalid")
    return elapsed


def member_path(root, name):
    rel = PurePosixPath(name)
    require(rel.parts and not rel.is_absolute() and ".." not in rel.parts and name == rel.as_posix()
            and all(":" not in p and "\\" not in p for p in rel.parts), "unsafe member path")
    path = root / name
    require(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink(), "member escapes archive root")
    return path


def raw_transfer(folder, export_sha=None):
    """Check byte-preserved originals and materialized archive members independently."""
    archive = folder / "archive"
    data = archive / "data"
    file = archive / "evidence.tar.gz"
    transfer = read(archive / "verified-transfer.json")
    doc = read(data / "export-receipt.json")
    seal = sha(data / "export-receipt.json")
    require(sha(file) == transfer["archive_sha256"] and seal == transfer["manifest_sha256"]
            and (export_sha is None or export_sha == seal), "transfer or export pin mismatch")
    require(all(doc[k] == transfer[k] for k in ("key", "scope", "session", "area"))
            and transfer["key"] == folder.name and transfer["area"] == "attempts"
            and doc["schema_version"] == 1, "raw transfer identity differs")
    specs = doc["files"]
    require(len(specs) == transfer["files_checked"] and type(transfer["byte_limit"]) is int,
            "transfer file count/limit differs")
    total = sum(v["bytes"] for v in specs.values())
    require(total <= transfer["byte_limit"], "transfer exceeded issued byte bound")
    seen = set()
    with tarfile.open(file, "r|gz") as tar:
        for index, member in enumerate(tar):
            n = member.name
            require(member.isfile() and n not in seen and n in specs.keys() | {"export-receipt.json"}
                    and (n == "export-receipt.json") == (index == 0), "unexpected or repeated TAR member")
            local = member_path(data, n)
            require(local.stat().st_size == member.size, "materialized file size differs")
            with tar.extractfile(member) as content:
                digest = hashlib.file_digest(content, "sha256").hexdigest()
            if n == "export-receipt.json":
                require(digest == seal, "member export receipt differs from extracted bytes")
            else:
                require(type(specs[n]["bytes"]) is int and specs[n] == {"bytes": member.size, "sha256": digest},
                        "TAR member differs from export receipt")
            require(digest == sha(local), "extracted member differs from TAR")
            seen.add(n)
    require(seen == specs.keys() | {"export-receipt.json"} ==
            {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()},
            "transfer member inventory incomplete")
    return transfer, doc, total


def cleanup(folder, transfer, receipt=None):
    journal = folder / "journal"
    path = receipt or journal / "journal-disposal.json"
    if not path.exists():
        return dict(state="pending", removal_confirmed=False)
    raw = read(path)
    removed = raw["private_tmpfs_removed"]
    require(raw["journal_removed"] is True and raw["attempt_id"] == transfer["key"] == folder.name
            and raw["scope"] == transfer["scope"] and raw["session"] == transfer["session"]
            and raw["transfer_manifest_sha256"] == transfer["manifest_sha256"]
            and isinstance(removed, list) and len(removed) == 2 and removed[1] == "tmp"
            and re.fullmatch(r"od7-h4-private-marks-[0-9A-Za-z]{6}", removed[0])
            and (path.parent / "ssh.exit-code").read_text(encoding="utf-8").strip() == "0",
            "cleanup missing, failed, or bound to a different transfer")
    require(utc(raw["utc"]) >= utc(transfer["utc"]), "cleanup receipt precedes verified transfer")
    return dict(state="closed", removal_confirmed=True, receipt_sha256=sha(path))


def rate_offset(i, rate):
    # Rust Duration uses nearest integer nanosecond. Use the exact binary fraction of i/rate.
    x = float(i / rate)
    n, d = x.as_integer_ratio()
    q, remainder = divmod(n * SECOND, d)
    return q + (2 * remainder > d or (2 * remainder == d and q % 2 == 1))


def joined_phase(observation, plan, planned, rate):
    summary = observation["phase"]
    end = observation["window_end_ns"]
    elapsed = summary["elapsed_ns"]
    start = observation["clock"]["start_mono_ns"]
    require(all(type(v) is int for v in (start, end, elapsed)) and 0 <= end <= elapsed,
            "measurement clock differs")
    require(observation["passed"] is True and observation["stop_reason"] is None
            and summary["first_failure_id"] is None and summary["planned"] == planned
            and observation["transport"] is None and "request_identities" not in observation,
            "phase is incomplete or instrumented")
    rows = {r["id"]: r for r in summary["attempts"]}
    release = observation["releases"]
    reaps = observation["reaps"]
    ids = list(range(planned))
    require(len(rows) == len(summary["attempts"]) == len(reaps) == len(release) == planned
            and sorted(rows) == ids and [r["id"] for r in release] == ids
            and sorted(r["id"] for r in reaps) == ids, "missing or duplicate actual operation ID")
    timeline = sorted((r["sequence"], tag, r["id"]) for group, tag in ((release, "get"), (reaps, "reap")) for r in group)
    require([i for i, _, _ in timeline] == list(range(2 * planned)), "discontinuous dispatcher sequence")
    active = set()
    peak = 0
    for _, op, i in timeline:
        if op == "get":
            active.add(i)
            peak = max(peak, len(active))
        else:
            require(i in active, "reap before release")
            active.remove(i)
    require(not active and peak == summary["peak_active"] <= 1024, "controller peak changed or IDs not drained")
    after = {r["id"]: r["reaped_ns"] for r in reaps}
    require(sum(t > end for t in after.values()) == observation["active_at_window_end"], "missing post-window completion")
    timer = observation["timer"]
    require(timer["error"] is None and timer["producer_terminal"] == "completed"
            and timer["thread"]["affinity"] == [4], "absolute Linux timer affinity or result differs")
    samples = []
    actual = []
    for i, r in enumerate(release):
        attempt = rows[i]
        slot = plan["slots"][i]
        rpc = attempt["primary"]
        due = rate_offset(i, rate)
        require(attempt["scheduled_ns"] == r["deadline_mono_ns"] - start == due and
                0 <= due <= r["producer_release_ns"] <= r["ticket_receive_ns"] <= attempt["released_ns"],
                "row and release differ from independent absolute schedule")
        require(slot["id"] == i and slot["operation"] == "get"
                and attempt["owner_slot"] == slot["owner"] == slot["endpoint"] == attempt["endpoint_slot"]
                and attempt["issue"] is rpc["issue"] is attempt["restore"] is None
                and attempt["observed_value_sha256"] == VALUE and "read_key_sha256" not in attempt, "observed GET route or scope differs")
        chain = [attempt[k] for k in ("released_ns", "permit_ns", "worker_start_ns", "key_ready_ns")]
        chain.extend((rpc["start_ns"], rpc["reply_ns"], attempt["done_ns"], after[i], elapsed))
        require(all(type(v) is int for v in chain) and chain == sorted(chain), "GET timing or reap differs")
        owner = slot["owner"]
        samples.append((owner, rpc["reply_ns"] - due, rpc["reply_ns"] - rpc["start_ns"]))
        actual.append((rpc["start_ns"], i, owner))
    ordered = sorted(actual)
    ranks_so_far = []
    inversions = 0
    for timestamp, _, _ in reversed(actual):
        inversions += bisect_left(ranks_so_far, timestamp)
        insort(ranks_so_far, timestamp)
    nominal = Fraction.from_float(rate)
    issued_rate = Fraction(planned*SECOND) / (max(r["released_ns"] for r in rows.values()) + Fraction(SECOND)/nominal)
    within_one_percent = 100*abs(issued_rate - nominal) <= nominal
    def five_plus(order):
        counts = [0, 0, 0]
        prior, streak = None, 0
        for slot in order:
            streak = streak+1 if slot == prior else 1
            if streak >= 5:
                counts[slot] += 1
            prior = slot
        return counts
    return samples, dict(planned=planned, start_mono_ns=start, drain_mono_ns=start+elapsed, drain_ns=elapsed-end,
                         complete=planned, peak=peak, counts=[sum(x[0] == j for x in samples) for j in range(3)],
                         sdk_adjacent_inversions=sum(x[0] > y[0] for x, y in zip(actual, actual[1:])),
                         sdk_ties=planned-len({x[0] for x in actual}), sdk_strict_inversions=inversions,
                         sdk_rank_displaced=sum(item[1] != i for i, item in enumerate(ordered)),
                         schedule_five_plus_by_owner=five_plus([x[2] for x in actual]),
                         sdk_five_plus_by_owner=five_plus([x[2] for x in ordered]),
                         actual_rate_per_second=float(issued_rate), within_one_percent=within_one_percent)


def rank99(values):
    require(bool(values) and all(type(x) is int and x > 0 for x in values), "invalid p99 sample population")
    return sorted(values)[-(-(len(values) * 99) // 100) - 1]


def raw_calibration(data, new=True):
    run = read(data / "evidence/run.json")
    proof = data / "evidence"
    plan = read(proof / "plan.json")
    warm = read(proof / "warmup-plan.json") if new else plan | {"slots": plan["slots"][:271]}
    require(run["order"] == ORDER and run["operations_per_block"] == 1024 and run["warmup_operations"] == 271
            and run["observation_sensors"] == "off" and run["quickack_variant"] == "E"
            and run["network_kind"] == "private_netns" and len(plan["slots"]) == 1024 and len(warm["slots"]) == 271,
            "not a complete short E/Linux calibration")
    rank_rows = {"A": [], "B": []}
    phases = []
    require(len(list(proof.glob("block-*.json"))) == 4, "unexpected block count")
    for i, arm in enumerate(ORDER):
        tag = f"block-{i:03}"
        block = read(proof / f"{tag}.json")
        require(block["index"] == i and block["arm"] == arm and block["passed"] is True
                and block["marked"] is False and block["issue"] is None and block["write_counters_unchanged"] is True,
                "measured block does not match expected arm or outcome")
        if new:
            require(block["plan_sha256"] == sha(proof / "plan.json")
                    and block["warmup_plan_sha256"] == sha(proof / "warmup-plan.json"),
                    "block plan pair changed")
        for field in ("before", "before-issue", "after"):
            own = read(proof / f"owners-{tag}-{field}.json")
            require(own["passed"] is True and own["error"] is None and own["boundary"] == f"{tag}-{field}",
                    "owner boundary missing or failed")
        for p, dispatch in (("warmup", warm), ("measurement", plan)):
            samples, receipt = joined_phase(block[p], dispatch, len(dispatch["slots"]), run["rate"])
            phases.append(dict(block=i, arm=arm, phase=p, **receipt))
            if p == "measurement":
                require(receipt["within_one_percent"], f"measurement {i} did not achieve target pacing ±1%")
                rank_rows[arm].extend(samples)
    p99 = {}
    counts = {}
    for arm, series in rank_rows.items():
        p99[arm], counts[arm] = {}, {}
        for role, slot in zip(POPS, (None, 0, 1, 2), strict=True):
            group = [r for r in series if slot is None or slot == r[0]]
            counts[arm][role] = len(group)
            p99[arm][role] = {clock: rank99([v[i + 1] for v in group]) for i, clock in enumerate(COLUMNS)}
    require(counts["A"] == counts["B"] and counts["A"]["all"] == 2048, "calibration populations differ")
    return phases, p99, counts


def raw_resources(data, phases, raw):
    monitored = [json.loads(x) for x in (data / "resources.jsonl").read_bytes().splitlines()]
    final = read(data / "storage-final.json")
    t_end = final["monotonic_ns"]
    require(type(t_end) is int and t_end > 0 and bool(monitored), "missing monitored resources")
    times = [r["monotonic_ns"] for r in monitored]
    require(all(type(t) is int and 0 < t <= t_end for t in times) and sorted(set(times)) == times,
            "resource sample time is not increasing")
    if times[-1] == t_end:
        require(all(monitored[-1][k] == final[k] for k in ("ext4_free_bytes", "tmpfs_free_bytes",
                    "ext4_used_since_start", "ext4_minimum_free")), "storage final counters disagree")
    in_run = [t for t in times if t < t_end]
    require(bool(in_run), "only final resource sample present")
    coverage = []
    for p in phases:
        a, b = p["start_mono_ns"], p["drain_mono_ns"]
        values = [t for t in in_run if a <= t <= b]
        require(bool(values) and in_run[0] <= a <= b <= t_end, "missing filesystem sample in a completed phase")
        coverage.append(dict(block=p["block"], phase=p["phase"], samples=len(values)))
    rows = monitored + [final]
    before = monitored[0]["ext4_start_free_bytes"]
    for row in rows:
        wanted = ("ext4_free_bytes", "tmpfs_free_bytes", "ext4_used_since_start",
                  "ext4_minimum_free", "ext4_remaining_forecast", "ext4_start_free_bytes")
        require(all(type(row[k]) is int and row[k] >= 0 for k in wanted), "unobserved filesystem counter")
        require(row["ext4_start_free_bytes"] == before and
                row["ext4_used_since_start"] == max(0, before - row["ext4_free_bytes"]) and
                row["ext4_minimum_free"] == 64 * MIB + row["ext4_remaining_forecast"]
                and row["ext4_free_bytes"] >= row["ext4_minimum_free"], "observed disk headroom or baseline drift")
    return dict(raw=raw, temp=final["retained_tmpfs_allocated_bytes"],
                persistent=max(r["ext4_used_since_start"] for r in rows),
                free=min(r["ext4_free_bytes"] for r in rows), mem=min(r["tmpfs_free_bytes"] for r in rows)), coverage


def load_reader():
    path = HERE.parent / "order176e/reader.py"
    spec = spec_from_file_location("_independent_176f_shared_environment", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def eligible_row(pin, transfer, data, p99, ranks, view, disposal):
    require(view["position"] == pin["position"] == transfer["key"]
            and view["technical_result"] == "PASS" and view["status"] == "complete"
            and view["blocks_attempted"] == 4 and view["final_boundary_accepted"] is True
            and view["first_execution_error"] is None and view["qualification"] is False
            and view["reader_validated"] is True and view["authorization_granted_by_reader"] is False
            and view["p99_ns"] == p99 and view["denominator"] == ranks,
            "working reader disagrees with independently joined IDs")
    return disposal["removal_confirmed"] is True


def source_receipts(source, overlay=None, full=False):
    lock = read(source / "source-lock.json")
    fixture = read(source / "fixture.json")
    key = "crates/hydracache-server/tests/support/imap_od7_176e_adapter.rs"
    header = "crates/hydracache-server/tests/support/imap_od7_176e_build_id.rs"
    require(len(lock["files"]) == 1056 and fixture["runtime"] == "multi_thread" and
            fixture["workers"] == 4 and fixture["calibration_order"] == [ORIGINAL, CAP4]
            and fixture["execution_authorized"] is fixture["qualification"] is False
            and fixture["overlay_sha256"] == lock["diagnostic"]["overlay_sha256"]
            and sha(source / "fixture.json") == lock["diagnostic"]["calibration_fixture_sha256"]
            and set(fixture["changed"]) == {key, header}
            and all(fixture["changed"][name] == lock["files"][name]["sha256"] for name in fixture["changed"]),
            "unexpected local calibration source manifest")
    require(overlay is None or fixture["overlay_sha256"] == overlay, "issued runner uses another overlay")
    packed = source / "source.tar.gz"
    require(sha(packed) == lock["archive_sha256"], "packaged source SHA differs from lock")
    if full:
        seen = set()
        with tarfile.open(packed, "r|gz") as source_tar:
            for file in source_tar:
                require(file.isfile() and file.name not in seen and file.name in lock["files"], "source inventory differs")
                value = lock["files"][file.name]
                with source_tar.extractfile(file) as payload:
                    b = payload.read() if file.name == key else None
                    h = hashlib.sha256(b).hexdigest() if b is not None else hashlib.file_digest(payload, "sha256").hexdigest()
                require((value["sha256"], value["bytes"], value["mode"]) == (h, file.size, file.mode), "source member differs")
                if b is not None:
                    require(b.count(RUNTIME_MARKER.encode()) == 1
                            and b.count(b"handle.metrics().num_workers(), 4") == 1
                            and b.count(b"RuntimeFlavor::MultiThread") == 1, "runtime marker not tied to runtime assertions")
                seen.add(file.name)
        require(seen == lock["files"].keys(), "missing source members")
    return dict(lock_sha256=sha(source / "source-lock.json"), fixture_sha256=sha(source / "fixture.json"),
                archive_sha256=lock["archive_sha256"], overlay_sha256=fixture["overlay_sha256"], files=1056,
                runtime="multi_thread", workers=4, status="PASS", authorization_granted_by_reader=False)


def attempt(scope, name, pin_file, frozen, cleanup_file=None, prior_file=None, source=None, prior_sha256=None):
    require(name in (ORIGINAL, CAP4), "only the two short calibrations are in scope")
    prior = None
    if name == CAP4:
        require(prior_file is not None, "cap4 requires first calibration's standalone acceptance report")
        prior = accepted_report(prior_file, prior_sha256)
        require(prior["position"] == ORIGINAL and prior["can_advance"] is True,
                "original has not been accepted")
    else:
        require(prior_file is None and prior_sha256 is None, "unexpected predecessor for original")
    pin = read(pin_file)
    require(pin["position"] == name, "external pin belongs to another position")
    frozen_source = source_receipts(source or scope.parent / "source-01", pin["overlay_sha256"])
    folder = scope / "attempts" / name
    data = folder / "archive/data"
    transfer, seal, raw = raw_transfer(folder, pin["export_receipt_sha256"])
    require(transfer["scope"] == scope.name, "transfer scope differs from registration folder")
    stage = scope / "registration.json"
    reference = scope / "references" / f"{name}.json"
    require(sha(stage) == pin["stage_registration_sha256"] and sha(reference) == pin["reference_sha256"],
            "stage registration or raw reference pin differs")
    stage_registration = read(stage)
    accepted = [x for x in stage_registration["attempts"] if x["attempt_id"] == name]
    require(len(accepted) == 1 and accepted[0]["reference_sha256"] == pin["reference_sha256"]
            and stage_registration["scope"] == transfer["scope"], "missing or duplicate registered calibration")
    issue = read(data / "evidence/order176e-issue.json")
    require((data / "evidence/order176e-issue.json").read_bytes() == (data / "order176e-consumed.json").read_bytes()
            and issue["position"] == name and issue["issued"] is True and issue["synthetic"] is False and
            issue["build"] == pin["build"] and issue["authority_sha256"] == pin["authority_sha256"],
            "issue and one-use marker differ")
    wrapped = read(data / "evidence/owners-reference.json")
    require(wrapped == {"reference": read(reference), "sha256": sha(reference)}, "raw native reference mismatch")
    outer = read(data / "attempt-receipt.json")
    require(outer["attempt"] == accepted[0] and outer["registration_sha256"] == pin["stage_registration_sha256"]
            and outer["build_receipt_sha256"] == pin["build_receipt_sha256"], "controller status does not bind registration")
    reader = load_reader()
    view = reader.position(data, pin, frozen)
    report = dict(position=name, technical_result=view["technical_result"], status=view["status"],
                  scope=transfer["scope"], session=transfer["session"], archive_sha256=transfer["archive_sha256"],
                  transfer_manifest_sha256=transfer["manifest_sha256"], external_pin_sha256=sha(pin_file),
                  stage_registration_sha256=sha(stage), reference_sha256=sha(reference),
                  diagnostic_only=True, qualification=False, authorization_granted_by_reader=False,
                  can_advance=False, build=pin["build"], authority_sha256=pin["authority_sha256"],
                  started_utc=outer["started_utc"], finished_utc=outer["finished_utc"])
    if view["status"] != "complete" or view["technical_result"] != "PASS":
        require(view["p99_ns"] is None, "partial calibration emitted p99")
        return report | dict(reason="technical-stop", working_reader=view, p99_ns=None)
    stdout = (data / "harness.stdout.log").read_text(encoding="utf-8")
    require(stdout.count(RUNTIME_MARKER) == 1, "missing or repeated runtime worker proof")
    raw_phases, p99, ranks = raw_calibration(data)
    peaks, coverage = raw_resources(data, raw_phases, raw)
    duration = elapsed_ns(outer)
    drain = max(row["drain_ns"] for row in raw_phases)
    require(peaks == {k: view["peaks"][k] for k in peaks} and duration == view["elapsed_ns"]
            and drain == view["drain_ns"], "reader resource or measured duration discrepancy")
    s2 = read(data / "stand-s2/gate/roster.json")
    ended = cleanup(folder, transfer, cleanup_file)
    accepted = eligible_row(pin, transfer, data, p99, ranks, view, ended)
    if prior is not None:
        require(prior["scope"] == report["scope"] and prior["session"] == report["session"]
                and prior["build"] == report["build"] and prior["authority_sha256"] == report["authority_sha256"]
                and prior["stage_registration_sha256"] == report["stage_registration_sha256"],
                "original not accepted in this fresh registration")
        require(prior["s2_id"] != s2["id"] and not set(tuple(t) for t in prior["s2_child_incarnations"])
                & {(m["pid"], m["start"]) for m in s2["members"]}, "cap4 reused the original S2 triple")
        require(utc(outer["started_utc"]) >= utc(prior["cleanup_utc"]), "cap4 began before original cleanup")
    return report | dict(
        can_advance=accepted, cleanup=ended, reason="reader-and-cleanup-pass" if accepted else "cleanup-pending",
        calibration_source=frozen_source, observed_runtime_marker=RUNTIME_MARKER, prior_report_sha256=prior_sha256,
        cleanup_utc=read(cleanup_file or folder / "journal/journal-disposal.json")["utc"] if accepted else None,
        s2_id=s2["id"], s2_child_incarnations=[[m["pid"], m["start"]] for m in s2["members"]],
        blocks_attempted=4, elapsed_ns=duration, drain_ns=drain, peaks=peaks, storage_coverage=coverage,
        phases=raw_phases, p99_ns=p99, denominator=ranks,
    )


def round_mib(n):
    return MIB * ((n + MIB - 1) // MIB)


def projection(values):
    require(len(values) == 2, "need two independent actual calibration measurements")
    numeric = ("raw", "temp", "persistent", "free", "mem")
    for item in values:
        require(all(type(item["peaks"][key]) is int and item["peaks"][key] > 0 for key in numeric) and
                type(item["elapsed_ns"]) is int and item["elapsed_ns"] > 0 and
                type(item["drain_ns"]) is int and item["drain_ns"] >= 0,
                "invalid verified calibration time or resource counter")
    timing = [dict(position=o["position"], factor=24, elapsed_ns=o["elapsed_ns"]*24, drain_ns=o["drain_ns"]*24)
              for o in values]
    peek = [v["peaks"] for v in values]
    demand = max(v["raw"] for v in peek) * 24
    tmp = max(1024*MIB, round_mib(30 * max(v["temp"] for v in peek)))
    ext = max(256*MIB, round_mib(48 * max(v["persistent"] for v in peek)))
    room = min(v["free"] for v in peek)
    memory = min(v["mem"] for v in peek)
    limits = dict(whole_time=all(t["elapsed_ns"] <= 600*SECOND for t in timing),
                  drained_in_time=all(t["drain_ns"] <= 30*SECOND for t in timing),
                  archive=3*demand <= 4096*MIB, persistent_headroom=room >= ext + 128*MIB,
                  temporary_headroom=memory >= tmp + 512*MIB)
    return dict(result="technical-pass" if all(limits.values()) else "stop", gates=limits, timing=timing,
                projected_export_bytes=demand, scratch=tmp,
                budget=dict(ext4_peak_bytes=ext, drain_reserve_bytes=64*MIB,
                            local_peak_bytes=max(2048*MIB, min(4096*MIB, round_mib(4*demand))),
                            max_seconds=600, drain_seconds=30),
                observed_min_free_bytes=room, observed_min_tmpfs_free_bytes=memory,
                authorization_granted_by_reader=False, qualification=False)


def forecast(files, report_sha256=()):
    require(len(files) == len(report_sha256) == 2, "forecast requires two external accepted-report SHA-256 pins")
    a, b = (accepted_report(p, h) for p, h in zip(files, report_sha256, strict=True))
    require(a["prior_report_sha256"] is None and b["prior_report_sha256"] == report_sha256[0],
            "cap4 report was accepted against a different original report")
    require((a["position"], b["position"]) == (ORIGINAL, CAP4), "two distinct short calibrations in order required")
    require(all(o["can_advance"] is True and o["technical_result"] == "PASS" and o["status"] == "complete"
                and o["blocks_attempted"] == 4 and o["reason"] == "reader-and-cleanup-pass"
                and o["cleanup"]["removal_confirmed"] is True and o["qualification"] is False for o in (a, b)),
            "forecast requires 2/2 real and cleaned-up positions")
    require(a["s2_id"] != b["s2_id"] and a["archive_sha256"] != b["archive_sha256"]
            and all(a[k] == b[k] for k in ("scope", "session", "build", "authority_sha256", "stage_registration_sha256"))
            and utc(a["cleanup_utc"]) <= utc(b["started_utc"]), "not consecutive fresh S2 calibrations under one authority")
    return projection([a, b]) | {"inputs_sha256": list(report_sha256)}


def selfcheck(root):
    """Exercise exact parsing and arithmetic on authorized local read-only evidence."""
    folder = root / "s2-175c-cal/attempts/calibration-e-linux"
    transfer, seal, raw = raw_transfer(folder)
    data = folder / "archive/data"
    phases, ranks, sizes = raw_calibration(data, new=False)
    peaks, cover = raw_resources(data, phases, raw)
    cleaned = cleanup(folder, transfer)
    require(cleaned["removal_confirmed"], "historical cleanup failed")
    comparison = read(folder / "crosscheck.json")["independent"]["ranks"]
    groups = dict(all="all", F0="follower_slot_0", F1="follower_slot_1")
    clocks = dict(schedule="reply_from_schedule", sdk="reply_from_sdk")
    for arm in ("A", "B"):
        for role, source_name in groups.items():
            for clock, source_clock in clocks.items():
                require(ranks[arm][role][clock] == comparison[arm][source_name][source_clock],
                        "historical p99 differs from earlier independent ranks")
    require(rate_offset(1, 1745.185762579507) == 573005
            and rank99(list(range(1, 101))) == 99 and rank99(list(range(1, 102))) == 100,
            "known rounding cases failed")
    rejected = []
    for case, edit, gate in (
        ("elapsed-by-one-ns", {"elapsed_ns": 25*SECOND + 1}, "whole_time"),
        ("drain-by-one-ns", {"drain_ns": 1_250_000_001}, "drained_in_time"),
        ("tmpfs-short-by-byte", {"peaks": peaks | {"mem": (1024+512)*MIB - 1}}, "temporary_headroom"),
        ("persistent-short-by-byte", {"peaks": peaks | {"free": (256+128)*MIB - 1}}, "persistent_headroom"),
        ("archive-over-maximum", {"peaks": peaks | {"raw": (4096*MIB)//72 + 1}}, "archive"),
    ):
        fixture = dict(position="arithmetic-only", peaks=peaks, elapsed_ns=25*SECOND, drain_ns=1_250_000_000)
        outcome = projection([fixture, fixture | edit])
        require(outcome["result"] == "stop" and outcome["gates"][gate] is False, "threshold failed closed")
        rejected.append(case)
    require(projection([fixture, fixture])["result"] == "technical-pass", "exact budget edge should pass")
    return dict(result="PASS", historical_only=True, position=folder.name, can_advance=False,
                archived_calibration=dict(archive_sha256=transfer["archive_sha256"], member_count=len(seal["files"]),
                                          phases=phases, peaks=peaks, coverage=cover, cleanup=cleaned,
                                          elapsed_ns=elapsed_ns(read(data/"attempt-receipt.json")), p99_ns=ranks,
                                          denominator=sizes),
                negative_arithmetic_examples=rejected, actual_new_calibrations=0, qualification=False)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    view = modes.add_parser("attempt")
    view.add_argument("scope", type=Path)
    view.add_argument("name")
    view.add_argument("pinned", type=Path)
    view.add_argument("frozen", type=Path)
    view.add_argument("output", type=Path)
    view.add_argument("--cleanup", type=Path)
    view.add_argument("--prior", type=Path)
    view.add_argument("--prior-sha256")
    view.add_argument("--source", type=Path)
    projected = modes.add_parser("forecast")
    projected.add_argument("original", type=Path)
    projected.add_argument("cap4", type=Path)
    projected.add_argument("output", type=Path)
    projected.add_argument("--original-sha256", required=True)
    projected.add_argument("--cap4-sha256", required=True)
    test = modes.add_parser("selfcheck")
    test.add_argument("historical", type=Path)
    test.add_argument("output", type=Path)
    local_source = modes.add_parser("source")
    local_source.add_argument("source", type=Path)
    local_source.add_argument("output", type=Path)
    args = cli.parse_args()
    if args.mode == "attempt":
        report = attempt(args.scope, args.name, args.pinned, args.frozen, args.cleanup, args.prior, args.source, args.prior_sha256)
    elif args.mode == "forecast":
        report = forecast((args.original, args.cap4), (args.original_sha256, args.cap4_sha256))
    elif args.mode == "source":
        report = source_receipts(args.source, full=True)
    else:
        report = selfcheck(args.historical)
    json_write(args.output, report)
    print(report.get("position", args.mode), report.get("technical_result", report.get("result", report.get("status"))))
