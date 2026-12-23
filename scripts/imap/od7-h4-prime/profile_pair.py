"""Orchestrate the preregistered plain/instrumented H4′ observation pairs."""

from pathlib import Path
import traceback

import campaign as plain
import profile_campaign as profile


def pair_roster(scope, instrumented, allowed):
    plain.need(plain.parent.ID.fullmatch(scope+"-i"), "joint scope name is too long")
    both = {
        "P": [dict(row, profile="plain") for row in
              profile.roster(scope+"-p", instrumented["plain_build_receipt_sha256"], "observation", allowed)],
        "I": profile.roster(scope+"-i", instrumented["build_receipt_sha256"], "observation", allowed),
    }
    rows = []
    for p, i in zip(both["P"], both["I"], strict=True):
        # The frozen per-profile roster already reverses the traversal and
        # swaps the order of the measured arms in the second replicate.
        plain.need(profile.pair_key(p) == profile.pair_key(i) and p["replicate"] == i["replicate"],
                   "the two diagnostic profile rosters do not match")
        order = ["P", "I"] if i["replicate"] == 1 else ["I", "P"]
        rows.append(dict(index=i["slot"], order=order, P=p, I=i))
    return both, rows


def prepare_paired(work, args, build, paths, allowed, budget, scratch):
    attempts, order = pair_roster(args.scope, build, allowed)
    plain.need(order, "no full diagnostic pairs admitted")
    common = dict(schema_version=profile.PROFILE_SCHEMA, qualified=False, phase="observation",
                  pair_scope=args.scope, budget=budget, tmpfs_forecast_per_run=scratch,
                  plain_admission_sha256=plain.file_sha(paths["plain_admission"]),
                  inputs={key: dict(path=path.relative_to(work).as_posix(), sha256=plain.file_sha(path))
                          for key, path in paths.items()})
    _, ps, _ = plain.check.verify_build(work/"transfer-plain-01/data")
    plain_source_lock = plain.file_sha(work/"transfer-plain-01/data/source-lock.json")
    plain.need(ps.get("diagnostic") is None, "plain comparator changed to an instrumented build")
    profiles = {
        "P": dict(common, scope=args.scope+"-p", profile="plain", label="plain-01", attempts=attempts["P"],
                  build_receipt_sha256=build["plain_build_receipt_sha256"], source_lock_sha256=plain_source_lock),
        "I": dict(common, scope=args.scope+"-i", profile="instrumented", label=args.build,
                  attempts=attempts["I"], **build),
    }
    parent = work/args.scope
    # Compile both runners before making the first request.
    runners = {label: profile.profile_runner(work, entry["scope"], entry) for label, entry in profiles.items()}
    packet = dict(common, scope=args.scope, rows=order, profiles=profiles)
    if args.offline:
        return packet
    plain.need(not parent.exists() and all(not (work/p["scope"]).exists() for p in profiles.values()),
               "registered observation scope already exists")
    parent.mkdir()
    plain.save(parent/"pair-plan.json", packet)
    for label, pr in profiles.items():
        child = work/pr["scope"]
        try:
            runners[label].prepare(work, pr["scope"], pr["label"], "observation",
                                   paths["calibration_admission"] if label == "I" else None)
        finally:
            if child.is_dir():
                plain.save(child/"profile.json", pr)
    hashes = {k: plain.file_sha(work/pr["scope"]/"seal.json") for k, pr in profiles.items()}
    plain.save(parent/"pair-seal.json", dict(plan_sha256=plain.file_sha(parent/"pair-plan.json"),
                                             scopes=hashes, utc=plain.utc(), qualification=False))
    (parent/"pairs").mkdir()
    return packet


