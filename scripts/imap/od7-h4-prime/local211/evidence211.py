"""Receipt checks shared by the §211 local controller and its offline replay."""
import hashlib
import json
import re
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from read_grid import PORTS, NODES, MAP_SHA, canonical, digest, fingerprint, need, phase_receipt, read, uint

ORDER = [2, 0, 1]
MODES = ("U", "A", "P")
RESERVE = 64 * 1024 * 1024


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def exact(left, right, reason):
    def normalized(value):
        return json.dumps(value, sort_keys=True, allow_nan=False)
    need(normalized(left) == normalized(right), reason)


def owners(pages, epoch):
    pairs = [dict(primary=None, backup=None) for _ in range(271)]
    need(len(pages) == 3, "three owner reports required")
    for slot, member in enumerate(pages):
        cursor = 0
        sequence = None
        need(len(member) == 5, "incomplete owner report")
        for page in member:
            seq = uint(page["observation_sequence"], "map sequence")
            need(seq > 0 and sequence in (None, seq), "mixed map sequence")
            sequence = seq
            need(page["complete"] is True and page["schema_version"] == 1
                 and page["readiness"]["ready"] is True
                 and page["readiness"]["epoch"] == page["observation_epoch"] == epoch
                 and page["compatible_members"] == page["reachable_members"] == 3
                 and uint(page["age_ms"], "age") <= 3000, "stale or foreign map")
            need(len(page["partitions"]) == min(64, 271 - cursor), "partition count")
            for row in page["partitions"]:
                need(uint(row["id"], "partition") == cursor, "partition gap")
                need(row["state"] == "empty" and uint(row["certified_version"], "version") == 0,
                     "nonempty fixture")
                for kind in ("primary", "backup"):
                    flag = row["local_" + kind]
                    need(type(flag) is bool, "local owner type")
                    if flag:
                        need(pairs[cursor][kind] is None, "multiple local owners")
                        pairs[cursor][kind] = slot
                cursor += 1
            exact(page["next_after"], None if cursor == 271 else cursor - 1, "wrong cursor")
        need(cursor == 271, "incomplete partitions")
    need(all(None not in row.values() and row["primary"] != row["backup"] for row in pairs),
         "missing owner or colocated backup")
    roster = dict(ports=PORTS, identities=NODES)
    need(digest(canonical(["od7-fixed-owners-v1", roster, 2, pairs])) == MAP_SHA, "R11 map changed")
    return pairs


def authority(views):
    need(len(views) == 3, "missing member view")
    epoch = uint(views[0]["leader"]["epoch"], "leader epoch")
    need(epoch > 0, "zero epoch")
    for view in views:
        leader = view["leader"]
        need(view["source"] == "live" and leader["node_id"] == NODES[2]
             and uint(leader["term"], "term") == 1 and leader["epoch"] == epoch,
             "S2 leader, term or epoch mismatch")
        members = view["members"]
        need(sorted(row["node_id"] for row in members) == sorted(NODES)
             and all(row["role"] == "member" and row["reachable"] is True
                     and uint(row["generation"], "generation") == 1 for row in members),
             "member identity, role or generation mismatch")
    return epoch


def check_s2(s2, roster, registration):
    exact(s2["roster"], roster, "substituted S2 roster")
    members = roster["members"]
    need(re.fullmatch("[0-9a-f]{32}", roster["id"]) and uint(roster["parent"], "parent") > 0,
         "invalid control identity")
    need(len(members) == len({r["pid"] for r in members}) == 3, "invalid member count")
    tids = set()
    for slot, member in enumerate(members):
        need(uint(member["slot"], "slot") == slot and uint(member["start"], "start") > 0
             and uint(member["pid"], "pid") > 0 and member["pid"] != roster["parent"], "stale member")
        expect = dict(id=roster["id"], parent=roster["parent"], **member,
                      registration_sha256=registration)
        for label in (["ready", "release-tick", "release-campaign"] if slot == 2
                      else ["ready", "release-tick"]):
            exact(s2[f"{label}-{slot}"], expect, "S2 marker mismatch")
        reactor = s2[f"grid-{slot}"]
        need(reactor["slot"] == slot and reactor["pid"] == member["pid"]
             and uint(reactor["tid"], "grid thread") > 0, "grid identity")
        tids.add(reactor["tid"])
    need(len(tids) == 3 and len(s2) == 11, "unexpected S2 evidence")


