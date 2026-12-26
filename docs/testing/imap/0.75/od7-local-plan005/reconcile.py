"""Reconcile local M3 PLAN-005 receipts with the SDK ledger and daemon trace."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "od7-local-plan004"))
import verify as v4


TRACE = "M3_P5 "
CONTEXT = re.compile(r"[0-9a-f]{32}")
PREFIX_STAGES = {"flushed", "backup", "propose", "certified"}
PUT_STAGES = PREFIX_STAGES | {"issued", "proof", "epoch_refusal"}
PUT_ORDER = ("issued", "proof", "flushed", "backup", "propose")
AUTHORITY_FIELDS = ("epoch", "term", "leader", "conf")
SLOTS = {1, 2}
SDK_ERROR_CODES = {"InvalidRequest", "Unauthenticated", "Unauthorized", "NotFound", "Conflict",
                   "QuotaExceeded", "DeadlineExceeded", "Unavailable", "Unsupported", "GapRepairRequired",
                   "SessionLost", "Internal"}
SDK_RETRY_ADVICE = {"Never", "SameConnection", "ReconnectIdempotent", "RepairRequired"}


def flag(row, key):
    value = row[key]
    v4.require(value in {"true", "false"}, "invalid daemon boolean")
    return value == "true"


def context(row):
    value = row["ctx"]
    v4.require(CONTEXT.fullmatch(value) and int(value, 16), "invalid ReadIndex context")
    return value


def operation_key(slot, partition, tag):
    return slot, partition, tag


def trace_rows(root):
    for slot in range(3):
        with (root / f"processes/member-{slot}.log").open(encoding="utf-8") as source:
            for line in source:
                if line.startswith(TRACE):
                    yield slot, v4.fields(line, TRACE)


def parse_trace(rows, put_keys, seeds, writer_partitions):
    put_tags = {key[2] for key in put_keys}
    operations = defaultdict(dict)
    issued_contexts = set()
    contexts = {}
    completions = defaultdict(dict)
    for slot, row in rows:
        stage = row["stage"]
        if stage in {"cancel", "closed"}:
            receipt = completions[slot, context(row)]
            v4.require(stage not in receipt, "duplicate ReadIndex terminal marker")
            receipt[stage] = row
            continue
        v4.require(stage in PUT_STAGES, "unknown PLAN-005 trace stage")
        key = operation_key(slot, v4.number(row, "p"), row["tag"])
        if stage == "issued":
            identity = slot, context(row)
            v4.require(identity not in issued_contexts, "ReadIndex context reused within a daemon")
            issued_contexts.add(identity)
        if key not in put_keys:
            v4.require(row["tag"] not in put_tags, "writer tag logged for a different slot or partition")
            v4.require(key in seeds or key[1] not in writer_partitions,
                       "unregistered PUT tag in writer partition")
            continue
        operation = operations[key]
        v4.require(stage not in operation, "duplicate PUT marker for a single ledger attempt")
        if stage == "issued":
            contexts[identity] = key
        if stage in PUT_ORDER:
            later = set(PUT_ORDER[PUT_ORDER.index(stage) + 1:]) | {"certified", "epoch_refusal"}
            v4.require(later.isdisjoint(operation), "PUT markers appear out of order in one daemon")
        operation[stage] = row
    for identity, key in contexts.items():
        operations[key].update(completions.get(identity, {}))
    return operations


def prefix(row, partition, epoch="epoch"):
    return {"partition": partition, "epoch": v4.number(row, epoch), "version": v4.number(row, "v"),
            "previous": v4.digest(row["previous"]), "digest": v4.digest(row["digest"])}


def authority_change(row):
    if not flag(row, "available"):
        return {"available": False}
    old = {field: v4.number(row, f"old_{field}") for field in AUTHORITY_FIELDS}
    new = {field: v4.number(row, f"new_{field}") for field in AUTHORITY_FIELDS}
    changed = [field for field in AUTHORITY_FIELDS if old[field] != new[field]]
    v4.require(changed, "cancel marker recorded unchanged authority")
    # Leader IDs and daemon clocks are immaterial to the comparison.
    return {"available": True, "changed": changed, "indexed": flag(row, "indexed")}


def analyze_attempt(row, trace, expected_version, accepted_generations):
    attempted = {"seq": row["seq"], "value_sha256": row["value_sha256"], "sdk_outcome": row["outcome"],
                 "expected_version_if_applied": expected_version, "markers": sorted(trace),
                 "cause": "unproven", "server_diagnosis": None, "certified_prefix": None}
    if row["outcome"] == "sdk_error":
        # SDK free-form errors can contain network addresses.
        v4.require(row["error_code"] in SDK_ERROR_CODES and row["retry_advice"] in SDK_RETRY_ADVICE,
                   "unknown SDK error code or retry advice")
        attempted["sdk_error_code"] = row["error_code"]
        attempted["retry_advice"] = row["retry_advice"]
    if "issued" in trace:
        attempted["readindex_context"] = context(trace["issued"])
    proof = flag(trace["proof"], "ok") if "proof" in trace else None
    attempted["proof_succeeded"] = proof
    v4.require(proof is not True or {"cancel", "closed"}.isdisjoint(trace),
               "successful ReadIndex proof conflicts with its cancellation or channel closure")
    if "cancel" in trace:
        attempted["authority_change"] = authority_change(trace["cancel"])
    if proof is False:
        v4.require(not (set(trace) & (PREFIX_STAGES | {"epoch_refusal"})),
                   "failed proof has post-proof mutation markers")
        v4.require(row["outcome"] != "applied", "failed proof conflicts with SDK acknowledgement")
        if "cancel" in trace and "closed" in trace:
            attempted["server_diagnosis"] = "readindex_authority_cancelled_before_install"
            if attempted.get("sdk_error_code") == "Unavailable":
                attempted["cause"] = attempted["server_diagnosis"]
    values = [prefix(trace[stage], row["partition"]) for stage in PREFIX_STAGES if stage in trace]
    if values:
        v4.require(all(value == values[0] and value["version"] == expected_version for value in values),
                   "mutation trace prefixes or expected version disagree")
        attempted["observed_prefix"] = values[0]
    flushed = trace.get("flushed")
    backup = trace.get("backup")
    proposed = trace.get("propose")
    if flushed:
        v4.require(v4.number(flushed, "replicas") == 1, "wrong planned replica count")
    durable = bool(flushed and backup and flag(backup, "exact"))
    if durable:
        durable = (v4.number(flushed, "owner_gen"), v4.number(backup, "backup_gen")) == accepted_generations
    admitted = bool(proposed and flag(proposed, "admitted"))
    attempted["two_durable_acks"] = durable
    attempted["proposal_admitted"] = admitted
    if "certified" in trace:
        v4.require("epoch_refusal" not in trace, "PUT has contradictory terminal markers")
        if durable and admitted and proof is True and "issued" in trace:
            attempted["certified_prefix"] = values[0]
            attempted["server_diagnosis"] = "certified_before_reply"
            if row["outcome"] == "applied":
                attempted["cause"] = attempted["server_diagnosis"]
    if "epoch_refusal" in trace:
        refusal = trace["epoch_refusal"]
        old_epoch = v4.number(refusal, "old")
        new_epoch = v4.number(refusal, "new")
        committed = v4.number(refusal, "committed")
        applied = v4.number(refusal, "applied")
        v4.require(old_epoch != new_epoch and applied <= committed,
                   "epoch refusal has inconsistent epoch or Raft indexes")
        v4.require(row["outcome"] != "applied", "epoch refusal conflicts with SDK acknowledgement")
        exact = flag(refusal, "exact")
        attempted["epoch_refusal"] = {
            "exact": exact, "old_epoch": old_epoch, "new_epoch": new_epoch, "applied_index": applied,
            "commit_index": committed, "term": v4.number(refusal, "term"),
            **{field: flag(refusal, field) for field in ("roles", "members", "live")},
        }
        if values:
            v4.require(values[0]["version"] == v4.number(refusal, "v")
                       and values[0]["epoch"] == old_epoch and values[0]["digest"] == v4.digest(refusal["digest"]),
                       "epoch refusal disagrees with proposed prefix")
        if proof is True and "issued" in trace:
            attempted["server_diagnosis"] = "epoch_refusal"
            if exact and durable and admitted:
                attempted["server_diagnosis"] = "epoch_refusal_with_exact_applied_prefix"
                attempted["certified_prefix"] = values[0]
            if attempted.get("sdk_error_code") == "Unavailable" and attempted.get("retry_advice") == "Never":
                attempted["cause"] = attempted["server_diagnosis"]
    return attempted


def generations(checkpoint, owner):
    return tuple(v4.integer(entry["member"]["generation"], 1) for _, entry in sorted(
        zip(checkpoint["placement"], checkpoint["digests"]), key=lambda pair: pair[0]["member_slot"] != owner
    ))


def read_recount(rows, known_values):
    successes = {1: set(), 2: set()}
    for read in rows:
        slot = v4.integer(read["ingress_slot"])
        v4.require(slot in SLOTS, "read used a non-survivor ingress")
        result = read["result"]
        outcome = ("value_sha256" in result, "error" in result, result.get("missing") is True)
        v4.require(outcome.count(True) == 1, "SDK read recorded conflicting outcomes")
        if outcome[0]:
            value = v4.digest(result["value_sha256"])
            v4.require(result["ttl_none"] is True, "final PUT value has unexpected TTL")
            v4.require(value in known_values, "SDK read returned an unregistered value")
            successes[slot].add(value)
    v4.observed(all(successes.values()), "no successful SDK value from both survivors")
    v4.require(successes[1] == successes[2] and len(successes[1]) == 1,
               "successful SDK reads disagree across or within ingress slots")
    return next(iter(successes[1]))


def final_state(seed, post, rows, attempts, members):
    slot, partition = seed["writer_slot"], seed["partition"]
    checkpoint = seed["checkpoint"]
    initial = v4.copy_pair(checkpoint, SLOTS, partition, members)
    v4.require(all(place["primary"] is (place["member_slot"] == slot) for place in checkpoint["placement"]),
               "registered writer was not primary on its seed")
    acked = [row for row in rows if row["outcome"] == "applied"]
    ack_value = acked[-1]["value_sha256"] if acked else v4.digest(seed["value_sha256"])
    attempted_value = rows[-1]["value_sha256"] if rows else ack_value
    ack_version = initial["prefix"]["version"] + len(acked)
    v4.require(post["partition"] == partition and set(post["slots"]) == SLOTS
               and post["expected_value_sha256"] == ack_value and post["expected_version"] == ack_version,
               "runner writer audit expectation differs from raw ledger")
    receipt = post["receipt"]
    v4.observed("checkpoint" in receipt and "sdk_reads" in receipt, "writer audit lacks final copy or SDK receipts")
    final = v4.copy_pair(receipt["checkpoint"], SLOTS, partition, members)
    v4.require(final["rows"] == initial["rows"] and final["retained_outcomes"] == initial["retained_outcomes"],
               "final row or retained outcome count differs from the fixture")
    reads = receipt["sdk_reads"]
    known_values = {seed["value_sha256"], *(row["value_sha256"] for row in rows)}
    value = read_recount(reads, known_values)
    v4.require(value in {ack_value, attempted_value}, "both survivors returned an older acknowledged value")
    advanced = value != ack_value
    if advanced and attempts:
        v4.require(attempts[-1]["proof_succeeded"] is not False,
                   "failed before-install proof conflicts with the value read through both survivors")
    v4.require(final["prefix"]["version"] == ack_version + int(advanced),
               "certified version disagrees with the SDK-observed value and raw ACK count")
    if final["prefix"]["version"] == initial["prefix"]["version"]:
        v4.require(final["prefix"] == initial["prefix"] and final["image_sha256"] == initial["image_sha256"],
                   "digest drift without a new certified version")
    if attempts and attempts[-1]["certified_prefix"] is not None:
        v4.require(value == attempted_value, "certified last attempt is absent from both survivor reads")
    attempts_by_tag = {result["value_sha256"]: result for result in attempts}
    terminal_attempt = attempts_by_tag.get(value)
    if terminal_attempt and (observed := terminal_attempt.get("observed_prefix")):
        v4.require(final["prefix"] == observed, "terminal mutation prefix differs from both final replica receipts")
    if final["prefix"]["version"] == initial["prefix"]["version"] + 1:
        v4.require(final["prefix"]["previous"] == initial["prefix"]["digest"],
                   "final prefix does not extend the seed digest")
    return {"last_ack_sha256": ack_value, "last_attempt_sha256": attempted_value, "observed_sha256": value,
            "expected_version_from_acks": ack_version, "final_checkpoint": final,
            "failed_attempt_visible": advanced, "ingress_counts": ingress_counts(reads, ack_value)}


def ingress_counts(reads, expected_ack):
    counts = {str(slot): Counter() for slot in sorted(SLOTS)}
    for read in reads:
        result = read["result"]
        if "value_sha256" in result:
            key = "ack_value" if result["value_sha256"] == expected_ack else "different_value"
        else:
            key = "error" if "error" in result else "missing"
        counts[str(read["ingress_slot"])][key] += 1
    return counts


def manifest(root, writer_count):
    required = {"timeline.jsonl", *(f"writer-{slot}.jsonl" for slot in range(1, writer_count + 1)),
                *(f"processes/member-{slot}.log" for slot in range(3))}
    found = set()
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        if name in required:
            v4.require(name not in found, "duplicate reconciliation input in manifest")
            v4.require(v4.file_hash(root / name) == v4.digest(expected), "reconciliation input hash mismatch")
            found.add(name)
    v4.observed(found == required, "manifest does not bind all reconciliation inputs")
    return {"files_checked": len(found)}


def writer_rows(root, events, seeds, writer_count):
    rows = {slot: [] for slot in SLOTS}
    for seed in seeds:
        slot = seed["writer_slot"]
        path = root / f"writer-{slot}.jsonl"
        active = slot <= writer_count
        v4.require(active or not path.exists(), "writer ledger present for an inactive slot")
        if active:
            rows[slot] = list(v4.json_rows(path))
            summary = v4.writer_ledger(rows[slot], slot, seed["partition"], 0, require_clean=False)
            completion = v4.one({"writer completion": [row for row in events["writer_complete"]
                                                       if row["writer_slot"] == slot]}, "writer completion")
            v4.require(completion["partition"] == seed["partition"]
                       and completion["attempts"] == summary["attempts"]
                       and completion["acknowledged"] == summary["outcomes"].get("applied", 0)
                       and completion["hit_attempt_limit"] is False,
                       "writer completion disagrees with ledger or reached attempt limit")
    failures = [row for ledger in rows.values() for row in ledger if row["outcome"] != "applied"]
    if failures:
        first_finish = min(failure["finished_us"] for failure in failures)
        firsts = {(failure["writer_slot"], failure["seq"]) for failure in failures
                  if failure["finished_us"] == first_finish}
        declared = v4.one(events, "writer_failed")
        v4.require((declared["writer_slot"], declared["seq"]) in firsts
                   and declared["since_post_us"] == first_finish, "first failure disagrees with raw ledger")
        v4.require(all(row["started_us"] <= first_finish for ledger in rows.values() for row in ledger),
                   "new PUT issued after the first observed failure")
    else:
        v4.require(not events["writer_failed"], "runner recorded a failure absent from raw ledger")
    return rows


def attempt_recount(seed, rows, operations, members):
    partition, slot = seed["partition"], seed["writer_slot"]
    initial = v4.copy_pair(seed["checkpoint"], SLOTS, partition, members)
    expected_version = initial["prefix"]["version"] + 1
    expected_previous = initial["prefix"]["digest"]
    generations_before = generations(seed["checkpoint"], slot)
    attempts = []
    for row in rows:
        key = operation_key(slot, partition, row["value_sha256"])
        result = analyze_attempt(row, operations.get(key, {}), expected_version, generations_before)
        observed = result.get("observed_prefix")
        if observed and expected_previous is not None:
            v4.require(observed["previous"] == expected_previous, "mutation trace breaks the known prefix chain")
        if row["outcome"] == "applied":
            expected_version += 1
            expected_previous = observed["digest"] if observed else None
        attempts.append(result)
    return attempts


def reconcile(root):
    events = v4.timeline(root)
    registration = v4.one(events, "registration")
    writer_count = v4.integer(registration["writers"])
    v4.require(registration["mode"] == "clean" and writer_count <= 2, "unexpected registered test case")
    integrity = v4.check(lambda: manifest(root, writer_count))
    result = {"writers": writer_count, "integrity": integrity}
    if integrity["status"] != "PASS":
        return result
    fixture = v4.one(events, "clean_fixture")
    seeds = fixture["writers"]
    v4.require([seed["writer_slot"] for seed in seeds] == [1, 2]
               and len({seed["partition"] for seed in [*seeds, fixture["copy"]]}) == 3,
               "unexpected or overlapping writer fixture")
    rows = writer_rows(root, events, seeds, writer_count)
    expected_keys = {operation_key(row["writer_slot"], row["partition"], row["value_sha256"])
                     for ledger in rows.values() for row in ledger}
    seed_keys = {operation_key(seed["writer_slot"], seed["partition"], seed["value_sha256"]) for seed in seeds}
    operations = parse_trace(trace_rows(root), expected_keys, seed_keys, {seed["partition"] for seed in seeds})
    members = registration["members"]
    result["slots"] = []
    for seed in seeds:
        slot = seed["writer_slot"]
        attempts = attempt_recount(seed, rows[slot], operations, members)
        posts = {"writer audit": [post for post in events["post_drain_verified"]
                                  if post["kind"] == "writer" and post["writer_slot"] == slot]}
        final = v4.check(lambda: final_state(seed, v4.one(posts, "writer audit"), rows[slot], attempts, members))
        post = posts["writer audit"][0] if len(posts["writer audit"]) == 1 else {}
        polls = post.get("receipt", {}).get("sdk_reads", [])
        counts = v4.check(lambda: ingress_counts(polls, post.get("expected_value_sha256")))
        visible = final.get("actual", {}).get("observed_sha256")
        for attempt in attempts:
            attempt["seen_in_both_final_sdk_ingresses"] = (
                attempt["value_sha256"] == visible if visible is not None else None
            )
        result["slots"].append({"slot": slot, "partition": seed["partition"], "attempts": attempts,
                                "polls": counts, "final_reconciliation": final})
    all_attempts = [attempt for slot in result["slots"] for attempt in slot["attempts"]]
    result["writer_outcomes"] = dict(Counter(attempt["sdk_outcome"] for attempt in all_attempts))
    result["unproven_attempts"] = sum(attempt["cause"] == "unproven" for attempt in all_attempts)
    return result


def self_test():
    partition = 149
    previous = "1" * 64
    tag = sha256(b"m3-writer-1-1").hexdigest()
    ctx = "0" * 31 + "1"
    key = operation_key(1, partition, tag)
    row = {"seq": 1, "partition": partition, "value_sha256": tag, "outcome": "sdk_error",
           "error_code": "Unavailable", "retry_advice": "Never"}
    entry = {"p": str(partition), "tag": tag}
    issued = (1, dict(entry, stage="issued", ctx=ctx))
    failed = (1, dict(entry, stage="proof", ok="false"))
    cancel = (1, {"stage": "cancel", "ctx": ctx, "available": "true", "old_epoch": "1", "new_epoch": "2",
                  "old_term": "1", "new_term": "1", "old_leader": "1", "new_leader": "1",
                  "old_conf": "1", "new_conf": "1", "indexed": "false"})
    close = (1, {"stage": "closed", "ctx": ctx})

    def analyze(rows):
        operations = parse_trace(rows, {key}, set(), {partition})
        return analyze_attempt(row, operations[key], 2, (1, 1))

    def rejected(name, action, reason=None):
        try:
            action()
        except v4.Rejected as error:
            if reason is not None:
                v4.require(str(error) == reason, f"negative control rejected for a different reason ({name})")
            return name
        raise v4.Rejected(f"negative control was accepted ({name})")

    v4.require(analyze([cancel, issued, close, failed])["cause"] == "readindex_authority_cancelled_before_install",
               "matching cancellation control failed")
    forged_context = (1, dict(cancel[1], ctx="0" * 31 + "2"))
    v4.require(analyze([forged_context, issued, close, failed])["cause"] == "unproven",
               "forged context was associated with a PUT")
    checks = ["cancel_before_issued_in_log", "forged_context_unproven"]
    forged_tag = (1, dict(issued[1], tag="f" * 64))
    checks.append(rejected("forged_tag", lambda: analyze([forged_tag, close, failed])))
    checks.append(rejected("wrong_member", lambda: analyze([(2, issued[1]), close, failed])))
    checks.append(rejected("context_reused_by_other_partition", lambda: analyze([
        issued, (1, dict(issued[1], p=str(partition + 1), tag="9" * 64)), close, failed,
    ]), "ReadIndex context reused within a daemon"))
    checks.append(rejected("successful_proof_after_cancel_and_close", lambda: analyze([
        issued, cancel, close, (1, dict(entry, stage="proof", ok="true")),
    ]), "successful ReadIndex proof conflicts with its cancellation or channel closure"))
    trace_prefix = dict(entry, v="2", epoch="1", digest="2" * 64, previous=previous)
    applied = [
        issued, (1, dict(entry, stage="proof", ok="true")),
        (1, dict(trace_prefix, stage="flushed", replicas="1", owner_gen="1")),
        (1, dict(trace_prefix, stage="backup", exact="true", backup_gen="1")),
        (1, dict(trace_prefix, stage="propose", admitted="true")),
        (1, dict(entry, stage="epoch_refusal", old="1", new="2", v="2", exact="true", applied="3",
                 committed="3", term="1", roles="true", members="true", live="true", digest="2" * 64)),
    ]
    inferred = analyze(applied)
    v4.require(inferred["cause"] == "epoch_refusal_with_exact_applied_prefix", "exact epoch-refusal control failed")
    checks.append("exact_epoch_refusal")
    local_timeout = analyze_attempt(dict(row, outcome="local_timeout"),
                                    parse_trace(applied, {key}, set(), {partition})[key], 2, (1, 1))
    v4.require(local_timeout["server_diagnosis"] == inferred["cause"] and local_timeout["cause"] == "unproven",
               "server refused but local timeout acquired a definite SDK cause")
    checks.append("local_timeout_after_exact_refusal_has_only_server_diagnosis")
    altered = applied.copy()
    altered[4] = (1, dict(altered[4][1], digest="3" * 64))
    checks.append(rejected("trace_digest_drift", lambda: analyze(altered)))

    def checkpoint(version, digest, predecessor):
        return {
            "placement": [{"member_slot": slot, "epoch": version, "primary": slot == 1,
                           "backup": slot == 2, "certified_version": version} for slot in sorted(SLOTS)],
            "digests": [{"member": {"node": str(slot), "generation": 1}, "topology_epoch": version,
                         "primary": slot == 1, "schema_version": 1, "rows": 1, "retained_outcomes": 1,
                         "image_sha256": "f" * 64, "prefix": {"partition": partition, "epoch": 1,
                         "version": version, "digest": digest, "previous": predecessor}} for slot in sorted(SLOTS)],
        }

    initial_tag = "e" * 64
    seed = {"writer_slot": 1, "partition": partition, "checkpoint": checkpoint(1, previous, "0" * 64),
            "value_sha256": initial_tag}
    post = {"writer_slot": 1, "partition": partition, "slots": [1, 2], "expected_version": 1,
            "expected_value_sha256": initial_tag, "receipt": {
                "checkpoint": checkpoint(2, "2" * 64, previous),
                "sdk_reads": [
                    {"ingress_slot": 1, "matches": False, "result": {"error": "redacted"}},
                    *({"ingress_slot": slot, "matches": False, "result": {"value_sha256": tag, "ttl_none": True}}
                      for slot in sorted(SLOTS)),
                ],
            }}
    args = (seed, post, [row], [inferred], ["0", "1", "2"])
    result = final_state(*args)
    v4.require(result["failed_attempt_visible"] and result["ingress_counts"]["1"]["error"] == 1,
               "failed-visible control or separate poll error recount failed")
    checks.append("failed_attempt_visible_on_both_ingresses")
    cancelled = analyze([issued, cancel, close, failed])
    checks.append(rejected("cancelled_before_install_yet_visible", lambda: final_state(
        seed, post, [row], [cancelled], ["0", "1", "2"]
    ), "failed before-install proof conflicts with the value read through both survivors"))
    post["receipt"]["checkpoint"]["digests"][1]["prefix"]["digest"] = "3" * 64
    checks.append(rejected("single_copy_digest_drift", lambda: final_state(*args)))
    post["receipt"]["checkpoint"] = checkpoint(2, "3" * 64, previous)
    checks.append(rejected("matching_copies_drift_from_trace", lambda: final_state(*args)))
    post["receipt"]["checkpoint"] = checkpoint(2, "2" * 64, previous)
    post["receipt"]["sdk_reads"].pop()
    missing = v4.check(lambda: final_state(*args))
    v4.require(missing["status"] == v4.MISSING, "missing ingress was not distinguished from a verified case")
    checks.append("missing_ingress_unverified")
    return {"synthetic": True, "checks_passed": len(checks), "checks_skipped": 0, "checks": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path, nargs="*", help="closed PLAN-005 evidence directory")
    parser.add_argument("--self-test", action="store_true", help="run synthetic controls without changing files")
    args = parser.parse_args()
    if not (args.case or args.self_test):
        parser.error("specify an evidence directory or --self-test")
    results = [v4.check(lambda: self_test())] if args.self_test else []
    for index, case in enumerate(args.case, 1):
        results.append({"case_index": index, **v4.check(lambda: reconcile(case))})
    print(json.dumps(results, ensure_ascii=True, indent=2))
    for result in results:
        if result["status"] != "PASS":
            return 1
        details = result["actual"]
        if "integrity" in details and (details["integrity"]["status"] != "PASS" or any(
            slot["final_reconciliation"]["status"] != "PASS" for slot in details.get("slots", [])
        )):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