def open_paired(work, scope):
    parent = work/scope
    plan = plain.read(parent/"pair-plan.json")
    seal = plain.read(parent/"pair-seal.json")
    plain.need(plan["scope"] == scope and plan["qualified"] is seal["qualification"] is False
               and plan["phase"] == "observation" and plain.file_sha(parent/"pair-plan.json") == seal["plan_sha256"],
               "joint observation registration differs")
    for key, value in plan["inputs"].items():
        input_path = profile.checked_path(work, Path(value["path"]))
        plain.need(plain.file_sha(input_path) == value["sha256"], "joint observation input changed: " + key)
    original, _, plain_sha = plain.check.verify_build(work/"transfer-plain-01/data")
    observer = plan["profiles"]["I"]
    build = profile.build_proof(work, observer["label"], work/plan["inputs"]["overlay_receipt"]["path"])
    plain.need(all(observer[k] == v for k,v in build.items()) and
               plan["profiles"]["P"]["build_receipt_sha256"] == plain_sha and
               plan["profiles"]["P"]["source_lock_sha256"] == original["source_lock_sha256"],
               "joint observer or plain binaries differ")
    both, rows = pair_roster(scope, build, {profile.pair_key(row["P"]) for row in plan["rows"]})
    plain.need(rows == plan["rows"], "joint observation order or roster differs")
    registrations = {}
    for label, pr in plan["profiles"].items():
        child = work/pr["scope"]
        plain.need(pr["pair_scope"] == scope and pr["attempts"] == both[label]
                   and plain.read(child/"profile.json") == pr and
                   plain.file_sha(child/"seal.json") == seal["scopes"][label], "per-profile registration differs")
        runner = profile.profile_runner(work, pr["scope"], pr)
        _, _, registration, _ = runner.checked_plan(work, pr["scope"])
        registrations[label] = registration["attempts"]
    return parent, plan, seal, registrations


def output_for(work, spec):
    return work/spec["scope"]/"attempts"/spec["attempt_id"]


def describe_attempt(work, spec):
    folder = output_for(work, spec)
    path = folder/"analysis.json"
    report = plain.read(path)
    receipt = plain.read(folder/"attempt-receipt.json")
    journal = plain.read(folder/"journal/journal-disposal.json")
    plain.need(receipt["attempt"] == spec and receipt["status"] == "completed" and
               receipt["host_qdisc_unchanged"] is True and journal["journal_removed"] is True and
               report["qualification"] is False, "profile completed attempt identity differs")
    receipt_sha = plain.file_sha(folder/"attempt-receipt.json")
    analysis_sha = plain.file_sha(path)
    return dict(analysis_sha256=analysis_sha, receipt_sha256=receipt_sha, status=report["status"],
                started_utc=receipt["started_utc"], finished_utc=receipt["finished_utc"],
                scope=spec["scope"], attempt=spec["attempt_id"])


def mark_unissued(work, spec, reason):
    folder = output_for(work, spec)
    folder.mkdir()
    plain.save(folder/"unissued.json", dict(attempt=spec, reason=reason, qualification=False))


def read_history(work, parent, plan, registrations, count):
    blocked = {}
    seal_sha = plain.file_sha(parent/"pair-seal.json")
    for idx, row in enumerate(plan["rows"][:count]):
        doc = plain.read(parent/"pairs"/f"{idx:03}"/"outcome.json")
        key = profile.pair_key(row["P"])
        plain.need(doc["index"] == idx and doc["order"] == row["order"] and doc["qualification"] is False
                   and doc["seal_sha256"] == seal_sha
                   and doc["status"] in ("observed", "pair_stop", "unissued"), "earlier joint run has a technical stop")
        if key in blocked:
            plain.need(doc["status"] == "unissued" and doc["reason"] == blocked[key], "pair dependency drift")
        else:
            plain.need(doc["status"] != "unissued", "independent pair was withheld without a prior stop")
        found = []
        for label in row["order"]:
            slot = registrations[label][idx]
            folder = output_for(work, slot)
            skipped = folder/"unissued.json"
            if skipped.is_file():
                plain.need(not (folder/"analysis.json").exists() and
                           plain.read(skipped) == dict(attempt=slot, reason=doc["reason"], qualification=False),
                           "unissued arm has conflicting evidence")
            else:
                found.append(label)
                plain.need(doc["profiles"][label] == describe_attempt(work, slot), "profile evidence drift")
        expected = 0 if doc["status"] == "unissued" else len(doc["profiles"])
        plain.need(len(found) == expected and found == row["order"][:expected] and
                   (doc["status"] != "observed" or expected == 2) and
                   (doc["status"] != "pair_stop" or expected > 0 and doc["reason"] == idx),
                   "earlier pair evidence incomplete")
        if expected == 2:
            first, second = (doc["profiles"][label] for label in row["order"])
            plain.need(plain.check.utc_stamp(first["finished_utc"]) <= plain.check.utc_stamp(second["started_utc"]),
                       "earlier pair order or isolation differs")
        all_verified = expected == 2 and all(r["status"] == "verified" for r in doc["profiles"].values())
        if all_verified:
            comparison = compare_pair(work, registrations["P"][idx], registrations["I"][idx])
            plain.need(doc["comparison"] == comparison and (doc["status"] == "observed") is
                       all(measurement["passed"] for measurement in comparison.values()),
                       "earlier live profile comparison differs")
        elif doc["status"] == "pair_stop":
            last_label = found[-1]
            report = plain.read(output_for(work, registrations[last_label][idx])/"analysis.json")
            plain.need(report["status"] == "not_admitted" and report["observer"]["stop_class"] == "pair",
                       "earlier profile attempt does not authorize an independent continuation")
        else:
            plain.need(doc["status"] == "unissued", "earlier profile outcome differs")
        if doc["status"] == "pair_stop":
            blocked[key] = idx
    return blocked


