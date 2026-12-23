"""Replay the local clean S2 starts from the sealed process evidence."""

import argparse
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import tarfile


MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
SOURCE = "711eb9dbd4ae011c8f45ef764e24a0d4cf7811283e73227cfbe9db05439d6712"
LOCK = "5da65bd14e488de1cf65823206f5fcd54798dd61affa56260ad48239c47a6b9e"
PROTOCOL = "8adf903113f634e8c47f8cc9ad3028f8bb01becdcec4b593a245e8b79e6f8eb5"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    return json.loads(raw, object_pairs_hook=unique)


def manifest(blobs):
    return "".join(f"{digest(blobs[name])}  {name}\n" for name in sorted(blobs)).encode()


def read_archive(path, side):
    raw = path.read_bytes()
    require(len(raw) == side["bytes"] and digest(raw) == side["sha256"],
            "outer archive checksum or size differs")
    blobs = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for item in archive:
            path = PurePosixPath(item.name)
            require(item.isfile() and re.fullmatch(r"[a-zA-Z0-9._/-]+", item.name)
                    and not path.is_absolute() and ".." not in path.parts
                    and path.as_posix() == item.name and item.name not in blobs,
                    "unsafe or duplicate archive member")
            with archive.extractfile(item) as source:
                body = source.read()
            require(len(body) == item.size, "incomplete archive member")
            blobs[item.name] = body
    require(side["files"] == len(blobs) and blobs.pop("SHA256SUMS") == manifest(blobs),
            "archive file list or member checksum differs")
    return blobs


def map_digest(roster, leader, pairs):
    material = ["od7-fixed-owners-v1",
                dict(ports=roster["ports"], identities=roster["identities"]), leader,
                [dict(primary=pair["primary"], backup=pair["backup"]) for pair in pairs]]
    return digest(json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode())


def check_reference(reference, policy, build):
    pairs = reference["owners"]
    require(reference["build"] == build and reference["quickack_variant"] == policy,
            "reference build or policy differs")
    require(len(pairs) == 271 and reference["leader_slot"] == 2
            and map_digest(reference["roster"], 2, pairs) == reference["map_sha256"] == MAP,
            "frozen owner map differs")


def owner_observation(proof, boundary, reference, reference_sha, pids, harness_pid):
    require(proof["boundary"] == boundary and proof["reference_sha256"] == reference_sha
            and proof["member_pids"] == pids and proof["harness_pid"] == harness_pid,
            f"{boundary} observation is bound to a different process or reference")
    policy = reference["quickack_variant"]
    require(proof["quickack_variant"] == policy and proof["adapter_variants"] == [policy] * 3,
            f"{boundary} QUICKACK policy differs")
    raw = proof["observation"].get("Ok")
    if raw is None:
        require(proof["passed"] is False and "Err" in proof["observation"],
                f"{boundary} owner observation absent")
        return dict(passed=False, leader=None, term=None, matching_pairs=None)
    leader = raw["leader_slot"]
    pairs = raw["owners"]
    place = raw["placement"]
    identities = reference["roster"]["identities"]
    require(type(leader) is int and leader in range(3) and len(pairs) == 271
            and proof["map_sha256"] == map_digest(reference["roster"], leader, pairs)
            and place["leader"]["node_id"] == identities[leader]
            and [member["node_id"] for member in place["members"]] == identities
            and place["primary"] == [pair["primary"] for pair in pairs],
            f"{boundary} owner coordinates disagree")
    matching = sum(a == b for a, b in zip(pairs, reference["owners"], strict=True))
    term = place["leader"]["term"]
    require(type(term) is int and term > 0 and type(proof["passed"]) is bool,
            f"{boundary} invalid term or decision")
    require(not proof["passed"] or (leader == 2 and term == 1 and matching == 271),
            f"{boundary} changed leader, term, or owner pair was admitted")
    return dict(passed=proof["passed"], leader=leader, term=term, matching_pairs=matching)


