"""Independently verify one §175 transfer directly from its compressed TAR."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import controller

RATE = 1745.185762579507
CLOCKS = ("reply_from_schedule", "reply_from_sdk")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result, "duplicate JSON key: " + key)
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def nearest(values, top, bottom):
    check(values, "empty rank population")
    return sorted(values)[(len(values) * top + bottom - 1) // bottom - 1]


def verify_spec(spec, plan, slot):
    stage, policy = spec["stage"], spec["quickack_variant"]
    mode = spec["arm_a"]["generator"]
    check(stage in {"calibration", "aa", "policy_comparison"} and policy in {"B", "E"}
          and mode in {"linux", "c1"}, "unexpected stage, policy or generator")
    check(spec["map_sha256"] == controller.MAP and spec["sensors"] == "off"
          and spec["profile"] == "plain" and spec["schema_version"] == 2
          and spec["kind"] == "owner_get" and spec["network"] == {"kind": "private_netns"}
          and all(spec[k] == {"marked": False, "generator": mode} for k in ("arm_a", "arm_b")),
          "unexpected map, recording, schema, workload or network")
    if stage == "calibration":
        check(plan is None and slot is None and spec["order"] == "ABBA"
              and (spec["warmup_operations"], spec["operations_per_block"]) == (271, 1024),
              "unexpected calibration")
    else:
        check(spec["order"] in {"ABBABAAB", "BAABABBA"}
              and spec["warmup_operations"] == 1024
              and spec["operations_per_block"] == (12288 if mode == "linux" else 16384),
              "unexpected phase dimensions")
        check((plan is None) == (slot is None), "plan and slot are required together")
        if plan is not None:
            controller.validate_plan(plan)
            check(type(slot) is int and 0 <= slot < 24 and spec["slot"] == slot, "incorrect global slot")
            row = plan["slots"][slot]
            suffix = "aa" if stage == "aa" else "be"
            check(row["phase"] == ("aa" if stage == "aa" else "comparison")
                  and spec["scope"] == plan["scope"] + "-" + suffix
                  and plan["calibration_sha256"] is not None
                  and spec["protocol_sha256"] == plan["protocol_sha256"]
                  and spec["build_receipt_sha256"] == plan["build_sha256"]
                  and (row["attempt_id"], row["policy"], row["mode"], row["order"]) ==
                      (spec["attempt_id"], policy, mode, spec["order"]), "incorrect registered slot")
    return mode


def cpu_ticks(samples):
    before, after = samples["before"], samples["after"]
    result = {}
    for a, b in zip(before, after, strict=True):
        check(a["process"] == b["process"], "CPU process changed")
        start, end = a["usage"]["Ok"], b["usage"]["Ok"]
        proc = a["process"]
        role = "generator" if proc["role"] == "generator" else f"member_slot_{proc['slot']}"
        deltas = [end[k] - start[k] for k in ("system_ticks", "user_ticks")]
        check(start["start_ticks"] == end["start_ticks"] and role not in result and min(deltas) >= 0,
              "invalid CPU delta")
        result[role] = sum(deltas)
    check(set(result) == {"generator", "member_slot_0", "member_slot_1", "member_slot_2"},
          "incomplete process CPU")
    return result


def extract_window(data, count, mode, *, measured=True):
    phase = data["phase"]
    check(data["passed"] is True and data.get("stop_reason") is None
          and data.get("transport") is None and "request_identities" not in data
          and phase["first_failure_id"] is None and len(phase["attempts"]) == phase["planned"] == count,
          "incomplete window or unexpected SDK observations")
    stop = data["window_end_ns"]
    elapsed = phase["elapsed_ns"]
    check(0 < stop <= elapsed, "invalid window end")
    rows = []
    previous_done = 0
    for i, current in enumerate(phase["attempts"]):
        primary = current["primary"]
        stamps = [current[k] for k in ("scheduled_ns", "released_ns", "permit_ns", "worker_start_ns", "key_ready_ns")]
        stamps.extend([primary["start_ns"], primary["reply_ns"], current["done_ns"]])
        check(all(type(t) is int for t in stamps)
              and 0 <= stamps[0] <= stamps[1] < stop <= elapsed
              and stamps == sorted(stamps) and stamps[-1] <= elapsed
              and stamps[-2] > stamps[-3], f"invalid timing for ID {i}")
        check(current["id"] == i and current["owner_slot"] == current["endpoint_slot"]
              and current["owner_slot"] in {0, 1, 2} and current["issue"] is None
              and current["restore"] is None and primary["issue"] is None
              and re.fullmatch(r"[a-f0-9]{64}", current["observed_value_sha256"] or ""),
              f"invalid GET for ID {i}")
        if mode == "c1":
            check(stamps[0] == previous_done, f"C1 schedule mismatch for ID {i}")
        else:
            check(abs(stamps[0] - i * 1e9 / RATE) <= 1, f"Linux planned deadline mismatch for ID {i}")
        previous_done = stamps[-1]
        rows.append((current["owner_slot"], stamps[-2] - stamps[0], stamps[-2] - stamps[-3], stamps[1]))
    pace = None if mode == "c1" else count * 1e9 / (max(r[3] for r in rows) + 1e9 / RATE)
    check(not measured or pace is None or abs(pace / RATE - 1) <= 0.01, "measured pace outside 1%")
    return rows, pace, elapsed - stop


def verify_quickack(doc, spec, block, phase, rows):
    counts = Counter(r[0] for r in rows)
    policy = spec["quickack_variant"]
    window = f"block-{block:03}-{phase}"
    check(doc["passed"] is True and doc["window"] == window and doc["planned"] == len(rows)
          and doc["map_sha256"] == spec["map_sha256"] and doc["reference_sha256"] == spec["reference_sha256"]
          and doc["quickack_variant"] == policy and len(doc["slots"]) == 3, "invalid QUICKACK window")
    for slot, sample in enumerate(doc["slots"]):
        check(sample["passed"] is True and sample["slot"] == slot and sample["variant"] == policy
              and sample["expected_values"] == counts[slot], "invalid QUICKACK slot")
        for trigger in ("value", "window_update"):
            before, after = sample["before"][trigger], sample["after"][trigger]
            fields = ("attempts", "successes", "failures", "unbound", "skipped")
            d = {f: after[f] - before[f] for f in fields}
            check(min(d.values()) >= 0 and d["failures"] == d["unbound"] == 0
                  and d["attempts"] == d["successes"] and (policy != "B" or d["attempts"] == 0),
                  "invalid QUICKACK counters")
            if trigger == "value":
                check(d["successes" if policy == "E" else "skipped"] == counts[slot],
                      "incomplete QUICKACK Value accounting")


def reference_for(folder, spec):
    path = folder.parent.parent / "references" / (spec["attempt_id"] + ".json")
    raw = path.read_bytes()
    check(sha(raw) == spec["reference_sha256"], "reference SHA-256 disagrees")
    ref = decode(raw)
    owners = ref["owners"]
    roster = ref["roster"]
    material = ["od7-fixed-owners-v1", {"ports": roster["ports"], "identities": roster["identities"]},
                ref["leader_slot"], [{"primary": x["primary"], "backup": x["backup"]} for x in owners]]
    check(sha(json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode()) == controller.MAP
          and ref["map_sha256"] == controller.MAP and ref["leader_slot"] == 2 and len(owners) == 271
          and ref["quickack_variant"] == spec["quickack_variant"], "reference map, leader or policy differs")
    return ref


def read_transfer(archive, spec, mode):
    """Verify every exported member, holding only metadata and compact block reductions."""
    signatures, docs, blocks = {}, {}, {}
    with tarfile.open(archive, "r|gz") as stream:
        for member in stream:
            name = member.name
            path = PurePosixPath(name)
            check(member.isfile() and path.as_posix() == name and not path.is_absolute()
                  and ".." not in path.parts and ":" not in name and "\\" not in name
                  and name not in signatures, "unsafe or repeated TAR member")
            with stream.extractfile(member) as f:
                raw = f.read()
            signatures[name] = {"sha256": sha(raw), "bytes": len(raw)}
            match = re.fullmatch(r"evidence/block-(\d{3})\.json", name)
            if match:
                i = int(match[1])
                check(i < len(spec["order"]), "unexpected block index")
                doc = decode(raw)
                check(doc["index"] == i and doc["passed"] is True and doc["marked"] is False
                      and doc["generator"] == mode and doc["arm"] == spec["order"][i]
                      and doc["server_marks"] is None and doc["server_off"]["Ok"]["unchanged"] is True
                      and doc["placement_stable"] is True and doc["write_counters_unchanged"] is True,
                      "invalid block or server observations enabled")
                parts = [extract_window(doc[phase], spec[key], mode, measured=phase == "measurement") for phase, key in
                         (("warmup", "warmup_operations"), ("measurement", "operations_per_block"))]
                blocks[i] = (parts, cpu_ticks(doc["measurement"]["resources"]), doc["plan_sha256"])
            elif (name in {"export-receipt.json", "attempt-receipt.json", "config.json",
                           "evidence/manifest.json", "evidence/plan.json", "evidence/run.json"}
                  or re.fullmatch(r"evidence/(owners-block-\d{3}-(before|before-issue|after)|quickack-block-\d{3}-(warmup|measurement))\.json", name)):
                docs[name] = decode(raw)
    export = docs["export-receipt.json"]
    export_sha = signatures.pop("export-receipt.json")["sha256"]
    check(export["area"] == "attempts" and export["key"] == spec["attempt_id"]
          and export["scope"] == spec["scope"] and export["files"] == signatures, "export manifest mismatch")
    evidence_sha = signatures["evidence/manifest.json"]["sha256"]
    evidence = {k.removeprefix("evidence/"): v["sha256"] for k, v in signatures.items()
                if k.startswith("evidence/") and k != "evidence/manifest.json"}
    check(docs["evidence/manifest.json"]["files"] == evidence, "evidence manifest mismatch")
    return docs, blocks, evidence_sha, export_sha, evidence


def verify(attempt_folder, spec, *, expected_archive_sha256, expected_manifest_sha256=None,
           expected_export_sha256=None, plan=None, slot=None):
    """Return independently measured ranks and an optional controller record."""
    folder = Path(attempt_folder)
    mode = verify_spec(spec, plan, slot)
    ref = reference_for(folder, spec)
    archive = folder / "archive/evidence.tar.gz"
    with archive.open("rb") as f:
        archive_sha = hashlib.file_digest(f, "sha256").hexdigest()
    check(archive_sha == expected_archive_sha256, "archive SHA-256 mismatch")
    docs, blocks, manifest_sha, export_sha, evidence = read_transfer(archive, spec, mode)
    check(expected_manifest_sha256 in (None, manifest_sha)
          and expected_export_sha256 in (None, export_sha), "external manifest pin mismatch")
    receipt = docs["attempt-receipt.json"]
    check(receipt["attempt"] == spec and receipt["status"] == "completed" and receipt["exit_code"] == 0
          and receipt["host_qdisc_unchanged"] is True, "execution receipt disagrees")
    run, workload, config = (docs[x] for x in ("evidence/run.json", "evidence/plan.json", "config.json"))
    for data in (run, config):
        keys = ("arm_a", "arm_b", "order", "stage", "quickack_variant", "warmup_operations",
                "operations_per_block", "schema_version", "kind")
        check(all(data[k] == spec[k] for k in keys) and data["observation_sensors"] == "off",
              "run or configuration differs from registration")
    check(run["map_sha256"] == controller.MAP and run["reference_sha256"] == spec["reference_sha256"]
          and run["network_kind"] == "private_netns" and run["seed"] == workload["seed"] == 75007
          and run["payload_bytes"] == workload["payload_bytes"] == 128 and workload["route"] == "owner"
          and workload["family"] == "read" and run["tcp_wire"] is None and run["clk_tck"] == 100,
          "wrong executed workload, network or observation mode")
    n = spec["operations_per_block"]
    roster = workload["placement"]
    owners = [p["primary"] for p in ref["owners"]]
    schedule = workload["slots"]
    check(len(schedule) == n and len(workload["keys"]) == 271 and roster["primary"] == owners
          and roster["leader"]["node_id"] == roster["members"][2]["node_id"], "invalid fixed owner plan")
    slots = []
    for i, r in enumerate(schedule):
        check(r["id"] == i and r["operation"] == "get" and len(r["partitions"]) == 1
              and r["owner"] == r["endpoint"] == owners[r["partitions"][0]], "invalid owner or operation")
        slots.append(r["owner"])
    samples = {"A": [], "B": []}
    cpu, pace = {"A": Counter(), "B": Counter()}, []
    check(set(blocks) == set(range(len(spec["order"]))), "missing measurement block")
    for i, label in enumerate(spec["order"]):
        parts, ticks, plan_sha = blocks[i]
        check(plan_sha == evidence["plan.json"], "block plan SHA differs")
        prefix = f"block-{i:03}"
        for tag in ("before", "before-issue", "after"):
            own = docs[f"evidence/owners-{prefix}-{tag}.json"]
            observed = own["observation"]["Ok"]
            check(own["passed"] is True and own["map_sha256"] == controller.MAP
                  and own["reference_sha256"] == spec["reference_sha256"]
                  and own["quickack_variant"] == spec["quickack_variant"]
                  and own["adapter_variants"] == [spec["quickack_variant"]] * 3
                  and observed["leader_slot"] == 2 and observed["owners"] == ref["owners"],
                  "owner placement, leader or policy drift")
        for phase, (rows, rate, drain) in zip(("warmup", "measurement"), parts, strict=True):
            check([r[0] for r in rows] == slots[:len(rows)], "GET order differs from owner plan")
            verify_quickack(docs[f"evidence/quickack-{prefix}-{phase}.json"], spec, i, phase, rows)
            pace.append(dict(block=i, phase=phase, get_per_s=rate, drain_ns=drain, arm=label))
        samples[label].extend(parts[1][0])
        cpu[label].update(ticks)
    ranks, counts, rare = {}, {}, {}
    for label, rows in samples.items():
        check(len(rows) == spec["order"].count(label) * n, "wrong arm denominator")
        ranks[label], counts[label] = {}, {}
        for pop, owner in zip(controller.POPS, (None, 0, 1), strict=True):
            chosen = [r for r in rows if owner is None or r[0] == owner]
            counts[label][pop] = len(chosen)
            ranks[label][pop] = {clock: nearest([r[i] for r in chosen], 99, 100)
                                 for i, clock in enumerate(CLOCKS, 1)}
        if mode == "c1":
            v = [r[2] for r in rows]
            rare[label] = dict(sdk_n=len(v), sdk_ge_25_ms=sum(x >= 25_000_000 for x in v),
                               sdk_ge_40_ms=sum(x >= 40_000_000 for x in v), sdk_p9999_ns=nearest(v, 9999, 10000))
    check(counts["A"] == counts["B"], "asymmetric rank populations")
    rare = rare or None
    record = None if plan is None else controller.record(plan, slot, archive_sha, ranks, rare=rare,
                                                         origin="archive")
    return dict(attempt_id=spec["attempt_id"], stage=spec["stage"], archive_sha256=archive_sha,
                manifest_sha256=manifest_sha, export_sha256=export_sha, rank_denominators=counts,
                ranks=ranks, rare=rare, cpu=cpu, pace=pace, record=record,
                record_sha256=None if record is None else controller.digest(record),
                legacy_or_unbound=plan is None, qualification=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("spec", type=Path, help="registered attempt object or passport with attempt")
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--export-sha256")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--slot", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    spec = decode(args.spec.read_bytes())
    result = verify(args.folder, spec.get("attempt", spec),
                    expected_archive_sha256=args.archive_sha256,
                    expected_manifest_sha256=args.manifest_sha256,
                    expected_export_sha256=args.export_sha256,
                    plan=decode(args.plan.read_bytes()) if args.plan else None, slot=args.slot)
    raw = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.out:
        with args.out.open("x", encoding="utf-8") as f:
            f.write(raw)
    else:
        print(raw, end="")


if __name__ == "__main__":
    main()