def compare_pair(work, pspec, ispec):
    plain.need(pspec["profile"] == "plain" and ispec["profile"] == "instrumented"
               and profile.pair_key(pspec) == profile.pair_key(ispec)
               and all(pspec[k] == ispec[k] for k in ("replicate", "order", "map_sha256", "operations_per_block",
                                                       "warmup_operations", "arm_a", "arm_b")),
               "plain and instrumented measurements have different registered inputs")
    p = plain.read(output_for(work, pspec)/"analysis.json")
    i = plain.read(output_for(work, ispec)/"analysis.json")
    return dict(unmarked=profile.full_comparison(p, i, pspec, ispec, "AA"),
                marked=profile.full_comparison(p, i, pspec, ispec, "BB"))


def run_paired(work, scope, start, stop):
    parent, plan, _, regs = open_paired(work, scope)
    plain.need(0 <= start <= stop < len(plan["rows"]), "joint pair interval")
    blocked = read_history(work, parent, plan, regs, start)
    pair_stopped = False
    for idx in range(start, stop+1):
        row = plan["rows"][idx]
        key = profile.pair_key(row["P"])
        folder = parent/"pairs"/f"{idx:03}"
        folder.mkdir()
        outcome = dict(index=idx, order=row["order"], qualification=False,
                       profiles={}, status="technical_stop", reason=None, seal_sha256=plain.file_sha(parent/"pair-seal.json"))
        try:
            if key in blocked:
                outcome.update(status="unissued", reason=blocked[key])
                for label in row["order"]:
                    mark_unissued(work, regs[label][idx], blocked[key])
                pair_stopped = True
                continue
            for label in row["order"]:
                entry = plan["profiles"][label]

                def admitted_priority(out, earlier):
                    # Every earlier pair was verified by the joint ledger.
                    plain.need(out == work/entry["scope"] and earlier == regs[label][:idx],
                               "per-profile order changed under joint execution")
                    return {}

                runner = profile.profile_runner(work, entry["scope"], entry, admitted_priority)
                code = runner.launch(work, entry["scope"], idx, idx)
                spec = regs[label][idx]
                folder_for_profile = output_for(work, spec)
                outcome["profiles"][label] = describe_attempt(work, spec)
                if code != 0:
                    report = plain.read(folder_for_profile/"analysis.json")
                    outcome["reason"] = idx
                    if report["observer"]["stop_class"] == "pair":
                        outcome["status"] = "pair_stop"
                        blocked[key] = idx
                        pair_stopped = True
                    for remaining in row["order"][len(outcome["profiles"]):]:
                        mark_unissued(work, regs[remaining][idx], idx)
                    break
            else:
                first, second = (outcome["profiles"][label] for label in row["order"])
                plain.need(plain.check.utc_stamp(first["finished_utc"]) <= plain.check.utc_stamp(second["started_utc"]),
                           "paired runs overlapped or their order changed")
                comparison = compare_pair(work, regs["P"][idx], regs["I"][idx])
                outcome["comparison"] = comparison
                if all(measurement["passed"] for measurement in comparison.values()):
                    outcome["status"] = "observed"
                else:
                    outcome.update(status="pair_stop", reason=idx)
                    blocked[key] = idx
                    pair_stopped = True
            if outcome["status"] == "technical_stop":
                return 3
        except Exception:
            plain.create_file(folder/"failure.log", traceback.format_exc().encode())
            raise
        finally:
            plain.save(folder/"outcome.json", outcome)
            print("profile pair", idx, outcome["status"], flush=True)
    return 3 if pair_stopped else 0
