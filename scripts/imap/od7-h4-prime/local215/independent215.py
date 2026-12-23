"""Recount archived §215 evidence without importing the fixture or its readers."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sys


MAP_SHA = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
PORTS = [18525, 26211, 24747, *range(24611, 24620)]
NODES = [f"member-127-0-0-1-{port}" for port in PORTS[:3]]
TEST = "od7_connect214::clean::local214_sdk_connect_receipt"
ARGV = ["--exact", TEST, "--ignored", "--nocapture", "--test-threads=1"]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items), "duplicate_json_key")
    return obj


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def pin(raw):
    return sha256(raw).hexdigest()


def object_pin(obj):
    return pin(json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())


def natural(value, minimum=1):
    return type(value) is int and minimum <= value < 2**64


def positive_times(*values):
    return all(natural(v) for v in values)


def equality(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def sealed(root, expected=None):
    all_paths = list(root.rglob("*"))
    require(root.is_dir() and not root.is_symlink() and all(
        not p.is_symlink() and not getattr(p, "is_junction", lambda: False)() for p in all_paths),
        "linked_evidence")
    manifest = (root/"manifest.json").read_bytes()
    observed_pin = pin(manifest)
    require(expected is None or expected == observed_pin, "different_manifest_pin")
    expected_files = decode(manifest)
    sources = {p.relative_to(root).as_posix():p.read_bytes() for p in all_paths if p.is_file()
               and p != root/"manifest.json"}
    require(expected_files == {name:pin(raw) for name,raw in sources.items()}, "file_hash_or_coverage")
    return observed_pin, sources


def verify_s2(prefix, sidecars, registration):
    roster = prefix["roster"]
    members = roster["members"]
    require(len(members) == 3 and all(m["slot"] == i and positive_times(m["pid"], m["start"])
                for i,m in enumerate(members)) and len({m["pid"] for m in members}) == 3,
            "wrong_members")
    require(re.fullmatch(r"[a-f0-9]{32}", roster["id"]) and natural(roster["parent"])
            and all(m["pid"] != roster["parent"] for m in members), "wrong_roster_id")
    marks = prefix["s2"]
    require(equality(marks["roster"], roster), "changed_s2_roster")
    expected_names = {"roster", "release-campaign-2"}
    tids = set()
    for i, member in enumerate(members):
        labels = ["ready", "release-tick", "grid"]
        expected_names.update(f"{name}-{i}" for name in labels)
        expected = dict(id=roster["id"], parent=roster["parent"], **member,
                        registration_sha256=registration)
        for label in labels[:2] + (["release-campaign"] if i == 2 else []):
            require(equality(marks[f"{label}-{i}"], expected), "changed_s2_marker")
        grid = marks[f"grid-{i}"]
        require(grid["pid"] == member["pid"] and grid["slot"] == i and natural(grid["tid"]),
                "changed_grid_thread")
        tids.add(grid["tid"])
    require(len(tids) == 3 and set(marks) == expected_names
            and equality(marks, sidecars), "s2_sidecar_mismatch")
    return members


def verify_r11(snapshot, members, daemon_sha):
    require(equality(snapshot["members"], members) and snapshot["binary_sha256"] == [daemon_sha]*3
            and equality(snapshot["grid_cpu"], [[1], [2], [3]]), "snapshot_process_mismatch")
    require(len(snapshot["begin"]) == len(snapshot["end"]) == 3, "missing_authority_view")
    epoch = snapshot["begin"][0]["leader"]["epoch"]
    require(natural(epoch), "invalid_epoch")
    for view in snapshot["begin"] + snapshot["end"]:
        leader = view["leader"]
        require(view["source"] == "live" and leader["node_id"] == NODES[2]
                and leader["term"] == 1 and leader["epoch"] == epoch
                and sorted(row["node_id"] for row in view["members"]) == sorted(NODES)
                and all(row["role"] == "member" and row["reachable"] is True
                        and row["generation"] == 1 for row in view["members"]), "authority_changed")
    require(len(snapshot["pages"]) == 3, "wrong_page_members")
    pairs = [{"primary": None, "backup": None} for _ in range(271)]
    for slot, pages in enumerate(snapshot["pages"]):
        require(len(pages) == 5, "incomplete_owner_pages")
        sequence = pages[0]["observation_sequence"]
        require(natural(sequence), "invalid_owner_sequence")
        cursor = 0
        for page in pages:
            require(page["observation_sequence"] == sequence and page["schema_version"] == 1
                    and page["complete"] is True and page["readiness"]["ready"] is True
                    and page["readiness"]["epoch"] == page["observation_epoch"] == epoch
                    and page["compatible_members"] == page["reachable_members"] == 3
                    and natural(page["age_ms"], 0) and page["age_ms"] <= 3000
                    and len(page["partitions"]) == min(64, 271-cursor), "stale_or_wrong_owner_page")
            for row in page["partitions"]:
                require(row["id"] == cursor and row["state"] == "empty"
                        and row["certified_version"] == 0, "nonempty_or_missing_partition")
                for role in ("primary", "backup"):
                    local = row["local_"+role]
                    require(type(local) is bool, "invalid_owner_flag")
                    if local:
                        require(pairs[cursor][role] is None, "duplicate_owner")
                        pairs[cursor][role] = slot
                cursor += 1
            require(page["next_after"] == (None if cursor == 271 else cursor-1), "changed_page_cursor")
    require(all(None not in row.values() and row["primary"] != row["backup"] for row in pairs),
            "missing_or_colocated_owner")
    require(object_pin(["od7-fixed-owners-v1", {"ports":PORTS, "identities":NODES}, 2, pairs]) == MAP_SHA,
            "r11_digest_mismatch")
    return epoch


def verify_transcript(rows, members, registration, generations, start, end):
    number = [0, 0, 0]
    accepted = []
    previous_finish = start
    for row in rows:
        i = row["slot"]
        require(natural(i, 0) and i == len(accepted) < 3, "unexpected_handshake_slot")
        number[i] += 1
        require(row["attempt"] == number[i] and row["pid"] == members[i]["pid"]
                and row["registration_sha256"] == registration
                and row["connection_generation"] == generations[i], "handshake_identity_changed")
        before, after = row["start_mono_ns"], row["finish_mono_ns"]
        require(positive_times(before, after) and previous_finish <= before < after <= end,
                "handshake_clock")
        previous_finish = after
        if row["accepted"] is True:
            require(row["error_code"] is None and row["error_detail"] is None, "accepted_with_error")
            accepted.append(after)
        else:
            require(row["accepted"] is False and type(row["error_code"]) is str
                    and row["error_code"], "invalid_failed_handshake")
    require(len(accepted) == 3, "missing_accept")
    return number, accepted


def verify_sockets(opening, terminal, closed, lifecycle, roster):
    first, last = opening["members"], terminal["members"]
    require(len(first) == len(last) == 3, "changed_terminal_socket")
    require(closed["slots"] == [0, 1, 2] and len(lifecycle["server_fds"]) == 3, "missing_closed_slot")
    clients, servers, generations = [], [], []
    for i, row in enumerate(first):
        terminal_row = last[i]
        fields = ("slot", "pid", "process_start_ticks", "connection_generation", "hc2_addr",
                  "hc2_connections", "connection_socket", "connection_client_socket")
        require(all(equality(row[field], terminal_row[field]) for field in fields),
                "changed_terminal_socket")
        require(row["slot"] == i and row["pid"] == roster[i]["pid"]
                and row["process_start_ticks"] == roster[i]["start"]
                and natural(row["connection_generation"]), "changed_process_birth_or_generation")
        gens = row["connection_generation"]
        server = row["connection_socket"]
        client = row["connection_client_socket"]
        require(positive_times(server["inode"], client["inode"]) and server["state"] == client["state"] == "01"
                and server["local"] == row["hc2_addr"] and server["local"] == client["remote"]
                and server["remote"] == client["local"]
                and re.fullmatch(r"127\.0\.0\.1:[0-9]+", client["local"])
                and row["hc2_addr"] == f"127.0.0.1:{PORTS[9+i]}" and row["hc2_connections"] == 1,
                "socket_pair_mismatch")
        fds = lifecycle["server_fds"][i]
        require(fds and all(natural(n) for n in fds) and len(fds) == len(set(fds))
                and server["inode"] not in fds, "server_socket_still_open")
        for boundary in (row, terminal_row):
            sockets = boundary["sockets"]
            require(sum(equality(sock, server) for sock in sockets) == 1
                    and sum(sock["state"] == "01" and sock["local"] == row["hc2_addr"] for sock in sockets) == 1
                    and any(sock["state"].lower() == "0a" and sock["local"] == row["hc2_addr"]
                            and sock["inode"] in fds for sock in sockets), "socket_table_mismatch")
        clients.append(client["inode"])
        servers.append(server["inode"])
        generations.append(gens)
    require(len(set(clients+servers)) == 6 and closed["client_inodes"] == sorted(clients),
            "client_close_inode_mismatch")
    return generations, clients, servers


def verify_primary(files):
    root = "P/receipts-214/"
    passport_pin = pin(files[root+"passport.json"])
    index = decode(files[root+"primary/index.json"])
    require(index["schema"] == "od7.prefix.v1" and index["status"] == "stopped"
            and index["records"] == 1 and index["passport_sha256"] == passport_pin
            and all(index[k] is False for k in ("release_eligible", "measurement_allowed", "publishable")),
            "unexpected_primary_summary")
    key = root+"primary/000000.json"
    records = {name for name in files if name.startswith(root+"primary/")}
    require(records == {key, root+"primary/index.json"}, "unexpected_primary_records")
    row = decode(files[key])
    require(index["last_sha256"] == pin(files[key]) and row["previous_sha256"] == passport_pin
            and row["passport_sha256"] == passport_pin and row["ordinal"] == 0
            and row["record"]["kind"] == "terminal" and row["record"]["status"] == "stopped"
            and row["record"]["issued"] == row["record"]["confirmed"] == row["record"]["outstanding"] == 0,
            "unexpected_primary_terminal")


def verify_attempt(root, expected_manifest=None):
    manifest_sha, files = sealed(root, expected_manifest)

    def evidence(name):
        return decode(files[name])

    plan = evidence("lifecycle.json")
    prefix = evidence("P/prefix.json")
    passport = evidence("P/receipts-214/passport.json")
    opening = evidence("sdk/connect-grid.json")
    terminal = evidence("sdk/connect-terminal.json")
    closed = evidence("sdk/connect-closed.json")
    transcript = [decode(l) for l in files["sdk/connect-194.jsonl"].splitlines()]
    helper_log = files["helper.log"].decode("utf8")
    require(plan["status"] == "closed" and type(plan["helper_exit"]) is int and plan["helper_exit"] == 0
            and positive_times(plan["helper_pid"], plan["helper_start_ticks"])
            and not any(plan["helper_pid"] == m["pid"] for m in prefix["roster"]["members"]),
            "helper_failed_or_reused_pid")
    require(plan["argv"] == ARGV and
            re.findall(r"^test (\S+) \.\.\. ok\s*$", helper_log, flags=re.M) == [TEST] and
            re.search(r"^running 1 test\s*$", helper_log, flags=re.M) and
            re.search(r"^test result: ok\. 1 passed; 0 failed; 0 ignored;", helper_log, flags=re.M),
            "wrong_helper_test")
    require("sdk/release" in files and prefix["mode"] == passport["mode"] == "P"
            and prefix["connection_only"] is True and prefix["r9_worker_enabled"] is False
            and passport["scope"] == "local_connection_only"
            and prefix["preflight"] is None and passport["opening_command_sha256"] is None
            and not any(name.startswith(("P/commands-", "P/results-")) for name in files),
            "unexpected_r9_activity")
    verify_primary(files)
    require(all(type(v) is int and v == 0 for v in (
        prefix["issued_gets"], prefix["issued_r9"], plan["issued_gets"], plan["r9_commands"],
        terminal["issued_gets"], closed["issued_gets"]))
        and equality(terminal["submitted_by_slot"], [0, 0, 0]), "unexpected_requests")
    require(all(r["release_eligible"] is False for r in (prefix, passport, opening, terminal, closed))
            and prefix["stop_errors"] == [] and prefix["connection_errors"] == []
            and prefix["exit_codes"] == [-9]*3 and prefix["graceful_departure_proved"] is False,
            "unsupported_release_or_shutdown_claim")
    reg = prefix["registration"]
    registration, daemon, sdk = object_pin(reg), plan["server_sha256"], plan["e_sha256"]
    require(all(re.fullmatch(r"[a-f0-9]{64}", s) for s in (daemon, sdk)) and daemon != sdk
            and prefix["executable_sha256"] == passport["builds"]["server_sha256"] == opening["build_sha256"] == daemon
            and passport["builds"]["e_sha256"] == opening["sdk_executable_sha256"] == sdk
            and bytes(reg["build_sha256"]).hex() == daemon
            and reg["id"] == passport["roster_id"] == prefix["roster"]["id"]
            and all(x["registration_sha256"] == registration
                    for x in (plan, passport, opening, terminal, closed)), "registration_or_build_mismatch")
    require(opening["schema_version"] == 1 and opening["quickack_variant"] == "E"
            and opening["trace_features"] == [] and opening["connect_receipt_source"] == "sdk_handshake_clean_e"
            and all(re.fullmatch(r"[a-f0-9]{64}", opening[k]) and opening[k] == passport[k]
                    for k in ("machine_id_sha256", "boot_id_sha256")), "sdk_profile_or_boot")
    sidecars = {n[5:-5]:decode(raw) for n,raw in files.items() if n.startswith("P/s2-") and n.endswith(".json")}
    members = verify_s2(prefix, sidecars, registration)
    require(passport["s2_sha256"] == object_pin(prefix["s2"]), "passport_s2_changed")
    leaf_hashes = []
    require(len(passport["members"]) == len(reg["members"]) == 3, "missing_member_pin")
    for i, member in enumerate(members):
        p, r = passport["members"][i], reg["members"][i]
        leaf = bytes(r["leaf_sha256"]).hex()
        require(r["node_id"] == NODES[i] and r["generation"] == 1 and r["tls_name"] == "localhost"
                and r["address"] == f"127.0.0.1:{PORTS[i]}"
                and len(leaf) == 64 and p["tls_leaf_sha256"] == leaf
                and p["slot"] == i and p["pid"] == member["pid"] and p["process_start_ticks"] == member["start"],
                "passport_member_changed")
        leaf_hashes.append(leaf)
    require(len(set(leaf_hashes)) == 3, "duplicate_tls_identity")
    first, last = prefix["snapshots"]
    epoch = verify_r11(first, members, daemon)
    require(epoch == verify_r11(last, members, daemon), "epoch_changed")
    r11 = passport["r11"]
    require(r11["map_sha256"] == MAP_SHA and r11["epoch"] == epoch and r11["leader_slot"] == 2
            and r11["term"] == 1 and r11["partitions"] == 271
            and r11["start_ns"] == first["start_ns"] and r11["end_ns"] == first["end_ns"],
            "passport_r11_changed")
    require(reg["not_before_unix_ms"] <= prefix["start_ms"] < prefix["end_ms"] < reg["expires_unix_ms"],
            "registration_expired")
    order = [first["start_ns"], first["end_ns"], plan["start_ns"], opening["snapshot_mono_ns"],
             plan["opened_ns"], plan["release_ns"], terminal["snapshot_mono_ns"], closed["snapshot_mono_ns"],
             plan["helper_exit_ns"], plan["server_check_ns"], last["start_ns"], last["end_ns"],
             prefix["teardown_ns"]]
    require(positive_times(*order) and order == sorted(order)
            and plan["start_ns"] < opening["snapshot_mono_ns"]
            and opening["snapshot_mono_ns"] < terminal["snapshot_mono_ns"] < closed["snapshot_mono_ns"],
            "lifecycle_order")
    clock = passport["clock"]
    before, wall, after = (clock[k] for k in ("mono_before_ns", "unix_ns", "mono_after_ns"))
    require(positive_times(before, wall, after) and opening["snapshot_mono_ns"] <= before <= after
            and after <= plan["release_ns"] and after-before <= 1_000_000, "passport_clock_order")
    offsets = [wall-after, wall-before]
    require(offsets == passport["monotonic_to_unix_offset_bounds_ns"]
            and passport["registration_unix_ms"] == [reg["not_before_unix_ms"], reg["expires_unix_ms"]]
            and reg["not_before_unix_ms"]*1_000_000 <= first["start_ns"] + offsets[0]
            and plan["server_check_ns"] + offsets[1] < reg["expires_unix_ms"]*1_000_000,
            "registration_clock_or_expiry")
    generations, clients, servers = verify_sockets(opening, terminal, closed, plan, members)
    attempts, accepted = verify_transcript(transcript, members, registration, generations,
                                           plan["start_ns"], opening["snapshot_mono_ns"])
    open_receipt, close_receipt = prefix["connection_open"], prefix["connection_close"]
    require(open_receipt["status"] == "observed" and close_receipt["status"] == "closed"
            and open_receipt["connections_sha256"] == pin(files["sdk/connect-194.jsonl"])
            and close_receipt["terminal_sha256"] == pin(files["sdk/connect-terminal.json"])
            and close_receipt["closed_sha256"] == pin(files["sdk/connect-closed.json"])
            and close_receipt["closed_mono_ns"] == closed["snapshot_mono_ns"]
            and close_receipt["helper_exit"] == 0, "sdk_receipt_hash_or_status")
    for i, row in enumerate(open_receipt["connections"]):
        require(row["slot"] == i and row["pid"] == members[i]["pid"]
                and row["process_start_ticks"] == members[i]["start"]
                and row["connection_generation"] == generations[i] and row["accepted_mono_ns"] == accepted[i]
                and row["client_inode"] == clients[i] and row["server_inode"] == servers[i],
                "sdk_adapter_changed_observation")
    require(len(open_receipt["connections"]) == 3 and
            equality(open_receipt["connections"], close_receipt["connections"]) and
            equality(open_receipt["connections"], passport["connections"]), "sdk_receipt_coverage")
    return dict(status="pass", manifest_sha256=manifest_sha, files=len(files), registration_sha256=registration,
                manifest_externally_pinned=expected_manifest is not None, s2_markers=len(sidecars),
                r11_snapshots=2, r11_partitions=271, leader_slot=2, term=1, epoch=epoch, r11_sha256=MAP_SHA,
                helper_exit=0, matching_tests=1, attempts=attempts, accepted_mono_ns=accepted,
                generations=generations, client_inodes=clients, server_inodes=servers, closed_slots=closed["slots"],
                release_to_closed_ns=closed["snapshot_mono_ns"]-plan["release_ns"],
                server_check_before_second_map_ns=last["start_ns"]-plan["server_check_ns"],
                issued_gets=0, r9_commands=0, s2_exit_codes=prefix["exit_codes"],
                loaded_shutdown_proved=False, measurement_allowed=False, release_eligible=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("--manifest-sha256")
    options = parser.parse_args()
    try:
        print(json.dumps(verify_attempt(options.attempt, options.manifest_sha256), indent=2))
    except (ValueError, KeyError, TypeError, OSError, IndexError, OverflowError) as err:
        detail = str(err)
        code = detail if re.fullmatch(r"[a-z0-9_]{1,100}", detail) else type(err).__name__
        print(json.dumps({"status":"fail", "reason":code}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
