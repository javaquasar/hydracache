"""Read an issued S2 calibration before any journal disposal."""

import json
import stat
import sys
import tarfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176d import matrix as m
from order176e import export, reader, s2_adapter as ap, stops


CALIBRATIONS = ("calibration-1-original", "calibration-1-cap4")
IDENTITY = ("area", "key", "scope", "session", "byte_limit")
CONTROLS = ("stop_file", "placement_request", "placement_ready", "placement_post_request", "placement_post_ready")
need = m.need


def registered(adapter, controller, frozen, phase_dir):
    build = adapter.build
    need(build["purpose"] == "final" and type(build["exit_code"]) is int and build["exit_code"] == 0
         and build.get("execution_authorized") is not False and build["source_files_checked"] == 1056
         and controller.TOKEN.fullmatch(build["session"]), "successful stand build required")
    need(m.catalog(frozen) == adapter.rows, "frozen matrix differs from the adapter")
    registration = adapter.registration
    reg_sha = ap.digest(registration)
    common = {k: v for k, v in registration.items() if k != "positions"}
    authority_sha = ap.digest(common | dict(registration_sha256=reg_sha, externally_authorized=True))
    build_sha = ap.digest(build)
    protocol = ap.digest(dict(scope=adapter.scope, registration=reg_sha, build=build_sha,
                              source=build["source_lock_sha256"], controller_inputs=adapter.dependencies,
                              authority=authority_sha, qualification=False))
    need(registration["build"] == ap.build_identity(build) and controller.E_REG == registration
         and controller.E_REG_SHA == reg_sha and controller.E_AUTHORITY_SHA == authority_sha
         and controller.PRIME_SHA == adapter.protocol == protocol and controller.TEST == ap.ISSUED,
         "build, authority or controller is unbound")
    source, specs = adapter.compose("calibration", **stops.SHORT)
    controller_path = Path(controller.__file__)
    controller_bytes = source.encode("utf-8")
    need(controller_path.read_bytes() == controller_bytes
         and getattr(controller, "__controller_bytes__", controller_bytes) == controller_bytes,
         "private controller differs from the calibration composition")
    stage_path = phase_dir / "registration.json"
    stage = m.read(stage_path)
    scope = adapter.scope + "-cal"
    need(tuple(spec["attempt_id"] for spec in specs) == CALIBRATIONS and controller.REPEAT_SCOPE == scope
         and set(stage) == {"attempts", "scope", "controller_sha256", "protocol_sha256", "budget",
                            "preflight_sha256", "qualified"}
         and stage["scope"] == scope and stage["protocol_sha256"] == protocol and stage["qualified"] is False
         and stage["controller_sha256"] == m.sha(controller_path) and stage["budget"] == stops.SHORT["budget"]
         and reader.is_digest(stage["preflight_sha256"]) and stage_path.read_bytes() == ap.raw(stage),
         "wrong stage registration, controller, or budget")
    bound = []
    for spec in specs:
        ref = phase_dir / "references" / (spec["attempt_id"] + ".json")
        controller.e_reference(spec, m.read(ref))
        bound.append(spec | {"reference_sha256": m.sha(ref)})
    m.same(stage["attempts"], bound, "stage calibration rows or reference bytes differ")
    return {spec["attempt_id"]: spec for spec in bound}, dict(
        authority_sha256=authority_sha, registration_sha256=reg_sha,
        stage_registration_sha256=m.sha(stage_path), build_receipt_sha256=build_sha)


