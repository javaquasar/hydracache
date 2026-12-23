"""Read §186 P connection evidence. This module has no issuing path."""

import ipaddress
import json
from pathlib import Path
import re


SDK_FILE = "p-sdk-connect.json"
SOCKET_FILE = "p-socket-observation.json"
ROLES = {("generator", None), *(("member", slot) for slot in range(3))}
SLOTS = {0, 1, 2}
FIXTURE_SCOPE = "diagnostic_fixture"
LIVE_SCOPE = "live_p_connection"
COLLECTOR_MISSING = "P primary SDK connection and socket collector unavailable"


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _uint(value):
    return type(value) is int and value > 0


def _index(rows, key, expected, reason):
    _require(isinstance(rows, list) and len(rows) == len(expected), reason)
    result = {key(row): row for row in rows}
    _require(result.keys() == expected, reason)
    return result


def _slot(row):
    slot = row["slot"]
    _require(type(slot) is int and slot in SLOTS, "slot identity")
    return slot


def _role(row):
    if row["role"] == "generator":
        _require(row["slot"] is None, "generator slot")
        return "generator", None
    return row["role"], _slot(row)


def _run_roster(run):
    members = _index(run["members"], _slot, SLOTS, "S2 member roster")
    processes = _index(run["processes"], _role, ROLES, "S2 process roster")
    pids = [row["pid"] for row in processes.values()]
    _require(all(map(_uint, pids)) and len(set(pids)) == 4, "S2 process PIDs")
    node_ids = set()
    for slot, member in members.items():
        node_id = member["node_id"]
        listener = member["listeners"]["hc2_slot"]
        generation = member["connection_generation"]
        _require(isinstance(node_id, str) and node_id.strip(), "S2 node identity")
        node_ids.add(node_id)
        _require(_uint(member["pid"]) and member["pid"] == processes["member", slot]["pid"],
                 "S2 member PID")
        _require(_uint(listener) and listener == 9 + slot, "S2 HC/2 listener slot")
        _require(_uint(generation) and generation == 75001 + slot, "S2 submitted HC/2 generation")
    _require(len(node_ids) == 3, "S2 duplicate node identity")
    return members, processes


def _unique_pairs(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate field")
    return result


def _read(folder, name, binding, source):
    path = folder / name
    _require(not path.is_symlink() and path.is_file(), f"missing regular primary file {name}")
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=_unique_pairs)
    except (OSError, ValueError, RecursionError):
        raise ValueError(f"unreadable primary file {name}") from None
    _require(isinstance(value, dict), f"invalid primary file {name}")
    _require(type(value.get("schema_version")) is int and value["schema_version"] == 1,
             f"schema version {name}")
    _require(all(value.get(key) == item for key, item in binding.items()), f"attempt binding {name}")
    _require(value.get("source") == source and value.get("clock") == "CLOCK_MONOTONIC",
             f"source or clock {name}")
    for field in ("boot_id", "netns_inode"):
        _require(field in value, f"clock or namespace identity {name}")
    _require(isinstance(value["boot_id"], str) and re.fullmatch(r"[0-9a-f]{32}", value["boot_id"])
             and _uint(value["netns_inode"]), f"clock or namespace identity {name}")
    return value


def _endpoint(value):
    address, port = value["address"], value["port"]
    _require(isinstance(address, str) and "%" not in address and _uint(port) and port <= 65535,
             "invalid observed endpoint")
    try:
        return ipaddress.ip_address(address), port
    except ValueError:
        raise ValueError("invalid observed endpoint") from None


def _incarnation(observed, expected):
    pid, start = observed["pid"], observed["start_ticks"]
    _require(_uint(pid) and pid == expected["pid"] and _uint(start), "observed process incarnation")
    if "start_ticks" in expected:
        _require(_uint(expected["start_ticks"]) and start == expected["start_ticks"],
                 "observed process start differs from run")
    return pid, start


def _check_handshake(row, generation):
    ack = row["handshake_ack"]
    _require(row["sdk_connect_ok"] is True and _uint(row["submitted_generation"])
             and row["submitted_generation"] == generation, "successful SDK connect missing")
    for field in ("ack_connection_generation", "envelope_connection_generation"):
        _require(_uint(ack[field]) and ack[field] == generation, "HC/2 handshake generation")
    for field in ("ack_protocol_generation", "envelope_protocol_generation"):
        _require(_uint(ack[field]) and ack[field] == 6, "HC/2 wire protocol generation")
    correlation = row["handshake_correlation_id"]
    _require(_uint(correlation) and _uint(ack["correlation_id"])
             and correlation == ack["correlation_id"], "HC/2 handshake correlation")


