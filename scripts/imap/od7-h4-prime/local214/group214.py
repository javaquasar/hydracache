"""Seal the diagnostic U/A/P startup boundary before a command becomes visible."""
from pathlib import Path
import re
import ssl
import sys
import time

PRIME = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PRIME / name) for name in ("local211", "local213")]
import environment213 as env
import uap211 as ctl
from evidence211 import MAP_SHA, MODES, ORDER, RESERVE, authority, canonical, check_receipt
from evidence211 import check_s2, digest, exact, file_hash, fingerprint, need, owners, uint
from d1_211 import read_pin


PIN_FIELDS = ("server_sha256", "e_sha256", "h6_sha256", "d1_sha256", "b74_sha256", "fixture_sha256")
SCOPES = ("saved_archive", "local_empty_preflight", "controlled_only", "local_connection_only")
NO_PUBLICATION = dict(active_load=False, measurement_allowed=False, publishable=False, release_eligible=False)


def capture_clock():
    before = time.monotonic_ns()
    wall = time.time_ns()
    return dict(mono_before_ns=before, unix_ns=wall, mono_after_ns=time.monotonic_ns())


def _clock(clock):
    begin, wall, end = (uint(clock[k], k) for k in ("mono_before_ns", "unix_ns", "mono_after_ns"))
    need(0 < begin <= end and end-begin <= 1_000_000 and wall > 0, "clock_bridge_unavailable")
    return wall-end, wall-begin


def _snapshot(state, pin, planned_cpus=None):
    need(state["version"] == 2 and state["order"] == ORDER and state["issued_gets"] == 0
         and state["release_eligible"] is False, "wrong_startup_scope")
    roster = state["roster"]
    registration = state["registration"]
    mode = state["mode"]
    if mode == "U":
        need(registration is None, "inactive_registration")
        identity = None
    else:
        identity = digest(canonical(registration))
        need(registration["id"] == roster["id"] and
             registration["build_sha256"] == fingerprint(pin, "binary"), "registration_scope")
        start, expires = (uint(registration[k], k) for k in ("not_before_unix_ms", "expires_unix_ms"))
        need(start <= uint(state["start_ms"], "start_ms") < expires, "registration_expired")
        members = registration["members"]
        need(len(members) == 3 and len({bytes(m["leaf_sha256"]) for m in members}) == 3,
             "registration_roster")
        for slot, member in enumerate(members):
            need(member["node_id"] == ctl.NODES[slot] and
                 member["address"] == f"{ctl.HOST}:{ctl.PORTS[slot]}" and
                 member["tls_name"] == "localhost" and member["generation"] == 1
                 and len(member["leaf_sha256"]) == 32, "registration_member")
    check_s2(state["s2"], roster, identity)
    first = state["snapshots"][0]
    epoch = authority(first["begin"])
    need(authority(first["end"]) == epoch, "unstable_epoch")
    owners(first["pages"], epoch)
    begin, end = (uint(first[k], k) for k in ("start_ns", "end_ns"))
    need(0 < begin < end, "unordered_map")
    exact(first["members"], roster["members"], "process_changed")
    exact(first["binary_sha256"], [pin] * 3, "executable_changed")
    cpus = first["grid_cpu"]
    need(len(cpus) == 3 and all(len(row) == 1 and uint(row[0], "grid CPU") >= 0 for row in cpus)
         and len({row[0] for row in cpus}) == 3, "grid_affinity_unavailable")
    if planned_cpus is not None:
        exact(cpus, [[planned_cpus[f"grid{i}"]] for i in range(3)], "grid_affinity_changed")
    stages = ["start", "before_control"]
    need([r["stage"] for r in state["reserve"][:2]] == stages and
         all(uint(row[k], "reserve bytes") >= RESERVE for row in state["reserve"][:2]
             for k in ("results", "private")), "reserve_missing")
    return identity, epoch, begin, end


def _environment(data, failures):
    if data is None:
        failures.append("environment_unavailable")
        return None, None
    inventory = data["inventory"]
    policy = data.get("policy")
    assessment = env.assess_environment(inventory, data.get("archive_estimate"), policy)
    exact(data["assessment"], assessment, "environment_assessment_changed")
    failures.extend(assessment["refusals"])
    # statvfs reports the guest filesystem. This stage had no independently
    # registered physical host storage observation or owner-issued run decision.
    return inventory, policy


