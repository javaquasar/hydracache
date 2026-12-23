"""Continue only the two untouched B/Linux mirror positions from rpair-01."""

import argparse
import json
from pathlib import Path
import sys
import traceback


SELF = Path(__file__).resolve()
sys.path.insert(0, str(SELF.parents[1]))
import sequence as seq


c = seq.c
need, read, save, sha = seq.need, seq.read, seq.save, seq.sha
ORIGINAL = "rpair-01"
MIRROR = "rmirror-01"
B = "b-linux-both"
D = "d-c1-both"
STOP_PIN = "979ad3fa0641851ee748e8a7101b92bf2163f746e3e1d39ecd22d4815147605b"
FORWARD_PIN = "aa3aa1043f9cfcf4d5502b2d634ce5ab561e868b7172b84e3eabd2d419da39b4"
CONTINUATION_PIN = "b3ed2c578aa749cb948b49e57784a8d855b13a08c2d6ea5a9838724d33a2abeb"
INCIDENT_COPY_PIN = "d25859f5fb7a8852859d93fd469e94f1ffb1907548c7bd66b67432ccbb915090"
EVIDENCE_FILES = {
    "owners-initial.json", "owners-reference.json", "placement-admission.json",
    "placement-threads-admission.json", "retained-server-marks.json", "verdict.json",
}


def pinned_note(name, pin):
    path = seq.PROTOCOL.parent / name
    need(sha(path) == pin, "signed decision changed: " + name)
    return read(path)


def contrast(plain, instrumented, positions, replicate):
    p, spec_p = plain
    ins, spec_i = instrumented
    need(spec_p["profile"] == "plain" and spec_i["profile"] == "instrumented"
         and all(spec["cell"] == B and spec["replicate"] == replicate for spec in (spec_p, spec_i))
         and spec_p["order"] == spec_i["order"] == seq.ORDERS[replicate - 1],
         "mismatched B/Linux P/I")
    arms = {arm: seq.pc.full_comparison(p, ins, spec_p, spec_i, arm * 2) for arm in "AB"}
    return dict(cell=B, replicate=replicate, arms=arms, positions=list(positions))


def passing(comparison):
    return set(comparison["arms"]) == {"A", "B"} and all(
        arm["passed"] is True for arm in comparison["arms"].values()
    )


def timing(receipt):
    begin, end = (c.check.utc_stamp(receipt[name]) for name in ("started_utc", "finished_utc"))
    need(begin <= end, "reversed attempt UTC bounds")
    return begin, end


def gap(a, b):
    delta = timing(b)[0] - timing(a)[1]
    need(delta.days >= 0, "overlapping original or mirror attempts")
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def receipt_path(folder, spec):
    return folder / "attempts" / spec["attempt_id"]


def matched_prefix(plan, handles):
    need(plan["scope"] == ORIGINAL and plan["step"] == "pair"
         and plan["schedule"] == seq.schedule("pair", (B, D)) and sorted(handles) == list(range(8)),
         "original P/I sequence differs")
    for slot, (_, _, home, spec) in handles.items():
        expected = plan["schedule"][slot]
        need(all(spec[name] == value for name, value in expected.items()),
             "original physical attempt identity differs")
        need(home.name == ORIGINAL + "-" + spec["profile"][0], "original physical scope differs")
    for profile in ("plain", "instrumented"):
        folders = {home for _, _, home, spec in handles.values() if spec["profile"] == profile}
        need(len(folders) == 1, "original profile moved")
        home, = folders
        expected = {spec["attempt_id"] for _, _, _, spec in handles.values()
                    if spec["profile"] == profile and spec["slot"] < 3}
        need({p.name for p in (home / "attempts").iterdir()} == expected,
             "original unissued position acquired an attempt or a prefix row vanished")