def check_placement(blobs):
    request_raw = blobs["control/placement_request.json"]
    request = decode(request_raw)
    ready = decode(blobs["control/placement_ready.json"])
    require(request["schema_version"] == ready["schema_version"] == 1 and ready["ok"] is True
            and ready["request_sha256"] == digest(request_raw)
            and ready["request_read_monotonic_ns"] <= ready["monotonic_ns"],
            "placement request and response disagree")
    harness = request["harness_pid"]
    require(type(harness) is int and harness > 1, "invalid harness process")
    members = request["members"]
    require([member["slot"] for member in members] == [0, 1, 2]
            and len(ready["before"]) == len(ready["after"]) == 3,
            "incomplete placement roster")
    require(ready["buffer_mode_by_slot"] == [], "placement enabled a recording mode")
    keys = []
    for slot, member in enumerate(members):
        pid, tid, ticks = (member[key] for key in ("pid", "grid_tid", "grid_start_ticks"))
        require(all(type(value) is int and value > 1 for value in (pid, tid, ticks))
                and len({harness, pid, tid}) == 3
                and 0 < member["grid_attested_mono_ns"] <= ready["request_read_monotonic_ns"],
                "invalid or future worker attestation")
        before = ready["before"][slot]
        pinned = ready["after"][slot]
        require(all((row["pid"], row["tid"], row["start_ticks"]) == (pid, tid, ticks)
                    for row in (before, pinned)) and pinned["mask"] == [slot + 1],
                "placement worker replaced or assigned the wrong CPU")
        require(before["mask"] == [0, 5, 6, 7], "placement inherited mask differs")
        witness = decode(blobs[f"raw/member-{slot}/grid-drive-thread.json"])["Ok"]
        require(witness == dict(schema_version=1, event="grid_drive_completed", pid=pid, tid=tid,
                                start_ticks=ticks, comm="hydracache-grid",
                                observed_monotonic_ns=member["grid_attested_mono_ns"]),
                "grid witness differs from placement request")
        keys.append((pid, tid, ticks))
    require(len({id_value for pid, tid, _ in keys for id_value in (pid, tid)}) == 6,
            "duplicate process or thread across placement slots")
    native = decode(blobs["evidence/placement-admission.json"])
    require(native["accepted"] is True and native["request"] == request
            and native["request_sha256"] == digest(request_raw), "native placement approval differs")
    return harness, keys


def read_native(blobs):
    native = {name.removeprefix("evidence/"): digest(raw) for name, raw in blobs.items()
              if name.startswith("evidence/") and name != "evidence/manifest.json"}
    require(decode(blobs["evidence/manifest.json"])["files"] == native,
            "native evidence checksum or membership differs")
    return decode(blobs["evidence/verdict.json"])


def chronology(receipt):
    start, finish = (datetime.fromisoformat(receipt[key]) for key in ("started", "finished"))
    require(start.tzinfo and finish.tzinfo and start < finish, "invalid start chronology")
    return start, finish


CASES = (("B", "linux"), ("E", "linux"), ("B", "c1"), ("E", "c1"),
         ("E", "c1"), ("B", "c1"), ("E", "linux"), ("B", "linux"))
BUILD_KEYS = ("build", "harness_sha256", "server_sha256", "overlay_sha256")
ZERO_WORK = ("preload_operations", "warmup_gets", "planned_gets")
CPU = dict(harness="0,5-7", members=["0,5-7"] * 3, grid=["1", "2", "3"])


def registered_plan(work):
    raw = (work / "registration.json").read_bytes()
    plan = decode(raw)
    pin = digest(raw)
    require(decode((work / "seal.json").read_bytes()) == {"registration_sha256": pin}
            and plan["schema"] == 1 and plan["profile"] == "clean-s2"
            and plan["workload"] is False and plan["qualification"] is False
            and plan["replacement"] is False and plan["owner_map"] == MAP
            and plan["expected_term"] == 1 and plan["expected_leader"] == 2
            and plan["protocol_sha256"] == PROTOCOL and plan["floor"] == 64 * 1024**2,
            "registration seal, profile, or authority differs")
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", plan["build"]["build"])
            and all(re.fullmatch(r"[0-9a-f]{64}", plan["build"][key]) for key in BUILD_KEYS[1:]),
            "invalid build identity")
    for i, (case, (variant, mode)) in enumerate(zip(plan["cases"], CASES, strict=True), 1):
        rank = 1 if i <= 4 else 2
        expected = dict(tag=f"b{i:02}-{variant.lower()}-{mode}", variant=variant, mode=mode,
                        order="ABBABAAB" if rank == 1 else "BAABABBA",
                        reference=f"aa-{variant.lower()}-{mode}-{rank}.json")
        require(all(case[key] == value for key, value in expected.items()),
                "start order, mode, or inherited reference differs")
    return plan, pin