def _checked_connections(receipt, members, build, machine, boot, registration, snapshot_end, before):
    """Compare an explicit SDK witness. A PID or one socket alone never implies a generation."""
    if receipt is None or receipt["status"] == "stopped":
        return None
    need(all(x is not None for x in (build, machine, boot, registration, before)),
         "connection_scope_missing")
    evidence = {k: receipt[k] for k in ("status", "build_profile", "registration_sha256",
        "sdk_executable_sha256", "machine_id_sha256", "boot_id_sha256", "connections_sha256",
        "snapshot_mono_ns", "connections")}
    need(evidence["status"] == "observed" and evidence["build_profile"] == "clean_e" and
         evidence["sdk_executable_sha256"] == build and evidence["registration_sha256"] == registration
         and evidence["machine_id_sha256"] == machine and evidence["boot_id_sha256"] == boot and
         snapshot_end <= uint(evidence["snapshot_mono_ns"], "connect snapshot") <= before,
         "connection_scope_changed")
    fingerprint(evidence["connections_sha256"], "connection witness")
    rows = evidence["connections"]
    need(list(range(3)) == [row["slot"] for row in rows], "connection_slots")
    inodes = set()
    for row, member in zip(rows, members, strict=True):
        need(row["pid"] == member["pid"] and row["process_start_ticks"] == member["start"] and
             0 < uint(row["accepted_mono_ns"], "connect time") <= evidence["snapshot_mono_ns"] and
             uint(row["connection_generation"], "connection generation") > 0,
             "connection_identity_changed")
        for key in ("server_inode", "client_inode"):
            ino = uint(row[key], key)
            need(ino > 0 and ino not in inodes, "connection_inode_reuse")
            inodes.add(ino)
    evidence["connections"] = [{k: row[k] for k in ("slot", "pid", "process_start_ticks",
        "accepted_mono_ns", "connection_generation", "server_inode", "client_inode")} for row in rows]
    return evidence


