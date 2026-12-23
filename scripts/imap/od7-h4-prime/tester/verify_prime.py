"""Offline cross-check of one preregistered H4′ attempt."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts" / "imap"))
import od7_verify_h4_ax42 as pair


CONFIG_FIELDS = (
    "schema_version", "kind", "stage", "arm_a", "arm_b", "order",
    "operations_per_block", "warmup_operations", "quickack_variant",
)
TEST = "od7_h4_ax42_pair"
BACKGROUND = (0, 5, 6, 7)
IDENTITY = ("pid", "tid", "start_ticks")
COUNTERS = ("runtime_ns", "delay_ns", "intervals")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read(root, name):
    return pair.read_json(pair.safe_member(root, name).read_bytes())


def binding(reference_path, spec, stage, build):
    require(stage in {"calibration", "observation", "aa"} and stage == spec["stage"],
            "stage differs from the external registration")
    require(type(spec["schema_version"]) is int and spec["schema_version"] == 2,
            "external registration is not schema 2")
    for field in ("reference_sha256", "protocol_sha256", "build_receipt_sha256", "map_sha256"):
        require(re.fullmatch(r"[a-f0-9]{64}", spec[field]), f"invalid registered {field}")
    for field in ("scope", "attempt_id"):
        require(re.fullmatch(r"[A-Za-z0-9_-]+", spec[field]), f"invalid registered {field}")
    raw = Path(reference_path).read_bytes()
    require(sha(raw) == spec["reference_sha256"], "external reference SHA-256 differs")
    reference = pair.read_json(raw)
    require(all(reference[field] == spec[field] for field in ("map_sha256", "quickack_variant")),
            "external reference policy or owner map differs")
    serialized = (json.dumps(build, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    require(sha(serialized) == spec["build_receipt_sha256"], "external build receipt SHA-256 differs")
    require(build["schema_version"] == 1 and build["purpose"] == "final" and
            type(build["exit_code"]) is int and build["exit_code"] == 0,
            "build receipt does not identify a completed final build")
    names = {"harness": "hc2_daemon_process", "daemon": "hydracache-server"}
    require(set(build["binaries"]) == set(names.values()), "build receipt binary roster differs")
    for role, name in names.items():
        binary = build["binaries"][name]
        path = PurePosixPath(binary["path"])
        require(path.as_posix() == binary["path"] and path.parts[:2] == ("target", "release") and
                ".." not in path.parts and re.fullmatch(r"[a-f0-9]{64}", binary["sha256"]) and
                reference["build"][f"{role}_sha256"] == binary["sha256"],
                f"registered {role} differs from release build")
    return raw, reference


def checked_transfer(archive, spec, session):
    identity = {"area": "attempts", "key": spec["attempt_id"], "scope": spec["scope"], "session": session}
    transfer = read(archive, "verified-transfer.json")
    data = archive / "data"
    require(archive.resolve() == archive.absolute() and data.resolve() == data.absolute(),
            "transfer path resolves outside its evidence directory")
    seal_raw = pair.safe_member(data, "export-receipt.json").read_bytes()
    seal = pair.read_json(seal_raw)
    require(seal["schema_version"] == 1 and all(
        transfer[key] == seal[key] == value for key, value in identity.items()
    ) and sha(seal_raw) == transfer["manifest_sha256"], "transfer belongs to a different attempt")
    files = seal["files"]
    require("export-receipt.json" not in files and type(transfer["files_checked"]) is int and
            len(files) == transfer["files_checked"], "transfer has a different file count")
    listing = list(data.rglob("*"))
    require(all(not path.is_symlink() and (path.is_dir() or path.is_file()) for path in listing),
            "invalid expanded transfer entry")
    require({path.relative_to(data).as_posix() for path in listing if path.is_file()} ==
            set(files) | {"export-receipt.json"}, "expanded transfer listing differs")
    for name, row in files.items():
        stored = pair.safe_member(data, name)
        require(type(row["bytes"]) is int and stored.stat().st_size == row["bytes"] and
                pair.file_sha(stored) == row["sha256"], f"expanded transfer differs for {name}")
    compressed = pair.safe_member(archive, "evidence.tar.gz")
    require(pair.file_sha(compressed) == transfer["archive_sha256"], "transfer archive SHA-256 differs")
    claims = files | {"export-receipt.json": {"bytes": len(seal_raw), "sha256": sha(seal_raw)}}
    seen = set()
    with tarfile.open(compressed, "r|gz") as stream:
        for record in stream:
            name = record.name
            require(record.isfile() and name in claims and name not in seen,
                    "archive contains an unknown or duplicate entry")
            claim = claims[name]
            require(record.size == claim["bytes"] and
                    pair.stream_sha(stream.extractfile(record)) == claim["sha256"],
                    f"archive and expansion differ for {name}")
            seen.add(name)
    require(seen == set(claims), "archive omits sealed entries")
    return data, files, transfer["manifest_sha256"]


def launch(data, spec, build, reference, manifest_sha256):
    receipt = read(data, "attempt-receipt.json")
    config = read(data, "config.json")
    ns = read(data, "namespace.json")
    ns_command = read(data, "namespace-command.json")
    ns_final = read(data, "namespace-final.json")
    method = read(data, "harness-command.json")
    require(receipt["attempt"] == spec and all(
        receipt[field] == spec[field] for field in ("scope", "build_receipt_sha256")
    ), "attempt receipt differs from the external registration")
    require(all(config[field] == spec[field] for field in CONFIG_FIELDS), "executed config differs")
    host = ns["host_inode"]
    private = ns["private_inode"]
    namespace = config["network"]
    require(type(host) is type(private) is int and min(host, private) > 0 and host != private and
            ns["interfaces"] == ["lo"] and ns["controller_cpus"] == list(BACKGROUND) and
            private == receipt["netns_inode"] == namespace["namespace_inode"] and
            host == ns_command["host_inode"] == namespace["host_namespace_inode"] and
            ns["uid"] == receipt["uid"] and namespace["kind"] == spec["network"]["kind"] == "private_netns" and
            receipt["host_qdisc_unchanged"] is True and receipt["host_qdisc_before"] == receipt["host_qdisc_after"] and
            [row["kind"] for row in ns_final["qdisc"]] == ["noqueue"],
            "private network or host isolation differs")
    require(ns_command["protocol_sha256"] == spec["protocol_sha256"] and
            ns_command["source_lock_sha256"] == build["source_lock_sha256"] and
            ns_command["argv"][:10] ==
            ["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u", "-c"],
            "namespace command differs from registered protocol or build")
    require(pair.utc_stamp(build["finished_utc"]) <= pair.utc_stamp(receipt["started_utc"]) ==
            pair.utc_stamp(ns_command["started_utc"]) <= pair.utc_stamp(method["utc"]) <=
            pair.utc_stamp(receipt["finished_utc"]), "launch receipts are out of UTC order")
    root = PurePosixPath("/dev/shm") / build["session"]
    attempt = root / "campaigns" / spec["scope"] / "attempts" / spec["attempt_id"]
    harness = root / build["binaries"]["hc2_daemon_process"]["path"]
    source = root / ("source-" + build["source_lock_sha256"])
    require(config["evidence_dir"] == str(attempt / "evidence") and method["cwd"] == str(source) and
            namespace["netem_hook"] == str(source / "scripts" / "imap" / "od7-netem.sh"),
            "executed source or evidence path differs")
    args = method["argv"]
    env_start = args.index("env")
    require(args[:3] == ["setpriv", "--reuid", str(receipt["uid"])] and
            args[env_start-3:env_start] == ["taskset", "--cpu-list", "0,5,6,7"] and
            args[env_start+1] == "-i" and
            args[-6:] == [str(harness), "--ignored", "--exact", TEST, "--nocapture", "--test-threads=1"],
            "executed command is not the registered harness test")
    entries = [word.split("=", 1) for word in args[env_start+2:-6]]
    env = dict(entries)
    required = {
        "HYDRACACHE_RUN_DAEMON_PROCESS_E2E": "1",
        "HYDRACACHE_OD7_H4_AX42_CONFIG": str(attempt / "config.json"),
        "HYDRACACHE_OD7_FIXED_OWNERS": "1",
        "HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE": str(
            root / "campaigns" / spec["scope"] / "references" / spec["attempt_id"] / "reference.json"
        ),
        "HYDRACACHE_OD7_FIXED_OWNERS_PORTS": ",".join(map(str, reference["roster"]["ports"])),
        "HYDRACACHE_OD7_QUICKACK_VARIANT": spec["quickack_variant"],
        "LANG": "C.UTF-8",
        "TMPDIR": str(attempt / "tmp"),
    }
    allowed = set(required) | {
        "PATH", "HOME",
    }
    require(len(entries) == len(env) and set(env) <= allowed and
            all(env.get(key) == value for key, value in required.items()) and bool(env.get("PATH") and env.get("HOME")),
            "harness environment differs from the fixed-owner launch")
    stdout = pair.safe_member(data, "harness.stdout.log").read_text(encoding="utf-8").splitlines()
    marker = " ".join(("OD7_H4_PRIME_ATTEMPT", spec["scope"], spec["attempt_id"],
                       spec["reference_sha256"], reference["build"]["harness_sha256"],
                       reference["build"]["daemon_sha256"]))
    require(stdout and stdout[0] == marker and sum(line.startswith("OD7_H4_PRIME_ATTEMPT ") for line in stdout) == 1,
            "harness log belongs to another attempt")
    footer = " ".join(("OD7_H4_PRIME_MANIFEST", spec["scope"], spec["attempt_id"], manifest_sha256))
    require(stdout[-1] == footer and sum(line.startswith("OD7_H4_PRIME_MANIFEST ") for line in stdout) == 1,
            "harness log names a different native evidence manifest")
    stderr = pair.safe_member(data, "harness.stderr.log").read_text(encoding="utf-8")
    require("SKIP" not in "\n".join(stdout) + stderr, "registered harness reported a skipped test")
    require(receipt["status"] == "completed" and type(receipt["exit_code"]) is int and receipt["exit_code"] == 0 and
            receipt["stop_reason"] is None and receipt["placement_before"] is True and receipt["placement_after"] is True and
            stdout.count("running 1 test") == 1 and
            sum(line.startswith(f"test {TEST} ... ") for line in stdout) == 1 and
            sum(line.startswith("test result:") for line in stdout) == 1 and
            sum(line.startswith("test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured;") for line in stdout) == 1,
            "harness log does not establish one completed exact test")
    return receipt, ns


def counter_sample(value, identity, cpu, begin, end, label):
    require(set(value) == {"Ok"}, f"{label}: missing successful thread sample")
    sample = value["Ok"]
    keys = {*IDENTITY, "processor", "affinity", "nr_migrations", "schedstat",
            "read_begin_mono_ns", "read_end_mono_ns"}
    require(set(sample) == keys and set(sample["schedstat"]) == set(COUNTERS) and
            all(pair.integer(sample[key]) for key in (*IDENTITY, "processor", "nr_migrations",
                                                       "read_begin_mono_ns", "read_end_mono_ns")) and
            all(pair.integer(sample["schedstat"][key]) for key in COUNTERS) and
            begin <= sample["read_begin_mono_ns"] <= sample["read_end_mono_ns"] <= end and
            tuple(sample[key] for key in IDENTITY[:len(identity)]) == identity and
            sample["processor"] == cpu and sample["affinity"] == str(cpu),
            f"{label}: thread identity, CPU, counters or sample clock differs")
    return sample


def counter_delta(previous, current, label):
    require(all(previous[key] == current[key] for key in (*IDENTITY, "nr_migrations")),
            f"{label}: thread incarnation changed or thread migrated")
    delta = {key: current["schedstat"][key] - previous["schedstat"][key] for key in COUNTERS}
    require(min(delta.values()) >= 0, f"{label}: scheduler counters decreased")
    return delta


def cpu_boundary(value, reactors, timer, previous_end, label):
    require(set(value) == {"read_begin_mono_ns", "read_end_mono_ns", "reactors", "timer"},
            f"{label}: wrong boundary envelope")
    begin, end = (value[key] for key in ("read_begin_mono_ns", "read_end_mono_ns"))
    require(pair.integer(begin) and pair.integer(end) and previous_end <= begin <= end and
            len(value["reactors"]) == len(reactors) == 3, f"{label}: invalid boundary clock or TID coverage")
    samples = [counter_sample(row, identity, index + 1, begin, end, label)
               for index, (row, identity) in enumerate(zip(value["reactors"], reactors))]
    if timer is None:
        require(value["timer"] is None, f"{label}: unexpected pacer sample")
    else:
        samples.append(counter_sample(value["timer"], timer, 4, begin, end, label))
    return samples, end


def verify_cpu(get, run, spec, grid, attestation):
    """Check all four admitted roles, nesting, raw counters and window joins."""
    require(grid is not None and len(grid) == 3 and attestation is not None,
            "CPU evidence has no admitted reactor incarnations")
    stamp = {key: spec[key] for key in ("schema_version", "reference_sha256", "map_sha256", "quickack_variant")}
    admission = get("cpu-admission.json")
    pair.verify_fixed_stamp(admission, stamp, "CPU admission")
    require(admission["passed"] is True and admission["issue"] is None, "CPU admission did not pass")
    previous, end = cpu_boundary(admission["boundary"], grid, None, max(attestation["sampled_mono_ns"]),
                                 "CPU admission")
    preload = get("preload.json")
    require(preload["finished_mono_ns"] <= admission["boundary"]["read_begin_mono_ns"],
            "CPU admission was sampled before the preload finished")
    generator_pid = run["processes"][0]["pid"]
    windows = []
    for index in range(len(spec["order"])):
        block = get(f"block-{index:03}.json")
        for phase in ("warmup", "measurement"):
            label = f"CPU block {index} {phase}"
            sample = get(f"cpu-block-{index:03}-{phase}.json")
            pair.verify_fixed_stamp(sample, stamp, label)
            native = block[phase]
            require(sample["passed"] is True and sample["issue"] is None and
                    type(sample["block_index"]) is int and sample["block_index"] == index and
                    sample["phase"] == phase and sample["generator"] == block["generator"] and
                    sample["clock"] == native["clock"] and sample["window_end_ns"] == native["window_end_ns"] and
                    sample["elapsed_ns"] == native["phase"]["elapsed_ns"],
                    f"{label}: CPU sample belongs to a different phase")
            boundaries = sample["boundaries"]
            require(set(boundaries) == {"before", "window_end", "after"}, f"{label}: incomplete boundary coverage")
            timer = ((generator_pid, native["timer"]["thread"]["tid"])
                     if block["generator"] == "linux" else None)
            snapshots = []
            for name in ("before", "window_end", "after"):
                current, end = cpu_boundary(boundaries[name], grid, timer, end, f"{label} {name}")
                for old, new in zip(previous, current):
                    counter_delta(old, new, f"{label} {name}")
                previous = current
                snapshots.append(current)
            previous = previous[:3]
            clock = sample["clock"]
            earliest_start = clock["bridge_before_ns"] + clock["start_lead_ns"]
            cutoff = earliest_start + sample["window_end_ns"]
            drained = earliest_start + sample["elapsed_ns"]
            require(boundaries["before"]["read_end_mono_ns"] <= clock["bridge_before_ns"] and
                    earliest_start <= cutoff <= drained and
                    cutoff <= boundaries["window_end"]["read_begin_mono_ns"] and
                    drained <= boundaries["after"]["read_begin_mono_ns"],
                    f"{label}: CPU brackets do not enclose the native issue/drain windows")
            windows.append({"block": index, "phase": phase, "generator": block["generator"],
                            "thread_count": len(snapshots[0]),
                            "to_window_end": [counter_delta(a, b, label) for a, b in zip(*snapshots[:2])],
                            "through_drain": [counter_delta(a, b, label) for a, b in zip(*snapshots[1:])]})
    require(end <= min(attestation["final_sampled_mono_ns"]), "last CPU sample is outside the closing attestation")
    return windows


def nearest_rank_p99(values):
    require(bool(values) and all(pair.integer(value) for value in values), "empty or invalid p99 denominator")
    return sorted(values)[(99 * len(values) + 99) // 100 - 1]


def within_five_percent(a, b):
    return pair.integer(a) and pair.integer(b) and a > 0 and 20 * abs(b - a) <= a


def six_p99(get, spec, leader_slot):
    followers = {f"follower_slot_{slot}": slot for slot in range(3) if slot != leader_slot}
    scopes = {"all": None, **followers}
    observations = {scope: {"A": [[], []], "B": [[], []]} for scope in scopes}
    for block, arm in enumerate(spec["order"]):
        rows = get(f"block-{block:03}.json")["measurement"]["phase"]["attempts"]
        require(len(rows) == spec["operations_per_block"], "A/A raw sample count differs")
        for row in rows:
            reply = row["primary"]["reply_ns"]
            for scope, slot in scopes.items():
                if slot is None or row["owner_slot"] == slot:
                    schedule, sdk = observations[scope][arm]
                    schedule.append(reply - row["scheduled_ns"])
                    sdk.append(reply - row["primary"]["start_ns"])
    metrics = {}
    for scope, arms in observations.items():
        metrics[scope] = {}
        for clock, a, b in zip(("reply_from_schedule", "reply_from_sdk"), arms["A"], arms["B"]):
            require(len(a) == len(b), f"{scope}: A/A denominators differ")
            a_p99, b_p99 = nearest_rank_p99(a), nearest_rank_p99(b)
            metrics[scope][clock] = {"a_p99_ns": a_p99, "b_p99_ns": b_p99, "count_per_arm": len(a),
                                     "within_5_percent": within_five_percent(a_p99, b_p99)}
    return metrics


def _verify_attempt(reference_path, spec, stage, transfer_dir, build):
    reference_raw, reference = binding(reference_path, spec, stage, build)
    data, files, export_sha = checked_transfer(Path(transfer_dir), spec, build["session"])
    evidence = data / "evidence"
    anchor = files["evidence/manifest.json"]["sha256"]
    receipt, namespace = launch(data, spec, build, reference, anchor)
    result = pair.verify_pair(evidence, spec, anchor, fixed_reference_raw=reference_raw)
    require(result["status"] in {"verified", "not_admitted", "incomparable"} and not result["qualification"],
            "completed harness lacks a verified diagnostic outcome")
    network = result["network"]
    require(network["private_inode"] == namespace["private_inode"] and
            network["host_inode"] == namespace["host_inode"], "fixture and controller namespaces differ")
    grid = pair.verify_placement_transfer(data, result["grid_request"], namespace, spec["attempt_id"])
    get, _, _ = pair.manifest_sources(evidence, anchor)
    cpu = verify_cpu(get, get("run.json"), spec, grid, result["grid_thread_attestation"])
    if stage == "aa":
        metrics = six_p99(get, spec, reference["leader_slot"])
        for scope, clocks in metrics.items():
            for clock, row in clocks.items():
                reported = result["comparison"]["p99"][scope][clock]
                require(all(reported[key] == row[key] for key in ("a_p99_ns", "b_p99_ns", "count_per_arm")),
                        f"{scope}/{clock}: fixture and independent p99 differ")
        passed = all(row["within_5_percent"] for scope in metrics.values() for row in scope.values())
        require((result["status"] == "verified") is passed, "A/A gate disagrees with six raw nearest-rank p99")
        result["six_p99"] = metrics
    result.update(cpu_windows=cpu, export_manifest_sha256=export_sha, private_netns_inode=namespace["private_inode"],
                  execution_scope=spec["scope"], started_utc=receipt["started_utc"], finished_utc=receipt["finished_utc"])
    return result


def verify_attempt(reference_path, spec, stage, transfer_dir, build):
    """Return a verified diagnostic or raise ValueError on absent or invalid evidence."""
    try:
        return _verify_attempt(reference_path, spec, stage, transfer_dir, build)
    except (OSError, EOFError, KeyError, TypeError, IndexError, tarfile.TarError) as error:
        raise ValueError(f"{spec.get('attempt_id', '<unknown>')}: incomplete or invalid evidence: {error}") from error
