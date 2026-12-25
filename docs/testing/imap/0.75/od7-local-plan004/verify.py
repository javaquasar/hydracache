"""Recount local M3 drain evidence without loading or changing a cluster."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re


DRAIN_US = 30_000_000
CHUNK_BYTES = 65_536
MAX_IMAGE_BYTES = 256 * 1024**2
RESERVE_BYTES = 64 * 1024**2
HEX64 = re.compile(r"[0-9a-f]{64}")
DRAIN_STAGES = ("ownership", "hc2_resources", "raft_leave", "readiness", "services")
SNAPSHOT = "HYDRACACHE_IMAP_SNAPSHOT "
DRAIN = "HYDRACACHE_IMAP_DRAIN "
FAULT = "HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT "
MISSING = "НЕ ПРОВЕРЕНО"


class Rejected(ValueError):
    pass


class Missing(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def observed(condition, reason):
    if not condition:
        raise Missing(reason)


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, "invalid integer field")
    return value


def digest(value):
    require(isinstance(value, str) and HEX64.fullmatch(value), "invalid SHA-256 field")
    return value


def check(action):
    try:
        return {"status": "PASS", "actual": action()}
    except (Missing, FileNotFoundError) as error:
        return {"status": MISSING, "reason": str(error) if isinstance(error, Missing)
                else "required evidence file is absent"}
    except Rejected as error:
        return {"status": "FAIL", "reason": str(error)}
    except (ValueError, KeyError, TypeError, OSError):
        return {"status": "FAIL", "reason": "invalid or unreadable evidence fields"}


def json_rows(path):
    with path.open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            require(isinstance(row, dict), "JSONL record is not an object")
            yield row


def timeline(root):
    events = defaultdict(list)
    last_ms = -1
    for row in json_rows(root / "timeline.jsonl"):
        at_ms = integer(row["elapsed_ms"])
        require(at_ms >= last_ms, "runner timeline moved backwards")
        last_ms = at_ms
        stage = row["stage"]
        events[stage].append({} if stage == "incomplete" else row["data"])
    return events


def one(events, name):
    rows = events[name]
    observed(rows, f"missing {name} record")
    require(len(rows) == 1, f"duplicate {name} records")
    return rows[0]


def fields(line, prefix):
    result = {}
    for token in line.removeprefix(prefix).split():
        key, value = token.split("=", 1)
        require(key not in result, "duplicate daemon log field")
        result[key] = value
    return result


def number(entry, key):
    return integer(int(entry[key]))


def file_hash(path):
    with path.open("rb") as source:
        return sha256_file(source)


def sha256_file(source):
    hasher = sha256()
    while block := source.read(1024 * 1024):
        hasher.update(block)
    return hasher.hexdigest()


def integrity(root, writer_count):
    required = {"timeline.jsonl", "admin-response.body",
                *(f"member-{slot}.stages.log" for slot in range(3)),
                *(f"writer-{slot}.jsonl" for slot in range(1, writer_count + 1))}
    listed = set()
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        if name in required:
            require(name not in listed, "duplicated input in SHA256SUMS")
            require(file_hash(root / name) == digest(expected), "raw input SHA-256 mismatch")
            listed.add(name)
    observed(listed == required, "manifest does not bind all required raw inputs")
    return {"files_checked": len(listed)}


@dataclass(frozen=True)
class Snapshot:
    stage: str
    partition: int
    epoch: int
    image: str
    clock_us: int
    cursor: int
    chunks: int
    image_bytes: int
    source_version: int
    applied_version: int

    @classmethod
    def parse(cls, line):
        data = fields(line, SNAPSHOT)
        observed(all(key in data for key in ("image", "clock_us", "source_version", "applied_version")),
                 "daemon snapshot log lacks per-image clock or version fields")
        return cls(data["stage"], number(data, "partition"), number(data, "epoch"),
                   digest(data["image"]), number(data, "clock_us"), number(data, "next_chunk"),
                   number(data, "chunks"), number(data, "bytes"),
                   number(data, "source_version"), number(data, "applied_version"))


def snapshot_progress(points):
    observed(points, "no per-image daemon records")
    first = points[0]
    require(first.stage == "resume" and first.cursor == 0, "first image did not begin at cursor 0")
    require(0 < first.image_bytes <= MAX_IMAGE_BYTES, "image length outside codec bounds")
    require(first.chunks == (first.image_bytes + CHUNK_BYTES - 1) // CHUNK_BYTES,
            "recorded chunk count disagrees with encoded length")
    chunk_cursor = 0
    applied = 0
    installed = activated = None
    movement = [first]
    previous_us = first.clock_us
    for point in points:
        require(point.clock_us >= previous_us, "per-process snapshot clock moved backwards")
        previous_us = point.clock_us
        require((point.partition, point.epoch, point.image, point.chunks, point.image_bytes) ==
                (first.partition, first.epoch, first.image, first.chunks, first.image_bytes),
                "manifest identity or dimensions changed during trace")
        require(0 <= point.cursor <= first.chunks, "chunk cursor outside manifest")
        require(point.source_version == first.source_version, "captured source version changed")
        require(activated is None, "snapshot progress continued after activation")
        if point.stage == "resume":
            require(point.applied_version == 0, "status receipt is not a publication receipt")
            require(point.cursor >= chunk_cursor, "same image resumed below confirmed chunk cursor")
            observed(point.cursor == chunk_cursor, "resume jumped beyond recorded chunk receipts")
            continue
        if point.stage == "chunk_staged":
            require(installed is None and point.cursor == chunk_cursor + 1,
                    "chunk receipt repeated, skipped or followed install")
            require(point.applied_version == 0, "chunk receipt incorrectly published a prefix")
            chunk_cursor = point.cursor
        elif point.stage == "installed":
            require(installed is None and point.cursor == chunk_cursor == first.chunks,
                    "install preceded full chunk progress or repeated")
            require(point.applied_version >= first.source_version,
                    "durable install prefix is below the captured version")
            installed = point
        elif point.stage == "activated":
            require(installed is not None and point.cursor == first.chunks,
                    "post-install progress preceded durable install")
            require(point.applied_version >= applied, "post-install prefix moved backwards")
            activated = point
        else:
            raise Rejected("unknown snapshot stage")
        movement.append(point)
        applied = point.applied_version
    require(installed is not None and activated is not None, "clean trace lacks install or activation")
    gap = max(((later.clock_us - earlier.clock_us, earlier.stage, later.stage)
               for earlier, later in zip(movement, movement[1:])), default=None)
    return {"partition": first.partition, "epoch": first.epoch, "image_sha256": first.image,
            "image_bytes": first.image_bytes, "chunks": first.chunks,
            "captured_version": first.source_version, "installed_version": installed.applied_version,
            "activated_version": activated.applied_version,
            "post_install_version_delta": activated.applied_version - installed.applied_version,
            "installed_to_activated_us": activated.clock_us - installed.clock_us,
            "maximum_observed_gap_us": gap[0], "gap_stages": list(gap[1:]),
            "continuous_no_movement_time_us": None}


def stage_logs(root, slot=0):
    with (root / f"member-{slot}.stages.log").open(encoding="utf-8") as source:
        return [line for line in source if line.startswith((SNAPSHOT, DRAIN))]


def clean_route(root):
    hits = 0
    for slot in range(3):
        with (root / f"member-{slot}.stages.log").open(encoding="utf-8") as source:
            hits += sum(line.startswith(FAULT) for line in source)
    require(hits == 0, "clean case recorded an outbound fault injection hit")
    return {"recorded_outbound_fault_hits": hits}


def tail_observations(samples, lines):
    observed(samples, "runner did not retain passive log observations")
    relevant = [row for row in samples if row["slot"] == 0 and row["line"].startswith((SNAPSHOT, DRAIN))]
    pending = iter(lines)
    gaps = []
    previous_us = 0
    last_progress_us = 0
    cursor = 0
    for row in relevant:
        now_us = integer(row["since_post_us"])
        poll_us = integer(row["previous_poll_us"])
        require(now_us >= previous_us and poll_us <= now_us, "runner observation clock moved backwards")
        line = row["line"]
        require(any(line == raw.rstrip("\r\n") for raw in pending), "observed stage is missing in raw daemon log")
        movement = line.startswith(DRAIN)
        if line.startswith(SNAPSHOT):
            state = Snapshot.parse(line)
            movement = state.cursor > cursor or state.stage in {"installed", "activated"}
            cursor = state.cursor
        if movement:
            gaps.append(now_us - last_progress_us)
            last_progress_us = now_us
        previous_us = now_us
    observed(gaps, "no owner progress was discovered by the runner")
    return {"reported_lines": len(relevant), "largest_runner_discovery_gap_us": max(gaps),
            "last_runner_progress_discovery_us": last_progress_us}


def process_images(lines, partition):
    points = [Snapshot.parse(line) for line in lines if line.startswith(SNAPSHOT)]
    keys = {(point.partition, point.epoch, point.image) for point in points}
    observed(points, "snapshot observations are absent")
    require(len(keys) == 1 and keys.pop()[0] == partition,
            "expected one manifest for the seeded departure partition")
    result = snapshot_progress(points)
    require(result["post_install_version_delta"] == 0,
            "the untouched departure partition changed after install")
    return result


def wave_progress(logs, samples, partition, expected_epoch):
    slots = [slot for slot, lines in enumerate(logs) if any(line.startswith(SNAPSHOT) for line in lines)]
    observed(slots, "snapshot observations are absent")
    require(slots == [0, 2], "expected exactly two snapshot waves, from slots 0 and 2")
    waves = [{"source_slot": slot, **process_images(logs[slot], partition)} for slot in slots]
    first, second = waves
    require((first["epoch"], second["epoch"]) == (expected_epoch, expected_epoch + 2),
            "snapshot wave epochs disagreed with the ordered handoff")
    require(all(first[key] == second[key] for key in ("partition", "image_sha256", "image_bytes", "chunks", "captured_version")),
            "second wave manifest disagrees with the first wave")
    discoveries = {}
    for slot in slots:
        raw = [line.rstrip("\r\n") for line in logs[slot] if line.startswith(SNAPSHOT)]
        sampled = [row for row in samples if row["slot"] == slot and row["line"].startswith(SNAPSHOT)]
        observed(sampled, "runner did not observe a required snapshot wave")
        require([row["line"] for row in sampled] == raw, "sampled snapshot wave differs from raw log")
        times = [integer(row["since_post_us"]) for row in sampled]
        require(times == sorted(times), "runner sampled a wave out of order")
        discoveries[slot] = times
    require(discoveries[0][-1] <= discoveries[2][0], "runner observed the second wave before the first activation")
    return {"waves": waves, "second_wave_first_discovery_us": discoveries[2][0],
            "first_wave_activation_discovery_us": discoveries[0][-1]}


def verify_stages(lines, response, header_us):
    stages = [fields(line, DRAIN) for line in lines if line.startswith(DRAIN)]
    observed(stages, "departing process drain stages are absent")
    require(tuple(stage["stage"] for stage in stages) == DRAIN_STAGES,
            "drain stages did not progress through all five steps")
    require(all(stage["complete"] == "true" for stage in stages), "drain stage did not complete")
    elapsed_ms = [number(stage, "elapsed_ms") for stage in stages[:-1]]
    require(elapsed_ms == sorted(elapsed_ms) and max(elapsed_ms) < DRAIN_US // 1000,
            "server drain staging exceeded the registered budget or moved backwards")
    require(all(number(stage, "stage_ms") <= number(stage, "elapsed_ms") for stage in stages[:-1]),
            "server stage duration exceeds its reported elapsed time")
    services = stages[-1]
    require(number(services, "remaining_services") == 0, "services remained at drain completion")
    require(response["status"] == 200 and response["body"]["drain"]["timed_out"] is False
            and response["body"]["drain"]["remaining"] == 0, "authoritative drain response was incomplete")
    require(header_us <= DRAIN_US, "client POST-to-headers exceeded 30 seconds")
    return {"client_post_to_headers_us": header_us, "confirmed_stage_count": len(stages),
            "server_elapsed_through_readiness_ms": elapsed_ms[-1],
            "server_services_stage_ms": number(services, "stage_ms"),
            "server_services_budget_ms": number(services, "budget_ms")}


def verify_binary(registration, expected_daemon, expected_runner):
    daemon = digest(registration["daemon_sha256"])
    runner = digest(registration["runner_sha256"])
    observed(expected_daemon and expected_runner, "no independent expected binary hashes supplied")
    require(daemon == expected_daemon and runner == expected_runner,
            "registered daemon or test runner SHA-256 disagrees with supplied build")
    return {"daemon_sha256": daemon, "runner_sha256": runner}


def install_samples(samples, partition):
    observed(samples, "no K5 install health samples")
    counts = Counter()
    active_phases = Counter()
    fenced_samples = 0
    maximum_fence_age_ms = None
    for data in samples:
        state = data["state"]
        require(state in {"observed", "unavailable", "scan_failed"}, "unknown K5 observation state")
        counts[state] += 1
        if state != "observed":
            require(not set(data).intersection({"fenced_count", "details", "active"}),
                    "unknown install observation contains authoritative detail")
            continue
        fence_count = integer(data["fenced_count"])
        details = data["details"]
        require(len(details) <= min(fence_count, 16), "fence detail exceeds observation bounds")
        require((data["oldest_observed_age_ms"] is None) == (fence_count == 0),
                "observed fence count and age disagree")
        for fence in details:
            if fence["partition"] == partition:
                fenced_samples += 1
                age = integer(fence["observed_age_ms"])
                maximum_fence_age_ms = max(maximum_fence_age_ms or 0, age)
        if data["active"] is not None and data["active"]["partition"] == partition:
            phase = data["active"]["phase"]
            require(phase in {"fencing", "writing_rows", "awaiting_publication", "syncing_publication",
                              "cleaning_chunks"}, "unknown target installation phase")
            integer(data["active"]["attempt_age_ms"])
            active_phases[phase] += 1
    return {"observation_counts": dict(counts), "target_active_phases": dict(active_phases),
            "target_fenced_samples": fenced_samples, "maximum_observed_fence_age_ms": maximum_fence_age_ms}


def writer_ledger(rows, slot, partition, headers_us, require_clean=True):
    outcomes = Counter()
    overlapped = acknowledged_in_window = 0
    previous_finish = previous_seq = None
    last_applied = None
    for row in rows:
        require(integer(row["writer_slot"], 1) == slot, "record belongs to a different writer slot")
        require(integer(row["partition"]) == partition, "a writer used a non-registered partition")
        sequence = integer(row["seq"])
        require(sequence == (1 if previous_seq is None else previous_seq + 1), "writer sequence is not 1..N")
        require(type(row["started_us"]) is int and type(row["finished_us"]) is int,
                "writer timestamps must be signed integer offsets")
        started, finished = row["started_us"], row["finished_us"]
        require(started <= finished, "writer completion preceded operation start")
        if previous_seq is not None:
            require(started >= previous_finish, "writer ledger overlaps the slot's SDK calls")
        previous_seq, previous_finish = sequence, finished
        outcome = row["outcome"]
        require(outcome in {"applied", "rejected", "sdk_error", "local_timeout"}, "unknown writer outcome")
        outcomes[outcome] += 1
        expected_digest = sha256(f"m3-writer-{slot}-{sequence}".encode()).hexdigest()
        require(digest(row["value_sha256"]) == expected_digest, "writer PUT value digest disagrees with slot and sequence")
        if outcome == "applied":
            last_applied = row["value_sha256"]
        overlapped += started < headers_us and finished >= 0
        acknowledged_in_window += outcome == "applied" and 0 <= started <= finished <= headers_us
    require(sum(outcomes.values()) > 0, "registered writer made no SDK call")
    if require_clean:
        require(not (set(outcomes) - {"applied"}), "writer recorded a rejected PUT, SDK error or local timeout")
        require(acknowledged_in_window > 0, "registered writer lacks an acknowledged SDK call in the drain window")
    return {"slot": slot, "partition": partition, "attempts": sum(outcomes.values()),
            "outcomes": dict(outcomes), "calls_intersecting_drain": overlapped,
            "last_applied_value_sha256": last_applied,
            "applied_calls_entirely_in_drain": acknowledged_in_window}


def sha256_value(value):
    if isinstance(value, list):
        require(len(value) == 32 and all(type(byte) is int and 0 <= byte <= 255 for byte in value),
                "invalid SHA-256 byte array")
        return bytes(value).hex()
    return digest(value)


def copy_pair(checkpoint, expected_slots, partition, members=None):
    placement = checkpoint["placement"]
    digests = checkpoint["digests"]
    require(len(placement) == len(digests) == 2, "checkpoint does not contain two independent replica receipts")
    require(digests[0]["member"] != digests[1]["member"], "both replica digests came from the same member")
    copies = []
    for role, receipt in zip(placement, digests):
        require(role["epoch"] == receipt["topology_epoch"] and role["primary"] == receipt["primary"]
                and role["certified_version"] == receipt["prefix"]["version"]
                and role["backup"] is not role["primary"], "placement and digest receipts disagree")
        copies.append({**receipt, "member_slot": role["member_slot"]})
    require({integer(copy["member_slot"]) for copy in copies} == set(expected_slots),
            "checkpoint replica slots disagree with the expected pair")
    if members is not None:
        require(len(members) == len(set(members)) == 3 and all(
            copy["member"]["node"] == members[copy["member_slot"]] for copy in copies),
            "replica member identity does not match registered slot")
    require({copy["primary"] for copy in copies} == {True, False}
            and all(type(copy["primary"]) is bool for copy in copies),
            "checkpoint lacks a matching primary and backup")
    audited = []
    for replica in copies:
        prefix = replica["prefix"]
        require(integer(prefix["partition"]) == partition and replica["schema_version"] == 1,
                "replica audited a different partition or uses an unknown schema")
        audited.append({"topology_epoch": integer(replica["topology_epoch"], 1),
                        "prefix": {"partition": partition, "epoch": integer(prefix["epoch"], 1),
                                   "version": integer(prefix["version"], 1),
                                   "digest": sha256_value(prefix["digest"]),
                                   "previous": sha256_value(prefix["previous"])},
                        "image_sha256": sha256_value(replica["image_sha256"]),
                        "rows": integer(replica["rows"], 1),
                        "retained_outcomes": integer(replica["retained_outcomes"], 1)})
    require(audited[0] == audited[1], "replica certified prefixes, image digests or counts disagree")
    return audited[0]


def checkpoint_transition(before, after, partition, members=None):
    initial = copy_pair(before, [0, 1], partition, members)
    final = copy_pair(after, [1, 2], partition, members)
    before_epoch = initial.pop("topology_epoch")
    after_epoch = final.pop("topology_epoch")
    require(after_epoch > before_epoch, "both remaining replica receipts preceded the new epoch")
    require(initial == final, "certified departure partition content changed after drain")
    return {**final, "before_epoch": before_epoch, "after_epoch": after_epoch,
            "before_slots": [0, 1], "after_slots": [1, 2]}


def survivor_sdk_reads(rows, expected_value):
    matched = [row for row in rows if row["matches"] is True]
    require(len(matched) == 2 and {row["ingress_slot"] for row in matched} == {1, 2},
            "expected a matching SDK read through each survivor")
    require(all(row["result"]["value_sha256"] == expected_value
                and row["result"]["ttl_none"] is True for row in matched),
            "survivor SDK reads disagree with the seeded value or TTL")


def verify_writer_audit(post, ledger, before, members):
    require(post["partition"] == ledger["partition"], "writer audit names a different partition")
    final = copy_pair(post["receipt"]["checkpoint"], [1, 2], ledger["partition"], members)
    initial = copy_pair(before, [1, 2], ledger["partition"], members)
    require(final["prefix"]["version"] == initial["prefix"]["version"] + ledger["outcomes"].get("applied", 0),
            "writer audit final certified version disagrees with raw ACKs")
    require(final["rows"] == initial["rows"] and final["retained_outcomes"] == initial["retained_outcomes"],
            "writer audit changed row count or the retained seed outcome")
    if not ledger["outcomes"].get("applied", 0):
        require(final["prefix"] == initial["prefix"] and final["image_sha256"] == initial["image_sha256"],
                "inactive writer seed image or certified prefix changed")
    survivor_sdk_reads(post["receipt"]["sdk_reads"], ledger["last_applied_value_sha256"])
    return final["prefix"]["version"]


def preflight(events, image_bytes):
    before = one(events, "pre_start_disk")
    during = one(events, "pre_post_disk")
    require(len(before["available_bytes"]) == 1 and len(during["available_bytes"]) == 3,
            "expected free-space checks before startup and for all three member directories before POST")
    result = []
    for event, record in (("pre_start", before), ("pre_post", during)):
        require(integer(record["reserve_bytes"]) == RESERVE_BYTES, "disk reserve changed from 64 MiB")
        anticipated = integer(record["image_work_bytes"])
        require(anticipated >= image_bytes, "storage estimate does not cover encoded image bytes")
        free = [integer(value) for value in record["available_bytes"]]
        require(min(free) >= anticipated + RESERVE_BYTES, "disk reserve or storage estimate was exhausted")
        result.append({"stage": event, "free_bytes": free, "required_bytes": anticipated,
                       "min_after_estimate_bytes": min(free) - anticipated})
    return result


def verify_image_admission(seed, registration):
    require(seed["slots"] == [0, 1] and seed["value_bytes"] == 96 * 1024 and seed["ttl_ms"] is None,
            "departure seed payload, source pair or TTL differs from the fixed fixture")
    seeded = copy_pair(seed["checkpoint"], [0, 1], seed["partition"], registration["members"])
    image = digest(seed["image_sha256"])
    size = integer(seed["encoded_image_bytes"], 1)
    require(seeded["image_sha256"] == image, "registered image does not match pre-POST certified image")
    require((seeded["prefix"]["version"], seeded["rows"], seeded["retained_outcomes"]) == (1, 1, 1),
            "departure seed version, rows or retained outcomes differ from the fixed fixture")
    for audit in seed["audit_lines"]:
        require(audit is not None, "source or original backup audit marker is absent")
        encoded, line = audit
        prefix = "HYDRACACHE_M3_AUDIT "
        require(line.startswith(prefix), "unexpected pre-POST audit marker")
        data = fields(line, prefix)
        require(encoded == size == number(data, "bytes") and data["image"] == image
                and number(data, "partition") == seed["partition"], "pre-POST replica audit marker disagrees with seed")
    require(len(seed["audit_lines"]) == 2, "expected source and original backup audit markers")
    expected_hash = registration["expected_image_sha256"]
    expected_size = registration["expected_image_bytes"]
    require(expected_hash is None or digest(expected_hash) == image, "registered expected image digest disagrees")
    require(expected_size is None or integer(expected_size) == size, "registered expected image length disagrees")
    return {"audited_before_post": True, "image_bytes": size, "image_sha256": image,
            "registered_expected_digest": expected_hash is not None,
            "registered_expected_length": expected_size is not None}


def verify_run(root, writers, expected_daemon, expected_runner):
    def registration():
        data = one(timeline(root), "registration")
        require(data["mode"] == "clean" and data["writers"] == writers
                and data["drain_ms"] == DRAIN_US // 1000, "registered case or deadline disagrees with invocation")
        return data

    def fixture():
        return one(timeline(root), "clean_fixture")["copy"]

    def response():
        events = timeline(root)
        posted = one(events, "admin_post")
        data = one(events, "admin_response")
        require(posted["partition"] == fixture()["partition"], "POST was recorded with a different seed partition")
        require(data["status"] is not None, "no admin response headers were received")
        require(file_hash(root / "admin-response.body") == digest(data["body_sha256"]), "admin response body SHA-256 disagrees")
        require(json.loads((root / "admin-response.body").read_bytes()) == data["body"],
                "recorded admin response differs from the saved body")
        return data, integer(data["headers_since_post_us"])

    def image():
        seed = fixture()
        pre = copy_pair(seed["checkpoint"], [0, 1], seed["partition"], registration()["members"])
        result = wave_progress([stage_logs(root, slot) for slot in range(3)], timeline(root)["stage_observed"],
                               integer(seed["partition"]), pre["topology_epoch"] + 1)
        for wave in result["waves"]:
            require(wave["image_sha256"] == pre["image_sha256"] and wave["image_bytes"] == seed["encoded_image_bytes"]
                    and wave["captured_version"] == wave["activated_version"] == pre["prefix"]["version"],
                    "transfer snapshot disagrees with the pre-POST image audit")
        return result

    def drain():
        reply, headers_us = response()
        result = verify_stages(stage_logs(root), reply, headers_us)
        body_us = integer(reply["since_post_us"])
        exit_receipt = one(timeline(root), "departing_exit")
        require(exit_receipt["success"] is True and not exit_receipt["observer_errors"],
                "departing process exit was unsuccessful or unavailable")
        exit_us = integer(exit_receipt["since_post_us"])
        require(headers_us <= body_us <= DRAIN_US and exit_us <= DRAIN_US,
                "full admin reply or departing process exit exceeded 30 seconds")
        return {**result, "client_post_to_body_us": body_us, "client_post_to_exit_observed_us": exit_us}

    def writers_check(require_clean=True):
        members = registration()["members"]
        events = timeline(root)
        configured = one(events, "clean_fixture")["writers"]
        require(len(configured) == 2 and [item["writer_slot"] for item in configured] == [1, 2]
                and len({item["partition"] for item in configured + [fixture()]}) == 3,
                "the two writer seed partitions and the evacuation partition must be distinct")
        active = configured[:writers]
        present = {slot for slot in (1, 2) if (root / f"writer-{slot}.jsonl").is_file()}
        observed(len(present) >= writers, "registered writer evidence is absent")
        require(present == {item["writer_slot"] for item in active}, "unexpected or missing writer slot")
        headers_us = response()[1] if writers else None
        ledgers = []
        for item in configured:
            slot = item["writer_slot"]
            require(set(item["slots"]) == {1, 2} and item["ttl_ms"] is None,
                    "writer seed was not confined to the surviving pair")
            if slot in present:
                ledger = writer_ledger(json_rows(root / f"writer-{slot}.jsonl"), slot, item["partition"],
                                       headers_us, require_clean=require_clean)
                completion = one({"writer completion": [row for row in events["writer_complete"]
                                                         if row["writer_slot"] == slot]}, "writer completion")
                require(completion["attempts"] == ledger["attempts"] and
                        completion["acknowledged"] == ledger["outcomes"].get("applied", 0) and
                        completion["hit_attempt_limit"] is False, "writer completion disagrees with ledger or reached limit")
            else:
                ledger = {"slot": slot, "partition": item["partition"], "attempts": 0, "outcomes": {},
                          "last_applied_value_sha256": digest(item["value_sha256"])}
            if not require_clean:
                audit = one({"writer audit": [row for row in events["post_drain_verified"]
                                             if row["kind"] == "writer" and row["writer_slot"] == slot]}, "writer audit")
                if ledger["last_applied_value_sha256"] is None:
                    ledger["last_applied_value_sha256"] = digest(item["value_sha256"])
                ledger["certified_final_version"] = verify_writer_audit(audit, ledger, item["checkpoint"], members)
            ledgers.append(ledger)
        return ledgers

    def writer_recount():
        events = timeline(root)
        configured = one(events, "clean_fixture")["writers"]
        members = registration()["members"]
        _, headers_us = response() if writers else (None, 0)
        facts = []
        for item in configured:
            slot = item["writer_slot"]
            ledger = {"attempts": 0, "outcomes": {}, "applied_calls_entirely_in_drain": 0}
            if slot <= writers:
                ledger = writer_ledger(json_rows(root / f"writer-{slot}.jsonl"), slot, item["partition"],
                                       headers_us, require_clean=False)
            matching = [row for row in events["post_drain_verified"] if row["kind"] == "writer" and row["writer_slot"] == slot]
            post = one({"writer audit": matching}, "writer audit")
            initial = copy_pair(item["checkpoint"], [1, 2], item["partition"], members)
            final = None
            if "checkpoint" in post["receipt"]:
                final = copy_pair(post["receipt"]["checkpoint"], [1, 2], item["partition"], members)["prefix"]["version"]
            facts.append({"slot": slot, "attempts": ledger["attempts"], "outcomes": ledger["outcomes"],
                          "applied_calls_entirely_in_drain": ledger["applied_calls_entirely_in_drain"],
                          "expected_certified_version_from_acks": initial["prefix"]["version"] + ledger["outcomes"].get("applied", 0),
                          "observed_certified_version": final})
        return facts

    def copies():
        seed = fixture()
        partition = integer(seed["partition"])
        posts = timeline(root)["post_drain_verified"]
        after = one({"copy": [post for post in posts if post["kind"] == "copy"]}, "copy")
        require(after["partition"] == partition, "post-drain snapshot audited a different partition")
        require("checkpoint" in after and "sdk_reads" in after, "no certified two-copy audit after drain")
        survivor_sdk_reads(after["sdk_reads"], digest(seed["value_sha256"]))
        return checkpoint_transition(seed["checkpoint"], after["checkpoint"], partition, registration()["members"])

    def ranking():
        events = timeline(root)
        configured = one(events, "clean_fixture")
        observed("ranking" in configured, "ranking seed was absent from this fixture revision")
        before = configured["ranking"]
        after = one({"ranking": [row for row in events["post_drain_verified"] if row["kind"] == "ranking"]}, "ranking")
        require(after["partition"] == before["partition"] and set(after["slots"]) == {1, 2},
                "ranking audit names a different partition or replica pair")
        ledger = {"partition": before["partition"], "outcomes": {},
                  "last_applied_value_sha256": digest(before["value_sha256"])}
        version = verify_writer_audit({"partition": before["partition"], "receipt": after}, ledger,
                                      before["checkpoint"], registration()["members"])
        return {"partition": before["partition"], "certified_final_version": version}

    def terminal():
        events = timeline(root)
        result = one(events, "clean_result")
        require(result["passed"] is True and not events["incomplete"], "runner recorded a failing or incomplete clean result")
        done = one(events, "complete")
        require(done["status"] == response()[0]["status"] == 200, "terminal record and raw drain status disagree")
        return {"completed": True}

    def fixture_identity():
        data = one(timeline(root), "clean_fixture")
        members = registration()["members"]
        registered_seeds = [data["copy"], *data["writers"]]
        if "ranking" in data:
            registered_seeds.append(data["ranking"])
        require(len({item["partition"] for item in registered_seeds}) == len(registered_seeds),
                "registered seed partitions overlap")
        seeds = [{"partition": item["partition"], "key_sha256": digest(item["key_sha256"]),
                  "value_sha256": digest(item["value_sha256"]), "ttl_ms": item["ttl_ms"],
                  "receipt": copy_pair(item["checkpoint"], item["slots"], item["partition"], members)}
                 for item in registered_seeds]
        return {"seed_count": len(seeds),
                "combined_identity_sha256": sha256(json.dumps(seeds, sort_keys=True).encode()).hexdigest()}

    return {"case_writers": writers, "writer_diagnostic_recount": check(writer_recount), "criteria": {
        "manifest_integrity": check(lambda: integrity(root, writers)),
        "build_identity": check(lambda: verify_binary(registration(), expected_daemon, expected_runner)),
        "registered_case": check(lambda: {"writers": registration()["writers"], "drain_ms": DRAIN_US // 1000}),
        "image_admission": check(lambda: verify_image_admission(fixture(), registration())),
        "fixture_seed_identity": check(fixture_identity),
        "snapshot_and_progress": check(image),
        "passive_route": check(lambda: clean_route(root)),
        "runner_log_discovery": check(lambda: tail_observations(timeline(root)["stage_observed"], stage_logs(root))),
        "drain_stages_and_deadline": check(drain),
        "writer_activity": check(writers_check),
        "writer_seed_audits": check(lambda: writers_check(require_clean=False)),
        "two_copy_audit": check(copies),
        "ranking_seed_audit": check(ranking),
        "disk_preflight": check(lambda: preflight(timeline(root), integer(fixture()["encoded_image_bytes"]))),
        "install_health": check(lambda: install_samples(timeline(root)["install_health"], fixture()["partition"])),
        "runner_completion": check(terminal),
    }}


def compare_cases(runs):
    observed(len(runs) == 3, "0, 1 and 2 actual writer cases are required")
    snapshots = [run["criteria"]["snapshot_and_progress"] for run in runs]
    observed(all(item["status"] == "PASS" for item in snapshots), "at least one image trace is unverified")
    images = [wave for item in snapshots for wave in item["actual"]["waves"]]
    require(len({(item["chunks"], item["image_bytes"], item["captured_version"]) for item in images}) == 1,
            "encoded image shapes were different across cases")
    require(len({item["image_sha256"] for item in images}) == 1, "canonical image differed across cases")
    seeds = [run["criteria"]["fixture_seed_identity"] for run in runs]
    observed(all(item["status"] == "PASS" for item in seeds), "at least one seeded fixture audit is unverified")
    require(seeds[0]["actual"] == seeds[1]["actual"] == seeds[2]["actual"],
            "copy or writer seed identities differed across cases")
    return {"same_encoding_dimensions": True, "same_canonical_image": True}


def probe_corruption(root, output, expected_daemon, expected_runner):
    """Alter two isolated evidence copies and recompute their manifest hashes."""
    clean = verify_run(root, 1, expected_daemon, expected_runner)["criteria"]
    keys = ("manifest_integrity", "build_identity", "snapshot_and_progress", "writer_seed_audits")
    observed(all(clean[key]["status"] == "PASS" for key in keys),
             "the corruption probe requires intact build, manifest, snapshot and writer audit evidence")
    target = "writer-1.jsonl"
    rows = list(json_rows(root / target))
    observed(len(rows) >= 2, "no non-final writer PUT is available to alter")
    original_digest = digest(rows[0]["value_sha256"])
    rows[0]["value_sha256"] = ("1" if original_digest[0] == "0" else "0") + original_digest[1:]
    names = ("timeline.jsonl", "admin-response.body", *(f"member-{slot}.stages.log" for slot in range(3)))
    require(not output.exists(), "corruption output directory already exists")
    require(not output.resolve().is_relative_to(root.resolve()), "corruption output must be separate from source evidence")
    output.mkdir()

    def clone(case):
        result_dir = output / case
        result_dir.mkdir()
        for name in names:
            (result_dir / name).write_bytes((root / name).read_bytes())
        (result_dir / target).write_bytes((root / target).read_bytes())
        return result_dir

    def reseal(result_dir):
        (result_dir / "SHA256SUMS").write_text("".join(
            f"{file_hash(result_dir / name)}  {name}\n" for name in (*names, target)), encoding="utf-8")
        return verify_run(result_dir, 1, expected_daemon, expected_runner)["criteria"]

    writer_case = clone("writer-put-altered")
    (writer_case / target).write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    result = reseal(writer_case)

    wave_case = clone("second-activation-omitted")
    second_wave = wave_case / "member-2.stages.log"
    log_lines = second_wave.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [line for line in log_lines if not line.startswith(f"{SNAPSHOT}stage=activated ")]
    require(len(log_lines) - len(kept) == 1, "second wave activation cannot be isolated")
    second_wave.write_text("".join(kept), encoding="utf-8")
    interrupted = reseal(wave_case)
    require(result["manifest_integrity"]["status"] == "PASS", "resealed copy did not pass byte integrity")
    require(result["writer_activity"] == {"status": "FAIL", "reason": "writer PUT value digest disagrees with slot and sequence"},
            "resealed corruption was not rejected by the independent writer digest")
    require(interrupted["manifest_integrity"]["status"] == "PASS" and
            interrupted["snapshot_and_progress"] == {"status": "FAIL", "reason": "clean trace lacks install or activation"},
            "resealed loss of second-wave activation was not rejected")
    return {"modified_sequence": rows[0]["seq"], "original_preserved": True,
            "original_writer_activity": clean["writer_activity"]["status"],
            "copied_manifest": "PASS", "copied_writer_activity": "FAIL",
            "second_wave_activation_omitted": "FAIL"}


def self_test():
    image = "a" * 64

    def mark(stage, time, cursor, applied=0):
        return Snapshot(stage, 4, 9, image, time, cursor, 2, CHUNK_BYTES + 1, 1, applied)

    trace = [mark("resume", 0, 0), mark("chunk_staged", 10, 1), mark("resume", 9999, 1),
             mark("chunk_staged", 10010, 2), mark("installed", 10020, 2, 1), mark("activated", 10030, 2, 1)]
    writer = {"writer_slot": 1, "partition": 5, "seq": 1, "started_us": 100, "finished_us": 200,
              "outcome": "applied", "value_sha256": sha256(b"m3-writer-1-1").hexdigest()}
    second = {**writer, "seq": 2, "started_us": 201, "finished_us": 250,
              "value_sha256": sha256(b"m3-writer-1-2").hexdigest()}
    probes = [
        ("observed gap ignores retry", "PASS", "10000", lambda: snapshot_progress(trace)),
        ("same-image rewind", "FAIL", "resumed below", lambda: snapshot_progress(trace[:2] + [mark("resume", 9999, 0)] + trace[3:])),
        ("missing activation", "FAIL", "lacks install", lambda: snapshot_progress(trace[:-1])),
        ("missing chunk", "FAIL", "preceded full", lambda: snapshot_progress(trace[:3] + trace[4:])),
        ("clock reversal", "FAIL", "backwards", lambda: snapshot_progress(trace[:-1] + [mark("activated", 10019, 2, 1)])),
        ("missing snapshot", MISSING, "no per-image", lambda: snapshot_progress([])),
        ("writer overlaps", "PASS", "entirely_in_drain", lambda: writer_ledger([writer], 1, 5, 200)),
        ("writer outside window", "FAIL", "lacks an acknowledged", lambda: writer_ledger([writer], 1, 5, 199)),
        ("writer error follows ACK", "FAIL", "SDK error", lambda: writer_ledger([writer, {**second, "outcome": "sdk_error"}], 1, 5, 250)),
        ("non-final writer value altered", "FAIL", "digest disagrees", lambda: writer_ledger([{**writer, "value_sha256": image}, second], 1, 5, 250)),
        ("writer ledger starts with missing row", "FAIL", "sequence is not 1..N", lambda: writer_ledger([second], 1, 5, 250)),
        ("K5 fabricated zero", "FAIL", "authoritative detail", lambda: install_samples([{"state": "scan_failed", "fenced_count": 0}], 4)),
    ]
    results = []
    for label, expected, message, action in probes:
        actual = check(action)
        results.append({"case": label, "expected": expected, "observed": actual["status"],
                        "matched": actual["status"] == expected and message in str(actual)})
    failed = sum(not result["matched"] for result in results)
    print(json.dumps({"synthetic": True, "executed": len(results), "skipped": 0,
                      "passed": len(results) - failed, "failed": failed, "checks": results}, indent=2))
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for number, name in enumerate(("zero", "one", "two")):
        parser.add_argument(f"--{name}", type=Path, help=f"evidence directory for {number} writers")
    parser.add_argument("--daemon-sha256", help="independently computed SHA-256 of the tested daemon")
    parser.add_argument("--runner-sha256", help="independently computed SHA-256 of the exact test binary")
    parser.add_argument("--probe-corruption", type=Path, metavar="FRESH_OUTPUT_DIR",
                        help="verify rejection of resealed changes in isolated copies of --one")
    parser.add_argument("--self-test", action="store_true", help="run synthetic success and rejection controls")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    roots = (args.zero, args.one, args.two)
    if not any(root is not None for root in roots):
        parser.error("supply at least one of --zero, --one or --two")
    if args.probe_corruption:
        if args.one is None:
            parser.error("the corruption probe requires --one")
        probe = check(lambda: probe_corruption(args.one, args.probe_corruption, args.daemon_sha256, args.runner_sha256))
        print(json.dumps({"offline_corruption_probe": probe}, indent=2, ensure_ascii=True))
        return {"PASS": 0, "FAIL": 1, MISSING: 2}[probe["status"]]
    runs = [verify_run(root, writers, args.daemon_sha256, args.runner_sha256)
            for writers, root in enumerate(roots) if root is not None]
    matched = check(lambda: compare_cases(runs))
    counts = Counter(item["status"] for run in runs for name, item in run["criteria"].items()
                     if name != "install_health")
    counts[matched["status"]] += 1
    k5 = Counter(run["criteria"]["install_health"]["status"] for run in runs)
    print(json.dumps({"cases": runs, "cross_case_shape": matched, "required_counts": dict(counts),
                      "k5_observation_counts": dict(k5)}, indent=2, ensure_ascii=True))
    return 1 if counts["FAIL"] else 2 if counts[MISSING] else 0


if __name__ == "__main__":
    raise SystemExit(main())