def check_live(data, mode, pin):
    need(mode in MODES and data["mode"] == mode and data["version"] == 2, "wrong profile")
    exact([r["stage"] for r in data["reserve"]], ["start", "before_control", "end"], "reserve coverage")
    for row in data["reserve"]:
        need(all(uint(row[k], "reserve bytes") >= RESERVE for k in ("results", "private")),
             "below 64 MiB free reserve")
    need(data["release_eligible"] is False and data["issued_gets"] == 0, "local-only scope")
    need(data["order"] == ORDER and data["executable_sha256"] == pin, "binary or order")
    roster = data["roster"]
    reg = data["registration"]
    identity = None
    if mode != "U":
        need(reg["id"] == roster["id"] and reg["build_sha256"] == fingerprint(pin, "binary"),
             "registration scope")
        need(reg["not_before_unix_ms"] <= data["start_ms"] < data["end_ms"] < reg["expires_unix_ms"],
             "registration expired")
        need(len(reg["members"]) == 3 and len({bytes(m["leaf_sha256"]) for m in reg["members"]}) == 3,
             "registration roster")
        for i, member in enumerate(reg["members"]):
            need(member["node_id"] == NODES[i] and member["generation"] == 1
                 and member["address"] == f"127.0.0.1:{PORTS[i]}"
                 and member["tls_name"] == "localhost" and len(member["leaf_sha256"]) == 32,
                 "member registration")
        identity = digest(canonical(reg))
    else:
        need(reg is None, "registration present on ordinary listener")
    check_s2(data["s2"], roster, identity)
    need(len(data["snapshots"]) == 2, "missing recheck")
    first, last = data["snapshots"]
    need(0 < first["start_ns"] < first["end_ns"] <= last["start_ns"] < last["end_ns"],
         "unordered snapshots")
    epochs = []
    for snap in data["snapshots"]:
        epoch = authority(snap["begin"])
        need(authority(snap["end"]) == epoch, "epoch changed across pages")
        epochs.append(epoch)
        owners(snap["pages"], epoch)
        exact(snap["members"], roster["members"], "process identity changed")
        exact(snap["binary_sha256"], [pin] * 3, "running executable changed")
        exact(snap["grid_cpu"], [[1], [2], [3]], "reactor placement changed")
    need(epochs[0] == epochs[1], "reconfiguration")
    preflight = data["preflight"]
    connection_only = data.get("connection_only", False)
    if connection_only:
        check_connection_only(data, identity)
    elif mode == "P":
        cmd = preflight["command"]
        need(cmd["registration_sha256"] == identity and cmd["loaded"] is False
             and cmd["stage"] == "preflight" and cmd["run"] == 1, "wrong preflight command")
        need(len(preflight["ready"]) == len(preflight["receipts"]) == 3, "worker coverage")
        ids = []
        for slot in range(3):
            ready = preflight["ready"][slot]
            exact(ready, dict(slot=slot, pid=roster["members"][slot]["pid"],
                              registration_sha256=identity), "wrong worker")
            finish, reason, rows = phase_receipt(preflight["receipts"][slot], ready, 0, cmd,
                                                 preflight["published_before_ns"])
            need(reason is None and finish <= data["snapshots"][1]["start_ns"], "stop or drain")
            ids.extend(r[0] for r in rows)
        need(ids == list(range(6)) and data["snapshots"][0]["end_ns"] <=
             preflight["published_before_ns"] < cmd["start_ns"], "probe coverage or order")
    else:
        need(preflight is None, "probe activity in inactive profile")
    return dict(mode=mode, registration=identity, leader=2, term=1, epoch=epochs[0],
                map_sha256=MAP_SHA, partitions=271, probes=6 if mode == "P" and not connection_only else 0,
                executable_sha256=pin, release_eligible=False, idle_rtt_ns=None,
                **(dict(connection_only=True, sdk_disposition="closed") if connection_only else {}))


def check_connection_only(data, identity):
    need(data["mode"] == "P" and data["connection_only"] is True and data["preflight"] is None
         and data["r9_worker_enabled"] is False and uint(data["issued_r9"], "R9 count") == 0
         and uint(data["issued_gets"], "GET count") == 0 and not data["connection_errors"],
         "invalid connection-only scope")
    opening, closing = data["connection_open"], data["connection_close"]
    need(opening["status"] == "observed" and closing["status"] == "closed"
         and uint(closing["helper_exit"], "helper exit") == 0, "missing clean SDK lifecycle")
    need(opening["build_profile"] == "clean_e" and opening["registration_sha256"] == identity,
         "SDK registration or build changed")
    exact({name: closing[name] for name in opening if name != "status"},
          {name: opening[name] for name in opening if name != "status"}, "SDK identity changed before close")
    for name in ("terminal_sha256", "closed_sha256"):
        fingerprint(closing[name], name)
    rows = opening["connections"]
    need([row["slot"] for row in rows] == [0, 1, 2], "SDK slot coverage")
    first, last = data["snapshots"]
    end = uint(closing["closed_mono_ns"], "close time")
    opened = uint(opening["snapshot_mono_ns"], "opening socket time")
    for row, member in zip(rows, data["roster"]["members"], strict=True):
        need(row["pid"] == member["pid"] and row["process_start_ticks"] == member["start"]
             and uint(row["connection_generation"], "connection generation") > 0
             and first["end_ns"] <= uint(row["accepted_mono_ns"], "handshake time") <= opened,
             "SDK process, generation or handshake time changed")
    clock = data["connection_clock"]
    need(opened <= clock["mono_before_ns"] <= clock["mono_after_ns"] <= end <= last["start_ns"],
         "SDK lifecycle out of order")
    valid, expiry = (data["registration"][k] * 1_000_000 for k in ("not_before_unix_ms", "expires_unix_ms"))
    need(valid <= first["start_ns"] + clock["unix_ns"] - clock["mono_after_ns"] and
         last["end_ns"] + clock["unix_ns"] - clock["mono_before_ns"] < expiry,
         "SDK lifecycle outside registration")


def check_receipt(data, mode, pin):
    observed = check_live(data, mode, pin)
    exact(data["stop_errors"], [], "failed to signal stop")
    exact(data["exit_codes"], [-9, -9, -9], "unexpected daemon exit")
    need(data["teardown"] == "disposable_empty_after_drain" and data["graceful_departure_proved"] is False
         and data["teardown_ns"] >= data["snapshots"][1]["end_ns"], "missing teardown proof")
    return observed
