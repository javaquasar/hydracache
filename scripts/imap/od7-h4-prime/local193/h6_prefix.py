"""Join a verified, time-bounded C1 prefix to the H6 archive without touching the old reader.

The caller verifies the complete frozen plan digest, window and drain from the
dispatch ledger and supplies the exact count of issued measurement operations.
"""

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "od7-h56/h6"))
import replay
from capture import require


@dataclass(frozen=True)
class BlockInputs:
    block: dict
    plan: dict
    roster: dict
    processes: dict
    diag: Path
    leader_pid: int

    @property
    def epoch(self):
        return self.block["server_marks"]["epoch"] - 1


def load_block(input_dir, block_index):
    evidence = input_dir / "evidence"
    diag = input_dir / "diag"
    run = replay.read_json(evidence / "run.json")
    plan = replay.read_json(evidence / "plan.json")
    block = replay.read_json(evidence / f"block-{block_index:03}.json")
    require(block["index"] == block_index, "requested block identity differs")
    roster = {row["slot"]: row for row in run["members"]}
    require(len(run["members"]) == 3 and set(roster) == {0, 1, 2}, "invalid physical slot roster")
    processes = {}
    for member in roster.values():
        pid = member["pid"]
        process = replay.read_trace(diag / f"h6-{pid}.tsv")
        require(pid not in processes and process.node == replay.raft_node_id(member["node_id"]),
                "process roster mismatch", slot=member["slot"])
        processes[pid] = process
    leader = plan["placement"]["leader"]["node_id"]
    [leader_pid] = [row["pid"] for row in roster.values() if row["node_id"] == leader]
    return BlockInputs(block, plan, roster, processes, diag, leader_pid)


def _paths(case, issued_count):
    block = case.block
    require(type(issued_count) is int and 0 < issued_count <= len(case.plan["slots"]),
            "invalid issued count")
    issued = range(issued_count)
    measurement = block["measurement"]
    transport = measurement["transport"]
    attempts = measurement["phase"]["attempts"]
    clients = transport["rows"]
    for title, rows in (("attempts", attempts), ("client stages", clients)):
        index = replay.index_rows(rows, ("id",))
        require(len(index) == issued_count and all((i,) in index for i in issued),
                "incomplete or unexpected issued prefix", stream=title, expected=issued_count, actual=len(index))
    previous_done = 0
    observed_attempts = {attempt["id"]: attempt for attempt in attempts}
    for operation in issued:
        attempt = observed_attempts[operation]
        start = attempt["primary"]["start_ns"]
        reply = attempt["primary"]["reply_ns"]
        done = attempt["done_ns"]
        scheduled = attempt["scheduled_ns"]
        require(previous_done <= start and 0 <= scheduled <= start <= reply <= done,
                "reordered or overlapping C1 dispatch", operation=attempt["id"])
        previous_done = done
    natives = replay.native_requests(block["server_marks"]["rows"])
    expected = {}
    for client in clients:
        operation = client["id"]
        attempt = observed_attempts[operation]["primary"]
        require(attempt["start_ns"] <= client["invoke_submit_ns"] <=
                client["grpc_request_stream_poll_ns"] <= client["grpc_decoded_response_ns"] <=
                client["invoke_done_ns"] <= attempt["reply_ns"],
                "client stages disagree with dispatch interval", operation=operation)
        slot = case.plan["slots"][operation]["owner"]
        key = slot, client["generation"], client["correlation"]
        actual_generation = case.roster.get(slot, {}).get("connection_generation")
        require(type(actual_generation) is int and actual_generation > 0 and key[1] == actual_generation,
                "client connection generation disagrees", operation=client["id"])
        require(key not in expected, "duplicate client request identity", operation=client["id"])
        native = natives.get(key, {})
        require(set(native) == replay.NATIVE_STAGES, "missing native request stage", operation=client["id"])
        expected[key] = native["h2_get_read_index_context"]["fields"][2]
    require(natives.keys() == expected.keys(), "native request outside issued prefix")
    contexts = set(expected.values())
    require(len(contexts) == issued_count, "duplicate GET ReadIndex context")
    # Capture may contain control traffic and health probes in addition to C1 GET.
    # An owner invocation identifies its window's GETs. ACKs may have another
    # context and are checked against the exact generation witness by replay_block.
    events = [event for process in case.processes.values() for event in process.events.get(case.epoch, [])]
    invocations = Counter(event.context for event in events
                          if event.kind == "owner_wait_invocation" and event.fields != ("-", "-"))
    require(invocations == dict.fromkeys(contexts, 1), "H6 invocation missing, repeated or outside issued prefix")
    control = Counter(event.context for event in events
                      if event.kind == "owner_wait_invocation" and event.fields == ("-", "-"))
    require(not (control.keys() & contexts) and all(count == 1 for count in control.values()),
            "ambiguous H6 control context")
    get_only = {"owner_proof_received", "value_prefix_start", "value_prefix_finish",
                "lookup_start", "lookup_finish", "owner_read_finish"}
    for event in events:
        if event.context != "-" and event.kind != "heartbeat_ack_step":
            require(event.context in contexts or
                    (event.context in control and event.kind not in get_only),
                    "H6 event outside issued prefix", kind=event.kind)
    return contexts