def stop_evidence(work, handles, note):
    _, _, launch, spec = handles[2]
    folder = receipt_path(launch, spec)
    archive = folder / "archive"
    build = read(launch / "plan.json")["build"]
    raw = read(folder / "attempt-receipt.json")
    transfer = read(archive / "verified-transfer.json")
    pair, prime = seq.reader.private_readers()
    data, files, export_sha = prime.checked_transfer(archive, spec, build["session"])
    native = data / "evidence"
    get, names, _ = pair.manifest_sources(native, files["evidence/manifest.json"]["sha256"])
    reference = launch / "references" / (spec["attempt_id"] + ".json")
    ref = read(reference)
    need(sha(reference) == spec["reference_sha256"] and ref["leader_slot"] == 2,
         "unexpected original D/C1 reference")
    need(set(names) == EVIDENCE_FILES
         and {p.name for p in native.iterdir()} == EVIDENCE_FILES | {"manifest.json"}
         and not (folder / "analysis.json").exists(), "failed D/C1 issued a measurement or warmup")
    need(get("owners-reference.json") == {"reference": ref, "sha256": spec["reference_sha256"]},
         "failed D/C1 used another reference")
    verdict = get("verdict.json")
    initial = get("owners-initial.json")
    obs = initial["observation"]["Ok"]
    mark = get("retained-server-marks.json")
    need(verdict["attempted_blocks"] == 0 and verdict["planned_blocks"] == 8
         and verdict["passed"] is initial["passed"] is False
         and initial["boundary"] == "initial" and initial["plans"] == {} and obs["leader_slot"] == 0
         and initial["error"] == verdict["error"] and initial["error"].startswith("different leader slot: expected 2, observed 0 (")
         and mark["rows"] == [] and mark["epoch"] == 0
         and len(obs["owners"]) == 271 and obs["owners"] == ref["owners"],
         "D/C1 stop was not the documented zero-work leader mismatch")
    stamp = {key: spec[key] for key in ("schema_version", "reference_sha256", "map_sha256", "quickack_variant")}
    roster = {name: ref["roster"][name] for name in ("ports", "identities")}
    owners = [{role: row[role] for role in ("primary", "backup")} for row in obs["owners"]]
    observed_map = pair.compact_sha(["od7-fixed-owners-v1", roster, obs["leader_slot"], owners])
    need(observed_map != stamp["map_sha256"], "leader change did not alter the owner-map stamp")
    pair.verify_fixed_stamp(verdict, stamp, "retained D/C1 verdict")
    pair.verify_fixed_stamp(initial, dict(stamp, map_sha256=observed_map), "retained D/C1 observation")
    need(raw == read(data / "attempt-receipt.json") and raw["attempt"] == spec
         and raw["status"] == "failed" and raw["exit_code"] == 101
         and raw["placement_before"] is True and raw["placement_after"] is False
         and raw["host_qdisc_unchanged"] is True and raw["host_qdisc_before"] == raw["host_qdisc_after"],
         "original failed execution receipt changed")
    passport = read(folder / "passport.json")
    launch_record = read(folder / "launch/remote-command.json")
    request = launch_record["request"]
    registration_sha = sha(launch / "registration.json")
    need(raw["registration_sha256"] == request["registration_sha256"] == registration_sha
         and passport["attempt"] == request["attempt"] == spec
         and passport["seal_sha256"] == sha(launch / "seal.json")
         and request["build"] == build and request["session"] == build["session"]
         and request["scope"] == raw["scope"] == spec["scope"]
         and request["protocol_sha256"] == seq.PIN
         and request["budget"] == read(launch / "plan.json")["budget"] == passport["budget"]
         and launch_record["controller_sha256"] == sha(launch / "controller.py"),
         "unbound original D/C1 launch")
    disposition_path = work / "held-02/journal-disposal.json"
    disposal = read(disposition_path)
    need(disposal["scope"] == spec["scope"] and disposal["attempt_id"] == spec["attempt_id"]
         and disposal["session"] == build["session"] == transfer["session"]
         and disposal["journal_removed"] is True and disposal["transfer_manifest_sha256"] == export_sha
         and c.check.utc_stamp(disposal["utc"]) >= timing(raw)[1],
         "missing authenticated journal disposition for D/C1")
    computed = dict(archive_sha256=transfer["archive_sha256"], attempt=spec["attempt_id"],
                    attempt_receipt_sha256=sha(folder / "attempt-receipt.json"), blocks=0,
                    cause="initial_leader_mismatch", cell=D, closed=[2, 3, 4, 5], exit_code=101,
                    expected_leader=ref["leader_slot"], expected_map_sha256=ref["map_sha256"],
                    export_files=len(files), export_sha256=export_sha, forward_slots=[0, 1],
                    host_qdisc_unchanged=True, initial_sha256=sha(native / "owners-initial.json"),
                    matching_primary_backup_pairs=len(obs["owners"]), measurement=0,
                    observed_leader=obs["leader_slot"], observed_map_sha256=observed_map,
                    physical_scope=spec["scope"], planned_blocks=verdict["planned_blocks"], qualification=False,
                    registration_sha256=sha(work / ORIGINAL / "registered.json"), remaining=[6, 7],
                    scope=ORIGINAL, slot=2, status="stopped_before_warmup",
                    unissued=[dict({name: seq_spec[name] for name in ("attempt_id", "cell", "profile", "replicate", "slot")},
                                   reason="same_cell_closed" if slot <= 5 else "independent_registration_required")
                              for slot, (_, _, _, seq_spec) in sorted(handles.items()) if slot >= 3],
                    verdict_sha256=sha(native / "verdict.json"), warmup=0)
    need(note == computed, "signed placement stop and original evidence disagree")
    return raw, dict(computed, journal_sha256=sha(disposition_path), native_registration_sha256=registration_sha,
                     failure_sha256=sha(folder / "failure.log"))


