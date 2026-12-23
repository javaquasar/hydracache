"""Verify the S2 startup evidence in a sealed stand attempt export."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
import zlib


MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
SLOTS = (0, 1, 2)
WARNING = b"HC_RAFT_QUORUM_NOT_READY"
BOUNDARIES = {
    "start": None, "admitted": None, "finished": None,
    **{f"stop-{slot}-{side}": slot for slot in SLOTS for side in ("before", "after")},
}


class WitnessError(ValueError):
    """The exported evidence cannot support technical admission."""


def require(condition, reason):
    if not condition:
        raise WitnessError(reason)


def valid_int(value, minimum=0):
    return type(value) is int and value >= minimum


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    def unique(items):
        result = dict(items)
        require(len(items) == len(result), "duplicate JSON key")
        return result

    return json.loads(raw, object_pairs_hook=unique)


def read_export(folder):
    path = folder / "archive/evidence.tar.gz"
    transfer = decode((path.parent / "verified-transfer.json").read_bytes())
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == transfer["archive_sha256"],
                "transfer archive checksum differs")
    docs, files = {}, {}
    with tarfile.open(path, "r:gz") as archive:
        for item in archive:
            name = item.name
            member_path = PurePosixPath(name)
            require(item.isfile() and re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
                    and not member_path.is_absolute() and ".." not in member_path.parts
                    and member_path.as_posix() == name and name not in files,
                    "invalid or duplicate archive member")
            with archive.extractfile(item) as stream:
                if (name.startswith(("stand-s2/", "evidence/owners-", "evidence/placement-"))
                        or name in {"export-receipt.json", "attempt-receipt.json", "config.json",
                                    "evidence/s2-admission.json", "evidence/manifest.json",
                                    "evidence/verdict.json"}):
                    docs[name] = stream.read()
                    pin = digest(docs[name])
                else:
                    pin = hashlib.file_digest(stream, "sha256").hexdigest()
            files[name] = dict(sha256=pin, bytes=item.size)
    export = decode(docs["export-receipt.json"])
    export_file = files.pop("export-receipt.json")
    require(export["schema_version"] == 1 and export["files"] == files
            and transfer["files_checked"] == len(files)
            and transfer["manifest_sha256"] == export_file["sha256"]
            and transfer["area"] == export["area"] == "attempts"
            and transfer["key"] == export["key"] == folder.name
            and all(transfer[key] == export[key] for key in ("session", "scope")),
            "transfer and export receipts disagree")
    native = decode(docs["evidence/manifest.json"])
    require(native["schema_version"] == 1 and native["files"] == {
        name.removeprefix("evidence/"): row["sha256"] for name, row in files.items()
        if name.startswith("evidence/") and name != "evidence/manifest.json"
    }, "native manifest differs")
    return docs, export_file["sha256"], transfer["archive_sha256"]


def check_gate(read, stand_files):
    prefix = "stand-s2/gate/"
    roster = read(prefix + "roster.json")
    parent, nonce, members = (roster[key] for key in ("parent", "id", "members"))
    require(set(roster) == {"parent", "id", "members"} and valid_int(parent, 2)
            and isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce)
            and [row["slot"] for row in members] == list(SLOTS), "invalid S2 roster")
    proofs = {}
    for slot, member in enumerate(members):
        require(set(member) == {"slot", "pid", "start"} and valid_int(member["slot"])
                and valid_int(member["pid"], 2) and valid_int(member["start"], 1), "invalid S2 child")
        names = [f"ready-{slot}.json", f"release-tick-{slot}.json"]
        if slot == 2:
            names.append("release-campaign-2.json")
        for name in names:
            expected = dict(member, id=nonce, parent=parent)
            observed = read(prefix + name)
            require(observed == expected and all(type(observed[k]) is int for k in
                                                ("pid", "slot", "parent", "start")),
                    f"S2 gate receipt differs for {name}")
            proofs[name] = observed
    require(len({parent, *(row["pid"] for row in members)}) == 4, "duplicate S2 PID")
    require(stand_files == {
        prefix + name for name in ("roster.json", *proofs)
    } | {f"stand-s2/member-{slot}.log" for slot in SLOTS} | {
        f"stand-s2/boundaries/{name}.json" for name in BOUNDARIES
    }, "S2 static file set differs")
    require(read("evidence/s2-admission.json") ==
            dict(roster=roster, proofs=proofs, order=[2, 0, 1], profile="clean-s2"),
            "native S2 admission differs from static receipts")
    return roster


def check_placement(read, roster):
    admission = read("evidence/placement-admission.json")
    request = admission["request"]
    require(admission["accepted"] is True and request["harness_pid"] == roster["parent"]
            and request["schema_version"] == 1 and len(request["members"]) == 3,
            "placement request disagrees with S2 parent")
    require(read("evidence/placement-after.json") == admission, "placement changed after workload")
    for boundary in ("admission", "after"):
        threads = read(f"evidence/placement-threads-{boundary}.json")
        require(threads["accepted"] is True and threads["schema_version"] == 1
                and threads["method"] == "executed_async_grid_drive"
                and threads["harness_pid"] == roster["parent"] and len(threads["members"]) == 3,
                f"placement threads {boundary} lacks an accepted roster")
        for expected, placed, sampled in zip(roster["members"], request["members"], threads["members"]):
            pid, slot = expected["pid"], expected["slot"]
            require(placed["pid"] == sampled["pid"] == pid and placed["slot"] == sampled["slot"] == slot
                    and sampled["selected"] == {"Ok": placed},
                    f"placement threads {boundary} differs in slot {slot}")
            main_thread = [task for task in sampled["tasks"]["Ok"] if task["tid"] == pid]
            require(len(main_thread) == 1 and main_thread[0]["start_ticks"] == {"Ok": expected["start"]},
                    f"placement threads {boundary} task identity differs in slot {slot}")


def map_digest(roster, pairs):
    material = ["od7-fixed-owners-v1", dict(ports=roster["ports"], identities=roster["identities"]),
                2, [dict(primary=row["primary"], backup=row["backup"]) for row in pairs]]
    return digest(json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode())


def check_owners(read, names, roster, attempt):
    wrapped = read("evidence/owners-reference.json")
    reference = wrapped["reference"]
    pairs = reference["owners"]
    policy = attempt["quickack_variant"]
    identities = reference["roster"]["identities"]
    require(reference["leader_slot"] == 2 and policy in ("B", "E")
            and len(identities) == len(set(identities)) == 3 and len(pairs) == 271
            and reference["quickack_variant"] == policy
            and wrapped["sha256"] == attempt["reference_sha256"]
            and map_digest(reference["roster"], pairs) == reference["map_sha256"] == attempt["map_sha256"] == MAP,
            "frozen map, policy, or reference differs")
    required = {"initial", "stable", "before-preload", "final"}
    for block in range(len(attempt["order"])):
        required.update(f"block-{block:03}-{phase}" for phase in ("before", "before-issue", "after"))
    require(names == required, "owner observations missing or unexpected")
    pids = [row["pid"] for row in roster["members"]]
    for name in sorted(names):
        proof = read(f"evidence/owners-{name}.json")
        require(proof["boundary"] == name and proof["passed"] is True and proof["error"] is None
                and proof["harness_pid"] == roster["parent"] and proof["member_pids"] == pids
                and proof["reference_sha256"] == wrapped["sha256"] and proof["map_sha256"] == MAP
                and proof["quickack_variant"] == policy and proof["adapter_variants"] == [policy] * 3,
                f"owner observation {name} has a different admission or binding")
        observation = proof["observation"]["Ok"]
        place = observation["placement"]
        term = place["leader"]["term"]
        require(observation["leader_slot"] == 2 and type(term) is int and term == 1
                and place["leader"]["node_id"] == identities[2]
                and [member["node_id"] for member in place["members"]] == identities
                and observation["owners"] == pairs and place["primary"] == [row["primary"] for row in pairs],
                f"owner observation {name} differs in leader, term, or map")
    return dict(boundaries=sorted(names), leader_slot=2, term=1, matching_owner_pairs=271, map_sha256=MAP)


def check_boundaries(docs, read, roster):
    snapshots = {}
    for name, target in BOUNDARIES.items():
        doc = read(f"stand-s2/boundaries/{name}.json")
        begin, end = doc["observed_before_mono_ns"], doc["observed_after_mono_ns"]
        require(doc["schema_version"] == 1 and doc["boundary"] == name and doc["target_slot"] == target
                and doc["buffered_event_time"] == "unknown" and doc["parent_pid"] == roster["parent"]
                and valid_int(begin, 1) and valid_int(end, begin) and len(doc["members"]) == 3,
                f"invalid log observation boundary {name}")
        snapshots[name] = doc
    order = sorted(snapshots, key=lambda name: snapshots[name]["observed_before_mono_ns"])
    require(order[:2] == ["start", "admitted"] and order[-1] == "finished"
            and all(order.index(f"stop-{slot}-before") + 1 == order.index(f"stop-{slot}-after")
                    for slot in SLOTS), "invalid log observation boundary order")
    for earlier, later in zip(order, order[1:]):
        require(snapshots[earlier]["observed_after_mono_ns"] <= snapshots[later]["observed_before_mono_ns"],
                "overlapping log observation boundaries")

    warnings = []
    for member in roster["members"]:
        slot = member["slot"]
        log = docs[f"stand-s2/member-{slot}.log"]
        offsets = {}
        previous = 0
        for name in order:
            row = snapshots[name]["members"][slot]
            size = row["visible_bytes"]
            expected_pid = None if name == "start" else member["pid"]
            require(row["slot"] == slot and row["pid"] == expected_pid,
                    f"log boundary {name} PID differs in slot {slot}")
            if name == "start":
                require(size is None, f"start log already exists in slot {slot}")
                size = 0
            require(valid_int(size, previous) and size <= len(log),
                    f"invalid byte boundary for slot {slot} at {name}")
            previous = offsets[name] = size
        require(offsets["finished"] == len(log), f"finished log size differs for slot {slot}")
        for marker in re.finditer(WARNING, log):
            first = next(i for i, name in enumerate(order) if offsets[name] >= marker.end())
            warnings.append(dict(
                slot=slot, marker_start_byte=marker.start(), marker_end_byte_exclusive=marker.end(),
                first_observation=order[first], previous_observation=order[first - 1] if first else None,
                crosses_previous_boundary=bool(first and offsets[order[first - 1]] > marker.start()),
                event_time="unknown",
            ))
    bounds = [
        dict(name=name, observed_before_mono_ns=snapshots[name]["observed_before_mono_ns"],
             observed_after_mono_ns=snapshots[name]["observed_after_mono_ns"],
             visible_bytes=[row["visible_bytes"] for row in snapshots[name]["members"]])
        for name in order
    ]
    return dict(boundaries=bounds, warning_count=len(warnings), warnings=warnings,
                clock="linux_CLOCK_MONOTONIC", meaning="complete_marker_visibility")


def verify(folder):
    """Replay a verified export. Return a JSON-serializable dict or raise WitnessError."""
    try:
        docs, export_sha, archive_sha = read_export(Path(folder))

        def read(name):
            require(name in docs, f"missing required witness {name}")
            return decode(docs[name])

        receipt = read("attempt-receipt.json")
        attempt = receipt["attempt"]
        config = read("config.json")
        verdict = read("evidence/verdict.json")
        require(receipt["exit_code"] == 0 and receipt["status"] == "completed" and verdict["passed"] is True
                and verdict["error"] is None, "native attempt reported a technical refusal")
        require(attempt["attempt_id"] == Path(folder).name and config["network"]["kind"] == "private_netns"
                and config["observation_sensors"] == "off" and config["order"] == attempt["order"]
                and config["quickack_variant"] == attempt["quickack_variant"],
                "isolated attempt or configuration binding differs")
        roster = check_gate(read, {name for name in docs if name.startswith("stand-s2/")})
        check_placement(read, roster)
        owner_names = {name.removeprefix("evidence/owners-").removesuffix(".json")
                       for name in docs if name.startswith("evidence/owners-")
                       and name != "evidence/owners-reference.json" and name.endswith(".json")}
        owners = check_owners(read, owner_names, roster, attempt)
        observations = check_boundaries(docs, read, roster)
        return dict(result="PASS", archive_sha256=archive_sha, export_sha256=export_sha,
                    s2_id=roster["id"], gate_receipts=7, placement_identity_matches=3,
                    owners=owners, log_observations=observations)
    except WitnessError:
        raise
    except (OSError, EOFError, tarfile.TarError, zlib.error, KeyError, TypeError, IndexError,
            AttributeError, ValueError) as exc:
        raise WitnessError(f"unreadable or invalid attempt evidence ({type(exc).__name__})") from None
