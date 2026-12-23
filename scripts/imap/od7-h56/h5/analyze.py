"""Join H5 application, TLS and packet metadata for one private fixture run."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import gzip
import hashlib
import json
from pathlib import Path


SEQ_MASK = (1 << 32) - 1
MAX_STREAM = 1 << 31


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def identity(row):
    tag = row.get("identity", row)
    return tag["generation"], tag["correlation"]


def put_unique(mapping, key, value, label):
    if key in mapping:
        raise ValueError(f"duplicate {label}: {key}")
    mapping[key] = value


def compatible(expected, actual):
    return (expected == actual and isinstance(actual, dict)
            and actual.get("clock") == "CLOCK_MONOTONIC"
            and bool(actual.get("boot_id")) and bool(actual.get("time_namespace")))


@dataclass(frozen=True)
class Packet:
    lo_ns: int
    hi_ns: int
    sport: int
    dport: int
    seq: int
    ack: int
    length: int
    flags: str

    def clock(self):
        return [self.lo_ns, self.hi_ns]


class Wire:
    def __init__(self, path):
        self.directions = defaultdict(list)
        with path.open(encoding="utf-8", newline="") as file:
            reader = csv.DictReader(file, delimiter="\t")
            fields = ("mono_lo_ns", "mono_hi_ns", "sport", "dport", "seq", "ack", "length", "flags")
            if tuple(reader.fieldnames or ()) != fields:
                raise ValueError("unexpected TCP metadata header")
            for row in reader:
                packet = Packet(*(int(row[key]) for key in fields[:-1]), row["flags"])
                if (not 0 <= packet.lo_ns <= packet.hi_ns or packet.length < 0
                        or not -1 <= packet.seq <= SEQ_MASK or not -1 <= packet.ack <= SEQ_MASK):
                    raise ValueError("invalid TCP metadata row")
                self.directions[packet.sport, packet.dport].append(packet)

    def match(self, ports):
        sent = self.directions[ports]
        reverse = self.directions[ports[::-1]]
        syns = {p.seq for p in sent if "S" in p.flags and p.seq >= 0}
        peer_syns = {p.seq for p in reverse if "S" in p.flags and p.seq >= 0}
        if len(syns) != 1 or len(peer_syns) != 1:
            return None
        origin = (next(iter(syns)) + 1) & SEQ_MASK
        peer_origin = (next(iter(peer_syns)) + 1) & SEQ_MASK
        if not (any("S" in p.flags and p.ack == origin for p in reverse)
                or any("S" in p.flags and p.ack == peer_origin for p in sent)):
            return None
        return Direction(sent, reverse, origin)


class ByteCoverage:
    """First packet for every observed byte and the envelope for a complete prefix."""

    def __init__(self, fragments):
        # Compress segment endpoints so repeated and overlapping packets assign
        # each elementary interval once, irrespective of sequence arrival order.
        self.edges = sorted({0, *(point for lo, hi, _ in fragments for point in (lo, hi))})
        self.first = [None] * (len(self.edges) - 1)
        unassigned = list(range(len(self.edges)))
        position = {edge: index for index, edge in enumerate(self.edges)}

        def find(index):
            while unassigned[index] != index:
                unassigned[index] = unassigned[unassigned[index]]
                index = unassigned[index]
            return index

        for lo, hi, clock in fragments:
            end = position[hi]
            index = find(position[lo])
            while index < end:
                self.first[index] = clock
                unassigned[index] = find(index + 1)
                index = unassigned[index]
        self.prefix = []
        lo = hi = 0
        for clock in self.first:
            if clock is None:
                break
            lo, hi = max(lo, clock[0]), max(hi, clock[1])
            self.prefix.append((lo, hi))

    def boundary(self, hi, prefix=False):
        # Byte hi-1 belongs to the interval immediately before a matching edge.
        index = bisect_left(self.edges, hi) - 1
        observed = self.prefix if prefix else self.first
        if 0 <= index < len(observed) and observed[index] is not None:
            return list(observed[index])
        return None


class Direction:
    def __init__(self, sent, reverse, origin):
        self.data = []
        self.tx_end = 0
        for packet in sorted(sent, key=lambda p: (p.lo_ns, p.hi_ns)):
            if packet.length == 0:
                continue
            if packet.seq < 0 or "S" in packet.flags:
                raise ValueError("missing absolute sequence or TCP fast-open payload")
            lo = (packet.seq - origin) & SEQ_MASK
            hi = lo + packet.length
            if hi >= MAX_STREAM:
                raise ValueError("packet exceeds the attested sequence span")
            self.tx_end = max(self.tx_end, hi)
            self.data.append((lo, hi, packet))
        self.ack_hi = []
        self.acks = []
        for packet in sorted(reverse, key=lambda p: (p.lo_ns, p.hi_ns)):
            if packet.ack < 0:
                continue
            hi = (packet.ack - origin) & SEQ_MASK
            if hi > self.tx_end + 1:
                raise ValueError("cumulative ACK exceeds the captured outgoing stream")
            if not self.ack_hi or hi > self.ack_hi[-1]:
                self.ack_hi.append(hi)
                self.acks.append(packet)
        self.ack_lo_ns = [p.lo_ns for p in self.acks]
        self.ack_end_ns = []
        latest = 0
        for packet in self.acks:
            latest = max(latest, packet.hi_ns)
            self.ack_end_ns.append(latest)
        self.tx = ByteCoverage([(lo, hi, packet.clock()) for lo, hi, packet in self.data])

    def covering_ack(self, hi):
        index = bisect_left(self.ack_hi, hi)
        if index < len(self.acks):
            return {"lo": self.ack_hi[index - 1] if index else 0,
                    "hi": self.ack_hi[index], "clock_ns": self.acks[index].clock(),
                    "carried_bytes": self.acks[index].length}
        return None

    def covering_tx(self, hi):
        return self.tx.boundary(hi)

    def covering_tx_prefix(self, hi):
        return self.tx.boundary(hi, prefix=True)

    def watermark(self, stamp):
        certain = bisect_left(self.ack_end_ns, stamp)
        possible = bisect_right(self.ack_lo_ns, stamp)
        return (self.ack_hi[certain - 1] if certain else 0,
                self.ack_hi[possible - 1] if possible else 0)


class Socket:
    def __init__(self, pid, row):
        self.pid = pid
        self.number = row["socket"]
        self.client = row["client"]
        self.local = row["local"]
        self.peer = row["peer"]
        addresses = [self.local.rsplit(":", 1), self.peer.rsplit(":", 1)]
        if any(addr != "127.0.0.1" for addr, _ in addresses):
            raise ValueError("H5 TCP input is restricted to the private IPv4 loopback")
        self.ports = tuple(int(port) for _, port in addresses)
        self.frames = {}
        self.messages = []
        self.frame_users = defaultdict(list)
        self.io = {True: [], False: []}
        self.offsets = {}
        self.faults = []

    def add(self, row):
        match row["event"]:
            case "frame":
                put_unique(self.frames, row["frame"], row, "H2 frame")
            case "message":
                self.messages.append(row)
            case "io":
                self.io[row["write"]].append(row)
            case "fault":
                self.faults.append(row)
            case event:
                raise ValueError(f"unexpected connection event {event}")

    def prepare(self):
        self.ordered_frames = sorted(self.frames.values(), key=lambda row: row["frame"])
        self.frame_ends = [row["hi"] for row in self.ordered_frames]
        if any(a > b for a, b in zip(self.frame_ends, self.frame_ends[1:])):
            raise ValueError("H2 frame ciphertext offsets regressed")
        for row in self.messages:
            first, last = row["first_frame"], row["last_frame"]
            if not 1 <= first <= last <= len(self.frames) + 1:
                raise ValueError("invalid gRPC frame span")
            for index in range(first, last + 1):
                if index in self.frames and self.frames[index]["ty"] == 0 and self.frames[index]["stream"] == 1:
                    self.frame_users[index].append(row)
        for write, reads in self.io.items():
            reads.sort(key=lambda row: row["lo"])
            prior = None
            for row in reads:
                if ((prior is not None and prior != row["lo"])
                        or not 0 <= row["lo"] < row["hi"] < MAX_STREAM
                        or row["began_ns"] > row["mono_ns"]):
                    raise ValueError("lost, overlapping or invalid successful socket I/O intervals")
                prior = row["hi"]
            self.offsets[write] = [row["hi"] for row in reads]

    def cover(self, write, lo, hi):
        bounds = self.offsets[write]
        first, last = bisect_right(bounds, lo), bisect_left(bounds, hi)
        rows = self.io[write]
        if last < len(rows) and first <= last and rows[first]["lo"] <= lo:
            return [rows[first], rows[last]]
        return None

    def overlaps(self, lo, hi):
        frames = []
        for index in range(bisect_right(self.frame_ends, lo), len(self.ordered_frames)):
            row = self.ordered_frames[index]
            if row["lo"] >= hi:
                break
            frames.append(row)
        return frames


def activity(socket, lo, hi, previous):
    if lo >= hi:
        return {"class": "no_outstanding_bytes", "range": [lo, hi], "frames": []}
    frames = socket.overlaps(lo, hi)
    result = {"class": "unresolved", "range": [lo, hi], "frames": frames}
    if not frames:
        return result
    # A TLS record shared by any other frame is ambiguous on the wire.
    if any(row["ty"] not in (0, 8) for row in frames):
        return result
    if len({row["ty"] for row in frames}) > 1:
        return {**result, "class": "mixed_frames"}
    covered = lo
    for frame in frames:
        if frame["lo"] > covered or frame["lo"] < lo or frame["hi"] > hi:
            return result
        covered = max(covered, frame["hi"])
    if covered != hi:
        return result
    if len(frames) == 1 and frames[0]["ty"] == 8 and frames[0]["length"] == 4:
        return {**result, "class": "standalone_window_update"}
    if all(frame["ty"] == 0 and frame["stream"] == 1 for frame in frames):
        users = [socket.frame_users[frame["frame"]] for frame in frames]
        if all(len(matches) == 1 and matches[0]["target"] and identity(matches[0]) == previous
               for matches in users):
            message = users[0][0]
            if (message["first_frame"] == frames[0]["frame"]
                    and message["last_frame"] == frames[-1]["frame"]):
                return {**result, "class": "previous_reply_data", "identity": message["identity"]}
        if any(len(matches) > 1 for matches in users):
            return {**result, "class": "mixed_frames"}
    return result


def transfer(source, peer, message, directions):
    first, last = message["first_frame"], message["last_frame"]
    if first not in source.frames or last not in source.frames:
        return {"status": "incomplete_frame"}
    lo, hi = source.frames[first]["lo"], source.frames[last]["hi"]
    written = source.cover(True, lo, hi)
    received = peer.cover(False, lo, hi) if peer else None
    direction = directions.get(source.ports)
    tx = direction.covering_tx(hi) if direction else None
    tx_prefix = direction.covering_tx_prefix(hi) if direction else None
    ack = direction.covering_ack(hi) if direction else None
    reasons = []
    for present, missing in ((written, "write"), (received, "read"), (tx, "tx"), (ack, "ack")):
        if not present:
            reasons.append(f"missing_{missing}")
    if tx and tx_prefix is None:
        reasons.append("missing_tx_prefix")
    if written and received and written[1]["began_ns"] > received[1]["mono_ns"]:
        reasons.append("incompatible_write_read_clocks")
    if written and tx and written[1]["began_ns"] > tx[1]:
        reasons.append("incompatible_write_tx_clocks")
    if received and tx and tx[0] > received[1]["mono_ns"]:
        reasons.append("incompatible_tx_read_clocks")
    if ack and tx and tx[0] > ack["clock_ns"][1]:
        reasons.append("incompatible_tx_ack_clocks")
    if ack and tx_prefix and tx_prefix[0] > ack["clock_ns"][1]:
        reasons.append("incompatible_tx_prefix_ack_clocks")
    if received and tx_prefix and tx_prefix[0] > received[1]["mono_ns"]:
        reasons.append("incompatible_tx_prefix_read_clocks")
    overlaps = source.overlaps(lo, hi)
    frame_mix = any(frame["ty"] != 0 or frame["stream"] != 1 or
                    any(identity(user) != identity(message) for user in source.frame_users[frame["frame"]])
                    for frame in overlaps)
    if frame_mix:
        reasons.append("shared_tls_record")
    return {"status": "resolved" if not reasons else "unresolved", "reasons": reasons,
            "sender_pid": source.pid, "socket": source.number,
            "local": source.local, "peer": source.peer, "ciphertext": [lo, hi],
            "message_frames": [first, last], "overlapping_frames": overlaps,
            "write": written, "first_tx_covering_ns": tx, "tx_prefix_completed_ns": tx_prefix, "read": received,
            "first_covering_ack": ack}


def outstanding(source, reply, direction, previous):
    if not direction or not reply.get("write") or any(
        reason.startswith("incompatible") for reason in reply.get("reasons", ())
    ):
        return {"class": "unresolved", "reason": "missing_write_wire_or_clock"}
    first = reply["write"][0]
    prior_hi = min(reply["ciphertext"][0], first["lo"])
    lower, upper = direction.watermark(first["began_ns"])
    if lower >= prior_hi:
        return activity(source, prior_hi, prior_hi, previous)
    if lower != upper:
        return {"class": "unresolved", "reason": "ack_order_indeterminate", "possible_hi": [lower, upper]}
    result = activity(source, lower, prior_hi, previous)
    result["ack_covering_prior_hi"] = ack = direction.covering_ack(prior_hi)
    target_tx = reply.get("first_tx_covering_ns")
    if not ack or not target_tx:
        order = "unavailable"
    elif ack["clock_ns"][1] < target_tx[0]:
        order = "before_target_tx"
    elif target_tx[1] < ack["clock_ns"][0]:
        order = "after_target_tx"
    else:
        order = "overlap_target_tx"
    result["prior_ack_order"] = order
    return result


def read_process(path, expected_clock):
    with path.open(encoding="utf-8") as file:
        start = json.loads(next(file))
        if (start["event"] != "start" or start["schema"] != 1
                or not 0 <= start["mono_lo_ns"] <= start["mono_hi_ns"]):
            raise ValueError(f"invalid H5 start metadata: {path.name}")
        if not compatible(expected_clock, start["clock_identity"]):
            raise ValueError(f"incompatible H5 process clock: {path.name}: {start['clock_identity']} != {expected_clock}")
        pid = start["pid"]
        if path.name != f"h5-{pid}.jsonl":
            raise ValueError("H5 PID and filename disagree")
        rows = []
        checkpoints = {}
        row = start
        for line in file:
            row = json.loads(line)
            if row["event"] == "checkpoint":
                if row["rows"] != len(rows) or row["dropped"] != 0:
                    raise ValueError(f"missing events or H5 capture loss in PID {pid}: {row}")
                put_unique(checkpoints, row["block"], row["mono_ns"], "H5 checkpoint")
            else:
                rows.append(row)
        if not checkpoints:
            raise ValueError(f"no acknowledged H5 checkpoints in PID {pid}")
        if row["event"] != "checkpoint":
            raise ValueError(f"H5 log PID {pid} ended without a checkpoint")
        return pid, rows, checkpoints


def load_fixture(evidence, diag, clock):
    run_path = evidence / "run.json"
    plan_path = evidence / "plan.json"
    run = load(run_path)
    plan = load(plan_path)
    placement = plan["placement"]
    member_slots = {member["slot"]: member["node_id"] for member in run["members"]}
    if member_slots != {slot: member["node_id"] for slot, member in enumerate(placement["members"])}:
        raise ValueError("planned and measured physical member slots disagree")
    leader, = (slot for slot, node_id in member_slots.items() if node_id == placement["leader"]["node_id"])
    blocks = {}
    expected = {}
    artifacts = [run_path, plan_path]
    for path in sorted(evidence.glob("block-*.json")):
        block = load(path)
        index = block["index"]
        artifacts.append(path)
        if block["measurement"] is None:
            blocks[index] = {"measurement": False, "passed": False}
            continue
        sidecar = diag / f"window-{index:03}-measurement.json"
        window = load(sidecar)
        artifacts.append(sidecar)
        if not compatible(clock, window.get("clock_identity")):
            raise ValueError(f"incompatible fixture clock for block {index}: {window.get('clock_identity')} != {clock}")
        bridge = window["clock"]
        origin = [bridge["bridge_before_ns"] + bridge["start_lead_ns"],
                  bridge["bridge_after_ns"] + bridge["start_lead_ns"]]
        if not origin[0] <= bridge["start_mono_ns"] <= origin[1] or window["block_index"] != index:
            raise ValueError(f"unbound fixture clock origin for block {index}")
        rows = block["measurement"]["phase"]["attempts"]
        if len(plan["slots"]) != run["operations_per_block"] or len(rows) > len(plan["slots"]):
            raise ValueError(f"block {index} disagrees with the registered plan")
        actual = {}
        for row in rows:
            put_unique(actual, row["id"], row, "fixture attempt")
        planned_neighbors = {}
        endpoint_slots = defaultdict(list)
        for slot in plan["slots"]:
            endpoint_slots[slot["endpoint"]].append(slot["id"])
        for ids in endpoint_slots.values():
            for position, identifier in enumerate(ids):
                planned_neighbors[identifier] = (ids[position - 1] if position else None,
                    ids[position + 1] if position + 1 < len(ids) else None)
        for slot in plan["slots"]:
            row = actual.pop(slot["id"], None)
            if slot["operation"] != "get" or slot["owner"] != slot["endpoint"]:
                raise ValueError(f"block {index} is not the registered owner GET workload")
            if row and row["endpoint_slot"] not in (None, slot["endpoint"]):
                raise ValueError(f"GET endpoint does not match the registered slot: {index}/{slot['id']}")
            outcome = "unissued" if not row else (
                "failed" if row["issue"] or row["primary"]["issue"] or row["primary"]["reply_ns"] is None
                else "completed")
            timing = None
            fixture_bounds = None
            if outcome == "completed":
                reply, started = row["primary"]["reply_ns"], row["primary"]["start_ns"]
                scheduled, done = row["scheduled_ns"], row["done_ns"]
                timing = {"schedule_to_reply": reply - scheduled, "sdk_to_reply": reply - started,
                          "schedule_to_done": done - scheduled, "sdk_to_done": done - started}
                fixture_bounds = {"sdk_start": [base + started for base in origin],
                                  "sdk_reply": [base + reply for base in origin]}
            planned_prev, planned_next = planned_neighbors[slot["id"]]
            put_unique(expected, (index, slot["id"]), {
                "endpoint_slot": slot["endpoint"], "owner_slot": slot["owner"],
                "partitions": slot["partitions"], "outcome": outcome, "fixture_latency_ns": timing,
                "fixture_clock_bounds_ns": fixture_bounds,
                "owner_role": "leader" if slot["owner"] == leader else "follower",
                "previous_planned_id": planned_prev, "next_planned_id": planned_next,
            }, "planned GET ID")
        if actual:
            raise ValueError(f"block {index} contains unknown attempt IDs")
        blocks[index] = {"measurement": True, "passed": block["passed"], "arm": block["arm"],
                         "generator": block["generator"], "marked": block["marked"]}
    if not expected:
        raise ValueError("no measured GET attempts were retained by the fixture")
    return run, blocks, expected, artifacts


def poll_neighbors(submits, stages, generator):
    groups = defaultdict(list)
    for key, submit in submits.items():
        correlation = identity(submit)
        poll = stages.get((generator, "client_poll", correlation))
        if poll is not None:
            groups[(key[0], correlation[0])].append((poll, key, correlation))
    result = {}
    for rows in groups.values():
        rows.sort()
        counts = Counter(poll for poll, _, _ in rows)
        for index, (poll, key, _) in enumerate(rows):
            before = rows[index - 1] if index > 0 else None
            after = rows[index + 1] if index + 1 < len(rows) else None
            if counts[poll] > 1:
                result[key] = (None, None)
                continue
            result[key] = (before if before is not None and counts[before[0]] == 1 else None,
                           after if after is not None and counts[after[0]] == 1 else None)
    return result


def previous_replies(messages, submitted):
    by_stream = defaultdict(list)
    for (client, tag), (source, message) in messages.items():
        if not client:
            key = submitted[tag]
            by_stream[source.pid, source.number, key[0], tag[0]].append((message["last_frame"], key, tag))
    result = {}
    for rows in by_stream.values():
        rows.sort()
        for previous, current in zip(rows, rows[1:]):
            if previous[0] != current[0]:
                result[current[1]] = previous[1:]
    return result


def previous_dispatches(submits, stages, expected, members):
    by_stream = defaultdict(list)
    for key, submit in submits.items():
        tag = identity(submit)
        member = members[expected[key]["endpoint_slot"]]
        began = stages.get((member, "server_dispatch", tag))
        done = stages.get((member, "server_dispatch_done", tag))
        if began is not None:
            by_stream[member, key[0], tag[0]].append((began, key, tag, done))
    result = {}
    for rows in by_stream.values():
        rows.sort()
        for previous, current in zip(rows, rows[1:]):
            if previous[0] != current[0]:
                result[current[1]] = {"attempt": previous[1], "identity": previous[2], "done_ns": previous[3]}
    return result


def causal_order(stamps):
    known = [(name, stamp) for name, stamp in stamps if stamp is not None]
    return [[a, x, b, y] for (a, x), (b, y) in zip(known, known[1:]) if x > y]


def analyze(diag, evidence, tcp, meta, ledger):
    tcp_meta = load(meta)
    clock = tcp_meta.get("clock_identity")
    if (tcp_meta.get("valid") is not True or type(tcp_meta.get("dropped")) is not int
            or tcp_meta["dropped"] != 0 or not compatible(clock, clock)):
        raise ValueError("invalid or lossy TCP capture or missing clock provenance")
    run, blocks, expected, artifacts = load_fixture(evidence, diag, clock)
    generator, = (proc["pid"] for proc in run["processes"] if proc["role"] == "generator")
    members = {proc["slot"]: proc["pid"] for proc in run["processes"] if proc["role"] == "member"}
    pids = {generator, *members.values()}
    artifacts.extend((meta, tcp))
    sockets = {}
    stage_occurrences = defaultdict(list)
    submits = {}
    submitted_correlations = {}
    metadata_faults = []
    ready_blocks = {index for index, block in blocks.items() if block["measurement"]}
    for pid in sorted(pids):
        path = diag / f"h5-{pid}.jsonl"
        artifacts.append(path)
        _, rows, checkpoints = read_process(path, clock)
        if not ready_blocks.issubset(checkpoints):
            raise ValueError(f"PID {pid} is missing measured block checkpoints: {ready_blocks - checkpoints.keys()}")
        for row in rows:
            event = row["event"]
            if event == "socket":
                if row["client"] != (pid == generator):
                    raise ValueError(f"unexpected socket role for PID {pid}")
                put_unique(sockets, (pid, row["socket"]), Socket(pid, row), "TLS socket")
            elif event == "submit":
                key = row["block"], row["id"]
                if pid != generator or key not in expected:
                    raise ValueError(f"unexpected H5 submit PID/GET identity: {pid}/{key}")
                generation, correlation = identity(row)
                if generation != 75_001 + expected[key]["endpoint_slot"] or not correlation:
                    raise ValueError(f"unbound GET session: {key}")
                put_unique(submitted_correlations, identity(row), key, "GET correlation")
                put_unique(submits, key, row, "GET submit ID")
            elif event == "stage":
                stage_occurrences[pid, row["stage"], identity(row)].append(row["mono_ns"])
            elif event == "fault" and row["socket"] is None:
                metadata_faults.append({"pid": pid, **row})
            else:
                sockets[pid, row["socket"]].add(row)

    by_endpoint = {}
    messages = {}
    wire = Wire(tcp)
    directions = {}
    for sock in sockets.values():
        sock.prepare()
        put_unique(by_endpoint, (sock.local, sock.peer), sock, "directional TCP tuple")
        directions[sock.ports] = wire.match(sock.ports)
        metadata_faults.extend({"pid": sock.pid, **fault} for fault in sock.faults)
        for message in sock.messages:
            if message["target"] and identity(message) in submitted_correlations:
                put_unique(messages, (sock.client, identity(message)), (sock, message), "GET message")

    stages = {}
    for key, times in stage_occurrences.items():
        if key[2] in submitted_correlations:
            if len(times) != 1:
                raise ValueError(f"duplicate application stage: {key}: {times}")
            stages[key] = times[0]
    neighbors = poll_neighbors(submits, stages, generator)
    prior_replies = previous_replies(messages, submitted_correlations)
    prior_dispatches = previous_dispatches(submits, stages, expected, members)
    counts = defaultdict(Counter)
    for key, registered in sorted(expected.items()):
        block = blocks[key[0]]
        row = {"block": key[0], "id": key[1], "arm": block["arm"],
               "generator": block["generator"], "marked": block["marked"], **registered}
        submit = submits.get(key)
        if submit is None:
            reason = "unissued" if registered["outcome"] == "unissued" else "missing_submit"
            row.update(status="unresolved", reasons=[reason], outstanding={"class": "unresolved"})
        else:
            tag = identity(submit)
            member = members[registered["endpoint_slot"]]
            names = ("client_poll", "server_ready", "server_dispatch", "server_dispatch_done",
                     "server_reply_poll", "client_decode")
            marks = {name: stages.get((generator if name.startswith("client") else member, name, tag))
                     for name in names}
            prev, nxt = neighbors.get(key, (None, None))
            prior_reply = prior_replies.get(key)
            row.update(generation=tag[0], correlation=tag[1], generator_pid=generator,
                       member_pid=member, submit_ns=submit["mono_ns"], stages_ns=marks,
                       previous_poll=prev, next_poll=nxt, previous_reply=prior_reply,
                       previous_dispatch=prior_dispatches.get(key))
            violations = causal_order([("submit", submit["mono_ns"]), *marks.items()])
            if fixture_bounds := registered["fixture_clock_bounds_ns"]:
                violations.extend(causal_order([
                    ("sdk_start_lo", fixture_bounds["sdk_start"][0]), ("submit", submit["mono_ns"]),
                    ("client_decode", marks["client_decode"]), ("sdk_reply_hi", fixture_bounds["sdk_reply"][1]),
                ]))
            reasons = [f"missing_{name}" for name, stamp in marks.items() if stamp is None]
            outstanding_row = {"class": "unresolved"}
            for client, direction in ((True, "request"), (False, "reply")):
                binding = messages.get((client, tag))
                if binding is None:
                    reasons.append(f"missing_{direction}_message")
                    continue
                source, message = binding
                peer = by_endpoint.get((source.peer, source.local))
                if source.pid != (generator if client else member) or peer is None or peer.pid != (member if client else generator):
                    reasons.append(f"mismatched_{direction}_socket_processes")
                    continue
                joined = transfer(source, peer, message, directions)
                row[direction] = joined
                reasons.extend(f"{direction}_{reason}" for reason in joined.get("reasons", ()))
                if joined["status"] != "resolved" and not joined.get("reasons"):
                    reasons.append(f"{direction}_{joined['status']}")
                if joined.get("read"):
                    observed = joined["read"][1]["mono_ns"]
                    stage = "server_ready" if client else "client_decode"
                    violations.extend(causal_order([(f"{direction}_read", observed), (stage, marks[stage])]))
                if not client:
                    outstanding_row = outstanding(source, joined, directions[source.ports],
                                                  None if prior_reply is None else prior_reply[1])
            if violations:
                reasons.append("incompatible_application_socket_clocks")
            row.update(status="resolved" if not reasons else "unresolved", reasons=reasons,
                       causal_violations=violations, outstanding=outstanding_row)
        tally = counts[key[0]]
        tally[row["status"]] += 1
        tally[f"outstanding_{row['outstanding']['class']}"] += 1
        tally.update(row["reasons"])
        ledger.write(json.dumps(row, separators=(",", ":")) + "\n")

    return {"schema": 1, "clock_identity": clock, "tcp_dropped": 0, "expected_gets": len(expected),
            "submitted_gets": len(submits), "processes": run["processes"], "blocks": blocks,
            "counts": counts, "parser_faults": metadata_faults,
            "inputs_sha256": {str(path): digest(path) for path in artifacts}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("diag", "evidence", "tcp", "tcp-meta", "out"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--gzip", action="store_true", help="compress the per-GET ledger")
    args = parser.parse_args()
    args.out.mkdir()
    try:
        if args.gzip:
            output = gzip.open(args.out / "gets.jsonl.gz", "xt", encoding="utf-8", newline="\n", compresslevel=3)
        else:
            output = (args.out / "gets.jsonl").open("x", encoding="utf-8", newline="\n")
        with output as ledger:
            summary = analyze(args.diag, args.evidence, args.tcp, args.tcp_meta, ledger)
    except (ValueError, KeyError, OSError) as exc:
        (args.out / "failure.json").write_text(json.dumps({"error": str(exc)}) + "\n", encoding="utf-8")
        raise SystemExit(f"H5 replay failed: {exc}") from exc
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
