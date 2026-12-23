"""Independently replay the §189 grid and all issued R9 probe receipts."""

import argparse
import hashlib
import itertools
import json
from pathlib import Path
import re
import struct


PORTS = [18525, 26211, 24747, *range(24611, 24620)]
NODES = [f"member-127-0-0-1-{port}" for port in PORTS[:3]]
MAP_SHA = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
EDGES = tuple(itertools.permutations(range(3), 2))
STAGES = ("preflight", "warmup", "measurement")
COUNTS = (6, 12, 10002)
FIRST = 2_500_000_000
STEP = 2_500_000
LIMIT = 100_000_000
WINDOW = 30_000_000_000
BRIDGE_LIMIT = 1_000_000


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def uint(value, name):
    need(type(value) is int and 0 <= value < 2**64, name)
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def unique(pairs):
    result = dict(pairs)
    need(len(result) == len(pairs), "duplicate JSON key")
    return result


def read(path):
    need(path.is_file() and not path.is_symlink(), f"missing or nonregular input {path.name}")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def fingerprint(value, name):
    need(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) and value != "0" * 64, name)
    return list(bytes.fromhex(value))


def addr(port):
    return f"127.0.0.1:{port}"


def member_sockets(member, listeners):
    sockets = member["sockets"]
    need(isinstance(sockets, list), "socket rows")
    inodes = set()
    observed_listeners = set()
    hc2 = 0
    for row in sockets:
        inode = uint(row["inode"], "socket inode")
        need(inode > 0 and inode not in inodes, "missing or duplicate socket inode")
        inodes.add(inode)
        for endpoint in (row["local"], row["remote"]):
            need(re.fullmatch(r"[0-9.]+:[0-9]+", endpoint), "socket address shape")
        if row["state"] == "0A":
            need(row["remote"] == "0.0.0.0:0", "listener remote address")
            observed_listeners.add(row["local"])
        else:
            need(row["state"] == "01", "socket state")
            if row["local"] == listeners[2]:
                need(row["remote"].startswith("127.0.0.1:"), "HC/2 peer address")
                hc2 += 1
    need(set(listeners) <= observed_listeners, "missing member listener")
    need(hc2 > 0 and uint(member["hc2_connections"], "HC/2 connections") == hc2, "HC/2 socket count")