def seal_group(directory, *, mode, state, pins, scope="saved_archive", clock=None,
               environment=None, command=None, published_before_ns=None, connections=None,
               tls_leaves=None, clock_origin=None):
    """Publish a digestible startup receipt with no data-plane authorization."""
    need(mode in MODES and state["mode"] == mode and scope in SCOPES, "group_scope")
    builds = {key: pins.get(key) for key in PIN_FIELDS}
    for key, pin in builds.items():
        if pin is not None:
            fingerprint(pin, key)
    get_context = pins.get("get_context_sha256")
    if get_context is not None:
        fingerprint(get_context, "GET context")
    need(builds["server_sha256"] == state["executable_sha256"], "group_executable_changed")
    failures = [key + "_missing" for key, value in builds.items() if value is None]
    failures.extend(("host_backing_capacity_unverified", "owner_run_decision_absent"))
    connection_only = scope == "local_connection_only"
    if connection_only:
        need(mode == "P" and state.get("connection_only") is True
             and state["r9_worker_enabled"] is False and state["preflight"] is None
             and uint(state["issued_r9"], "R9 count") == 0, "connection_only_scope")
        failures.append("connection_only_scope")
    if scope == "controlled_only":
        failures.append("controlled_fields_only")
    roles = [builds[key] for key in ("e_sha256", "h6_sha256", "d1_sha256", "b74_sha256")]
    present = [v for v in roles if v is not None]
    need(len(set(present)) == len(present), "build_role_reuse")
    archive = scope == "saved_archive"
    if archive:
        check_receipt(state, mode, builds["server_sha256"])
        need(clock is None and clock_origin is None and command is None and connections is None and
             published_before_ns is None and tls_leaves is None, "invented_archive_observation")
        failures.append("retrospective_receipt")
    inventory, policy = _environment(environment, failures)
    identity, epoch, start, end = _snapshot(
        state, builds["server_sha256"], policy["roles"] if not archive and policy else None)
    if mode == "P" and not archive and not connection_only:
        exact({k: command[k] for k in ("stage", "run", "loaded", "registration_sha256")},
              dict(stage="preflight", run=1, loaded=False, registration_sha256=identity), "first_command")
        need(set(command) == {"stage", "run", "loaded", "registration_sha256", "start_ns"} and
             end <= uint(published_before_ns, "publication lower bound") < uint(command["start_ns"], "command"),
             "command_before_startup_evidence")
    else:
        need(command is None and published_before_ns is None, "unexpected_command")
    registration = state["registration"]
    leaves = ([bytes(member["leaf_sha256"]).hex() for member in registration["members"]]
              if registration else [None] * 3)
    if tls_leaves is not None:
        need(len(tls_leaves) == len(set(tls_leaves)) == 3, "tls_configuration")
        for leaf in tls_leaves:
            fingerprint(leaf, "TLS leaf")
        if registration:
            exact(tls_leaves, leaves, "tls_registration_changed")
        leaves = tls_leaves
    elif not archive or not registration:
        failures.append("live_tls_leaves_unavailable")
    machine = boot = None
    if not archive and inventory and clock_origin and all(clock_origin.values()):
        machine, boot = [clock_origin.get(k) for k in ("machine_id_sha256", "boot_id_sha256")]
        for key in ("machine_id_sha256", "boot_id_sha256"):
            fingerprint(clock_origin[key], key)
            need(clock_origin[key] == inventory[key], "environment_boot_changed")
    else:
        failures.append("live_host_identity_unavailable")
    clock_span = None
    if clock is None:
        failures.append("clock_bridge_unavailable")
    else:
        low, high = _clock(clock)
        clock_span = [low, high]
        need(end <= clock["mono_before_ns"], "clock_precedes_map")
        if command:
            need(published_before_ns <= clock["mono_before_ns"] and
                 clock["mono_after_ns"] < command["start_ns"], "clock_outside_command_preparation")
        if registration:
            valid, expires = (registration[k]*1_000_000 for k in ("not_before_unix_ms", "expires_unix_ms"))
            latest = command["start_ns"] if command else clock["mono_after_ns"]
            need(valid <= start + low and latest + high < expires, "group_outside_registration")
            if policy:
                # The policy uses monotonic bounds. The projected interval must lie inside
                # every possible translation of the actual worker registration.
                planned = policy["registration"]
                need(valid-low <= planned["valid_from_ns"] < planned["expires_ns"] <= expires-high,
                     "environment_registration_outside_worker_registration")
    members = state["roster"]["members"]
    if connections is not None:
        need((command is not None or connection_only) and clock is not None,
             "connection_without_clock_bridge")
    # The lower bound taken before the callback is only a publication witness.
    # A connection saved by the callback may be newer than that bound.
    cutoff = clock["mono_before_ns"] if (command or connection_only) and clock else None
    observed = _checked_connections(connections, members, builds["e_sha256"], machine, boot,
                                    identity, end, cutoff)
    if observed is None:
        failures.append("sdk_connection_generation_unobserved")
        if connections and connections["status"] == "stopped":
            reasons = connections["reasons"]
            need(type(reasons) is list and all(re.fullmatch(r"[a-z0-9_]{1,80}", code) for code in reasons),
                 "invalid_sdk_stop_reason")
            failures.extend(reasons)
    elif clock_span is None:
        failures.append("sdk_connection_clock_unverified")
        observed = None
    elif not all((not connection_only or end <= row["accepted_mono_ns"]) and
                 valid <= row["accepted_mono_ns"] + clock_span[0] and
                 row["accepted_mono_ns"] + clock_span[1] < expires for row in observed["connections"]):
        failures.append("sdk_connection_outside_registration")
        observed = None
    members_out = []
    for slot, member in enumerate(members):
        members_out.append(dict(slot=slot, pid=member["pid"], process_start_ticks=member["start"],
                            grid_tid=state["s2"][f"grid-{slot}"]["tid"],
                            grid_cpu=state["snapshots"][0]["grid_cpu"][slot][0],
                            tls_leaf_sha256=leaves[slot]))
    result = dict(schema_version=1, mode=mode, scope=scope,
                  status="stopped" if failures else "verified_empty_startup",
                  machine_id_sha256=machine, boot_id_sha256=boot, builds=builds,
                  roster_id=state["roster"]["id"], members=members_out,
                  get_context_sha256=get_context,
                  registration_sha256=identity, s2_sha256=digest(canonical(state["s2"])),
                  r11=dict(map_sha256=MAP_SHA, leader_slot=2, term=1, epoch=epoch, partitions=271,
                           start_ns=start, end_ns=end),
                  registration_unix_ms=([registration[k] for k in ("not_before_unix_ms", "expires_unix_ms")]
                                        if registration else None),
                  clock=clock, monotonic_to_unix_offset_bounds_ns=clock_span,
                  opening_command_sha256=digest(canonical(command)) if command else None,
                  opening_command_start_mono_ns=command["start_ns"] if command else None,
                  publication_lower_bound_ns=published_before_ns,
                  environment_sha256=digest(canonical(environment)) if environment else None,
                  connections=observed["connections"] if observed else None,
                  connection_receipt=observed, refusals=list(dict.fromkeys(failures)), **NO_PUBLICATION)
    path = directory/"passport.json"
    if environment is not None:
        ctl.publish(directory/"environment-214.json", environment)
    ctl.publish(path, result)
    exact(verify_group(path, digest(canonical(result))), result, "passport_readback")
    return result


