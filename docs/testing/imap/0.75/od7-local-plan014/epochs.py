"""Replay a fresh three-member PLAN-014 diagnostic capture using local clocks."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re


LOG_NAME = "member-{}.log.diagnostic.log"
STORE_NAME = "epoch-store.json"
SLOTS = (0, 1, 2)
MARKER = re.compile(rb"(?<!\S)HYDRACACHE_M3_EPOCH(?=[ \t\r\n]|$)")
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
HASH = re.compile(r"[0-9a-f]{64}\Z")
EMPTY_HASH = sha256(b"").hexdigest()
UINTS = ("seq", "us", "node", "term", "leader", "epoch", "config", "source",
         "index", "entry_term", "before")
ROLES = {"Leader", "Follower", "Candidate", "PreCandidate"}
CONFIG_KINDS = {"conf", "conf_v2"}
SYSTEM_KINDS = CONFIG_KINDS | {"empty"}
KINDS = SYSTEM_KINDS | {
    "start", "cancel", "repair", "promote", "leave", "member", "client",
    "topology", "prefix", "unknown",
}
PROPOSAL_RESULTS = {"assigned", "forwarded", "duplicate", "rejected", "unassigned"}
RESULTS = {
    "submit": PROPOSAL_RESULTS,
    "receive": PROPOSAL_RESULTS,
    "append": {"persisted"},
    "apply": {"changed", "duplicate", "unchanged", "empty", "config"},
    "snapshot": {"installed"},
}
FIELDS = UINTS + ("run", "role", "event", "kind", "hash", "origin", "result")
IDENTITY = ("index", "entry_term", "kind", "hash")
STORE_INDICES = ("commit", "applied", "snapshot_index", "snapshot_term")
ENTRY_TYPES = {"conf": "EntryConfChange", "conf_v2": "EntryConfChangeV2"}


def issue(issues, code, **location):
    issues.append({"code": code, **location})


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def is_uint(value):
    return type(value) is int and 0 <= value < 2**64


def invalid_field(row):
    if not isinstance(row, dict):
        return "record"
    for field in FIELDS:
        if field not in row:
            return field
    for field in UINTS:
        if not is_uint(row[field]):
            return field
    for field in ("seq", "node"):
        if row[field] == 0:
            return field
    for field in ("run", "origin", "hash", "role", "event", "kind", "result"):
        if not isinstance(row[field], str):
            return field
    if not TOKEN.fullmatch(row["run"]):
        return "run"
    if not HASH.fullmatch(row["hash"]):
        return "hash"
    for field, choices in (("role", ROLES), ("event", RESULTS), ("kind", KINDS)):
        if row[field] not in choices:
            return field
    event = row["event"]
    if row["result"] not in RESULTS[event]:
        return "result"
    if event == "submit":
        if row["origin"] == "-" or not TOKEN.fullmatch(row["origin"]):
            return "origin"
        if row["source"] != row["node"]:
            return "source"
    else:
        if row["origin"] != "-":
            return "origin"
        if event == "receive" and not row["source"]:
            return "source"
        if event != "receive" and row["source"]:
            return "source"
    if event in ("submit", "receive"):
        assigned = row["result"] == "assigned"
        if assigned != bool(row["index"]):
            return "index"
        if assigned != bool(row["entry_term"]):
            return "entry_term"
        if assigned and (
            row["role"] != "Leader" or row["leader"] != row["node"]
            or row["entry_term"] != row["term"]
        ):
            return "assigned_authority"
        if row["result"] == "forwarded" and (row["role"] != "Follower" or row["leader"] == 0):
            return "forwarding_authority"
    elif not row["index"]:
        return "index"
    elif not 0 < row["entry_term"] <= row["term"]:
        return "entry_term"
    if row["kind"] == "empty" and row["hash"] != EMPTY_HASH:
        return "hash"
    return None


def read_member(directory, slot, issues):
    rows = []
    try:
        with (directory / LOG_NAME.format(slot)).open("rb") as stream:
            for line_number, line in enumerate(stream, 1):
                marker = MARKER.search(line)
                if marker is None:
                    continue
                try:
                    row = json.loads(line[marker.end():], object_pairs_hook=unique_fields)
                except (ValueError, RecursionError):
                    issue(issues, "invalid_json", slot=slot, line=line_number)
                    continue
                field = invalid_field(row)
                if field is not None:
                    issue(issues, "invalid_field", slot=slot, line=line_number, field=field)
                    continue
                rows.append({**select(row, FIELDS), "slot": slot})
    except OSError:
        issue(issues, "unreadable_log", slot=slot)
    if not rows:
        issue(issues, "no_markers", slot=slot)
    return rows


def read_stores(directory, issues):
    try:
        reports = json.loads((directory / STORE_NAME).read_bytes(), object_pairs_hook=unique_fields)
    except OSError:
        issue(issues, "unreadable_store_report")
        return {}
    except (ValueError, RecursionError):
        issue(issues, "invalid_store_json")
        return {}
    if not isinstance(reports, list):
        issue(issues, "invalid_store_report")
        return {}
    stores = {}
    for report in reports:
        slot = report.get("slot") if isinstance(report, dict) else None
        if type(slot) is not int or slot not in SLOTS:
            issue(issues, "invalid_store_slot")
            continue
        if slot in stores:
            issue(issues, "duplicate_store_slot", slot=slot)
            continue
        store = validate_store(report, slot, issues)
        if store is not None:
            stores[slot] = store
    for slot in sorted(set(SLOTS) - stores.keys()):
        issue(issues, "missing_store_slot", slot=slot)
    return stores


def validate_store(report, slot, issues):
    for field in STORE_INDICES:
        if not is_uint(report.get(field)):
            issue(issues, "invalid_store_field", slot=slot, field=field)
            return None
    entries = report.get("entries")
    if not isinstance(entries, list):
        issue(issues, "invalid_store_field", slot=slot, field="entries")
        return None
    retained = {}
    index, term = report["snapshot_index"], report["snapshot_term"]
    if index:
        issue(issues, "store_snapshot_does_not_prove_coverage", slot=slot, index=index)
    if bool(index) != bool(term):
        issue(issues, "invalid_store_snapshot_boundary", slot=slot)
    for entry in entries:
        if not isinstance(entry, dict) or not valid_store_entry(entry):
            issue(issues, "invalid_store_entry", slot=slot)
            return None
        if entry["index"] != index + 1 or entry["term"] < term:
            issue(issues, "discontinuous_store_log", slot=slot, index=entry["index"],
                  expected=index + 1)
            return None
        index, term = entry["index"], entry["term"]
        retained[index] = (term, entry["hash"], entry["entry_type"])
    if not report["snapshot_index"] <= report["applied"] <= report["commit"] <= index:
        issue(issues, "invalid_store_apply_boundary", slot=slot)
        return None
    if report["commit"] != report["applied"]:
        issue(issues, "store_commit_ahead_of_apply", slot=slot,
              commit=report["commit"], applied=report["applied"])
    return {**select(report, STORE_INDICES), "last_index": index, "retained": retained}


def valid_store_entry(entry):
    return (
        is_uint(entry.get("index")) and entry["index"] > 0
        and is_uint(entry.get("term")) and entry["term"] > 0
        and isinstance(entry.get("hash"), str) and HASH.fullmatch(entry["hash"]) is not None
        and entry.get("entry_type") in ("EntryNormal", *ENTRY_TYPES.values())
    )


def select(row, fields):
    return {field: row[field] for field in fields}


def key(row):
    return tuple(row[field] for field in IDENTITY)


def ref(row):
    return select(row, ("slot", "seq"))


def apply_record(row):
    return select(row, ("slot", "seq", "us", "term", "role", "leader",
                        "before", "epoch", "config", "result"))


def apply_signature(row):
    return key(row), row["before"], row["epoch"], row["config"], row["result"]


def audit_member(rows, store, slot, issues):
    persisted = {}
    applies = defaultdict(list)
    append_tip = apply_tip = 0
    previous = None
    previous_change = None
    intervals = []
    snapshots = []
    segment = 0
    for row in rows:
        count_before = len(issues)
        loc = ref(row)
        event, index = row["event"], row["index"]
        expected_seq = previous["seq"] + 1 if previous else 1
        if row["seq"] != expected_seq:
            issue(issues, "sequence_gap", expected=expected_seq, **loc)
        if previous is not None:
            if row["us"] < previous["us"]:
                issue(issues, "clock_regressed", **loc)
            if row["term"] < previous["term"]:
                issue(issues, "term_regressed", **loc)
            if row["before"] != previous["epoch"] and event != "snapshot":
                issue(issues, "epoch_discontinuity", expected=previous["epoch"],
                      observed=row["before"], **loc)
            if row["config"] != previous["config"] and not (
                event == "snapshot" or event == "apply" and row["kind"] in CONFIG_KINDS
            ):
                issue(issues, "config_discontinuity", expected=previous["config"],
                      observed=row["config"], **loc)
        if event not in {"apply", "snapshot"} and row["before"] != row["epoch"]:
            issue(issues, "epoch_change_outside_apply", **loc)
        if event == "append":
            if index > append_tip + 1:
                issue(issues, "append_gap", expected=append_tip + 1, index=index, **loc)
            elif index <= append_tip:
                old = persisted.get(index)
                if index <= apply_tip or old is None or row["entry_term"] <= old[1]:
                    issue(issues, "invalid_append_replacement", index=index, **loc)
                # Raft permits a higher-term replacement of an uncommitted suffix.
                for discarded in [item for item in persisted if item >= index]:
                    del persisted[discarded]
            persisted[index] = key(row)
            append_tip = index
        if event == "apply":
            if index != apply_tip + 1:
                issue(issues, "apply_gap", expected=apply_tip + 1, index=index, **loc)
            if persisted.get(index) != key(row):
                issue(issues, "apply_without_matching_append", index=index, **loc)
            audit_apply(row, previous, issues)
            applies[index].append(row)
            apply_tip = max(apply_tip, index)
        if event == "snapshot":
            snapshots.append({
                **apply_record(row), **select(row, IDENTITY),
                "previous_observed_epoch": previous["epoch"] if previous else None,
            })
            issue(issues, "snapshot_does_not_prove_coverage", index=index, **loc)
            apply_tip = max(apply_tip, index)
            append_tip = max(append_tip, index)
        if len(issues) != count_before:
            segment += 1
        row["segment"] = segment
        if event == "apply" and row["before"] != row["epoch"]:
            if previous_change is not None:
                intervals.append({
                    "from_index": previous_change["index"],
                    "to_index": index,
                    "from_epoch": previous_change["epoch"],
                    "to_epoch": row["epoch"],
                    "elapsed_us": elapsed(previous_change, row),
                })
            previous_change = row
        previous = row
    counts = Counter(row["event"] for row in rows)
    if rows and not counts["apply"]:
        issue(issues, "no_apply", slot=slot)
    if store is not None:
        audit_store_match(store, persisted, applies, slot, issues)
    return {
        "slot": slot,
        "node": rows[0]["node"] if rows else None,
        "events": dict(counts),
        "apply_results": dict(Counter(row["result"] for row in rows if row["event"] == "apply")),
        "first_epoch": rows[0]["before"] if rows else None,
        "last_epoch": rows[-1]["epoch"] if rows else None,
        "last_applied_index": max(applies, default=0),
        "last_appended_index": max(persisted, default=0),
        "epoch_intervals": intervals,
        "snapshots": snapshots,
        "store": select(store, (*STORE_INDICES, "last_index")) if store else None,
    }


def audit_store_match(store, persisted, applies, slot, issues):
    retained = store["retained"]
    for index, stored in retained.items():
        if index not in persisted:
            issue(issues, "store_entry_without_append", slot=slot, index=index)
        elif store_identity(persisted[index]) != stored:
            issue(issues, "store_append_mismatch", slot=slot, index=index)
        local = applies.get(index, [])
        if index <= store["applied"] and not local:
            issue(issues, "store_applied_entry_without_apply", slot=slot, index=index)
        for row in local:
            if store_identity(key(row)) != stored:
                issue(issues, "store_apply_mismatch", slot=slot, index=index, seq=row["seq"])
    for index in sorted(persisted.keys() - retained.keys()):
        issue(issues, "append_without_store_entry", slot=slot, index=index)
    for index in sorted(applies):
        if index not in retained or index > store["applied"]:
            issue(issues, "apply_without_store_applied_entry", slot=slot, index=index)


def store_identity(identity):
    _, term, kind, digest = identity
    return term, digest, ENTRY_TYPES.get(kind, "EntryNormal")


def audit_apply(row, previous, issues):
    change = row["epoch"] - row["before"]
    if change != (1 if row["result"] == "changed" else 0):
        issue(issues, "invalid_apply_epoch", index=row["index"], **ref(row))
    expected_result = {"conf": "config", "conf_v2": "config", "empty": "empty"}.get(row["kind"])
    if expected_result is not None:
        if row["result"] != expected_result:
            issue(issues, "invalid_system_apply", index=row["index"], **ref(row))
        if expected_result == "config":
            # The apply loop skips an entry with no data, including an empty
            # configuration protobuf, before changing the configuration index.
            expected_config = row["index"]
            if row["hash"] == EMPTY_HASH:
                expected_config = previous["config"] if previous else row["config"]
            if row["config"] != expected_config:
                issue(issues, "invalid_config_index", index=row["index"], **ref(row))
    elif row["result"] in {"empty", "config"}:
        issue(issues, "invalid_command_apply", index=row["index"], **ref(row))


def elapsed(first, last):
    if (
        first["slot"] == last["slot"] and first["seq"] < last["seq"]
        and first["segment"] == last["segment"] and first["us"] <= last["us"]
    ):
        return last["us"] - first["us"]
    return None


def audit_group(by_slot, issues):
    runs = {row["run"] for rows in by_slot.values() for row in rows}
    if len(runs) > 1:
        issue(issues, "multiple_run_labels")
    isolated = len(runs) == 1
    slot_by_node = {}
    for slot, rows in by_slot.items():
        nodes = {row["node"] for row in rows}
        if len(nodes) != 1:
            isolated = False
            if nodes:
                issue(issues, "multiple_nodes_in_slot", slot=slot)
            continue
        node = next(iter(nodes))
        if node in slot_by_node:
            isolated = False
            issue(issues, "node_in_multiple_slots", slot=slot, other_slot=slot_by_node[node])
        else:
            slot_by_node[node] = slot
    if len(slot_by_node) == len(SLOTS):
        for rows in by_slot.values():
            for row in rows:
                if row["source"] and row["source"] not in slot_by_node:
                    issue(issues, "source_outside_group", **ref(row))
                if row["leader"] and row["leader"] not in slot_by_node:
                    issue(issues, "leader_outside_group", **ref(row))
    return next(iter(runs)) if len(runs) == 1 else None, isolated


def proposal_record(row):
    return select(row, (
        "slot", "seq", "us", "event", "node", "term", "role", "leader",
        "source", "origin", "kind", "hash", "index", "entry_term", "epoch", "config", "result",
    ))


def forwarded_key(row):
    return row["source"], row["kind"], row["hash"]


def is_leader_append(append, assigned):
    return (
        append["slot"] == assigned["slot"] and append["seq"] > assigned["seq"]
        and append["role"] == "Leader" and append["leader"] == append["node"]
        and append["term"] == append["entry_term"] == assigned["entry_term"]
    )


def check_assignment(assigned, appends_at_position, issues):
    observed = [row for row in appends_at_position if is_leader_append(row, assigned)]
    qualified = [row for row in observed if key(row) == key(assigned)]
    if len(qualified) == 1 and len(observed) == 1:
        return {"status": "matched", "append": ref(qualified[0])}
    if (
        len(observed) == 1 and assigned["kind"] in CONFIG_KINDS
        and observed[0]["kind"] == "empty" and observed[0]["hash"] == EMPTY_HASH
    ):
        return {
            "status": "configuration_replaced_by_empty",
            "append": {**ref(observed[0]), **select(observed[0], IDENTITY)},
        }
    status = "append_mismatch" if observed else "append_missing"
    issue(issues, "assigned_" + status, index=assigned["index"], **ref(assigned))
    return {
        "status": status,
        "observed_appends": [{**ref(row), **select(row, IDENTITY)} for row in appends_at_position],
    }


def source_candidates(assigned, applications, forwarded):
    if assigned["event"] == "submit":
        return [assigned]
    source_applies = [row for row in applications if row["node"] == assigned["source"]]
    return [
        row for row in forwarded.get(forwarded_key(assigned), [])
        if row["term"] <= assigned["entry_term"]
        and (not source_applies or any(row["seq"] < applied["seq"] for applied in source_applies))
    ]


def attribution(applications, appends, assignments, forwarded, isolated, require_interval=True):
    result = {
        "status": "incomplete",
        "reason": None,
        "assignment_candidates": [ref(row) for row in assignments],
        "leader_append": None,
        "submit_candidates": [],
        "initiator": None,
        "submit_to_apply_us": None,
    }
    if not isolated:
        result["reason"] = "run_or_membership_unverified"
        return result
    if not assignments:
        result["reason"] = "missing_assignment"
        return result
    if len(assignments) > 1:
        result.update(status="ambiguous", reason="multiple_assignments")
        return result
    assigned = assignments[0]
    leader_appends = [row for row in appends if is_leader_append(row, assigned)]
    if not leader_appends:
        result["reason"] = "missing_leader_append"
        return result
    if len(leader_appends) > 1:
        result.update(status="ambiguous", reason="multiple_leader_appends")
        return result
    leader_append = leader_appends[0]
    local_applications = [row for row in applications if row["slot"] == assigned["slot"]]
    if len(local_applications) != 1 or local_applications[0]["seq"] <= leader_append["seq"]:
        result["reason"] = "missing_ordered_leader_apply"
        return result
    result["leader_append"] = select(leader_append, ("slot", "seq", "us", "term", "role"))
    candidates = source_candidates(assigned, applications, forwarded)
    result["submit_candidates"] = [ref(row) for row in candidates]
    if not candidates:
        result["reason"] = "missing_forwarded_submit"
        return result
    if len(candidates) > 1:
        result.update(status="ambiguous", reason="multiple_forwarded_submits")
        return result
    submit = candidates[0]
    result["initiator"] = select(submit, (
        "slot", "seq", "us", "node", "term", "role", "leader", "origin", "epoch", "config",
    ))
    local_applies = [row for row in applications if row["slot"] == submit["slot"]]
    if len(local_applies) == 1:
        result["submit_to_apply_us"] = elapsed(submit, local_applies[0])
    if require_interval and result["submit_to_apply_us"] is None:
        result["reason"] = "missing_local_submit_to_apply_interval"
        return result
    result["status"] = "attributed"
    return result


def remove_node_hash(node):
    # hydra-raft-proto ConfChange(RemoveNode = 1, node_id).
    data = bytearray((16, 1, 24))
    while node >= 128:
        data.append((node & 127) | 128)
        node >>= 7
    data.append(node)
    return sha256(data).hexdigest()


def departure_tail(applications_by_index, transitions, stores, assigned, appends, forwarded, node):
    if not applications_by_index or not transitions or not node:
        return None
    index = max(applications_by_index)
    terminal_rows = applications_by_index[index]
    if len(terminal_rows) != 2 or {row["slot"] for row in terminal_rows} != {1, 2}:
        return None
    terminal = terminal_rows[0]
    if apply_signature(terminal) != apply_signature(terminal_rows[1]):
        return None
    if terminal["before"] != terminal["epoch"]:
        return None
    if {row["slot"] for row in applications_by_index.get(index - 1, [])} != set(SLOTS):
        return None
    if not all(stores[slot]["commit"] == stores[slot]["applied"] == index for slot in (1, 2)):
        return None
    if stores[0]["commit"] != index - 1 or stores[0]["applied"] != index - 1:
        return None
    if any(store["last_index"] > index for store in stores.values()):
        return None
    last_transition = transitions[-1]
    cause = last_transition["attribution"]
    if (
        last_transition["kind"] != "leave" or not last_transition["three_member_coverage"]
        or cause["status"] != "attributed" or cause["initiator"]["slot"] != 0
        or cause["initiator"]["origin"] != "membership_leave"
    ):
        return None

    empty_tail = terminal["kind"] == "empty" and terminal["result"] == "empty"
    removal_index = index - 1 if empty_tail else index
    if removal_index <= last_transition["index"]:
        return None
    removal_rows = applications_by_index[removal_index]
    removal = removal_rows[0]
    if (
        removal["kind"] != "conf" or removal["hash"] != remove_node_hash(node)
        or removal["result"] != "config" or removal["config"] != removal_index
        or any(apply_signature(row) != apply_signature(removal) for row in removal_rows)
    ):
        return None
    identity = key(removal)
    removal_cause = attribution(
        removal_rows, appends.get(identity, []), assigned.get(identity, []), forwarded,
        isolated=True, require_interval=False,
    )
    if removal_cause["status"] != "attributed":
        return None
    if not empty_tail:
        return {
            "status": "configuration_applied_only_on_surviving_slots", "index": index,
            "remove_slot_0_index": removal_index, "remove_slot_0_attribution": removal_cause,
        }
    if terminal["hash"] != EMPTY_HASH or terminal["config"] != removal_index:
        return None
    if stores[0]["retained"].get(index) != store_identity(key(terminal)):
        return None
    request_key = (index, terminal["entry_term"], "conf", removal["hash"])
    requests = assigned.get(request_key, [])
    if len(requests) != 1:
        return None
    request = requests[0]
    if not any(is_leader_append(row, request) for row in appends.get(key(terminal), [])):
        return None
    candidates = source_candidates(request, terminal_rows, forwarded)
    if len(candidates) != 1 or candidates[0]["slot"] not in (0, request["slot"]):
        return None
    return {
        "status": "empty_retained_without_apply_on_slot_0", "index": index,
        "remove_slot_0_index": removal_index, "remove_slot_0_attribution": removal_cause,
        "suppressed_request": ref(request), "suppressed_submit": ref(candidates[0]),
    }


def audit(directory):
    issues = []
    stores = read_stores(directory, issues)
    by_slot = {slot: read_member(directory, slot, issues) for slot in SLOTS}
    run, isolated = audit_group(by_slot, issues)
    members = [audit_member(rows, stores.get(slot), slot, issues) for slot, rows in by_slot.items()]
    applications, appends, assignments, forwarded = (defaultdict(list) for _ in range(4))
    applications_by_index = defaultdict(list)
    appends_by_position = defaultdict(list)
    proposals = []
    for rows in by_slot.values():
        for row in rows:
            event = row["event"]
            if event == "apply":
                applications[key(row)].append(row)
                applications_by_index[row["index"]].append(row)
            elif event == "append":
                appends[key(row)].append(row)
                appends_by_position[row["slot"], row["index"]].append(row)
            elif event in ("submit", "receive"):
                proposals.append(row)
                if row["result"] == "assigned":
                    assignments[key(row)].append(row)
                if event == "submit" and row["result"] == "forwarded":
                    forwarded[forwarded_key(row)].append(row)

    transitions = []
    other_applications = []
    for identity, rows in sorted(applications.items()):
        record = dict(zip(IDENTITY, identity))
        if any(row["before"] != row["epoch"] for row in rows):
            coverage = (
                isolated and len(rows) == len(SLOTS) and {row["slot"] for row in rows} == set(SLOTS)
                and len({apply_signature(row) for row in rows}) == 1
                and all(row["result"] == "changed" for row in rows)
                and len(applications_by_index[identity[0]]) == len(SLOTS)
            )
            cause = attribution(
                rows, appends.get(identity, []), assignments.get(identity, []), forwarded, isolated
            )
            transitions.append({
                **record, "three_member_coverage": coverage, "attribution": cause,
                "applies": [apply_record(row) for row in rows],
            })
        else:
            other_applications.append({
                **record, "applies": [
                    select(row, ("slot", "seq", "epoch", "config", "result")) for row in rows
                ],
            })

    attempts = []
    assignment_issues = []
    for row in proposals:
        attempt = proposal_record(row)
        if row["result"] == "assigned":
            attempt["assignment"] = check_assignment(
                row, appends_by_position[row["slot"], row["index"]], assignment_issues
            )
        attempts.append(attempt)
    tail = None
    if not issues and not assignment_issues:
        tail = departure_tail(
            applications_by_index, transitions, stores, assignments, appends, forwarded,
            members[0]["node"],
        )
    for index, rows in sorted(applications_by_index.items()):
        absent = sorted(set(SLOTS) - {row["slot"] for row in rows})
        if absent and (tail is None or index != tail["index"]):
            issue(issues, "missing_member_apply", index=index, slots=absent)
        if len({apply_signature(row) for row in rows}) != 1:
            issue(issues, "inconsistent_member_apply", index=index)
    coverage_complete = not issues and all(row["three_member_coverage"] for row in transitions)
    issues.extend(assignment_issues)
    for row in transitions:
        cause = row["attribution"]
        if cause["status"] != "attributed":
            issue(issues, "epoch_attribution_" + cause["status"],
                  index=row["index"], reason=cause["reason"])

    repeated = defaultdict(set)
    for index, entry_term, kind, digest in appends.keys() | applications.keys():
        if kind != "empty":
            repeated[(kind, digest)].add((index, entry_term))
    return {
        "run": run,
        "status": "incomplete" if issues else "complete",
        "coverage_complete": coverage_complete,
        "issues": issues,
        "members": members,
        "transitions": transitions,
        "other_applications": other_applications,
        "departure_tail": tail,
        "final_configuration_without_slot_0": (
            tail["index"] if tail and tail["status"] == "configuration_applied_only_on_surviving_slots"
            else None
        ),
        "proposal_counts": {
            event: dict(Counter(row["result"] for row in attempts if row["event"] == event))
            for event in ("submit", "receive")
        },
        "attempts": attempts,
        "repeated_payloads": [
            {
                "kind": kind, "hash": digest,
                "entries": [
                    {"index": index, "entry_term": term} for index, term in sorted(positions)
                ],
            }
            for (kind, digest), positions in sorted(repeated.items())
            if len(positions) > 1
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    report = audit(parser.parse_args().directory)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
