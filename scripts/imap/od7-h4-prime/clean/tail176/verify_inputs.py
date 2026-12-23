"""Verify the twelve archived §175c Linux runs consumed by §176, without extraction."""

import argparse
from collections import Counter
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile


SCOPES = {"aa": "s2-175c-aa", "policy_comparison": "s2-175c-be"}
NAMES = {
    phase: {f"{prefix}-{policy}-linux-{rep}"
            for policy in ("b", "e") for rep in range(1, count + 1)}
    for phase, prefix, count in (("aa", "aa", 4), ("policy_comparison", "comparison", 2))
}
ORDERS = {
    "aa": ("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"),
    "policy_comparison": ("ABBABAAB", "BAABABBA"),
}
MAP_SHA = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
PLAN_SHA = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"
QUOTAS = {"warmup": (347, 340, 337), "measurement": (4125, 4081, 4082)}
COUNTS = {name: sum(values) for name, values in QUOTAS.items()}
RATE = 1745.185762579507
BLOCK = re.compile(r"evidence/block-([0-9]{3})\.json")
HEX = re.compile(r"[0-9a-f]{64}")
OWNER_BOUNDARIES = {
    "initial", "stable", "before-preload", "final",
    *(f"block-{index:03}-{tag}" for index in range(8)
      for tag in ("before", "before-issue", "after")),
}


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        need(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def read(path):
    return decode(path.read_bytes())


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def matches(data, **expected):
    return all(key in data and data[key] == value for key, value in expected.items())


def window(data, name):
    phase, clock = data["phase"], data["clock"]
    attempts = phase["attempts"]
    end, elapsed = data["window_end_ns"], phase["elapsed_ns"]
    count = COUNTS[name]
    need(data["passed"] is True and data["stop_reason"] is None
         and data["transport"] is None and "request_identities" not in data
         and phase["first_failure_id"] is None and phase["planned"] == len(attempts) == count
         and matches(data["timer"], error=None, producer_terminal="completed"), "incomplete window")
    before, after, lead, start = (clock[key] for key in
        ("bridge_before_ns", "bridge_after_ns", "start_lead_ns", "start_mono_ns"))
    need(all(type(t) is int for t in (end, elapsed, before, after, lead, start))
         and 0 < end <= elapsed and 0 < before <= after and lead == 5_000_000
         and start == before + (after - before) // 2 + lead, "invalid window clock")
    need(len(data["releases"]) == len(data["reaps"]) == count, "incomplete dispatch journal")
    releases = {row["id"]: row for row in data["releases"]}
    reaps = {row["id"]: row for row in data["reaps"]}
    need(all(type(i) is int for i in (*releases, *reaps))
         and set(releases) == set(reaps) == set(range(count)), "missing or duplicated dispatch ID")
    owners, replies = [], [None, None, None]
    for i, row in enumerate(attempts):
        rpc, release, reap = row["primary"], releases[i], reaps[i]
        stamps = [row[key] for key in ("scheduled_ns", "released_ns", "permit_ns",
                                      "worker_start_ns", "key_ready_ns")]
        stamps.extend((rpc["start_ns"], rpc["reply_ns"], row["done_ns"], reap["reaped_ns"]))
        owner = row["owner_slot"]
        need(type(row["id"]) is int and row["id"] == i and type(owner) is int
             and owner in (0, 1, 2) and row["endpoint_slot"] == owner
             and matches(row, issue=None, restore=None, key_return_ns=None)
             and rpc["issue"] is None and HEX.fullmatch(row["observed_value_sha256"] or ""),
             f"invalid {name} GET ID {i}")
        need(all(type(t) is int for t in stamps)
             and 0 <= stamps[0] <= stamps[1] < end
             and stamps == sorted(stamps) and stamps[-1] <= elapsed and stamps[5] < stamps[6]
             and abs(stamps[0] - i * 1e9 / RATE) <= 1
             and release["deadline_mono_ns"] == start + stamps[0]
             and 0 <= release["ticket_receive_ns"] <= stamps[1],
             f"invalid {name} timing for ID {i}")
        owners.append(owner)
        replies[owner] = max(replies[owner] or 0, rpc["reply_ns"])
    need(tuple(owners.count(owner) for owner in range(3)) == QUOTAS[name], f"wrong {name} quotas")
    first = attempts[0]
    return dict(owners=owners, clock=clock, elapsed=elapsed, end=end, replies=replies,
                first_owner=first["owner_slot"], first_sdk=first["primary"]["start_ns"])


def block(doc, index, spec):
    need(matches(doc, index=index, arm=spec["order"][index], generator="linux", issue=None,
                 plan_sha256=PLAN_SHA, warmup_count=COUNTS["warmup"], server_marks=None)
         and doc["marked"] is False and doc["passed"] is True and doc["placement_stable"] is True
         and doc["write_counters_unchanged"] is True and doc["server_off"]["Ok"]["unchanged"] is True,
         f"invalid completed block {index} or server sensors enabled")
    warmup, measurement = (window(doc[name], name) for name in COUNTS)
    delta = measurement["clock"]["start_mono_ns"] - warmup["clock"]["start_mono_ns"]
    # Rust awaits the warmup phase and admission before capturing the measurement clock.
    # Bridge bounds also account for the distance between CLOCK_MONOTONIC and Instant samples.
    need(warmup["clock"]["bridge_after_ns"] + warmup["clock"]["start_lead_ns"] + warmup["elapsed"]
         < measurement["clock"]["bridge_before_ns"], f"warmup drain overlaps measurement in block {index}")
    origin = delta + measurement["first_sdk"]
    return dict(warmup=warmup, measurement=measurement, history=dict(
        index=index, arm=doc["arm"], warmup_completed=True, first_id=0,
        first_owner=measurement["first_owner"], warmup_elapsed_ns=warmup["elapsed"],
        drain_to_measurement_start_ns=delta - warmup["elapsed"],
        last_warmup_reply_to_first_sdk_ns=origin - max(warmup["replies"]),
        last_same_owner_warmup_reply_to_first_sdk_ns=origin - warmup["replies"][measurement["first_owner"]],
        last_warmup_reply_by_owner_to_first_sdk_ns=[origin - reply for reply in warmup["replies"]],
    ))


def archive_inputs(source, transfer, spec, position):
    signatures, docs, blocks = {}, {}, {}
    total = 0
    with tarfile.open(fileobj=source, mode="r|gz") as stream:
        for member in stream:
            name = member.name
            path = PurePosixPath(name)
            need(member.isfile() and path.as_posix() == name and not path.is_absolute()
                 and all(re.fullmatch(r"[a-zA-Z0-9_.-]+", part) and part not in (".", "..")
                         for part in path.parts)
                 and name not in signatures, "unsafe, nonregular or repeated TAR member")
            total += member.size
            limit = transfer["byte_limit"]
            need(type(limit) is int and 0 < limit <= 715827882 and 0 <= total <= limit,
                 "invalid transfer byte limit")
            raw = stream.extractfile(member).read()
            need(len(raw) == member.size, "invalid TAR member size")
            signatures[name] = dict(bytes=member.size, sha256=digest(raw))
            match = BLOCK.fullmatch(name)
            if match:
                index = int(match[1])
                need(index < 8, "unexpected block index")
                blocks[index] = block(decode(raw), index, spec)
            elif name.endswith(".json") and (name in {"config.json", "export-receipt.json",
                                                        "attempt-receipt.json"} or name.startswith("evidence/")):
                docs[name] = decode(raw)
    export = docs["export-receipt.json"]
    export_sha = signatures.pop("export-receipt.json")["sha256"]
    need(matches(export, area="attempts", key=spec["attempt_id"], scope=spec["scope"],
                 session=transfer["session"], files=signatures)
         and transfer["files_checked"] == len(signatures) and export_sha == transfer["manifest_sha256"],
         "incorrect export manifest or member hash/size")
    native = signatures["evidence/manifest.json"]["sha256"]
    evidence = {name.removeprefix("evidence/"): sig["sha256"] for name, sig in signatures.items()
                if name.startswith("evidence/") and name != "evidence/manifest.json"}
    need(native == position["manifest_sha256"] and docs["evidence/manifest.json"]["files"] == evidence,
         "incorrect native manifest or member hash")
    need(set(blocks) == set(range(8)), "missing primary block")
    return docs, blocks, signatures, export_sha


def plan_owners(docs, signatures, spec, s2):
    run, config, plan, verdict = (docs[name] for name in
        ("evidence/run.json", "config.json", "evidence/plan.json", "evidence/verdict.json"))
    fields = ("arm_a", "arm_b", "order", "stage", "quickack_variant", "warmup_operations",
              "operations_per_block", "schema_version", "kind")
    expected = {field: spec[field] for field in fields}
    need(all(matches(doc, **expected, observation_sensors="off") for doc in (run, config))
         and matches(run, seed=75007, partitions=271, replication_factor=2, payload_bytes=128,
                     rate=RATE, network_kind="private_netns", tcp_wire=None,
                     map_sha256=MAP_SHA, reference_sha256=spec["reference_sha256"])
         and config["control"]["pacer_cpu"] == 4 and config["network"]["kind"] == "private_netns",
         "executed configuration, seed or sensors differs")
    need(verdict["passed"] is True and matches(verdict, planned_blocks=8, attempted_blocks=8, error=None,
                                              map_sha256=MAP_SHA, stage=spec["stage"]),
         "unsuccessful verdict")
    need(signatures["evidence/plan.json"]["sha256"] == PLAN_SHA
         and matches(plan, family="read", route="owner", payload_bytes=128, seed=75007, phase="h4-ax42")
         and len(plan["keys"]) == 271 and len(plan["slots"]) == COUNTS["measurement"], "wrong GET plan")
    ref = docs["evidence/owners-reference.json"]
    roster, owners = (ref["reference"][key] for key in ("roster", "owners"))
    material = ["od7-fixed-owners-v1", dict(ports=roster["ports"], identities=roster["identities"]), 2,
                [dict(primary=pair["primary"], backup=pair["backup"]) for pair in owners]]
    need(ref["sha256"] == spec["reference_sha256"]
         and matches(ref["reference"], leader_slot=2, quickack_variant=spec["quickack_variant"], map_sha256=MAP_SHA)
         and digest(json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode()) == MAP_SHA,
         "wrong registered owner map")
    placement = plan["placement"]
    primaries = [pair["primary"] for pair in owners]
    need(len(owners) == 271 and placement["primary"] == primaries
         and [member["node_id"] for member in placement["members"]] == roster["identities"]
         and placement["leader"]["node_id"] == roster["identities"][2]
         and placement["leader"]["term"] == s2["owners"]["term"], "wrong planned owner map or leader")
    for boundary in OWNER_BOUNDARIES:
        doc = docs[f"evidence/owners-{boundary}.json"]
        observed = doc["observation"]["Ok"]
        need(doc["passed"] is True and matches(doc, boundary=boundary, error=None, map_sha256=MAP_SHA,
             reference_sha256=spec["reference_sha256"], quickack_variant=spec["quickack_variant"],
             adapter_variants=[spec["quickack_variant"]] * 3)
             and matches(observed, leader_slot=2, owners=owners, placement=placement),
             f"owner map or leader drift at {boundary}")
    result = []
    for i, row in enumerate(plan["slots"]):
        partition, = row["partitions"]
        need(type(partition) is int and 0 <= partition < 271
             and matches(row, id=i, operation="get", owner=primaries[partition], endpoint=primaries[partition]),
             f"invalid scheduled GET ID {i}")
        result.append(row["owner"])
    return result


def check_blocks(docs, blocks, owners, spec):
    history = []
    previous_end = 0
    for index in range(8):
        item = blocks[index]
        for name, count in COUNTS.items():
            phase = item[name]
            need(phase["owners"] == owners[:count], f"owner schedule differs in block {index} {name}")
            need(phase["clock"]["bridge_before_ns"] > previous_end, f"out of order block {index} {name}")
            previous_end = phase["clock"]["bridge_after_ns"] + phase["clock"]["start_lead_ns"] + phase["elapsed"]
            cpu = docs[f"evidence/cpu-block-{index:03}-{name}.json"]
            need(cpu["passed"] is True and matches(cpu, block_index=index, phase=name, generator="linux",
                 map_sha256=MAP_SHA, reference_sha256=spec["reference_sha256"], issue=None,
                 clock=phase["clock"], elapsed_ns=phase["elapsed"], window_end_ns=phase["end"]),
                 f"CPU clock sidecar differs in block {index} {name}")
            ack = docs[f"evidence/quickack-block-{index:03}-{name}.json"]
            need(ack["passed"] is True and len(ack["slots"]) == 3 and matches(ack, planned=count,
                 window=f"block-{index:03}-{name}", map_sha256=MAP_SHA,
                 quickack_variant=spec["quickack_variant"], reference_sha256=spec["reference_sha256"]),
                 f"QUICKACK receipt differs in block {index} {name}")
            for slot, sample in enumerate(ack["slots"]):
                need(sample["passed"] is True and matches(sample, slot=slot,
                     expected_values=QUOTAS[name][slot], variant=spec["quickack_variant"]),
                     f"QUICKACK owner quotas differ in block {index} {name}")
        history.append(item["history"])
    return history

def check_receipts(folder, docs, position, s2_row, spec, registration_sha, signatures, export_sha):
    archive_sha = position["archive_sha256"]
    receipt = docs["attempt-receipt.json"]
    receipt_sha = sha(folder / "attempt-receipt.json")
    need(receipt_sha == signatures["attempt-receipt.json"]["sha256"]
         and matches(receipt, attempt=spec, registration_sha256=registration_sha, scope=spec["scope"],
                     status="completed", exit_code=0, stop_reason=None,
                     started_utc=position["started"], finished_utc=position["finished"])
         and receipt["host_qdisc_unchanged"] is True and receipt["placement_before"] is True
         and receipt["placement_after"] is True
         and datetime.fromisoformat(position["started"]) < datetime.fromisoformat(position["finished"]),
         "attempt receipt, registration or run interval differs")
    cross_sha = sha(folder / "crosscheck.json")
    need(cross_sha == position["crosscheck_sha256"], "crosscheck SHA-256 differs")
    cross = read(folder / "crosscheck.json")
    need(matches(cross, started=position["started"], finished=position["finished"], ns=receipt["netns_inode"])
         and matches(cross["summary"], archive_sha256=archive_sha, attempt=spec["attempt_id"],
                     analysis_sha256=position["analysis_sha256"], slot=spec["slot"], status="verified",
                     measured=8 * COUNTS["measurement"], warmup=8 * COUNTS["warmup"])
         and matches(cross["independent"], archive_sha256=archive_sha, attempt_id=spec["attempt_id"],
                     manifest_sha256=position["manifest_sha256"], export_sha256=export_sha)
         and matches(cross["primary"], archive_sha256=archive_sha, origin="archive", technical_failure=None),
         "crosscheck does not bind archive and completed attempt")
    s2_sha = sha(folder / "s2.json")
    need(s2_sha == s2_row["s2_sha256"], "S2 SHA-256 differs")
    s2 = read(folder / "s2.json")
    roster = docs["evidence/s2-admission.json"]["roster"]
    s2_id = s2["s2_id"]
    need(re.fullmatch(r"[a-f0-9]{32}", s2_id) and s2_id == roster["id"] == s2_row["id"]
         and matches(s2_row, archive_sha256=archive_sha, phase=spec["stage"], leader="2",
                     policy=spec["quickack_variant"], term=str(s2["owners"]["term"]))
         and matches(s2, result="PASS", archive_sha256=archive_sha, export_sha256=export_sha,
                     gate_receipts=7, placement_identity_matches=3)
         and matches(s2["owners"], leader_slot=2, map_sha256=MAP_SHA, matching_owner_pairs=271)
         and sorted(s2["owners"]["boundaries"]) == sorted(OWNER_BOUNDARIES),
         "S2 receipt not bound to admitted ID, archive and owner evidence")
    return s2, dict(attempt_receipt=receipt_sha, crosscheck=cross_sha, s2=s2_sha)


def verify_run(base, position, s2_row, spec, registration_sha):
    phase, name = position["phase"], position["name"]
    policy = name.split("-")[1].upper()
    rep = int(name[-1])
    order = ORDERS[phase][rep - 1]
    scope = SCOPES[phase]
    arm = dict(generator="linux", marked=False)
    need(matches(position, policy=policy, order=order, round=str(rep),
                 status="passed" if phase == "aa" else "measured",
                 measured=str(8 * COUNTS["measurement"]), warmup=str(8 * COUNTS["warmup"]))
         and matches(spec, stage=phase, scope=scope, attempt_id=name, quickack_variant=policy, order=order,
                     replicate=rep, slot=int(position["slot"]), arm_a=arm, arm_b=arm, kind="owner_get",
                     map_sha256=MAP_SHA, warmup_operations=COUNTS["warmup"],
                     operations_per_block=COUNTS["measurement"], sensors="off", profile="plain",
                     schema_version=2), "registered position, policy, order, quotas or sensors differs")
    relative = Path(scope) / "attempts" / name
    folder = base / relative
    archive = folder / "archive/evidence.tar.gz"
    pin = sha(archive)
    need(pin == position["archive_sha256"], "archive SHA-256 differs from positions.csv")
    transfer_path = folder / "archive/verified-transfer.json"
    transfer = read(transfer_path)
    need(matches(transfer, area="attempts", key=name, scope=scope, archive_sha256=pin,
                 manifest_sha256=position["transfer_sha256"]), "transfer receipt binding differs")
    with archive.open("rb") as source:
        docs, blocks, signatures, export_sha = archive_inputs(source, transfer, spec, position)
    s2, receipts = check_receipts(folder, docs, position, s2_row, spec, registration_sha, signatures, export_sha)
    owners = plan_owners(docs, signatures, spec, s2)
    history = check_blocks(docs, blocks, owners, spec)
    counts = dict(total=8 * COUNTS["measurement"], warmup=8 * COUNTS["warmup"],
                  by_arm_each=4 * COUNTS["measurement"])
    return dict(name=name, phase=phase, slot=spec["slot"], policy=policy, order=order, round=rep,
                archive=(relative / "archive/evidence.tar.gz").as_posix(), s2_id=s2["s2_id"],
                file_count=transfer["files_checked"], counts=counts, blocks=history, sha256=dict(
                    archive=pin, transfer_receipt=sha(transfer_path), export_manifest=export_sha,
                    native_manifest=position["manifest_sha256"], registration=registration_sha,
                    reference=spec["reference_sha256"], **receipts))


def index(rows_to_index, key):
    result = {}
    for row in rows_to_index:
        name = row[key]
        need(name not in result, "duplicate position or registration name")
        result[name] = row
    return result


def verify(base, tables):
    table_names = ("positions.csv", "s2.csv", "registrations.json")
    registrations = index(read(tables / "registrations.json"), "phase")
    positions = index([row for row in rows(tables / "positions.csv")
                       if row["mode"] == "linux" and row["phase"] in SCOPES], "name")
    s2_rows = index([row for row in rows(tables / "s2.csv")
                     if row["mode"] == "linux" and row["phase"] in SCOPES], "name")
    all_names = NAMES["aa"] | NAMES["policy_comparison"]
    need(set(positions) == set(s2_rows) == all_names, "expected exactly twelve Linux positions and S2 rows")
    runs = []
    for phase, scope in SCOPES.items():
        relative = Path(scope) / "registration.json"
        path = base / relative
        pin = sha(path)
        doc = read(path)
        specs = index(doc["attempts"], "attempt_id")
        public = registrations[phase]
        length = 16 if phase == "aa" else 8
        need(matches(public, registration=pin, scope=scope, positions=length, controller=doc["controller_sha256"])
             and matches(doc, scope=scope, qualified=False) and len(specs) == length
             and {name for name, spec in specs.items() if spec["arm_a"]["generator"] == "linux"} == NAMES[phase],
             "registration identity or Linux roster differs")
        for name in sorted(NAMES[phase], key=lambda name: int(positions[name]["slot"])):
            try:
                runs.append(verify_run(base, positions[name], s2_rows[name], specs[name], pin))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, tarfile.TarError, EOFError) as error:
                raise ValueError(f"{name}: {error}") from error
    need(len({r["s2_id"] for r in runs}) == len({r["sha256"]["archive"] for r in runs}) == 12,
         "duplicated S2 identity or archive")
    need(len({r["slot"] for r in runs if r["phase"] == "aa"}) == 8
         and len({r["slot"] for r in runs if r["phase"] == "policy_comparison"}) == 4,
         "duplicated registered slot")
    return dict(schema_version=1, section=176, result="PASS", archive_count=len(runs), seed=75007,
                map_sha256=MAP_SHA, plan_sha256=PLAN_SHA, leader_slot=2, block_count=8,
                per_block_owner_quotas=QUOTAS, table_sha256={name: sha(tables / name) for name in table_names},
                predecessor_scope="each block's completed warmup",
                measured=sum(r["counts"]["total"] for r in runs), warmup=sum(r["counts"]["warmup"] for r in runs),
                runs=runs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("tables", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        need(not args.output.exists(), "output already exists")
        result = verify(args.input, args.tables)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(result, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, tarfile.TarError, EOFError) as error:
        print(f"§176 input verification failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified {result['archive_count']} Linux archives, {result['measured']} measured GETs and "
          f"{result['warmup']} warmup GETs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