def check_s2(blobs, harness, pids):
    roster = decode(blobs["s2/roster.json"])
    nonce = roster["id"]
    require(re.fullmatch(r"[0-9a-f]{32}", nonce) and roster["parent"] == harness
            and [member["slot"] for member in roster["members"]] == [0, 1, 2]
            and [member["pid"] for member in roster["members"]] == pids,
            "S2 roster or parent differs")
    require(roster.keys() == {"id", "parent", "members"}, "unexpected S2 roster field")
    proofs = {}
    for member in roster["members"]:
        slot = member["slot"]
        require(member.keys() == {"slot", "pid", "start"} and type(member["start"]) is int
                and member["start"] > 0, "invalid S2 member start identity")
        for name in (f"ready-{slot}.json", f"release-tick-{slot}.json"):
            proofs[name] = dict(member, id=nonce, parent=harness)
        if slot == 2:
            proofs["release-campaign-2.json"] = dict(member, id=nonce, parent=harness)
    require({name.removeprefix("s2/") for name in blobs if name.startswith("s2/")} ==
            {"roster.json", *proofs}, "missing or unexpected S2 witness")
    for name, expected in proofs.items():
        require(decode(blobs[f"s2/{name}"]) == expected, f"invalid S2 witness {name}")
    expected = dict(roster=roster, proofs=proofs, order=[2, 0, 1], profile="clean-s2")
    require(decode(blobs["evidence/s2-admission.json"]) == expected, "S2 admission differs from witnesses")
    return nonce


def check_off(blobs):
    for name, raw in blobs.items():
        lower = name.lower()
        require("preload" not in lower and not lower.startswith(("evidence/block-", "startup/"))
                and lower not in {"evidence/run.json", "evidence/plan.json"}
                and not lower.endswith(".jsonl"),
                "workload or event recording artifact")
        if lower.endswith(".tsv"):
            require(not raw, "off recorder contains rows")
        if lower == "evidence/retained-server-marks.json":
            require(decode(raw)["rows"] == [], "refused start recorded server event rows")


def check_launch(config, launch, case):
    variant, mode = case["variant"], case["mode"]
    arm = dict(generator=mode, marked=False)
    require(config["schema_version"] == 2 and config["network"] == {"kind": "local_loopback"}
            and config["stage"] == "aa" and config["kind"] == "owner_get"
            and config["observation_sensors"] == "off" and config["quickack_variant"] == variant
            and config["arm_a"] == config["arm_b"] == arm and config["order"] == case["order"]
            and config["operations_per_block"] == (12288 if mode == "linux" else 16384)
            and config["warmup_operations"] == 1024 and config["control"]["pacer_cpu"] == 4,
            "scope, recorder, or A/A input differs")
    argv, env = launch["argv"], launch["env"]
    require(argv[:3] == ["taskset", "--cpu-list", "0,5-7"]
            and PurePosixPath(argv[3]).name.startswith("hc2_daemon_process-")
            and argv[4:] == ["--ignored", "--nocapture", "--test-threads=1", "--exact", "od7_s2_local"]
            and env["HC_OD7_S2_LOCAL"] == "startup-only"
            and env["HC_OD7_REPEAT_OBSERVATION"] == "off"
            and env["HYDRACACHE_OD7_QUICKACK_VARIANT"] == variant
            and not any(key.startswith(("HC_OD7_LOCAL_STARTUP", "HYDRACACHE_OD7_LOCAL_TRACE", "HC_OD7_S2_"))
                        for key in env if key != "HC_OD7_S2_LOCAL"),
            "launch path or recorder differs")
    return argv, env


SLOT_FIELDS = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
SCHEDULE_ARCHIVES = {
    "linux": "b1fd42f5cf94c9da7d2c585d08d0478111152305bbe1f0d059b73527f288eeb9",
    "c1": "0bfdd115a461599840d8d942c9f91a5bc7e51952964448445b4de5f73bfd9c14",
}