def read_current(work):
    plan, handles = seq.opened(work, ORIGINAL)
    matched_prefix(plan, handles)
    pinned_forward = pinned_note("forward-pair.json", FORWARD_PIN)
    summaries, reports, clocks = [], [], []
    for slot in (0, 1):
        _, _, home, spec = handles[slot]
        folder = receipt_path(home, spec)
        report, summary = seq.extract(folder, spec)
        need(summary["status"] == "verified", "original forward B/Linux did not pass")
        reports.append((report, spec))
        summaries.append(summary)
        clocks.append(read(folder / "attempt-receipt.json"))
    forward = contrast(*reports, (0, 1), 1)
    need(passing(forward) and pinned_forward == dict(scope=ORIGINAL, complete=False, qualification=False,
                                                   rows=summaries, comparisons=[forward]),
         "original forward comparison changed")
    original_stop, stop = stop_evidence(work, handles, pinned_note("placement-stop.json", STOP_PIN))
    gaps = dict(forward_between_processes_us=gap(clocks[0], clocks[1]),
                forward_to_placement_stop_us=gap(clocks[1], original_stop))
    return plan, handles, summaries, forward, original_stop, clocks[1], stop, gaps


def revised_specs(old, handles):
    profiles, roster = {}, []
    for local, original_slot in enumerate((6, 7)):
        _, _, home, bound = handles[original_slot]
        profile = bound["profile"]
        launch = MIRROR + "-" + profile[0]
        before = {key: value for key, value in bound.items() if key != "reference_sha256"}
        spec = dict(before, scope=launch, slot=local)
        seq.reader.validate_spec(spec, "observation")
        profiles[profile] = dict(old["profiles"][profile], scope=launch, attempts=[spec])
        roster.append(dict(logical_slot=original_slot, local_slot=local, profile_index=0,
                           profile=profile, historical_scope=bound["scope"], scope=launch,
                           cell=bound["cell"], replicate=bound["replicate"], attempt_id=bound["attempt_id"],
                           reference_sha256=bound["reference_sha256"]))
    return profiles, roster


def checked_copies(work, handles):
    directory = work / "preservation"
    names = ("06-incident.json", "nas-06-incident.json", "restored-06-incident.json")
    packed, copy, restored = (read(directory / name) for name in names)
    original = packed["archive"]
    need(original["sha256"] == copy["sha256"] == restored["sha256"] == INCIDENT_COPY_PIN
         and original["file"] == copy["file"] == restored["package"] == "06-incident.zip"
         and original["bytes"] == copy["bytes"] and original["files"] == restored["files"]
         and copy["readback"] is True, "incident preservation records disagree")
    expected = []
    for slot in (0, 1, 2):
        _, _, home, spec = handles[slot]
        transfer = read(receipt_path(home, spec) / "archive/verified-transfer.json")
        expected.append(dict({name: transfer[name] for name in
                              ("archive_sha256", "area", "key", "scope", "manifest_sha256")},
                             files=transfer["files_checked"]))
    for recovered in (packed["transfers"], restored["transfers"]):
        need(len(recovered) == len(expected) and all(transfer in recovered for transfer in expected),
             "incident preservation is missing an original transfer")
    return {name: sha(directory / name) for name in names}