def grid_identity(root, *, diagnostic_leader=None):
    grid = read(root / "grid.json")
    expected = 2 if diagnostic_leader is None else diagnostic_leader
    need(type(expected) is int and expected in (0, 2), "unsupported campaign")
    need(grid["schema_version"] == 1 and uint(grid["leader_slot"], "leader slot") == expected and grid["term"] == 1
         and grid["quorum_ok"] is True and uint(grid["epoch"], "authority epoch") > 0, "S2 authority")
    roster = dict(ports=PORTS, identities=NODES)
    need(grid["roster"] == roster, "R11 roster")
    owners = grid["owners"]
    need(isinstance(owners, list) and len(owners) == 271, "R11 partition count")
    pairs = []
    for row in owners:
        need(set(row) == {"primary", "backup"}, "R11 owner schema")
        primary = uint(row["primary"], "primary")
        backup = uint(row["backup"], "backup")
        need(primary < 3 and backup < 3 and primary != backup, "R11 owner pair")
        pairs.append(dict(primary=primary, backup=backup))
    need(digest(canonical(["od7-fixed-owners-v1", roster, 2, pairs])) == grid["map_sha256"] == MAP_SHA,
         "R11 pinned owner map")
    if diagnostic_leader is not None:
        need(read(root / "role.json") == dict(leader_slot=expected, release_eligible=False,
             r11_projection_sha256=MAP_SHA, diagnostic_role_sha256=digest(canonical(
                 ["od7-fixed-owners-v1", roster, expected, pairs]))), "diagnostic campaign receipt")
    else:
        need(not (root / "role.json").exists(), "unexpected diagnostic campaign")
    members = grid["members"]
    need(isinstance(members, list) and len(members) == 3, "grid member count")
    leaves = set()
    pids = set()
    registered_members = []
    identities = []
    for slot, member in enumerate(members):
        cluster, admin, hc2 = [addr(PORTS[slot + offset]) for offset in (0, 6, 9)]
        need(uint(member["slot"], "member slot") == slot and member["node_id"] == NODES[slot]
             and uint(member["generation"], "member generation") == 1
             and member["role"] == "member" and member["reachable"] is True
             and member["tls_name"] == "localhost" and member["quickack_variant"] == "E"
             and [member["cluster_addr"], member["admin_addr"], member["hc2_addr"]] == [cluster, admin, hc2],
             "member identity or profile")
        pid = uint(member["pid"], "member PID")
        leaf = member["tls_leaf_sha256"]
        leaf_bytes = fingerprint(leaf, "TLS leaf pin")
        need(0 < pid < 2**32 and pid not in pids and leaf not in leaves, "duplicate process or TLS identity")
        pids.add(pid)
        leaves.add(leaf)
        member_sockets(member, [cluster, admin, hc2])
        page = member["owner_page"]
        need(uint(page["sequence"], "owner page sequence") > 0 and len(page["ages_ms"]) == 5
             and all(uint(age, "owner page age") <= 3000 for age in page["ages_ms"]), "owner page freshness")
        for role in ("primary", "backup"):
            need(page[role] == [part for part, pair in enumerate(pairs) if pair[role] == slot], "owner page map")
        registered_members.append(dict(node_id=NODES[slot], generation=1, address=cluster,
                                       tls_name="localhost", leaf_sha256=leaf_bytes))
        identities.append(dict(pid=pid, slot=slot, registration_sha256=grid["registration_sha256"]))
        need(member["s2_listener"] == identities[-1] == read(root / "listeners" / f"ready-{slot}.json"),
             "S2 listener receipt identity")
        need(read(root / "results" / f"ready-{slot}.json") == identities[-1], "worker ready identity")
    registration_id = grid["registration_id"]
    need(isinstance(registration_id, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", registration_id),
         "registration ID")
    start = uint(grid["not_before_unix_ms"], "registration start")
    end = uint(grid["expires_unix_ms"], "registration end")
    need(end > start > 0, "registration lifetime")
    registration = dict(id=registration_id, not_before_unix_ms=start, expires_unix_ms=end,
                        build_sha256=fingerprint(grid["build_sha256"], "daemon build hash"),
                        members=registered_members)
    registration_sha = digest(canonical(registration))
    need(registration_sha == grid["registration_sha256"], "registration digest")
    build_receipt = root / "build.txt"
    if build_receipt.exists():
        daemon_hashes = []
        for line in build_receipt.read_text().splitlines():
            fields = line.split(maxsplit=1)
            if len(fields) == 2 and Path(fields[1]).name == "hydracache-server":
                daemon_hashes.append(fields[0])
        need(daemon_hashes == [grid["build_sha256"]], "daemon build receipt")
    original = root / "private" / "r9-registration.json"
    if original.exists() or original.is_symlink():
        need(read(original) == registration, "supplied registration differs from independently bound identity")
    return registration_sha, identities


def file_indices(folder, pattern, glob="*.json", ignored=()):
    found = set()
    for path in folder.glob(glob):
        if path.name in ignored:
            continue
        match = re.fullmatch(pattern, path.name)
        need(match is not None, f"unexpected receipt name {path.name}")
        parts = tuple(map(int, match.groups()))
        found.add(parts[0] if len(parts) == 1 else parts)
    return found


def octets(value):
    need(isinstance(value, list) and all(type(octet) is int and 0 <= octet <= 255 for octet in value),
         "probe octets")
    return bytes(value)


def phase_receipt(receipt, identity, sequence, command, published):
    for key, expected in identity.items():
        need(type(receipt[key]) is type(expected) and receipt[key] == expected, "phase participant identity")
    start = command["start_ns"]
    need(uint(receipt["sequence"], "sequence") == sequence
         and uint(receipt["start_ns"], "local common start") == start, "phase receipt command")
    before = uint(receipt["bridge_before_ns"], "first clock bracket")
    after = uint(receipt["bridge_after_ns"], "last clock bracket")
    finish = uint(receipt["finish_ns"], "local finish")
    need(published <= before <= after <= start and after - before <= BRIDGE_LIMIT, "clock bridge or publication order")
    center = (before + after) // 2
    low, high = center - before, after - center
    series = receipt["series"]
    stage = sequence % len(STAGES)
    run, loaded = command["run"], command["loaded"]
    need(series["stage"] == command["stage"] and uint(series["run"], "receipt run") == run
         and series["loaded"] is loaded, "phase receipt series")
    stopped = series["stopped"]
    need(stopped in (None, "disabled", "direction_busy", "missed_round", "wrong_reply", "rpc_failed", "timeout"),
         "unrecognized phase stop")
    expected_ids = [probe for probe in range(COUNTS[stage]) if EDGES[probe % 6][0] == identity["slot"]]
    samples = series["samples"]
    need(isinstance(samples, list) and len(samples) <= len(expected_ids)
         and (stopped is not None or len(samples) == len(expected_ids)), "phase ID count")
    last_start = 0
    last_ends = [0] * 6
    observations = []
    for probe, row in zip(expected_ids, samples):
        edge = probe % 6
        source, target = EDGES[edge]
        need(uint(row["id"], "probe ID") == probe and uint(row["from"], "from slot") == source
             and uint(row["to"], "to slot") == target, "probe ID or direction")
        request = struct.pack(">8sQQBBBB36x", b"OD7RTTv1", run, probe, source, target, loaded, 0)
        response = octets(row["response"])
        need(octets(row["request"]) == request and len(response) in (0, len(request)), "probe wire request")
        good_reply = request[:27] + b"\x01" + request[28:]
        issue = row["issue"]
        need((issue is None and response == good_reply)
             or (stopped is not None and (
                 (issue == "timeout" and response in (b"", good_reply))
                 or (issue == "rpc_failed" and response == b"")
                 or (issue == "wrong_reply" and len(response) == 64 and response != good_reply)
             )), "probe response or outcome")
        planned = FIRST + STEP * probe if stage == 2 else 0
        sent = uint(row["sent_ns"], "probe send")
        received = uint(row["received_ns"], "probe receive")
        need(uint(row["planned_ns"], "probe plan") == planned and planned <= sent < received
             and last_start <= sent and start + received <= finish + low
             and (issue is not None or received - sent <= LIMIT), "probe clock or deadline")
        if stage == 2:
            need(last_ends[edge] <= planned and sent - planned < 6 * STEP and received <= WINDOW,
                 "measurement pacing or direction busy")
        else:
            need(max(last_ends) <= sent, "excluded phases must be sequential on each sender")
        last_start = sent
        last_ends[edge] = received
        if issue is None:
            observations.append((probe, sent, received, low, high))
    if stage == 2 and stopped is None:
        need(start + WINDOW <= finish + low, "measurement returned before its 30 s boundary")
    return finish, stopped, observations


def measurement(command, observations):
    ordered = sorted(observations)
    need([row[0] for row in ordered] == list(range(COUNTS[2])), "missing or repeated measurement IDs")
    start = command["start_ns"]
    first = start + min(row[1] for row in ordered)
    last = start + max(row[2] for row in ordered)
    latency = [received - sent for _, sent, received, _, _ in ordered]
    directions = [latency[edge::6] for edge in range(6)]
    first_bounds = [start + min(sent - low for _, sent, _, low, _ in ordered),
                    start + min(sent + high for _, sent, _, _, high in ordered)]
    last_bounds = [start + max(received - low for _, _, received, low, _ in ordered),
                   start + max(received + high for _, _, received, _, high in ordered)]
    need(last_bounds[0] - first_bounds[1] >= 15_000_000_000, "insufficient measured exchange interval")
    return dict(n=len(latency), run=command["run"], loaded=command["loaded"], start_ns=start,
                first_ns=first, last_ns=last, first_bounds_ns=first_bounds, last_bounds_ns=last_bounds,
                p50_ns=sorted(latency)[5000], p99_ns=sorted(latency)[9901], rank=9902,
                by_direction_ns=[sorted(values)[1650] for values in directions], direction_rank=1651,
                direction_counts=[len(values) for values in directions])


def _read_grid(root, partial):
    root = Path(root)
    registration_sha, identities = grid_identity(root)
    index = file_indices(root, r"index-(0|[1-9][0-9]*)\.json", "index-*.json")
    commands = file_indices(root / "commands", r"(0|[1-9][0-9]*)\.json")
    results = file_indices(root / "results", r"(0|[1-9][0-9]*)-([0-2])\.json",
                           ignored={f"ready-{slot}.json" for slot in range(3)})
    issued = index | commands
    if not issued and not results and partial:
        return dict(registration_sha256=registration_sha, windows={}, complete=False)
    need(issued and issued == set(range(len(issued))) and all(sequence in commands for sequence, _ in results),
         "command gap or unsolicited result")
    windows = {}
    label = None
    last_finish = 0
    interruption = None
    standalone = None
    for sequence in sorted(issued):
        stage = sequence % len(STAGES)
        final = sequence == max(issued)
        if sequence not in commands or sequence not in index:
            need(partial and final and sequence in index and not any(seq == sequence for seq, _ in results),
                 "unindexed or unpublished command")
            interruption = dict(sequence=sequence, reason="command_not_published")
            break
        command = read(root / "commands" / f"{sequence}.json")
        mark = read(root / f"index-{sequence}.json")
        if standalone is None:
            standalone = "registration_sha256" in command
        fields = {"stage", "run", "loaded", "start_ns"}
        if standalone:
            fields.add("registration_sha256")
            need(command.get("registration_sha256") == registration_sha, "foreign R9 command")
        need(set(command) == fields, "command schema")
        published = uint(mark["published_ns"], "controller publication")
        start = uint(command["start_ns"], "command clock")
        run = uint(command["run"], "command run")
        label_now = mark["label"]
        need(last_finish <= published < start and published > 0, "command issued ahead of the barrier")
        need(command["stage"] == STAGES[stage] and type(command["loaded"]) is bool
             and run == sequence + 1, "command order, run or load")
        need(run <= 32, "R9 replay admission capacity exceeded")
        need(isinstance(label_now, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", label_now)
             and label_now not in windows, "invalid or duplicate window label")
        if stage == 0:
            label, loaded = label_now, command["loaded"]
        need(label_now == label and command["loaded"] is loaded, "window label or load changed across phases")
        observed = []
        finished = []
        stops = {}
        for slot, identity in enumerate(identities):
            if (sequence, slot) not in results:
                continue
            receipt = read(root / "results" / f"{sequence}-{slot}.json")
            finish, stopped, rows = phase_receipt(receipt, identity, sequence, command, published)
            finished.append(finish)
            stops[slot] = stopped
            observed.extend(rows)
        if len(finished) != 3 or any(stop is not None for stop in stops.values()):
            need(partial and final, "missing receipt or issuance after a stopped phase")
            interruption = dict(sequence=sequence, stage=command["stage"], label=label, slot_stops=stops,
                                confirmed_ids=sorted(row[0] for row in observed))
            break
        last_finish = max(finished)
        need(sorted(row[0] for row in observed) == list(range(COUNTS[stage])), "lost or duplicate stage ID")
        if stage == 2:
            windows[label] = measurement(command, observed)
    complete = interruption is None and len(issued) % len(STAGES) == 0
    need(complete or partial, "incomplete final R9 triplet")
    result = dict(registration_sha256=registration_sha, windows=windows, complete=complete)
    if interruption is not None:
        result["interruption"] = interruption
    return result


def read_grid(root: Path, *, partial=False) -> dict:
    """Recompute complete windows. Allow a final partial triplet only on request."""
    try:
        return _read_grid(root, partial)
    except (KeyError, TypeError, IndexError, OverflowError) as error:
        raise ValueError(f"invalid grid or phase receipt: {error}") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--partial", action="store_true", help="report complete triplets from an interrupted run")
    args = parser.parse_args()
    try:
        print(json.dumps(read_grid(args.root, partial=args.partial), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as error:
        parser.exit(1, f"§189 grid refused: {error}\n")


if __name__ == "__main__":
    main()