def _check_connections(sdk, sockets, members, processes, before_ns):
    _require(all(sdk[k] == sockets[k] for k in ("boot_id", "netns_inode")), "clock or namespace mismatch")
    sdk_rows = _index(sdk["connections"], _slot, SLOTS, "SDK connection roster")
    pairs = _index(sockets["connections"], _slot, SLOTS, "socket connection roster")
    observed = _index(sockets["processes"], _role, ROLES, "observed process roster")
    incarnations = {key: _incarnation(row, processes[key]) for key, row in observed.items()}
    generator = incarnations["generator", None]
    _require(_incarnation(sdk["generator"], processes["generator", None]) == generator,
             "SDK generator incarnation")
    socket_inodes, endpoints = set(), set()
    for slot in sorted(SLOTS):
        row, pair, member = sdk_rows[slot], pairs[slot], members[slot]
        _check_handshake(row, member["connection_generation"])
        stamps = (row["connect_started_ns"], row["sdk_ok_ns"], pair["observed_ns"], before_ns)
        _require(all(map(_uint, stamps)) and stamps[0] < stamps[1] <= stamps[2] < stamps[3],
                 "connection not observed before the first window")
        # Membership identifies a daemon incarnation. HC/2 generation identifies its SDK stream.
        peer = pair["member"]
        _require(peer["node_id"] == member["node_id"] and _uint(pair["hc2_slot"])
                 and pair["hc2_slot"] == member["listeners"]["hc2_slot"]
                 and _incarnation(peer, processes["member", slot]) == incarnations["member", slot],
                 "socket member incarnation or listener slot")
        _require(_incarnation(pair["generator"], processes["generator", None]) == generator,
                 "socket generator incarnation")
        target = _endpoint(row["endpoint"])
        local = _endpoint(pair["generator_local"])
        _require(target == _endpoint(pair["generator_peer"]) == _endpoint(pair["member_local"])
                 and local == _endpoint(pair["member_peer"]) and local != target
                 and pair["state"] == "ESTABLISHED", "SDK endpoint or established socket pair")
        _require(member.get("loopback") is True and target[0].is_loopback and local[0].is_loopback
                 and target not in endpoints, "S2 endpoint uniqueness or loopback")
        endpoints.add(target)
        client_inode, member_inode = pair["generator_socket_inode"], pair["member_socket_inode"]
        _require(_uint(client_inode) and _uint(member_inode) and client_inode != member_inode
                 and not socket_inodes.intersection((client_inode, member_inode))
                 and _uint(row["socket_inode"]) and row["socket_inode"] == client_inode,
                 "SDK socket inode or reused socket")
        socket_inodes.update((client_inode, member_inode))


def _verify(folder, attempt, position, specification, run, before_ns, scope, missing):
    try:
        _require(all(isinstance(x, str) and x.strip() for x in (attempt, position))
                 and isinstance(specification, str) and re.fullmatch(r"[0-9a-f]{64}", specification),
                 "invalid attempt, position or specification")
        members, processes = _run_roster(run)
        binding = dict(attempt=attempt, position=position, specification=specification, scope=scope)
        sdk = _read(folder, SDK_FILE, binding, "p_sdk_handshake")
        sockets = _read(folder, SOCKET_FILE, binding, "p_proc_socket_pairs")
        _check_connections(sdk, sockets, members, processes, before_ns)
    except ValueError as exc:
        missing.append(str(exc))
    except (KeyError, TypeError, AttributeError, OSError):
        missing.append("incomplete or malformed P connection evidence")
    return dict(scope=scope, verified=not missing, missing=missing,
                execution_authorized=False, issued_gets=0)


def verify(folder: Path, attempt: str, position: str, specification: str, run: dict, before_ns: int) -> dict:
    """Keep live evidence closed until a controlled P producer has been implemented and verified."""
    return _verify(folder, attempt, position, specification, run, before_ns,
                   LIVE_SCOPE, [COLLECTOR_MISSING])


def verify_fixture(folder: Path, attempt: str, position: str, specification: str,
                   run: dict, before_ns: int) -> dict:
    """Validate the proposed joins for explicitly labelled, synthetic evidence."""
    return _verify(folder, attempt, position, specification, run, before_ns, FIXTURE_SCOPE, [])
