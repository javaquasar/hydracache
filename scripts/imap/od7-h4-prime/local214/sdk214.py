"""Join handshake receipts to sockets owned by the registered SDK and daemons."""
from hashlib import sha256
import json
import re


CLEAN_SOURCE = "sdk_handshake_clean_e"


class Unobserved(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Unobserved(reason)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_connect_field")
        result[key] = value
    return result


def _integer(value, minimum=1):
    return type(value) is int and minimum <= value < 2**64


def _digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _socket_pair(member, inodes):
    pair = member["connection_socket"], member["connection_client_socket"]
    listener = member["hc2_addr"]
    established = [item for item in member["sockets"]
                   if item["state"] == "01" and item["local"] == listener]
    require(established == [pair[0]] and type(member["hc2_connections"]) is int
            and member["hc2_connections"] == 1 and pair[0]["state"] == pair[1]["state"] == "01"
            and pair[0]["local"] == pair[1]["remote"] == listener
            and pair[0]["remote"] == pair[1]["local"], "unbound_sdk_socket")
    for socket in pair:
        inode = socket["inode"]
        require(_integer(inode) and inode not in inodes, "duplicate_sdk_socket_inode")
        inodes.add(inode)
    return pair


def _read(grid, raw, *, build_profile, before, registration, server, pin, sdk, boot, machine,
          expected_members):
    require(build_profile in ("clean_e", "H6"), "unknown_sdk_build_profile")
    require(_digest(registration) and _digest(server) and
            grid["registration_sha256"] == registration and grid["build_sha256"] == server,
            "foreign_sdk_registration_or_build")
    require(type(raw) is bytes and bool(raw), "connection_generation_unobserved")
    require(_digest(pin) and sha256(raw).hexdigest() == pin, "unsealed_sdk_connect_receipt")
    clean = build_profile == "clean_e"
    if clean:
        require(grid.get("connect_receipt_source") == CLEAN_SOURCE
                and grid["trace_features"] == [] and grid["quickack_variant"] == "E",
                "clean_e_sdk_source_unverified")
        require(all(_digest(value) and grid[key] == value for key, value in (
            ("sdk_executable_sha256", sdk), ("boot_id_sha256", boot), ("machine_id_sha256", machine)
        )), "foreign_sdk_process_or_boot")
        require(type(expected_members) is list and len(expected_members) == 3,
                "missing_s2_members")
        require(_integer(grid["snapshot_mono_ns"]) and grid["snapshot_mono_ns"] <= before,
                "late_sdk_socket_snapshot")
    else:
        require(grid.get("connect_receipt_source") in (None, "sdk_handshake_h6"),
                "sdk_profile_mismatch")
    require(_integer(before), "invalid_sdk_deadline")
    require(raw.endswith(b"\n"), "partial_sdk_connect_record")
    groups = [[], [], []]
    for line in raw.splitlines():
        row = json.loads(line, object_pairs_hook=_unique)
        attempt_slot = row["slot"]
        require(_integer(attempt_slot, 0) and attempt_slot < 3, "foreign_sdk_slot")
        groups[attempt_slot].append(row)

    members = grid["members"]
    require(type(members) is list and len(members) == 3, "sdk_member_count")
    require(len({member["pid"] for member in members}) == 3, "duplicate_sdk_member_pid")
    inodes = set()
    result = []
    for slot, member in enumerate(members):
        pid = member["pid"]
        require(type(member["slot"]) is int and member["slot"] == slot and _integer(pid),
                "foreign_sdk_member")
        birth = None
        deadline = before
        if clean:
            birth = member["process_start_ticks"]
            deadline = grid["snapshot_mono_ns"]
            expected = expected_members[slot]
            require(expected["slot"] == slot and expected["pid"] == pid
                    and _integer(birth) and expected["start"] == birth, "changed_sdk_member_process")
        generation = member.get("connection_generation")
        require(_integer(generation) and groups[slot], "connection_generation_unobserved")
        finish = 0
        for index, row in enumerate(groups[slot], 1):
            accepted = index == len(groups[slot])
            require(row["registration_sha256"] == registration and _integer(row["pid"])
                    and row["pid"] == pid and _integer(row["connection_generation"])
                    and row["connection_generation"] == generation and _integer(row["attempt"])
                    and row["attempt"] == index and row["accepted"] is accepted,
                    "sdk_connect_identity_or_outcome_changed")
            start, end = row["start_mono_ns"], row["finish_mono_ns"]
            error = row["error_code"]
            require(_integer(start) and _integer(end) and finish <= start <= end <= deadline
                    and (error is None if accepted else type(error) is str and bool(error)),
                    "sdk_connect_clock_or_error")
            finish = end
        pair = _socket_pair(member, inodes)
        result.append(dict(slot=slot, pid=pid, connection_generation=generation,
                           accepted_mono_ns=finish, server_inode=pair[0]["inode"],
                           client_inode=pair[1]["inode"], process_start_ticks=birth))
    return result


def observe_sdk(grid, raw_connections, *, build_profile, before_mono_ns,
                expected_registration_sha256, expected_build_sha256, expected_connections_sha256=None,
                expected_sdk_sha256=None, expected_boot_id_sha256=None, expected_machine_id_sha256=None,
                expected_members=None):
    """Report observed identity only. The caller pins the grid bytes separately."""
    try:
        connections = _read(
            grid, raw_connections, build_profile=build_profile, before=before_mono_ns,
            registration=expected_registration_sha256, server=expected_build_sha256,
            pin=expected_connections_sha256, sdk=expected_sdk_sha256, boot=expected_boot_id_sha256,
            machine=expected_machine_id_sha256, expected_members=expected_members,
        )
        clean = build_profile == "clean_e"
        return dict(status="observed", reasons=[], connections=connections, build_profile=build_profile,
                    registration_sha256=expected_registration_sha256,
                    connections_sha256=expected_connections_sha256,
                    sdk_executable_sha256=expected_sdk_sha256 if clean else None,
                    boot_id_sha256=expected_boot_id_sha256 if clean else None,
                    machine_id_sha256=expected_machine_id_sha256 if clean else None,
                    snapshot_mono_ns=grid["snapshot_mono_ns"] if clean else None,
                    release_eligible=False, measurement_allowed=False, publishable=False)
    except Unobserved as exc:
        reason = str(exc)
    except (ValueError, KeyError, TypeError, IndexError, UnicodeError, RecursionError):
        reason = "malformed_sdk_connect_evidence"
    return dict(status="stopped", reasons=[reason], connections=[], build_profile=build_profile,
                release_eligible=False, measurement_allowed=False, publishable=False)


def verify_terminal(grid, terminal, observation):
    """Confirm the clean E handshake witness stayed live until teardown began."""
    try:
        require(observation["status"] == "observed" and observation["build_profile"] == "clean_e"
                and terminal["registration_sha256"] == observation["registration_sha256"]
                and terminal["release_eligible"] is False
                and type(terminal["issued_gets"]) is int and terminal["issued_gets"] == 0,
                "foreign_sdk_terminal")
        require(_integer(terminal["snapshot_mono_ns"]) and
                grid["snapshot_mono_ns"] == observation["snapshot_mono_ns"] <
                terminal["snapshot_mono_ns"], "invalid_sdk_terminal_clock")
        fields = ("slot", "pid", "process_start_ticks", "connection_generation", "hc2_addr",
                  "connection_socket", "connection_client_socket")
        rows = terminal["members"]
        require(type(rows) is list and len(rows) == len(grid["members"]) == 3 and all(
            all(type(before[field]) is type(after[field]) and before[field] == after[field]
                for field in fields)
            for before, after in zip(grid["members"], rows, strict=True)
        ), "changed_terminal_sdk_connection")
        inodes = set()
        for row in rows:
            _socket_pair(row, inodes)
        return []
    except Unobserved as exc:
        return [str(exc)]
    except (ValueError, KeyError, TypeError, IndexError):
        return ["malformed_sdk_terminal"]