def _check_path(row):
    require("issue" not in row, row.get("issue", "unresolved path"), **row.get("witnesses", {}))
    for edge, interval in row["intervals"].items():
        require(interval["order_independently_proved"] and 0 <= interval["lo_ns"] <= interval["hi_ns"],
                "unproved H6 clock order", edge=edge, operation=row["id"])
    path = row["causal_path"]
    if row["role"] == "follower":
        # Difference of local elapsed times. Each direction remains an interval.
        a, b = path[3:5]
        c, d = path[9:11]
        require(a["event"] == c["event"] == "http_send_submit"
                and b["event"] == d["event"] == "http_envelope_received",
                "missing independent HTTP edges")
        pair = (d["ns"] - a["ns"]) - (c["ns"] - b["ns"])
        forward = row["intervals"]["owner.http_send_submit:leader.http_envelope_received"]
        response = row["intervals"]["leader.http_send_submit:owner.http_envelope_received"]
        require(pair == forward["lo_ns"] + response["hi_ns"] == forward["hi_ns"] + response["lo_ns"],
                "HTTP duration failed clock cancellation")
    else:
        pair = 0
    owner = row["owner_pid"]
    first = path[0]
    returned = next(event for event in path if event["event"] == "owner_wait_return")
    require(first["pid"] == returned["pid"] == owner, "owner wait crosses processes")
    wait = returned["ns"] - first["ns"]
    local = sum(a["pid"] == b["pid"] and b["ns"] - a["ns"]
                for a, b in zip(path, path[1:path.index(returned) + 1]))
    require(wait == local + pair == row["owner_wait"]["lo_ns"] == row["owner_wait"]["hi_ns"]
            and wait <= row["schedule_to_reply_ns"], "owner wait failed decomposition")
    return pair


def check_block(case, emit, *, issued_count):
    _paths(case, issued_count)
    # The historical entry point keeps its full planned ID equality check. This
    # explicit adapter passes a view over the issued IDs after independent checks.
    plan_view = dict(case.plan, slots=case.plan["slots"][:issued_count])
    require(all(row["id"] == i for i, row in enumerate(plan_view["slots"])),
            "frozen plan is not indexed by contiguous IDs")
    accepted = []

    def validate(row):
        pair = _check_path(row)
        accepted.append(dict(row, http_pair_ns=pair))

    summary = replay.replay_block(case.block, plan_view, case.roster, case.processes,
                                  case.diag, case.leader_pid, validate)
    require([row["id"] for row in accepted] == list(range(issued_count)), "unresolved issued H6 paths")
    for row in accepted:
        emit(row)
    summary["issued"] = issued_count
    summary["later_context_acks"] = sum(not row["decisive_ack"]["same_context"] for row in accepted)
    return summary


def model_prefix(case, count):
    """Build a test copy from archived rows and keep the original plan intact.

    Process receipts and clocks are archive metadata for the retained paths.
    This in-memory view carries no new capture seal.
    """
    original = case.block
    block = dict(original)
    measurement = block["measurement"] = dict(original["measurement"])
    phase = measurement["phase"] = dict(measurement["phase"])
    phase["attempts"] = [row for row in phase["attempts"] if row["id"] < count]
    transport = measurement["transport"] = dict(measurement["transport"])
    removed_clients = [row for row in transport["rows"] if row["id"] >= count]
    transport["rows"] = [row for row in transport["rows"] if row["id"] < count]
    removed_keys = {(row["generation"], row["correlation"]) for row in removed_clients}
    marks = block["server_marks"] = dict(original["server_marks"])
    removed_contexts = set()
    native_rows = []
    for row in marks["rows"]:
        if row["event"] in replay.NATIVE_STAGES and tuple(map(int, row["fields"][:2])) in removed_keys:
            if row["event"] == "h2_get_read_index_context":
                removed_contexts.add(row["fields"][2])
        else:
            native_rows.append(row)
    marks["rows"] = native_rows
    processes = {}
    for pid, proc in case.processes.items():
        events = dict(proc.events)
        events[case.epoch] = [row for row in events[case.epoch] if row.context not in removed_contexts]
        processes[pid] = replace(proc, events=events)
    return replace(case, block=block, processes=processes)