def read_schedules(work, verify_original=False):
    upstream = work.parent / "section-175/clean-175-aa"
    schedules = {}
    for mode, count in (("linux", 12288), ("c1", 16384)):
        tag = f"aa-b-{mode}-1"
        source = decode((work / "schedules" / f"{mode}-source.json").read_bytes())
        slots_raw = (work / "schedules" / f"{mode}.json").read_bytes()
        slots = decode(slots_raw)
        require(source["source"] == tag and source["archive_sha256"] == SCHEDULE_ARCHIVES[mode]
                and all(re.fullmatch(r"[0-9a-f]{64}", source[key]) for key in ("export_manifest", "plan_sha256"))
                and len(slots) == count and digest(slots_raw) == source["slots_sha256"]
                and all(row.keys() == set(SLOT_FIELDS) for row in slots),
                f"{mode} extracted slots or source receipt differs")
        if verify_original:
            archive = upstream / "attempts" / tag / "archive/evidence.tar.gz"
            require(file_pin(archive) == source["archive_sha256"], f"{mode} original archive differs")
            with tarfile.open(archive, "r:gz") as tar:
                export = tar.extractfile("export-receipt.json").read()
                raw_plan = tar.extractfile("evidence/plan.json").read()
            plan = decode(raw_plan)
            exported = decode(export)
            require(digest(export) == source["export_manifest"] and exported["key"] == tag
                    and digest(raw_plan) == source["plan_sha256"]
                    and exported["files"]["evidence/plan.json"] ==
                        dict(bytes=len(raw_plan), sha256=digest(raw_plan))
                    and slots == plan["slots"] and plan["family"] == "read" and plan["route"] == "owner"
                    and plan["seed"] == 75007 and plan["payload_bytes"] == 128 and len(plan["keys"]) == 271,
                    f"{mode} schedule differs from the original primary archive")
        schedules[mode] = [{key: value[key] for key in SLOT_FIELDS} for value in slots]
    return schedules