def make(work, scope):
    need(scope == MIRROR, "only rpair-01 to rmirror-01 is authorized")
    need(sha(seq.PROTOCOL.parent / "CONTINUATION.md") == CONTINUATION_PIN, "continuation protocol changed")
    old, handles, forward, comparison, stop_clock, forward_clock, stop, gaps = read_current(work)
    profiles, roster = revised_specs(old, handles)
    local_pin = seq.check_local(work)
    need(old["local_sha256"] == local_pin, "local admission differs")
    forward = [dict(row, scope=spec["scope"], registration_sha256=sha(home / "registration.json"))
               for row, (_, _, home, spec) in zip(forward, (handles[0], handles[1]), strict=True)]
    return dict(scope=MIRROR, previous=ORIGINAL, step="pair", qualification=False,
                program_sha256=sha(SELF), local_sha256=local_pin, protocol_sha256=seq.PIN,
                schedule=roster, profiles=profiles, original_rows=forward, original_comparison=comparison,
                placement_stop=stop, placement_stop_sha256=STOP_PIN, forward_note_sha256=FORWARD_PIN,
                continuation_sha256=CONTINUATION_PIN, incident_copies=checked_copies(work, handles),
                elapsed=gaps, original_stop_clock={name: stop_clock[name] for name in ("started_utc", "finished_utc")},
                original_forward_clock={name: forward_clock[name] for name in ("started_utc", "finished_utc")},
                original_profile_seals={name: sha(work / p["scope"] / "seal.json") for name, p in old["profiles"].items()},
                original_sequence_sha256=sha(work / ORIGINAL / "sequence.json"))


def launcher(plan, profile):
    active = seq.runner(plan["profiles"][profile])
    anchors = active.anchors
    extra = {"repeat_mirror_program": plan["program_sha256"],
             "repeat_mirror_plan": c.digest(c.json_bytes(plan))}
    active.anchors = lambda work: anchors(work) | extra
    return active


def registered_record(work, plan):
    out = work / plan["scope"]
    return dict(plan_sha256=sha(out / "sequence.json"), profiles={
        name: sha(work / profile["scope"] / "seal.json") for name, profile in plan["profiles"].items()
    })


def checked_profiles(work, plan):
    handles = []
    for row in plan["schedule"]:
        profile = plan["profiles"][row["profile"]]
        active = launcher(plan, row["profile"])
        home, meta, registration, seal = active.checked_plan(work, row["scope"])
        specs = registration["attempts"]
        need(meta["build"] == read(work / ("transfer-" + profile["label"]) / "data/build-receipt.json")
             and meta["phase"] == "observation" and registration["budget"] == profile["budget"]
             and len(specs) == 1 and specs[0] == dict(profile["attempts"][0], reference_sha256=row["reference_sha256"])
             and seal["registration_sha256"] == sha(home / "registration.json"), "mirror registration differs")
        spec, = specs
        name = spec["attempt_id"] + ".json"
        before = work / row["historical_scope"] / "references" / name
        after = home / "references" / name
        need(sha(after) == sha(before) == row["reference_sha256"] and after.read_bytes() == before.read_bytes(),
             "mirror changed a preregistered window, key, plan digest or order")
        handles.append((active, home, spec))
    return handles


def prepare(work, plan):
    need(plan == make(work, MIRROR), "mirror preparation needs the original signed stop and forward result")
    out = work / MIRROR
    out.mkdir()
    save(out / "sequence.json", plan)
    for row in plan["schedule"]:
        profile = plan["profiles"][row["profile"]]
        active = launcher(plan, row["profile"])
        active.prepare(work, profile["scope"], profile["label"], profile["phase"], None)
        active.checked_plan(work, profile["scope"])
    checked_profiles(work, plan)
    save(out / "registered.json", registered_record(work, plan))