def verify_group(path, sha256):
    receipt = read_pin(path, sha256)
    need(receipt["schema_version"] == 1 and receipt["mode"] in MODES and receipt["scope"] in SCOPES
         and receipt["status"] in ("stopped", "verified_empty_startup") and
         (receipt["status"] == "stopped") == (bool(receipt["refusals"]) or receipt["scope"] == "saved_archive")
         and all(receipt[k] is False for k in NO_PUBLICATION), "passport_protocol")
    if receipt["environment_sha256"] is not None:
        read_pin(path.with_name("environment-214.json"), receipt["environment_sha256"])
    if receipt["scope"] == "controlled_only":
        need("controlled_fields_only" in receipt["refusals"] and receipt["status"] == "stopped",
             "controlled_promotion")
    if receipt["scope"] == "local_connection_only":
        need(receipt["mode"] == "P" and receipt["status"] == "stopped"
             and "connection_only_scope" in receipt["refusals"]
             and all(receipt[name] is None for name in ("opening_command_sha256",
                 "opening_command_start_mono_ns", "publication_lower_bound_ns")), "connection_only_passport")
    return receipt


class CommandGate:
    """The §211 pre-command callback. Current callers can use it with issuance disabled."""
    def __init__(self, *, pins, destinations, archive_estimate=None, policy=None, connect_receipt=None,
                 connection_only=False):
        self.pins = pins
        self.destinations = destinations
        self.archive_estimate = archive_estimate
        self.policy = policy
        self.connect_receipt = connect_receipt
        self.connection_only = connection_only

    def __call__(self, directory, state, root, command, before):
        if self.connection_only:
            need(state.get("connection_only") is True and command is None and before is None
                 and callable(self.connect_receipt), "connection_only_scope")
        else:
            need(not state.get("connection_only"), "wrong startup gate")
        inventory = env.collect_inventory(self.destinations)
        assessment = env.assess_environment(inventory, self.archive_estimate, self.policy)
        environment = dict(inventory=inventory, assessment=assessment,
                           archive_estimate=self.archive_estimate, policy=self.policy)
        origin = {k: inventory[k] for k in ("machine_id_sha256", "boot_id_sha256")}
        leaves = [digest(ssl.PEM_cert_to_DER_cert((root/f"{slot}.pem").read_text())) for slot in range(3)]
        connections = self.connect_receipt(state, root) if (command or self.connection_only) and self.connect_receipt else None
        clock = capture_clock()
        receipt = seal_group(directory, mode=state["mode"], state=state, pins=self.pins,
                             scope="local_connection_only" if self.connection_only else "local_empty_preflight",
                             clock=clock, clock_origin=origin,
                             environment=environment, command=command, published_before_ns=before,
                             connections=connections, tls_leaves=leaves)
        if command is not None:
            need(receipt["status"] == "verified_empty_startup", "passport_stops_before_command")
        return receipt