def verify_transfer(controller, archive, identity):
    transfer = m.read(archive / "verified-transfer.json")
    need(all(transfer[k] == v for k, v in identity.items())
         and type(transfer["byte_limit"]) is int and type(transfer["files_checked"]) is int
         and all(reader.is_digest(transfer[k]) for k in ("archive_sha256", "manifest_sha256")),
         "transfer identity differs")
    data = archive / "data"
    tar = archive / export.ARCHIVE
    seal = data / export.RECEIPT
    def indirect(path):
        return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    need(data.is_dir() and not indirect(data)
         and tar.is_file() and not tar.is_symlink() and m.sha(tar) == transfer["archive_sha256"],
         "compressed transfer SHA or extraction root differs")
    need(seal.is_file() and not seal.is_symlink() and 0 < seal.stat().st_size <= 32 * 1024**2
         and m.sha(seal) == transfer["manifest_sha256"], "export receipt SHA differs")
    manifest = m.read(seal)
    files = manifest["files"]
    need(set(manifest) == {"schema_version", "area", "key", "scope", "session", "files"}
         and type(manifest["schema_version"]) is int and manifest["schema_version"] == 1
         and all(manifest[k] == identity[k] for k in IDENTITY if k != "byte_limit")
         and len(files) == transfer["files_checked"] > 0, "export receipt identity or count differs")
    want = files | {export.RECEIPT: dict(bytes=seal.stat().st_size, sha256=transfer["manifest_sha256"])}
    controller.portable_listing(want)
    for name, row in files.items():
        need(controller.export_allowed("attempts", name) and set(row) == {"bytes", "sha256"}
             and type(row["bytes"]) is int and row["bytes"] >= 0 and reader.is_digest(row["sha256"]),
             f"invalid export claim for {name}")
    need(sum(row["bytes"] for row in files.values()) <= identity["byte_limit"], "export exceeds byte limit")
    actual = set()
    for path in data.rglob("*"):
        need(not indirect(path), f"indirect extracted member {path.name}")
        if not path.is_dir():
            need(path.is_file(), f"nonregular extracted member {path.name}")
            actual.add(path.relative_to(data).as_posix())
    need(actual == want.keys(), "extracted file inventory differs")
    seen = set()
    with tarfile.open(tar, "r|gz") as stream:
        for item in stream:
            name = item.name
            need(name in want and name not in seen and item.isfile() and item.size == want[name]["bytes"]
                 and (seen or name == export.RECEIPT), f"invalid archive member: {name}")
            with stream.extractfile(item) as raw:
                pin = controller.evidence_digest(raw)
            target = data / name
            need(target.stat().st_size == item.size and m.sha(target) == pin == want[name]["sha256"],
                 f"archive or extracted member SHA differs: {name}")
            seen.add(name)
    need(seen == want.keys(), "missing archive member")
    export.check_order_receipts(data)
    return transfer