def opened(work, scope):
    need(scope == MIRROR, "invalid mirror scope")
    out = work / MIRROR
    need(out.is_dir() and out.resolve() == out, "mirror output redirects")
    plan = read(out / "sequence.json")
    need(plan == make(work, scope), "mirror plan changed")
    need(read(out / "registered.json") == registered_record(work, plan), "mirror registration changed")
    return out, plan, checked_profiles(work, plan)


def unchanged(work, out, plan):
    need(plan == make(work, MIRROR) and read(out / "sequence.json") == plan
         and read(out / "registered.json") == registered_record(work, plan),
         "mirror anchors changed")


def technical_record(folder, spec, logical_slot, log):
    paths = {}
    if folder.is_dir():
        need(folder.resolve() == folder, "mirror attempt redirects")
        for path in sorted(folder.rglob("*")):
            need(not path.is_symlink() and (path.is_dir() or path.is_file()), "invalid mirror attempt output")
            if path.is_file():
                paths[path.relative_to(folder).as_posix()] = sha(path)
    return dict(attempt=spec["attempt_id"], cell=spec["cell"], profile=spec["profile"],
                replicate=spec["replicate"], slot=logical_slot, local_slot=spec["slot"],
                scope=spec["scope"], status="technical_stop", error_sha256=sha(log),
                attempt_directory=folder.is_dir(), preserved=paths, qualification=False)


def historical_rows(plan):
    rows = [dict(row, scope=ORIGINAL + "-" + row["profile"][0]) for row in plan["original_rows"]]
    rows.append(dict(plan["placement_stop"], profile="plain", replicate=1))
    for row in plan["placement_stop"]["unissued"][:3]:
        rows.append(dict(row, attempt=row["attempt_id"], status="unissued",
                         scope=ORIGINAL + "-" + row["profile"][0], qualification=False))
    return rows


def reissued_row(row, spec, entry, registered):
    need(spec["slot"] == row["local_slot"] == entry["slot"]
         and entry["attempt"] == row["attempt_id"] == spec["attempt_id"]
         and spec["scope"] == row["scope"] and spec["replicate"] == 2, "wrong mirror row")
    return dict(entry, scope=spec["scope"], local_slot=spec["slot"], slot=row["logical_slot"],
                historical_scope=row["historical_scope"], registration_sha256=registered)