def schedule_digest(block, slots):
    rust = {key: block[key] for key in ("name", "phase", "count", "prefix", "dispatch")}
    rust["dispatch"] = dict(sorted(block["dispatch"].items()))
    rust["dispatch"]["arm"] = dict(sorted(rust["dispatch"]["arm"].items()))
    material = [rust, slots[:block["count"]]]
    return digest(json.dumps(material, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def check_prior(ref, prior, case, slots):
    require(len(ref["blocks"]) == len(prior["blocks"]) == 16 and len(ref["plans"]) == 16
            and prior["cpu"] == ref["cpu"] == CPU
            and ref["plans"].keys() == prior["plans"].keys(), "original §175 plan or CPU masks differ")
    require(all(row["id"] == i and row["owner"] == row["endpoint"]
                and len(row["partitions"]) == 1 and 0 <= row["partitions"][0] < 271
                and row["owner"] == prior["owners"][row["partitions"][0]]["primary"]
                and row["operation"] == "get" and row["predecessors"] == []
                for i, row in enumerate(slots)), "original operation slot differs from owner map")
    mode = case["mode"]
    pairs = []
    for i, (local, frozen) in enumerate(zip(ref["blocks"], prior["blocks"], strict=True)):
        warmup = i % 2 == 0
        name = f"block-{i // 2:03}-{'warmup' if warmup else 'measurement'}"
        expected = 1024 if warmup else (12288 if mode == "linux" else 16384)
        require(local["dispatch"]["namespace_isolated"] is False
                and frozen["dispatch"]["namespace_isolated"] is True and local["name"] == name
                and local["count"] == expected and local["prefix"] is warmup and len(slots) >= expected,
                "local plan network binding differs")
        dispatch = dict(local["dispatch"], namespace_isolated=True)
        require(dict(local, dispatch=dispatch) == frozen
                and dispatch["arm"] == dict(generator=mode, marked=False)
                and dispatch["label"] == case["order"][i // 2]
                and (dispatch["limit"], dispatch["mode"], dispatch["rate"]) ==
                    ((1024, "paced", 1745.185762579507) if mode == "linux" else (1, "closed", None))
                and dispatch["observation_sensors"] == "off"
                and dispatch["sdk_request_stages_observed"] is False
                and dispatch["server_request_events_observed"] is False,
                "local planned dispatch differs")
        new, old = ref["plans"][name], prior["plans"][name]
        require(schedule_digest(local, slots) == new["schedule_sha256"]
                and schedule_digest(frozen, slots) == old["schedule_sha256"]
                and dict(new, schedule_sha256=old["schedule_sha256"]) == old,
                f"§175 or loopback schedule digest differs for {name}")
        pairs.append(dict(block=name, historical=old["schedule_sha256"], loopback=new["schedule_sha256"]))
    require(dict(ref, blocks=prior["blocks"], build=prior["build"], plans=prior["plans"]) == prior,
            "original §175 reference differs beyond loopback and binaries")
    return pairs


def audit_attempt(blobs, side, case, build, prior, slots, runner_pin, registration_sha):
    receipt = decode(blobs["receipt.json"])
    require(receipt == side["receipt"] and receipt["tag"] == case["tag"]
            and all(receipt[key] == build[key] for key in BUILD_KEYS)
            and all(receipt[key] == case[key] for key in ("mode", "variant", "order"))
            and receipt["scope"] == "local_loopback" and receipt["profile"] == "clean-s2"
            and receipt["qualification"] is False and receipt["workload"] is False
            and receipt["registration_sha256"] == registration_sha
            and receipt["min_space"] >= 576 * 1024**2,
            "run receipt, tag, or binary identity differs")
    require(receipt["runner_sha256"] == digest(blobs["runner.py.txt"]) == runner_pin
            and receipt["registration_exit"] == 0, "runner identity or offline registration differs")
    config = decode(blobs["config.json"])
    launch = check_launch(config, decode(blobs["launch.json"]), case)
    reference = decode(blobs["reference.json"])
    reference_sha = digest(blobs["reference.json"])
    binary = dict(harness_sha256=build["harness_sha256"], daemon_sha256=build["server_sha256"])
    check_reference(reference, case["variant"], binary)
    checked_schedules = check_prior(reference, prior, case, slots)
    require(decode(blobs["inputs.json"]) ==
            dict(case, reference_local_sha256=reference_sha, schedules=checked_schedules),
            "bound A/A input receipt differs")
    check_off(blobs)
    verdict = read_native(blobs)
    passed = verdict["passed"]
    require(type(passed) is bool and type(verdict["attempted_blocks"]) is int
            and verdict["attempted_blocks"] == 0 and verdict["stage"] == "aa"
            and verdict["kind"] == "owner_get" and verdict["planned_blocks"] == len(case["order"])
            and verdict["private_roots_retained"] is False
            and verdict["quickack_variant"] == case["variant"]
            and (receipt["exit_code"] == receipt["native_exit"] == 0) == passed,
            "native verdict, workload, or exit status differs")
    if not passed:
        require(type(receipt["native_exit"]) is int and receipt["native_exit"] > 0
                and receipt["exit_code"] != 0 and isinstance(verdict["error"], str) and verdict["error"]
                and "evidence/startup-only.json" not in blobs, "native refusal is incomplete")
        failure = dict(outcome="native_refused", native_exit=receipt["native_exit"],
                       schedule_digest_pairs_checked=len(checked_schedules),
                       first_refusal=verdict["error"], boundaries={})
        if "evidence/placement-admission.json" in blobs:
            harness, workers = check_placement(blobs)
            pids = [worker[0] for worker in workers]
            if "evidence/s2-admission.json" in blobs:
                failure["nonce"] = check_s2(blobs, harness, pids)
            for boundary in ("initial", "stable"):
                name = f"evidence/owners-{boundary}.json"
                if name in blobs:
                    proof = decode(blobs[name])
                    observations = failure["boundaries"]
                    require(all(row["passed"] for row in observations.values()),
                            "owner observation continued after refusal")
                    observations[boundary] = owner_observation(
                        proof, boundary, reference, reference_sha, pids, harness)
                    require(proof["passed"] or proof["error"] == verdict["error"],
                            "owner refusal differs from the native verdict")
        return failure, launch
    require(verdict["error"] is None and verdict["map_sha256"] == MAP
            and verdict["reference_sha256"] == reference_sha and receipt["placement_handshakes"] == 1,
            "successful verdict has different pins or placement count")
    require(receipt["member_logs"] == [f"member-{i}.log" for i in range(3)]
            and all(blobs[name] for name in receipt["member_logs"])
            and b"test od7_fixed_owners_register ... ok" in blobs["registration.log"]
            and b"test od7_s2_local ... " in blobs["process.log"]
            and b"test result: ok. 1 passed; 0 failed; 0 ignored;" in blobs["process.log"],
            "expected Rust test or member log is missing")
    harness, workers = check_placement(blobs)
    require(set(name for name in blobs if name.startswith("control/")) ==
            {"control/placement_request.json", "control/placement_ready.json"},
            "unexpected placement control action")
    pids = [worker[0] for worker in workers]
    nonce = check_s2(blobs, harness, pids)
    observations = {}
    for boundary in ("initial", "stable"):
        proof = decode(blobs[f"evidence/owners-{boundary}.json"])
        obs = owner_observation(proof, boundary, reference, reference_sha, pids, harness)
        require(obs["passed"] is True and proof["runtime"] == {"Ok": CPU},
                f"{boundary} placement or CPU masks differ")
        observations[boundary] = obs
    initial, stable = (decode(blobs[f"evidence/owners-{boundary}.json"])["observation"]["Ok"]
                       for boundary in ("initial", "stable"))
    require(initial["placement"] == stable["placement"]
            and len(initial["pages"]) == len(stable["pages"]) == 3
            and all(a["sequence"] <= b["sequence"]
                    for a, b in zip(initial["pages"], stable["pages"], strict=True)),
            "placement, epoch, generation, or observation sequence changed")
    startup = decode(blobs["evidence/startup-only.json"])
    require(startup == dict(profile="clean-s2", qualification=False, preload_operations=0,
                           warmup_gets=0, planned_gets=0, observation_sensors="off",
                           variant=case["variant"], generator=case["mode"])
            and all(type(startup[key]) is int for key in ZERO_WORK),
            "startup-only receipt shows work or qualification")
    owner_controls = decode(blobs["evidence/owner-controls.json"])
    require(owner_controls["role_swaps_rejected"] == list(range(271))
            and owner_controls["alternate_leaders_rejected"] == [0, 1]
            and all(owner_controls[key] is True for key in
                    ("changed_term_rejected", "initial_term_rejected", "restored_accepted")),
            "owner comparator controls differ")
    return dict(outcome="passed", native_exit=0, boundaries=observations, nonce=nonce,
                harness_pid=harness, member_pids=pids, placement_handshakes=1,
                schedule_digest_pairs_checked=len(checked_schedules),
                preload_operations=0, warmup_gets=0, planned_gets=0), launch


def file_pin(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def check_build(work, build):
    path = work / f"{build['build']}-build.json"
    raw = path.read_bytes()
    require(decode(raw) == build, "compiled build receipt differs from registration")
    bundle = work / f"{build['build']}-binaries.tar.gz"
    with tarfile.open(bundle, "r|gz") as archive:
        found = {}
        for item in archive:
            require(item.name in {"harness", "server"} and item.name not in found
                    and item.isfile() and item.size > 4, "unexpected built artifact")
            with archive.extractfile(item) as source:
                marker = source.read(4)
                require(marker == b"\x7fELF", "built artifact is not a Linux ELF executable")
                hasher = hashlib.sha256(marker)
                while chunk := source.read(1024 * 1024):
                    hasher.update(chunk)
            found[item.name] = hasher.hexdigest()
    require(found == {name: build[f"{name}_sha256"] for name in ("harness", "server")},
            "sealed executable bytes differ from registered hashes")
    return digest(raw)


def check_pins(repo, pins):
    require(pins and isinstance(pins, dict), "missing registration file pins")
    for name, expected in pins.items():
        relative = PurePosixPath(name)
        path = (repo / name).resolve()
        require(not relative.is_absolute() and ".." not in relative.parts and path.is_relative_to(repo)
                and re.fullmatch(r"[0-9a-f]{64}", expected) and file_pin(path) == expected,
                f"registration pin differs for {name}")


def check_overlay(work, build):
    upstream = work.parent / "section-175/source-plain-175"
    source, lock = upstream / "source.tar.gz", upstream / "source-lock.json"
    prefix = "crates/hydracache-server/"
    runner = prefix + "tests/support/imap_od7_ax42.rs"
    grid = prefix + "src/grid_host.rs"
    changes = {runner, grid, prefix + "src/od7_s2_gate.rs",
               prefix + "tests/hc2_daemon_process.rs", prefix + "tests/support/od7_s2.rs",
               prefix + "tests/support/imap_od7_fixed_owners.rs"}
    require(file_pin(source) == SOURCE and file_pin(lock) == LOCK, "frozen §175 source provenance differs")
    overlay = work / (build["build"] + "-overlay.tar.gz")
    require(file_pin(overlay) == build["overlay_sha256"], "overlay checksum differs")
    with tarfile.open(overlay, "r:gz") as archive:
        names = archive.getnames()
        require(len(names) == len(changes) + 1 and set(names) == {"src/" + n for n in changes | {"od7-s2.json"}}
                and all(item.isfile() for item in archive), "unexpected diagnostic overlay member")
        payload = {name.removeprefix("src/"): archive.extractfile(name).read() for name in names}
    receipt = decode(payload["od7-s2.json"])
    require(receipt["profile"] == "clean-s2" and receipt["inputs"] == 1038
            and receipt["source_lock_sha256"] == LOCK
            and receipt["files"] == {name: digest(payload[name]) for name in changes},
            "overlay receipt differs from source bytes")
    with tarfile.open(source, "r:gz") as archive:
        original = {name: archive.extractfile(name).read() for name in (runner, grid)}
    for name, anchor, stop in (
        (runner, b"    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));",
         b"pub(crate) async fn run() {"),
        (grid, b"fn spawn_admission_drive(", None),
    ):
        regions = []
        for raw in (original[name], payload[name]):
            begin = raw.index(anchor)
            end = raw.index(stop, begin) if stop is not None else len(raw)
            regions.append(raw[begin:end])
        require(regions[0] == regions[1], f"diagnostic overlay changed the measured code in {name}")
    return dict(source_sha256=SOURCE, source_lock_sha256=LOCK, overlay_sha256=build["overlay_sha256"],
                overlay_files=sorted(changes), measured_regions_equal=True)


def launch_signature(launch, blobs):
    argv, env = launch
    config = decode(blobs["config.json"])
    work = PurePosixPath(config["evidence_dir"]).parent
    require(work.is_absolute() and config["evidence_dir"] == str(work / "evidence")
            and config["private_root"] == str(work / "private"),
            "launch does not use a private absolute work directory")
    require(env == dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work / "tmp"),
                        TMPDIR=str(work / "tmp"), HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",
                        HC_OD7_S2_LOCAL="startup-only", HC_OD7_REPEAT_OBSERVATION="off",
                        HYDRACACHE_OD7_QUICKACK_VARIANT=config["quickack_variant"],
                        HYDRACACHE_OD7_FIXED_OWNERS="1",
                        HYDRACACHE_OD7_FIXED_OWNERS_PORTS="18525,26211,24747,24611,24612,24613,24614,24615,24616,24617,24618,24619",
                        HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work / "reference.json"),
                        HYDRACACHE_OD7_H4_AX42_CONFIG=str(work / "config.json")),
            "launch environment has different fixed inputs or instrumentation")
    values = {}
    for key, value in env.items():
        if key == "HYDRACACHE_OD7_QUICKACK_VARIANT":
            continue
        prefix = str(work) + "/"
        values[key] = "<start>/" + value[len(prefix):] if value.startswith(prefix) else value
    return argv, values, str(work)


def verify(work, repo):
    plan, registration_sha = registered_plan(work)
    check_pins(repo, plan["pins"])
    build = plan["build"]
    sources = check_overlay(work, build)
    schedules = read_schedules(work)
    build_receipt_sha = check_build(work, build)
    runner_pin = file_pin(Path(__file__).with_name("runner.py"))
    require(plan["runner_sha256"] == runner_pin, "runner bytes differ from registration")
    tags = [case["tag"] for case in plan["cases"]]
    runs = work / "runs"
    issued = {path.name.removesuffix(".tar.gz") for path in runs.glob("*.tar.gz")}
    sides = {path.stem for path in runs.glob("*.json")}
    require(issued == sides == set(tags[:len(issued)]), "runs do not form the sealed issued prefix")
    rows, seen, stamps, launch_work = [], set(), [], set()
    signature = None
    previous_finish = datetime.fromisoformat(plan["registered"])
    require(previous_finish.tzinfo, "registration clock has no time zone")
    for case in plan["cases"]:
        tag = case["tag"]
        row = dict(tag=tag, variant=case["variant"], mode=case["mode"], planned_order=case["order"])
        rows.append(row)
        if tag not in issued:
            row["outcome"] = "unissued"
            continue
        try:
            side = decode((runs / f"{tag}.json").read_bytes())
            archive = runs / f"{tag}.tar.gz"
            require(side["sha256"] not in seen, "archive was reused")
            blobs = read_archive(archive, side)
            started, finished = chronology(side["receipt"])
            require(previous_finish <= started, "starts overlap or are out of sequence")
            prior_path = work.parent / "section-175/clean-175-aa/references" / case["reference"]
            prior = prior_path.read_bytes()
            require(digest(prior) == case["reference_sha256"], "original §175 reference pin differs")
            result, launch = audit_attempt(blobs, side, case, build, decode(prior),
                                           schedules[case["mode"]], runner_pin, registration_sha)
            argv, env, start_dir = launch_signature(launch, blobs)
            require(signature is None or (argv, env) == signature, "startup execution path differs by case")
            require(start_dir not in launch_work, "startup directory was reused")
            if result["outcome"] == "passed":
                require(result["nonce"] not in {item.get("nonce") for item in rows[:-1]},
                        "S2 start identity was reused")
            signature = argv, env
            launch_work.add(start_dir)
            seen.add(side["sha256"])
            previous_finish = finished
            row.update(result, archive_sha256=side["sha256"], archive_files=side["files"])
            if result["outcome"] == "passed":
                stamp = dict(tag=tag, sha256=side["sha256"], id=result["nonce"],
                             started=side["receipt"]["started"], finished=side["receipt"]["finished"],
                             variant=case["variant"], mode=case["mode"], order=case["order"],
                             leader=2, term=1, initial_pairs=271, stable_pairs=271, listeners=3,
                             timer_releases=3, campaign_releases=1, attempted_blocks=0, native_exit=0)
                require(decode((work / "dispatch" / f"{tag}.json").read_bytes()) == stamp,
                        "dispatch receipt differs from primary evidence")
                stamps.append(stamp)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, tarfile.TarError) as exc:
            message = "unreadable evidence file" if isinstance(exc, OSError) else str(exc)
            row.update(outcome="bad_evidence", reason=f"{type(exc).__name__}: {message}")
    complete_path = work / "complete.json"
    completion_ok = False
    issues = []
    if complete_path.exists():
        complete = decode(complete_path.read_bytes())
        completion_ok = complete == dict(starts=stamps, registration_sha256=registration_sha,
                                         qualification=False, workload=False, unissued=[])
        completion_ok = completion_ok and len(stamps) == len(CASES)
        if not completion_ok:
            issues.append("completion receipt differs")
    elif len(stamps) == len(CASES):
        issues.append("completion receipt is absent")
    for row in rows[:len(issued) - 1]:
        if row["outcome"] == "native_refused":
            issues.append(f"{row['tag']}: another start was issued after the first refusal")
    counts = {name: sum(row["outcome"] == name for row in rows)
              for name in ("passed", "native_refused", "bad_evidence", "unissued")}
    return dict(result="PASS" if completion_ok and not issues and counts["passed"] == len(CASES) else "FAIL",
                profile="clean-s2", scope="local_loopback", qualification=False,
                workload_executed=False if counts["passed"] == len(CASES) else None,
                same_launch_path=(len(stamps) == len(CASES)), registration_sha256=registration_sha,
                build=build, build_receipt_sha256=build_receipt_sha, sources=sources,
                schedule_digest_pairs_checked=sum(row.get("schedule_digest_pairs_checked", 0) for row in rows),
                counts=counts, issues=issues, rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("outdir", type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[5]
    try:
        result = verify(args.work.resolve(), repo)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, tarfile.TarError) as exc:
        message = "unreadable evidence file" if isinstance(exc, OSError) else str(exc)
        result = dict(result="FAIL", reason=f"{type(exc).__name__}: {message}")
    args.outdir.mkdir(parents=True, exist_ok=True)
    with (args.outdir / "replay.json").open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, sort_keys=True, indent=2)
        out.write("\n")
    for row in result.get("rows", []):
        print(row["tag"], row["outcome"], row.get("reason", row.get("first_refusal", "")))
    print(result["result"], result.get("reason", ""))
    return 0 if result["result"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