def launch_pins(controller, build, row, phase_dir, folder, spec, pins):
    data = folder / "archive/data"
    receipt = m.read(folder / "attempt-receipt.json")
    scope, name = spec["scope"], spec["attempt_id"]
    need((folder / "attempt-receipt.json").read_bytes() == (data / "attempt-receipt.json").read_bytes(),
         "live and exported attempt receipts differ")
    m.same(receipt["attempt"], spec, "attempt receipt does not match the registered row")
    need(receipt["scope"] == scope and receipt["order176e_registration_sha256"] == pins["registration_sha256"]
         and receipt["registration_sha256"] == pins["stage_registration_sha256"]
         and receipt["build_receipt_sha256"] == pins["build_receipt_sha256"],
         "attempt receipt scope, registration or build differs")
    root = PurePosixPath("/dev/shm") / build["session"]
    stage = root / "campaigns" / scope / "attempts" / name
    source = root / ("source-" + build["source_lock_sha256"])
    config = m.read(data / "config.json")
    ns = m.read(data / "namespace.json")
    private, host = ns["private_inode"], ns["host_inode"]
    uid = receipt["uid"]
    need(all(type(n) is int and n > 0 for n in (private, host, uid)) and private != host
         and receipt["netns_inode"] == private and ns["uid"] == uid and ns["controller_cpus"] == [0, 5, 6, 7],
         "wrong observed namespace or housekeeping CPUs")
    cfg_path = stage / "config.json"
    ref_path = stage.parents[1] / "references" / name / "reference.json"
    command = m.read(data / "harness-command.json")
    argv = command["argv"]
    need(len(argv) > 18 and all(isinstance(v, str) for v in argv) and argv[4].isdecimal() and int(argv[4]) > 0,
         "invalid harness command or group")
    home_values = [v.removeprefix("HOME=") for v in argv[12:-6] if v.startswith("HOME=")]
    need(len(home_values) == 1, "missing unique harness home")
    home = PurePosixPath(home_values[0])
    need(home.is_absolute() and home.root == "/" and ".." not in home.parts and str(home) == home_values[0],
         "invalid harness home path")
    expected_cfg = {k: spec[k] for k in ("schema_version", "kind", "stage", "arm_a", "arm_b", "order",
                                          "operations_per_block", "warmup_operations", "quickack_variant")}
    expected_cfg.update(observation_sensors=spec["sensors"], evidence_dir=str(stage / "evidence"),
                        private_root=str(home / build["session"] / "campaigns" / scope / name),
                        control=spec["control"] | {k: str(stage / "control" / (k + ".json")) for k in CONTROLS},
                        network=spec["network"] | dict(namespace_inode=private, host_namespace_inode=host,
                                                       netem_hook=str(source / "scripts/imap/od7-netem.sh")))
    m.same(config, expected_cfg, "actual execution configuration differs")
    cfg_sha = m.sha(data / "config.json")
    ref_sha = spec["reference_sha256"]
    issue_doc = controller.e_issue_document(spec, cfg_sha, ref_sha)
    issue_sha = ap.digest(issue_doc)
    environment = (controller.harness_env(home, stage / "tmp", cfg_path) | controller.prime_env(spec, ref_path) |
                   dict(HC_OD7_STAND_S2_DIR=str(stage / "stand-s2"),
                        HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=str(cfg_path)))
    for kind, sha in (("registration", pins["registration_sha256"]),
                      ("authority", pins["authority_sha256"]), ("issue", issue_sha)):
        key = "HC_OD7_ORDER176E_" + kind.upper()
        environment[key] = str(stage / "tmp" / ("order176e-" + kind + ".json"))
        environment[key + "_SHA256"] = sha
    executable = root / controller.portable(build["binaries"]["hc2_daemon_process"]["path"])
    prefix = controller.unprivileged(uid, int(argv[4]), "taskset", "--cpu-list", "0,5,6,7", "env", "-i")
    flags = [str(executable), "--ignored", "--exact", ap.ISSUED, "--nocapture", "--test-threads=1"]
    wanted_env = {f"{k}={v}" for k, v in environment.items()}
    need(command["cwd"] == str(source) and argv[:12] == prefix and argv[-6:] == flags
         and set(argv[12:-6]) == wanted_env and len(argv[12:-6]) == len(wanted_env), "actual harness command differs")
    net_cmd = m.read(data / "namespace-command.json")
    need(net_cmd == dict(argv=["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u",
                               "-c", controller.REMOTE_BOOT], host_inode=host,
                         source_lock_sha256=build["source_lock_sha256"], protocol_sha256=spec["protocol_sha256"],
                         started_utc=receipt["started_utc"]), "actual namespace launcher differs")
    pinned = pins | dict(config_sha256=cfg_sha, issue_sha256=issue_sha, reference_sha256=ref_sha)
    accepted_ref = m.read(data / "evidence/owners-reference.json")
    local_ref = phase_dir / "references" / (name + ".json")
    need(m.sha(local_ref) == ref_sha and accepted_ref["sha256"] == ref_sha, "native reference SHA differs")
    m.same(accepted_ref["reference"], m.read(local_ref), "native reference differs from raw registered reference")
    native_issue = m.read(data / "evidence/order176e-issue.json")
    native_expected = issue_doc | dict(mode="issued-s2", synthetic=False, issue_sha256=issue_sha, plans=row["plans"])
    m.same(native_issue, native_expected, "native issue does not match command, registration and frozen plans")
    return pinned


def verify_transcript(data, spec, build):
    stdout = (data / "harness.stdout.log").read_text(encoding="utf-8")
    stderr = (data / "harness.stderr.log").read_text(encoding="utf-8")
    lines = stdout.splitlines()
    scope = f'{spec["scope"]} {spec["attempt_id"]}'
    start = f'OD7_H4_PRIME_ATTEMPT {scope} {spec["reference_sha256"]} {build["harness_sha256"]} {build["daemon_sha256"]}'
    end = f'OD7_H4_PRIME_MANIFEST {scope} {m.sha(data / "evidence/manifest.json")}'
    need(lines and lines[0] == start and lines[-1] == end and lines.count(start) == lines.count(end) == 1
         and stdout.count("OD7_CALIBRATION_RUNTIME multi_thread workers=4") == 1
         and lines.count("running 1 test") == 1 and sum(l.startswith(f"test {ap.ISSUED} ... ") for l in lines) == 1
         and sum(l.startswith("test result: ok. 1 passed; 0 failed; 0 ignored;") for l in lines) == 1
         and "SKIP" not in stdout + stderr, "harness provenance, runtime marker or exact test disposition differs")