def evaluate(work, out, plan, handles, issue=False):
    rows = historical_rows(plan)
    comparisons = [plan["original_comparison"]]
    blocked = {D: "initial_leader_mismatch_slot_2"}
    elapsed = dict(plan["elapsed"])
    previous = plan["original_stop_clock"]
    fault_path, fault_log = out / "technical-stop.json", out / "technical-error.log"
    fault = read(fault_path) if fault_path.is_file() else None
    if fault:
        need(not issue and fault["slot"] in (6, 7), "invalid recorded mirror stop")
    reports = {}
    for row, (active, home, spec) in zip(plan["schedule"], handles, strict=True):
        folder = receipt_path(home, spec)
        registered = sha(home / "registration.json")
        logical = row["logical_slot"]
        expected = set()
        if B in blocked:
            decision = reissued_row(row, spec, seq.skipped(spec, blocked[B]), registered)
            if issue:
                folder.mkdir()
                save(folder / "unissued.json", decision)
            need({item.name for item in folder.iterdir()} == {"unissued.json"}
                 and read(folder / "unissued.json") == decision, "withheld mirror attempt was replaced")
            expected.add(spec["attempt_id"])
            rows.append(decision)
        elif fault and fault["slot"] == logical:
            need(technical_record(folder, spec, logical, fault_log) == fault, "mirror technical artifacts changed")
            if fault["attempt_directory"]:
                expected.add(spec["attempt_id"])
            blocked[B] = "technical_stop_slot_" + str(logical)
            rows.append(fault)
        else:
            try:
                if issue:
                    need(not any((home / "attempts").iterdir()), "unexpected mirror attempt directory before launch")
                    unchanged(work, out, plan)
                    active.registered_slot = row["profile_index"]
                    code = active.launch(work, home.name, row["profile_index"], row["profile_index"])
                    need(code in {0, 3}, "unexpected mirror native exit status")
                    save(folder / "repeat-seal.json", seq.bind_attempt(folder, spec))
                report, summary = seq.extract(folder, spec)
                live = read(folder / "attempt-receipt.json")
                passport = read(folder / "passport.json")
                need(passport["attempt"] == spec and passport["seal_sha256"] == sha(home / "seal.json")
                     and report["started_utc"] == live["started_utc"] and report["finished_utc"] == live["finished_utc"],
                     "mirror analysis or passport detached from execution")
                delta = gap(previous, live)
                # The native exit reflects the primary audit. extract() can further
                # withhold B/Linux if the archived positive tail control is too small.
                if issue:
                    need(code == (0 if report["status"] == "verified" else 3),
                         "mirror native status differs from the accepted analysis")
            except Exception:
                if not issue:
                    raise
                c.create_file(fault_log, traceback.format_exc().encode())
                fault = technical_record(folder, spec, logical, fault_log)
                save(fault_path, fault)
                if fault["attempt_directory"]:
                    expected.add(spec["attempt_id"])
                blocked[B] = "technical_stop_slot_" + str(logical)
                rows.append(fault)
            else:
                elapsed["placement_stop_to_mirror_us" if logical == 6 else "mirror_between_processes_us"] = delta
                if logical == 6:
                    elapsed["between_forward_and_reverse_us"] = gap(plan["original_forward_clock"], live)
                previous = live
                reports[row["profile"]] = (report, spec)
                rows.append(reissued_row(row, spec, summary, registered))
                expected.add(spec["attempt_id"])
                if summary["status"] != "verified":
                    blocked[B] = "failed_control_slot_" + str(logical)
        need({p.name for p in (home / "attempts").iterdir()} == expected, "mirror sequence directory drift")
    if B not in blocked:
        result = contrast(reports["plain"], reports["instrumented"], (6, 7), 2)
        comparisons.append(result)
        if not passing(result):
            blocked[B] = "reverse_profile_effect"
    need([row["slot"] for row in rows] == list(range(8)), "missing historical or mirror disposition")
    return dict(scope=MIRROR, step="pair", previous=ORIGINAL, complete=True, rows=rows,
                blocked=blocked, comparisons=comparisons, eligible=[] if B in blocked else [B],
                placement_stop_sha256=STOP_PIN, forward_note_sha256=FORWARD_PIN,
                continuation_sha256=CONTINUATION_PIN,
                elapsed=elapsed, technical_stop=fault,
                registration_sha256=sha(out / "registered.json"),
                historical_registration_sha256=plan["placement_stop"]["registration_sha256"],
                qualification=False)


def run(work, scope):
    out, plan, handles = opened(work, scope)
    need(not (out / "results.json").exists(), "mirror already closed")
    save(out / "run-started.json", dict(registration_sha256=sha(out / "registered.json"), utc=c.utc()))
    result = evaluate(work, out, plan, handles, issue=True)
    save(out / "results.json", result)
    return result


def checked_admission(work, scope):
    out, plan, handles = opened(work, scope)
    marker = read(out / "run-started.json")
    need(marker["registration_sha256"] == sha(out / "registered.json"), "mirror launch seal changed")
    result = evaluate(work, out, plan, handles)
    need(result == read(out / "results.json"), "mirror decision differs from sealed attempts")
    return plan, result


def summarize(work, scope):
    return checked_admission(work, scope)[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", default=MIRROR, choices=[MIRROR])
    parser.add_argument("action", choices=("plan", "prepare", "run", "summarize"))
    args = parser.parse_args()
    work = seq.WORK.resolve()
    if args.action in {"plan", "prepare"}:
        plan = make(work, args.scope)
        if args.action == "prepare":
            prepare(work, plan)
        print(json.dumps(plan, sort_keys=True))
    else:
        result = run(work, args.scope) if args.action == "run" else summarize(work, args.scope)
        print(json.dumps(result, sort_keys=True))
        if args.action == "run":
            return 2 if result["technical_stop"] else (0 if result["eligible"] else 3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
