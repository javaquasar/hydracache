#!/usr/bin/env python3
"""Replay H5/H6 on the three sealed source-06 H4 observation pairs."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sys


H4_ROOT = Path("target/od7-pipeline-075/h4-ax42")
SUMMARY_SHA = "55b67be59ccd7eb2411d2377bf6e21fc49b9d78832793b02eb97713c23fe8245"
MODES = {"c1": 15, "tokio": 20, "linux": 25}
BLOCKS = (1, 2, 4, 7)
ORDER = "ABBABAAB"
N = 12_288
RATE = 1745.185762579507
LIMITS = (877_000, 888_000)
BAND = 50_000
ZERO_CONTEXT = "0" * 32
CONTEXT = re.compile(r"[0-9a-f]{32}")
INVOKE = {
    "hc2_dispatch": 3,
    "h2_get_read_index_context": 3,
    "hc2_read_quorum": 3,
    "hc2_dispatch_done": 3,
    "hc2_reply_grpc_poll": 2,
}
PROOF = {"index_done", "owner_read", "index_unavailable", "index_timeout"}
SEND = {"send_started": 4, "send_finished": 5, "send_cancelled": 4}
KINDS = ("MsgReadIndex", "MsgHeartbeat", "MsgHeartbeatResponse", "MsgReadIndexResp")
PARTS = (
    "schedule_to_request_poll",
    "external_poll_to_decode_minus_dispatch_to_response_poll",
    "dispatch_to_read_index_start",
    "read_index",
    "read_index_done_to_owner_read",
    "owner_read_to_dispatch_done",
    "dispatch_done_to_response_poll",
    "decode_to_reply",
    "reply_to_done",
)
ENDPOINTS = ("reply", "done")
COHORTS = ("band_and_above", "within_band", "above_band", "over_limit")
READ_INDEX_PART = PARTS.index("read_index")


def require(condition, label):
    if not condition:
        raise ValueError(label)


def integer(value):
    return type(value) is int and value >= 0


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON field: {key}")
        result[key] = value
    return result


def read_json(path, expected, size=None):
    try:
        raw = path.read_bytes()
        require((size is None or len(raw) == size) and sha256(raw).hexdigest() == expected,
                "SHA-256 or size mismatch")
        # Published hashes pin the large block's exact bytes. Avoid a Python callback
        # on each of its event objects.
        parser = None if path.name.startswith("block-") else unique_fields
        return json.loads(raw, object_pairs_hook=parser)
    except (OSError, ValueError) as error:
        raise ValueError(f"{path.name}: {error}") from error


def digest_file(path, expected):
    with path.open("rb") as stream:
        require(file_digest(stream, "sha256").hexdigest() == expected, f"{path.name}: SHA-256 mismatch")


def validate_run(run, plan, spec, row, count):
    fields = ("kind", "stage", "arm_a", "arm_b", "order", "operations_per_block", "warmup_operations")
    require(all(run[key] == spec[key] for key in fields), "run differs from registered configuration")
    require((plan["family"], plan["route"], plan["payload_bytes"], plan["phase"], plan["seed"])
            == ("read", "owner", 128, "h4-ax42", 75007), "wrong owner GET plan")
    require((run["partitions"], run["replication_factor"], run["payload_bytes"], run["seed"],
             run["network_kind"], run["tcp_wire"], run["rate"], run["paced_in_flight_limit"])
            == (271, 2, 128, 75007, "private_netns", None, RATE, 1024),
            "wrong run fixture or transport scope")
    owners = plan["placement"]["primary"]
    require(len(owners) == 271 and set(owners) == {0, 1, 2}, "invalid partition ownership")
    slots = plan["slots"]
    require(len(slots) == count, "short operation plan")
    for i, operation in enumerate(slots):
        require(operation["id"] == i and operation["operation"] == "get" and not operation["predecessors"]
                and len(operation["partitions"]) == 1, f"invalid operation plan ID {i}")
        partition = operation["partitions"][0]
        require(integer(partition) and partition < len(owners)
                and operation["owner"] == operation["endpoint"] == owners[partition],
                f"plan owner mismatch at ID {i}")
    planned = plan["placement"]["members"]
    require(len(run["members"]) == len(planned) == 3, "expected three physical slots")
    leader = plan["placement"]["leader"]["node_id"]
    require([m["node_id"] for m in planned].count(leader) == 1, "bad leader roster")
    require(row["leader_slot"] in range(3) and planned[row["leader_slot"]]["node_id"] == leader,
            "leader slot disagrees with H4 summary")
    for slot, member in enumerate(run["members"]):
        require(member["slot"] == slot and member["node_id"] == planned[slot]["node_id"]
                and member["connection_generation"] == 75001 + slot and member["loopback"] is True,
                f"invalid member or connection generation at slot {slot}")


def raft_id(node):
    # grid_host.rs::raft_node_id uses stable_nonzero_hash (FNV-1a).
    value = 0xcbf29ce484222325
    for byte in node.encode():
        value = (value ^ byte) * 0x100000001b3 % (1 << 64)
    return max(1, value)


def checked_export(data, export, name):
    receipt = export["files"][name]
    return read_json(data / name, receipt["sha256"], receipt["bytes"])


def placement_roster(data, export, analysis, run, leader):
    ready = checked_export(data, export, "control/placement_ready.json")
    final = checked_export(data, export, "control/placement_post_ready.json")
    request = checked_export(data, export, "control/placement_request.json")
    attestation = analysis["grid_thread_attestation"]
    require(analysis["grid_cpu_assignment_verified"] is analysis["grid_cpu_execution_verified"] is True
            and ready["ok"] is final["ok"] is True and request["members"] == attestation["members"]
            and ready["request_sha256"] == final["request_sha256"] ==
            export["files"]["control/placement_request.json"]["sha256"],
            "grid placement receipts disagree")
    roster = []
    require(len(ready["after"]) == len(final["after"]) == len(request["members"]) == 3,
            "incomplete grid placement")
    for slot, attested in enumerate(request["members"]):
        member = run["members"][slot]
        expected = (member["pid"], attested["grid_tid"], attested["grid_start_ticks"])
        for receipt in (ready["after"][slot], final["after"][slot]):
            require(tuple(receipt[k] for k in ("pid", "tid", "start_ticks")) == expected
                    and receipt["mask"] == [slot + 1] and attested["slot"] == slot
                    and receipt["netns_inode"] == analysis["private_netns_inode"],
                    f"CPU or worker identity differs at physical slot {slot}")
        require(final["after"][slot]["processor"] == slot + 1, f"executed grid CPU differs at physical slot {slot}")
        roster.append({"slot": slot, "role": "leader" if slot == leader else "follower",
                       "node_id": member["node_id"], "raft_id": str(raft_id(member["node_id"])),
                       "grid_cpu": slot + 1, "pid": member["pid"], "grid_tid": attested["grid_tid"],
                       "process_start_ticks": analysis["process_identities"][slot + 1][1],
                       "generation": member["connection_generation"]})
    return roster


def load_attempt(root, summary, ledger, mode):
    position = MODES[mode]
    name = f"get-{mode}-observation-1"
    row = summary["slots"][position]
    entry = ledger["attempts"][position]
    attempt = root / "controller-01/campaign-source-06/attempts" / name
    require((row["slot"], row["id"], row["status"], row["result"], row["measured_ids"], row["gate"])
            == (position, name, "completed", "verified", 2 * len(BLOCKS) * N, False)
            and entry["status"] == "completed" and entry["exit_code"] == 0 and entry["stop_reason"] is None,
            "H4 observation control outcome differs")
    spec = entry["attempt"]
    require((spec["slot"], spec["attempt_id"], spec["stage"], spec["kind"], spec["order"],
             spec["operations_per_block"], spec["warmup_operations"])
            == (position, name, "observation", "owner_get", ORDER, N, 1024)
            and spec["arm_a"] == row["arm_a"] == {"generator": mode, "marked": False}
            and spec["arm_b"] == row["arm_b"] == {"generator": mode, "marked": True},
            "observation slot, mode or block order differs")
    require(entry["evidence"] == f"attempts/{name}/archive/data/evidence"
            and entry["analysis"] == {"path": f"attempts/{name}/analysis.json",
                                      "sha256": row["analysis_sha256"], "status": "verified"}
            and (entry["registration_sha256"], entry["build_receipt_sha256"])
            == (summary["registration_sha256"], summary["build_receipt_sha256"]),
            "H4 observation analysis ledger disagrees with summary")
    analysis = read_json(attempt / "analysis.json", row["analysis_sha256"])
    require((analysis["attempt_id"], analysis["status"], analysis["qualification"], analysis["tcp_wire"],
             analysis["registration_sha256"], analysis["protocol_sha256"], analysis["checked_passport_sha256"])
            == (name, "verified", False, None, summary["registration_sha256"], summary["protocol_sha256"],
                summary["passport_sha256"])
            and analysis["comparison"]["p99"] == row["p99_ns"] and len(analysis["blocks"]) == len(ORDER),
            "analysis scope, comparison or registration differs")
    digest_file(attempt / "archive/evidence.tar.gz", row["archive_sha256"])
    data = attempt / "archive/data"
    export = read_json(data / "export-receipt.json", analysis["export_manifest_sha256"])
    require((export["key"], export["scope"], export["area"]) == (name, "ax42-source-06", "attempts"),
            "export receipt belongs to a different attempt")
    receipt = checked_export(data, export, "attempt-receipt.json")
    for key in ("attempt", "started_utc", "finished_utc", "exit_code", "status", "stop_reason",
                "placement_before", "placement_after", "netns_inode"):
        require(receipt[key] == entry[key], f"attempt receipt disagrees with H4 ledger: {key}")
    evidence = data / "evidence"
    manifest = checked_export(data, export, "evidence/manifest.json")["files"]
    require(analysis["manifest_sha256"] == export["files"]["evidence/manifest.json"]["sha256"],
            "analysis disagrees with exported native manifest")
    require(all(export["files"][f"evidence/{file}"]["sha256"] == digest
                for file, digest in manifest.items()), "native and exported manifests disagree")
    plan = read_json(evidence / "plan.json", manifest["plan.json"])
    run = read_json(evidence / "run.json", manifest["run.json"])
    verdict = read_json(evidence / "verdict.json", manifest["verdict.json"])
    preload = read_json(evidence / "preload.json", manifest["preload.json"])
    require((verdict["passed"], verdict["error"], verdict["attempted_blocks"], verdict["planned_blocks"])
            == (True, None, 8, 8) and preload["issue"] is None and preload["outside_window"] is True
            and preload["plan_sha256"] == analysis["plan"]["sha256"] == manifest["plan.json"],
            "native verdict, preload or plan digest differs")
    validate_run(run, plan, spec, row, N)
    roles = placement_roster(data, export, analysis, run, row["leader_slot"])
    config = checked_export(data, export, "config.json")
    require(all(config[k] == run[k] for k in ("arm_a", "arm_b", "order", "operations_per_block"))
            and config["control"]["pacer_cpu"] == 4, "exported runtime configuration differs")
    network = analysis["network"]
    require(network["configured_one_way_us"] == 100 and network["effective_emulated_round_trip_ns"] == 199936,
            "recorded network delay configuration differs")
    return (evidence, manifest, plan, row, analysis, roles, preload["value_sha256"], {
        "attempt": name, "campaign_slot": position, "mode": mode, "arm": "B", "block_order": run["order"],
        "blocks": list(BLOCKS), "get_payload_bytes": 128, "route": "owner", "partition_count": run["partitions"],
        "replication_factor": run["replication_factor"], "seed": run["seed"], "background_puts": 0,
        "paced_target_per_second": None if mode == "c1" else run["rate"],
        "in_flight_limit": 1 if mode == "c1" else run["paced_in_flight_limit"], "configured_pacer_cpu": 4,
        "network": {k: network[k] for k in ("scope", "configured_one_way_us", "effective_emulated_round_trip_ns",
                                           "fixture_to_member", "member_tcp_info", "netem_readbacks")},
        "roster": roles, "readiness_probes": run["readiness_probes"], "tcp_wire": run["tcp_wire"],
        "observation_control_p99": row["p99_ns"], "observation_control_status": analysis["status"],
        "archive_sha256": row["archive_sha256"], "analysis_sha256": row["analysis_sha256"],
        "export_manifest_sha256": analysis["export_manifest_sha256"], "manifest_sha256": analysis["manifest_sha256"],
        "native_plan_sha256": manifest["plan.json"],
        "qualified": False,
    })


def receipt_boundary(raw, frozen, previous, count):
    epoch, sizes = previous
    require(len(sizes) == 3, "missing earlier receipt state")
    if not raw["marked"]:
        require(raw["server_marks"] is None, "events present in unmarked block")
        off = raw["server_off"]["Ok"]
        require(off["epoch"] == epoch + 1 and off["unchanged"] is True
                and off["expected_total_file_bytes"] == sizes
                and off["receipts"] == [{"written": 0, "dropped": 0, "total_file_bytes": b} for b in sizes],
                "off-only marker receipt differs")
        written = [0, 0, 0]
        epoch = off["epoch"]
    else:
        marks = raw["server_marks"]
        require(raw["server_off"] is None and marks["epoch"] == epoch + 2 and not marks["errors"]
                and marks["scope"] == "process_relative_monotonic_ns", "invalid marker epoch, scope or collector")
        check = frozen["server_marks"]
        require(check["complete"] is True and check["joined"] == check["expected"] == count
                and check["missing_joins"] == 0 and not check["collector_errors"], "H4 server joins were incomplete")
        observed = Counter(event["slot"] for event in marks["rows"])
        require(set(observed) == {0, 1, 2} and len(marks["receipts"]) == 3, "incomplete marker roster")
        written = []
        next_sizes = []
        for i, receipt in enumerate(marks["receipts"]):
            require(all(integer(receipt[key]) for key in ("written", "dropped", "total_file_bytes"))
                    and receipt["dropped"] == 0 and receipt["written"] >= observed[i]
                    and receipt["total_file_bytes"] > sizes[i], f"contradictory marker receipt at slot {i}")
            written.append(receipt["written"])
            next_sizes.append(receipt["total_file_bytes"])
        sizes = next_sizes
        epoch = marks["epoch"]
    require(frozen["server_marker_boundary"] == {"written": written, "total_file_bytes": sizes},
            "marker boundary disagrees with frozen H4 analysis")
    return epoch, sizes


def check_block(raw, frozen, plan, roster, index, mode, count, plan_sha):
    require((raw["index"], frozen["block"], raw["arm"], frozen["arm"], raw["generator"], frozen["generator"])
            == (index, index, ORDER[index], ORDER[index], mode, mode)
            and raw["marked"] is (index in BLOCKS) and raw["plan_sha256"] == plan_sha, "block identity differs")
    require(raw["passed"] is True and raw["issue"] is None and not frozen["findings"]
            and raw["placement_stable"] is raw["write_counters_unchanged"] is True, "failed GET block")
    for when in ("before", "after"):
        require(raw["placement"][when]["Ok"] == plan["placement"], f"changed owner/leader placement at {when}")
    writes = raw["write_counters"]
    require(writes["before"]["Ok"] == writes["after"]["Ok"] and len(writes["after"]["Ok"]) == 3,
            "background writes detected or counter evidence absent")
    leader = plan["placement"]["leader"]
    for when in ("before", "at_window", "after"):
        probes = raw["readiness"][when]["Ok"]
        require([probe["slot"] for probe in probes] == [0, 1, 2], f"incomplete readiness roster at {when}")
        for probe in probes:
            live = probe["consensus"]
            require(probe["status"] == 200 and probe["imap"]["ready"] is True
                    and live["quorum_ok"] is True and live["source"] == "live"
                    and set(live["voter_ids"]) == {int(member["raft_id"]) for member in roster}
                    and (live["term"], live["epoch"], live["leader"], probe["imap"]["epoch"])
                    == (leader["term"], leader["epoch"], leader["node_id"], leader["epoch"]),
                    f"inconsistent ready/quorum/leader at {when}")
    phase = frozen["measurement"]
    require(phase["passed"] is True and phase["first_failure_id"] is None
            and all(phase[k] == count for k in ("planned", "issued", "released", "reaped"))
            and not phase["terminal_failures"] and not phase["unissued"], "incomplete H4 GET denominator")


def by_id(rows, count, label):
    require(len(rows) == count, f"{label}: missing or excess ID")
    result = {}
    for row in rows:
        op = row["id"]
        require(integer(op) and op < count and op not in result, f"{label}: invalid or duplicate ID {op}")
        result[op] = row
    return result


def ordered(stamps, label):
    require(all(integer(x) for x in stamps) and all(a <= b for a, b in zip(stamps, stamps[1:])),
            f"{label}: invalid monotonic clock order")


def uint_string(value):
    require(isinstance(value, str) and value.isascii() and value.isdecimal(), "invalid decimal marker field")
    return int(value)


def validate_send(event, fields, slot, raft_slots, leader):
    require(len(fields) == SEND[event] and fields[0] in KINDS, "invalid send stage fields")
    kind, src, dst = fields[:3]
    source, target = raft_slots.get(uint_string(src)), raft_slots.get(uint_string(dst))
    require(source == slot and target is not None and target != source, "Raft sender/target differs from roster")
    if kind in {"MsgHeartbeat", "MsgReadIndexResp"}:
        require(source == leader, "Raft message has unexpected leader source")
    else:
        require(target == leader, "Raft message has unexpected leader target")
    if event == "send_finished":
        require(fields[3] in ("true", "false"), "invalid Raft send outcome")
    if event == "send_started":
        require(fields[3] == "", "invalid send start marker")
    else:
        uint_string(fields[-1])
    return kind, source, target


def server_index(rows, roster):
    requests, proofs, messages = defaultdict(dict), defaultdict(dict), defaultdict(list)
    raft_slots = {int(member["raft_id"]): member["slot"] for member in roster}
    leader = next(member["slot"] for member in roster if member["role"] == "leader")
    for row in rows:
        slot, stamp, event, context, fields = (row[k] for k in
                                              ("slot", "server_mono_ns", "event", "context", "fields"))
        require(integer(slot) and slot < 3 and integer(stamp) and CONTEXT.fullmatch(context),
                "invalid server marker timestamp, slot or context")
        if event in INVOKE:
            require(context == ZERO_CONTEXT and len(fields) == INVOKE[event], "invalid invocation marker")
            generation, correlation = map(uint_string, fields[:2])
            require(generation == roster[slot]["generation"] and correlation > 0, "invalid invocation identity")
            key = slot, generation, correlation
            target = requests[key]
        else:
            require(context != ZERO_CONTEXT, "server context is absent")
            if event in SEND:
                kind, source, dest = validate_send(event, fields, slot, raft_slots, leader)
                messages[context].append((event, kind, source, dest, stamp, *fields[3:]))
                continue
            require(event in PROOF or event == "cancel", f"unknown server marker {event}")
            target = proofs[slot, context]
        require(event not in target, f"duplicate server {event}")
        target[event] = stamp, fields
    return requests, proofs, messages


def message_summary(marks, owner=None):
    counts = Counter()
    directions = defaultdict(lambda: [0, 0])
    for event, kind, source, target, stamp, *fields in marks:
        if owner is not None:
            if kind == "MsgReadIndex":
                require(source == owner, "different owner sent this GET's MsgReadIndex")
            if kind == "MsgReadIndexResp":
                require(target == owner, "ReadIndex response targets a different owner")
        state = event.removeprefix("send_")
        if event == "send_finished":
            state = "finished_ok" if fields[0] == "true" else "finished_failed"
        counts[f"{kind}.{state}"] += 1
        directions[kind, source, target][event != "send_started"] += 1
    # The export can contain repeated heartbeats and partial send lifecycles.
    # Only multiplicities are compared. No send terminal is chosen as quorum evidence.
    coverage = sum(abs(a - b) for a, b in directions.values())
    return counts, coverage


@dataclass(slots=True)
class Sample:
    block: int
    id: int
    slot: int
    reply: int
    done: int
    sdk_reply: int
    parts: tuple[int, ...]
    readiness_proxy: bool = False
    send_started_mask: int = 0
    send_cancelled_mask: int = 0
    control_count: int = 0
    control_twice: tuple[int, ...] = ()
    alternate_read_index_twice: int | None = None
    proxy_control_removed: int = 0


def joined_sample(block, client, trace, request, proof):
    require(set(request) == set(INVOKE) and set(proof) == {"index_done", "owner_read"},
            "missing server stages or contradictory terminal outcome")
    stamps = (client["scheduled_ns"], client["released_ns"], client["permit_ns"], client["worker_start_ns"],
              client["key_ready_ns"], client["primary"]["start_ns"], trace["invoke_submit_ns"],
              trace["grpc_request_stream_poll_ns"], trace["grpc_decoded_response_ns"], trace["invoke_done_ns"],
              client["primary"]["reply_ns"], client["done_ns"])
    ordered(stamps, "client")
    schedule, _, _, _, _, sdk, _, poll, decode, _, reply, done = stamps
    dispatch = request["hc2_dispatch"][0]
    index_done, elapsed = proof["index_done"]
    require(len(elapsed) == 1, "invalid ReadIndex elapsed field")
    # request_read_index starts wait_started before timeout_at; elapsed is
    # evaluated just before trace::record obtains its process-local timestamp.
    start = index_done - uint_string(elapsed[0])
    owner_read, fields = proof["owner_read"]
    require(len(fields) == 7 and fields[0] == "true", "owner read failed or has invalid fields")
    total, routing, quorum, lane, prefix, lookup = map(uint_string, fields[1:])
    require(routing + quorum + lane + prefix + lookup <= total
            and quorum == uint_string(request["hc2_read_quorum"][1][2]),
            "owner duration fields contradict hc2 quorum or overlap")
    dispatch_done = request["hc2_dispatch_done"][0]
    response_poll = request["hc2_reply_grpc_poll"][0]
    server = (dispatch, start, index_done, request["h2_get_read_index_context"][0],
              request["hc2_read_quorum"][0], owner_read, dispatch_done, response_poll)
    ordered(server, "server within owner process")
    external = (decode - poll) - (response_poll - dispatch)
    require(external >= 0, "client poll-to-decode shorter than same-ID server window")
    parts = (poll - schedule, external, start - dispatch, index_done - start,
             owner_read - index_done, dispatch_done - owner_read, response_poll - dispatch_done,
             reply - decode, done - reply)
    require(sum(parts[:-1]) == reply - schedule and sum(parts) == done - schedule, "partition does not close")
    return Sample(block, client["id"], client["owner_slot"], reply - schedule, done - schedule, reply - sdk, parts)


def valid_clock_anchor(phase, mode):
    clock = phase["clock"]
    lo, hi, start = (clock[key] for key in ("bridge_before_ns", "bridge_after_ns", "start_mono_ns"))
    ordered((lo, hi), "client phase clock bridge")
    lead = clock["start_lead_ns"]
    require(lead == (0 if mode == "c1" else 5_000_000) and integer(start) and lo + lead <= start <= hi + lead,
            "invalid client phase clock origin")


def validate_release(client, release, mode, previous_done, clock):
    schedule, released = client["scheduled_ns"], client["released_ns"]
    decision, wake, kind = (release[k] for k in ("decision_ns", "wake_ns", "wake_kind"))
    ordered((schedule, released), "client schedule/release")
    if mode == "c1":
        require(schedule == previous_done and kind == "closed" and wake is None, "changed C1 anchor")
        ordered((schedule, decision, released), "C1 release")
        return
    expected = round(Fraction.from_float(client["id"] / RATE) * 1_000_000_000)
    require(schedule == expected and kind in ("slept", "already_due"), "changed paced schedule or wake kind")
    if mode == "tokio":
        if kind == "slept":
            require(decision < schedule or decision == schedule == 0, "sleep decided after deadline")
            ordered((decision, schedule, wake, released), "Tokio sleep release")
        else:
            require(wake is None, "already-due Tokio release contains a wake")
            ordered((schedule, decision, released), "Tokio already-due release")
        return
    start = clock["start_mono_ns"]
    deadline, decided, woke, produced, received = (release[k] for k in (
        "deadline_mono_ns", "decision_mono_ns", "wake_mono_ns", "producer_release_mono_ns", "ticket_receive_ns"))
    ordered((decided, produced), "Linux producer clock")
    ordered((received, released), "Linux dispatcher clock")
    upper_origin = clock["bridge_after_ns"] + clock["start_lead_ns"]
    require(deadline == start + schedule and decision == max(0, decided - start)
            and release["producer_release_ns"] == max(0, produced - start)
            and produced <= upper_origin + received, "contradictory Linux ticket clock bridge")
    if kind == "slept":
        ordered((decided, deadline, woke, produced), "Linux sleep release")
        require(decided < deadline and wake == max(0, woke - start), "invalid Linux wake")
    else:
        require(wake is woke is None and decided >= deadline, "invalid Linux already-due release")


def inspect_block(raw, roster, plan, count, mode, value_sha, details):
    index = raw["index"]
    measurement = raw["measurement"]
    phase, transport = measurement["phase"], measurement["transport"]
    require(measurement["passed"] is True and phase["planned"] == count and phase["first_failure_id"] is None
            and transport["tcp_wire"] is None and transport["repeated_stages"] == 0, "bad client evidence scope/outcome")
    valid_clock_anchor(measurement, mode)
    calls = by_id(phase["attempts"], count, "GET")
    traces = by_id(transport["rows"], count, "client trace")
    releases = by_id(measurement["releases"], count, "release")
    reaps = by_id(measurement["reaps"], count, "reap")
    requests, proofs, messages = server_index(raw["server_marks"]["rows"], roster)
    used_requests, used_contexts = set(), {}
    samples, per_id = [], {}
    for i, operation in enumerate(plan["slots"]):
        require(i < count and operation["id"] == i, "joined operation plan identity mismatch")
        client, trace, reap, release = calls[i], traces[i], reaps[i], releases[i]
        slot = operation["owner"]
        require(client["owner_slot"] == client["endpoint_slot"] == slot
                and trace["generation"] == roster[slot]["generation"], f"ID {i}: routed owner or generation differs")
        require(client["issue"] is client["primary"]["issue"] is client["restore"] is client["key_return_ns"] is None
                and client["observed_value_sha256"] == value_sha, f"ID {i}: wrong GET outcome or payload")
        try:
            validate_release(client, release, mode, calls[i - 1]["done_ns"] if i else 0, measurement["clock"])
            ordered((client["done_ns"], reap["reaped_ns"], phase["elapsed_ns"]), "completion and reap")
        except ValueError as error:
            raise ValueError(f"ID {i}: {error}") from error
        correlation = trace["correlation"]
        require(integer(correlation) and correlation > 0, f"ID {i}: invalid correlation")
        key = slot, trace["generation"], correlation
        require(key in requests and key not in used_requests, f"ID {i}: absent or reused invocation identity")
        used_requests.add(key)
        request = requests[key]
        require("h2_get_read_index_context" in request, f"ID {i}: missing ReadIndex context binding")
        context = request["h2_get_read_index_context"][1][2]
        require(CONTEXT.fullmatch(context) and context != ZERO_CONTEXT and context not in used_contexts
                and (slot, context) in proofs, f"ID {i}: missing, wrong slot or reused ReadIndex context")
        used_contexts[context] = slot
        proof = proofs[slot, context]
        try:
            sample = joined_sample(index, client, trace, request, proof)
        except ValueError as error:
            raise ValueError(f"ID {i}: {error}") from error
        samples.append(sample)
        per_id[i] = context, request, proof
    require(len(samples) == count and used_requests == requests.keys(), "unexpected invocation or incomplete joins")
    unrelated = defaultdict(list)
    for (slot, context), proof in proofs.items():
        if context in used_contexts:
            require(used_contexts[context] == slot, "GET context has a proof on a different physical slot")
        else:
            require(set(proof) == {"index_done"}, "additional owner read or failed unbound context")
            stamp, fields = proof["index_done"]
            require(len(fields) == 1 and stamp >= uint_string(fields[0]), "invalid unbound index_done")
            unrelated[slot].append((stamp - uint_string(fields[0]), stamp))

    related_counts, unrelated_counts = Counter(), Counter()
    unmatched = [0, 0]
    for sample in samples:
        _, request, _ = per_id[sample.id]
        dispatch = request["hc2_dispatch"][0]
        response = request["hc2_reply_grpc_poll"][0]
        sample.readiness_proxy = any(dispatch < end and start < response for start, end in unrelated[sample.slot])
    controls = choose_controls(samples)
    alternative = choose_controls(samples, exclude_overlap=True)
    control_candidates = [sample for pool in control_pool(samples).values() for sample in pool]
    for sample in samples:
        context, request, proof = per_id[sample.id]
        marks = messages.pop(context, [])
        counts, coverage = message_summary(marks, sample.slot)
        related_counts.update(counts)
        unmatched[0] += coverage
        sample.send_started_mask = sum(1 << i for i, kind in enumerate(KINDS) if counts[f"{kind}.started"])
        sample.send_cancelled_mask = sum(1 << i for i, kind in enumerate(KINDS) if counts[f"{kind}.cancelled"])
        key = sample.block, sample.id
        selected = controls[key]
        sample.control_count = len(selected)
        if selected:
            sample.control_twice = tuple(median_twice([other.parts[i] for other in selected]) for i in range(len(PARTS)))
        selected_alternate = alternative[key]
        sample.proxy_control_removed = sum(other.readiness_proxy for other in selected)
        if selected_alternate:
            sample.alternate_read_index_twice = median_twice(
                [other.parts[READ_INDEX_PART] for other in selected_alternate])
        if details:
            detail = {
                "mode": mode, "block": index, "id": sample.id, "slot": sample.slot,
                "grid_cpu": roster[sample.slot]["grid_cpu"], "partition": plan["slots"][sample.id]["partitions"][0],
                "generation": traces[sample.id]["generation"], "correlation": traces[sample.id]["correlation"],
                "read_index_context": context, "reply_ns": sample.reply, "done_ns": sample.done,
                "parts_ns": dict(zip(PARTS, sample.parts)),
                "client_phase_ns": client_stages(calls[sample.id], traces[sample.id]),
                "owner_process_ns": {key: value[0] for key, value in (request | proof).items()},
                "owner_read_fields": proof["owner_read"][1],
                "control_ids": [other.id for other in selected],
                "read_index_control_ids_excluding_overlap_proxy": [other.id for other in selected_alternate],
                "control_segment_medians_ns": dict(zip(PARTS, map(half_ns, sample.control_twice))),
                "intersects_unbound_index_done_interval_proxy": sample.readiness_proxy,
                "raft_send_marks": [
                    {"event": event, "kind": kind, "source_slot": source, "target_slot": target,
                     "source_process_ns": stamp, "fields": fields}
                    for event, kind, source, target, stamp, *fields in marks],
            }
            details.write(json.dumps(detail, separators=(",", ":")) + "\n")
    for marks in messages.values():
        counts, coverage = message_summary(marks)
        unrelated_counts.update(counts)
        unmatched[1] += coverage
    return samples, {
        "process_relative_receipts": raw["server_marks"]["receipts"],
        "exported_by_slot": dict(Counter(row["slot"] for row in raw["server_marks"]["rows"])),
        "matched_get_send_event_counts": related_counts,
        "unbound_send_event_counts": unrelated_counts,
        "unpaired_send_multiplicity": dict(zip(("joined_get", "unbound"), unmatched)),
        "read_index_control_pool": {"candidates": len(control_candidates),
                                    "candidates_with_overlap_proxy": sum(x.readiness_proxy for x in control_candidates)},
        "unbound_index_done_by_slot": {
            slot: {"count": len(windows), "inter_completion_gap": quantiles(
                b - a for a, b in zip(ends, ends[1:]))}
            for slot, windows in unrelated.items()
            for ends in [sorted(end for _, end in windows)]
        },
        "start_lead_ns": measurement["clock"]["start_lead_ns"],
        "peak_active": phase["peak_active"],
        "window_ns": measurement["window_end_ns"],
        "completed_in_window": sum(sample.done + calls[sample.id]["scheduled_ns"] <= measurement["window_end_ns"]
                                   for sample in samples),
    }


def client_stages(client, trace):
    return {**{k: client[k] for k in ("scheduled_ns", "released_ns", "done_ns")},
            **client["primary"],
            **{k: trace[k] for k in ("grpc_request_stream_poll_ns", "grpc_decoded_response_ns",
                                     "invoke_submit_ns", "invoke_done_ns")}}


def rank(n, percent, scale=100):
    return (n * percent + scale - 1) // scale


def median_twice(values):
    ordered_values = sorted(values)
    m = len(ordered_values) // 2
    return ordered_values[m] + ordered_values[(len(ordered_values) - 1) // 2]


def half_ns(value):
    return value / 2 if value % 2 else value // 2


def quantiles(values):
    ordered_values = sorted(values)
    n = len(ordered_values)
    return {
        "n": n,
        **{f"p{label}_ns": ordered_values[rank(n, pc, 1000) - 1]
           for label, pc in (("50", 500), ("99", 990), ("999", 999)) if n},
        "max_ns": ordered_values[-1] if n else None,
    }


def middle(ordered_samples):
    n = len(ordered_samples)
    return ordered_samples[max(0, rank(n, 40) - 1):rank(n, 60)]


def control_pool(block_samples):
    strata = defaultdict(list)
    for sample in block_samples:
        # The attested grid CPU is fixed by physical slot in every block.
        strata[sample.block, sample.slot].append(sample)
    return {
        key: sorted(middle(sorted(samples, key=lambda x: (x.reply, x.id))), key=lambda x: x.id)
        for key, samples in strata.items()
    }


def choose_controls(samples, exclude_overlap=False):
    pools = control_pool(samples)
    if exclude_overlap:
        # Freeze the original rank window first. Filtering never promotes a
        # previously out-of-band candidate into the pool.
        pools = {key: [sample for sample in pool if not sample.readiness_proxy] for key, pool in pools.items()}
    ids = {key: [sample.id for sample in pool] for key, pool in pools.items()}
    controls = {}
    for sample in samples:
        key = sample.block, sample.slot
        pool, pool_ids = pools[key], ids[key]
        pivot = bisect_left(pool_ids, sample.id)
        # Only the five closest on either side can make the final five. The
        # extra right candidate allows for the target ID at the pivot.
        candidates = pool[max(0, pivot - 5):pivot + 6]
        controls[sample.block, sample.id] = sorted(
            (x for x in candidates if x.id != sample.id),
            key=lambda x: (abs(x.id - sample.id), x.id),
        )[:5]
    return controls


def dominant(samples, end):
    counts = Counter()
    for row in samples:
        parts = row.parts[:-1] if end == "reply" else row.parts
        largest = max(parts)
        indices = [i for i, duration in enumerate(parts) if duration == largest]
        counts[PARTS[indices[0]] if len(indices) == 1 else "tie"] += 1
    return dict(counts)


def cohort_profile(samples):
    return {
        "n": len(samples),
        "latency": {end: quantiles(getattr(x, end) for x in samples) for end in ENDPOINTS},
        "partition_ns": {key: quantiles(x.parts[i] for x in samples) for i, key in enumerate(PARTS)},
        "largest_interval_counts": {end: dominant(samples, end) for end in ENDPOINTS},
        "readiness_overlap_proxy_count": sum(row.readiness_proxy for row in samples),
        "get_ids_with_raft_send_started": {
            kind: sum(bool(row.send_started_mask & (1 << i)) for row in samples) for i, kind in enumerate(KINDS)},
        "get_ids_with_raft_send_cancelled": {
            kind: sum(bool(row.send_cancelled_mask & (1 << i)) for row in samples) for i, kind in enumerate(KINDS)},
    }


def latency_order(samples, endpoint):
    return sorted(samples, key=lambda x: (getattr(x, endpoint), x.block, x.id))


def describe(samples, all_tail):
    shape = {"all": cohort_profile(samples)}
    for end in ENDPOINTS:
        ordered_samples = latency_order(samples, end)
        p99 = rank(len(samples), 99)
        local = ordered_samples[p99:]
        global_tail = [x for x in samples if (x.block, x.id) in all_tail[end]]
        shape[end] = {
            "p99_rank": p99,
            "middle_40_to_60_percent": cohort_profile(middle(ordered_samples)),
            "positions_after_p99": cohort_profile(local),
            "arm_tail_subset": cohort_profile(global_tail),
            "strictly_over_local_p99": sum(getattr(x, end) > getattr(ordered_samples[p99 - 1], end) for x in local),
        }
    return shape


def thresholds(samples, end, limit):
    result = {key: [] for key in COHORTS}
    for sample in samples:
        duration = getattr(sample, end)
        if duration >= limit - BAND:
            result["band_and_above"].append(sample)
            result["within_band" if duration <= limit + BAND else "above_band"].append(sample)
        if duration > limit:
            result["over_limit"].append(sample)
    return result


def replacement(targets, end, baseline, limit, whole_baseline):
    parts = PARTS[:-1] if end == "reply" else PARTS
    limit_twice = 2 * limit
    stats = {}
    controlled = [x for x in targets if x.control_count]
    for i, key in enumerate(parts):
        fixed = lost = zero_fixed = 0
        for row in targets:
            duration = getattr(row, end)
            residual = duration - row.parts[i]
            old = duration > limit
            zero_fixed += old and residual <= limit
            if row.control_count:
                replaced = 2 * residual + row.control_twice[i] > limit_twice
                fixed += old and not replaced
                lost += replaced and not old
        stats[key] = {
            "target_segment": quantiles(x.parts[i] for x in targets),
            "median_of_matched_control_medians_ns": median_twice([x.control_twice[i] for x in controlled]) / 4
            if controlled else None,
            "fixed_by_control": fixed,
            "new_over_limit_by_control": lost,
            "after_control": baseline - fixed + lost,
            "whole_arm_after_control_in_this_group": whole_baseline - fixed + lost,
            "fixed_by_zero_upper_bound": zero_fixed,
            "after_ideal_zero": baseline - zero_fixed,
            "whole_arm_after_ideal_zero_in_this_group": whole_baseline - zero_fixed,
        }
    return {
        "target_ids": len(targets),
        "targets_over_limit": sum(getattr(x, end) > limit for x in targets),
        "targets_unbound_index_done_overlap_proxy": sum(x.readiness_proxy for x in targets),
        "comparison_gets_per_target_counts": dict(Counter(x.control_count for x in targets)),
        "one_segment_at_a_time": stats,
    }


def sensitivity(samples, end, limit, whole_baseline):
    baseline = sum(getattr(x, end) > limit for x in samples)
    n = len(samples)
    return {
        "n": n, "nearest_rank_allowance": n - rank(n, 99), "before": baseline,
        "whole_arm_before": whole_baseline,
        "target_cohorts": {
            key: replacement(rows, end, baseline, limit, whole_baseline)
            for key, rows in thresholds(samples, end, limit).items()
        },
    }


def readiness_control_sensitivity(samples, end, limit):
    baseline = sum(getattr(x, end) > limit for x in samples)
    target = thresholds(samples, end, limit)["band_and_above"]
    ri = READ_INDEX_PART
    slices = {
        "all_targets": target,
        "visible_overlap_targets": [x for x in target if x.readiness_proxy],
        "other_targets": [x for x in target if not x.readiness_proxy],
    }
    results = {}
    for key, rows in slices.items():
        old_count = original_after = alternate_after = 0
        alternate_missing = selection_changed = removed_uses = 0
        for sample in rows:
            elapsed = getattr(sample, end)
            elapsed_without_index_twice = 2 * (elapsed - sample.parts[ri])
            original = sample.control_twice[ri] if sample.control_count else 2 * sample.parts[ri]
            alternate = sample.alternate_read_index_twice
            alternate_missing += alternate is None
            original_after += elapsed_without_index_twice + original > 2 * limit
            alternate_after += (elapsed_without_index_twice +
                                (alternate if alternate is not None else 2 * sample.parts[ri])) > 2 * limit
            old_count += elapsed > limit
            selection_changed += sample.proxy_control_removed > 0
            removed_uses += sample.proxy_control_removed
        results[key] = {
            "target_ids": len(rows),
            "target_over_limit_before": old_count,
            "target_over_limit_after_original_control": original_after,
            "target_over_limit_after_filtered_control": alternate_after,
            "whole_arm_after_original_control": baseline - old_count + original_after,
            "whole_arm_after_filtered_control": baseline - old_count + alternate_after,
            "targets_with_changed_control_selection": selection_changed,
            "uses_of_overlapping_original_donors_removed": removed_uses,
            "targets_without_filtered_control": alternate_missing,
        }
    return {"arm_n": len(samples), "before": baseline, "nearest_rank_allowance": len(samples) - rank(len(samples), 99),
            "target_slices": results}


def observation(root, summary, ledger, mode, details):
    evidence, manifest, plan, frozen_row, frozen, roster, value_sha, config = load_attempt(root, summary, ledger, mode)
    block_receipts = {}
    samples = []
    previous = 0, [0, 0, 0]
    for index in range(len(ORDER)):
        filename = f"block-{index:03d}.json"
        try:
            raw = read_json(evidence / filename, manifest[filename])
            frozen_block = frozen["blocks"][index]
            check_block(raw, frozen_block, plan, roster, index, mode, N, manifest["plan.json"])
            previous = receipt_boundary(raw, frozen_block, previous, N)
            if index in BLOCKS:
                block, receipt = inspect_block(raw, roster, plan, N, mode, value_sha, details)
                expected = frozen_block["measurement"]
                completed = receipt["completed_in_window"]
                require((completed, len(block) - completed, receipt["window_ns"]) ==
                        (expected["completed_in_window"], expected["completed_in_drain"], expected["window_ns"]),
                        "native and H4 analysis window/drain differ")
                block_receipts[index] = {
                    "sha256": manifest[filename], "mark_epoch": previous[0],
                    "completed_in_drain": len(block) - completed, **receipt,
                }
                samples.extend(block)
            del raw
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise ValueError(f"{mode}/{filename}: {error}") from error
    require(len(samples) == 49_152, "incomplete marked arm denominator")
    all_tail = {}
    for end in ENDPOINTS:
        tail = latency_order(samples, end)[rank(len(samples), 99):]
        require(len(tail) == 491, "unexpected tail denominator")
        all_tail[end] = {(x.block, x.id) for x in tail}
    groups = {"all": samples, "followers": []}
    for member in roster:
        slot = member["slot"]
        role = member["role"]
        groups[f"{role}_slot_{slot}"] = part = [x for x in samples if x.slot == slot]
        if role == "follower":
            groups["followers"].extend(part)
    for key, checks in frozen_row["p99_ns"].items():
        group = groups[key]
        for clock, attr in (("reply_from_schedule", "reply"), ("reply_from_sdk", "sdk_reply")):
            stats = quantiles(getattr(x, attr) for x in group)
            require((stats["n"], stats["p99_ns"]) == (checks[clock]["count_per_arm"], checks[clock]["b_p99_ns"]),
                    f"{mode}/{key}: H4 p99 {clock} disagrees")
    overall_sensitivity = {}
    historical = {x["limit_ns"]: x for x in frozen_row["historical_sensitivity"]["B"]}
    for limit in LIMITS:
        overall_sensitivity[limit] = {}
        for end in ENDPOINTS:
            arm_before = sum(getattr(x, end) > limit for x in samples)
            expected = historical[limit][end]
            require((arm_before, len(samples)) == (expected["misses_from_schedule"], expected["offered"]),
                    f"{mode}/{limit}/{end}: H4 historical totals disagree")
            overall_sensitivity[limit][end] = {
                key: sensitivity(items, end, limit, arm_before) for key, items in groups.items()
            }
    block_profiles = {}
    for index in BLOCKS:
        local = [x for x in samples if x.block == index]
        block_profiles[index] = {"all": describe(local, all_tail), "by_owner_slot": {
            slot: describe([x for x in local if x.slot == slot], all_tail) for slot in range(3)}}
    window = sum(row["window_ns"] for row in block_receipts.values())
    completed = sum(row["completed_in_window"] for row in block_receipts.values())
    config["marked_result"] = {
        "offered": len(samples), "successful": len(samples), "failed": 0, "window_ns": window,
        "completed_in_window": completed, "completed_in_drain": len(samples) - completed,
        "released_per_window_second": len(samples) * 1_000_000_000 / window,
        "completed_per_window_second": completed * 1_000_000_000 / window,
    }
    return {
        "configuration": config,
        "groups": {key: describe(items, all_tail) for key, items in groups.items()},
        "block_profiles": block_profiles,
        "block_receipts": block_receipts,
        "sensitivity": overall_sensitivity,
        "read_index_control_excluding_visible_overlap_proxy": {
            limit: {end: readiness_control_sensitivity(samples, end, limit) for end in ENDPOINTS}
            for limit in LIMITS
        },
    }


def replay(root, details=None, modes=tuple(MODES)):
    summary = read_json(root / "coordinator-02/summary-data.json", SUMMARY_SHA)
    campaign = root / "controller-01/campaign-source-06"
    ledger = read_json(campaign / "controller.json", summary["controller_sha256"])
    require(summary["qualification"] is False and ledger["scope"] == "ax42-source-06"
            and all(ledger[key] == summary[key] for key in (
                "build_receipt_sha256", "protocol_sha256", "passport_sha256", "registration_sha256"))
            and len(ledger["attempts"]) == len(summary["slots"]) == 34, "source-06 ledger provenance differs")
    return {
        "schema_version": 1,
        "qualification": False,
        "source": {"scope": summary["scope"], "summary_sha256": SUMMARY_SHA,
                   "ledger_sha256": summary["controller_sha256"], **{
                       k: ledger[k] for k in ("build_receipt_sha256", "protocol_sha256", "passport_sha256",
                                              "registration_sha256")}},
        "prior_h4_owner_get_admission": {
            "not_admitted_slots": [x["slot"] for x in summary["slots"] if x.get("result") == "not_admitted"],
            "unissued_slots": [x["slot"] for x in summary["slots"] if x["status"] == "unissued"],
        },
        "method": {
            "quantiles": "nearest rank; ascending (latency_ns, block, ID); arm tail is the 491 positions above rank 48661",
            "control": "per block and physical owner/attested grid CPU, successful 128-byte GETs at inclusive "
                       "nearest ranks 40% to 60% of schedule-to-reply; up to five nearest other IDs ordered by "
                       "(absolute ordinal distance, ID); same controls for reply and done; exact arithmetic medians",
            "sensitivity": "historical limits in ns; strictly greater counts; each replacement changes exactly one "
                           "same-ID duration on the selected cohort, other IDs retain observations; zero is a bound "
                           "on fixed IDs under this frozen-trace substitution",
            "cohorts": {"band_and_above": "latency >= L-50000", "within_band": "L-50000 <= latency <= L+50000",
                        "above_band": "latency > L+50000", "over_limit": "latency > L"},
            "clocks": "client phase and each member use independent origins; compare only durations of the same "
                      "request, and subtract its server dispatch-to-gRPC-response-poll duration from its client "
                      "gRPC-request-poll-to-decode duration. The external residual combines both sides",
            "read_index_start": "estimated on owner clock as index_done stamp minus index_done.fields[0], the "
                                "request_read_index duration read just before logging the marker",
            "readiness_proxy": "overlap between owner dispatch-to-response-poll and an unmatched same-slot "
                               "index_done elapsed window. Unassigned contexts and boundary readiness samples do "
                               "not identify the sampler or exclude other readiness overlap. All IDs are retained",
            "readiness_proxy_sensitivity": "control rank window is unchanged; remove visible overlap donors "
                                           "before selecting neighbors. ReadIndex only, band-and-above targets",
            "raft": "send_* marks describe application send lifecycles; grouping uses the exact GET-bound "
                    "ReadIndex context, member IDs and message direction with multiplicities. Decisive ACK, "
                    "TCP byte/ACK/H2 frame and scheduler readiness boundaries are not available",
        },
        "modes": {mode: observation(root, summary, ledger, mode, details) for mode in modes},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--h4-root", type=Path, default=H4_ROOT, help="original or restored h4-ax42 tree")
    parser.add_argument("--mode", choices=MODES, action="append", help="repeat to select observation modes (all by default)")
    parser.add_argument("--details", type=Path, help="write new per-ID NDJSON at this path, potentially hundreds of MB")
    args = parser.parse_args(argv)
    try:
        if args.details:
            # A failed run can leave a partial NDJSON; the error and exit status
            # identify it and the destination is never silently replaced.
            with args.details.open("x", encoding="utf-8", newline="\n") as details:
                result = replay(args.h4_root, details, tuple(dict.fromkeys(args.mode or MODES)))
        else:
            result = replay(args.h4_root, modes=tuple(dict.fromkeys(args.mode or MODES)))
        json.dump(result, sys.stdout, separators=(",", ":"), sort_keys=True)
        print()
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(f"OD-7 H5/H6 replay failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