def verify_rate(data, spec):
    for block in range(4):
        phase = m.read(data / "evidence" / f"block-{block:03}.json")["measurement"]["phase"]
        rows = phase["attempts"]
        actual = len(rows)
        need(actual == spec["operations_per_block"], f"incomplete rate population for block {block}")
        # Equivalent to campaign.rate_from_releases / RATE with the same inclusive 1% tolerance.
        offered = max(r["released_ns"] for r in rows) * reader.RATE + 10**9
        need(99 * offered <= 100 * actual * 10**9 <= 101 * offered, f"block {block} issued rate differs by over 1%")


def verify_reserves(data, outcome):
    budget = stops.SHORT["budget"]
    peak = budget["ext4_peak_bytes"]
    drain = budget["drain_reserve_bytes"]
    rows = [json.loads(line) for line in (data / "resources.jsonl").read_bytes().splitlines()]
    rows.append(m.read(data / "storage-final.json"))
    baseline = rows[0]["ext4_start_free_bytes"]
    need(type(baseline) is int and baseline >= 64 * stops.MIB + peak + drain, "initial ext4 reserve differs")
    for row in rows:
        used = max(0, baseline - row["ext4_free_bytes"])
        left = peak - used + drain
        need(row["ext4_start_free_bytes"] == baseline and row["ext4_used_since_start"] == used <= peak
             and row["ext4_remaining_forecast"] == left
             and row["ext4_minimum_free"] == 64 * stops.MIB + left <= row["ext4_free_bytes"]
             and row["tmpfs_free_bytes"] >= 512 * stops.MIB, "monitored ext4 or tmpfs reserve differs")
    need(outcome["elapsed_ns"] <= budget["max_seconds"] * stops.SECOND
         and outcome["drain_ns"] <= budget["drain_seconds"] * stops.SECOND
         and 0 < outcome["peaks"]["temp"] <= stops.SHORT["scratch"], "calibration resource budget exceeded")


def precheck(adapter, controller, frozen, phase_dir, name):
    """Return reader pins and checked evidence without writing files or allowing progress."""
    need(name in CALIBRATIONS, "only the two S2 calibration positions are in scope")
    specs, pins = registered(adapter, controller, frozen, phase_dir)
    spec = specs[name]
    folder = phase_dir / "attempts" / name
    data = folder / "archive/data"
    identity = dict(area="attempts", key=name, scope=spec["scope"], session=adapter.build["session"],
                    byte_limit=stops.SHORT["budget"]["local_peak_bytes"] // 3)
    transfer = verify_transfer(controller, folder / "archive", identity)
    registration = adapter.registration
    pin = launch_pins(controller, adapter.build, adapter.rows[name], phase_dir, folder, spec, pins) | dict(
        schema="od7-176e-reader-v1", position=name, export_receipt_sha256=transfer["manifest_sha256"],
        **{k: registration[k] for k in ("matrix_sha256", "source_sha256", "overlay_sha256", "build")})
    outcome = reader.position(data, pin, frozen)
    need(outcome["reader_validated"] is True and outcome["qualification"] is False
         and outcome["status"] == "complete" and outcome["technical_result"] == "PASS"
         and outcome["blocks_attempted"] == 4 and outcome["cpu_windows"] == len(outcome["windows"]) == 8
         and outcome["final_boundary_accepted"] is True and outcome["first_execution_error"] is None
         and outcome["controller_stop_reason"] is None, "refused or incomplete calibration")
    verify_transcript(data, spec, pin["build"])
    verify_rate(data, spec)
    verify_reserves(data, outcome)
    witness = ap.s2.check_s2(folder)
    need(witness["result"] == "PASS" and witness["archive_sha256"] == transfer["archive_sha256"]
         and witness["export_sha256"] == transfer["manifest_sha256"], "S2 evidence missing")
    return dict(pin=pin, transfer=transfer, identity=identity, outcome=outcome, witness=witness)
