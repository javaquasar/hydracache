"""Read an issued, full S2 A/A export before journal disposal."""

import json
from pathlib import Path, PurePosixPath
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176b import sdk_order
from order176d import matrix as m
from order176e import export, reader, s2_adapter as ap, stops
from order176f import accept as calibration, independent


POSITIONS = ("aa-1-original", "aa-1-cap4", "aa-2-cap4", "aa-2-original",
             "aa-3-cap4", "aa-3-original", "aa-4-original", "aa-4-cap4")
SCOPE = "order176e-176g-aa"
ORDERS = ("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB")
COUNTS = dict(all=49152, F0=16500, F1=16324, L2=16328)
need = m.need


def registered(adapter, controller, frozen, phase_dir, envelope):
    budget, scratch = envelope["budget"], envelope["scratch"]
    approved_budget = dict(ext4_peak_bytes=256 * stops.MIB, drain_reserve_bytes=64 * stops.MIB,
                           local_peak_bytes=2048 * stops.MIB, max_seconds=600, drain_seconds=30)
    m.same(dict(budget=budget, scratch=scratch), dict(budget=approved_budget, scratch=1024 * stops.MIB),
           "forecast differs from the approved A/A resource envelope")
    build = adapter.build
    need(build["purpose"] == "final" and type(build["exit_code"]) is int and build["exit_code"] == 0
         and build.get("execution_authorized") is not False and build["source_files_checked"] == 1056
         and controller.TOKEN.fullmatch(build["session"]), "successful stand build required")
    m.same(m.catalog(frozen), adapter.rows, "frozen matrix differs from the adapter")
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
    source, specs = adapter.compose("aa", budget=budget, scratch=scratch)
    private = Path(controller.__file__)
    controller_bytes = source.encode("utf-8")
    need(private.read_bytes() == controller_bytes
         and getattr(controller, "__controller_bytes__", controller_bytes) == controller_bytes,
         "private controller differs from the A/A composition")
    expected_specs = [ap.spec(p, i, SCOPE, protocol, build_sha) for i, p in enumerate(adapter.rows.values())
                      if p["phase"] == "aa"]
    m.same(specs, expected_specs, "generated A/A specs differ from frozen slots")
    need(tuple(spec["attempt_id"] for spec in specs) == POSITIONS and all(
         spec["stage"] == "aa" and spec["order"] == ORDERS[spec["replicate"] - 1]
         and spec["operations_per_block"] == 12288 and spec["warmup_operations"] == 1024
         and spec["quickack_variant"] == "E" and spec["sensors"] == "off"
         and spec["arm_a"] == spec["arm_b"] == {"generator": "linux", "marked": False} for spec in specs),
         "unexpected full A/A roster, order or dimensions")
    stage_path = phase_dir / "registration.json"
    stage = m.read(stage_path)
    need(adapter.scope + "-aa" == controller.REPEAT_SCOPE == phase_dir.name == stage["scope"] == SCOPE
         and set(stage) == {"attempts", "scope", "controller_sha256", "protocol_sha256", "budget",
                            "preflight_sha256", "qualified"}
         and stage["protocol_sha256"] == protocol and stage["qualified"] is False
         and stage["controller_sha256"] == m.sha(private) and reader.is_digest(stage["preflight_sha256"])
         and stage_path.read_bytes() == ap.raw(stage), "wrong A/A registration or controller")
    m.same(stage["budget"], budget, "registered A/A budget differs from approved forecast")
    bound = []
    for spec in specs:
        ref = phase_dir / "references" / (spec["attempt_id"] + ".json")
        controller.e_reference(spec, m.read(ref))
        bound.append(spec | {"reference_sha256": m.sha(ref)})
    m.same(stage["attempts"], bound, "A/A registration rows or reference bytes differ")
    return {spec["attempt_id"]: spec for spec in bound}, dict(
        authority_sha256=authority_sha, registration_sha256=reg_sha,
        stage_registration_sha256=m.sha(stage_path), build_receipt_sha256=build_sha)


def verify_transfer(controller, folder, identity):
    archive = folder / "archive"
    data = archive / "data"
    for path in (archive, data, *data.rglob("*")):
        need(not path.is_symlink() and not getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
             f"indirect archive member {path.name}")
    seal = data / export.RECEIPT
    need(0 < seal.stat().st_size <= 32 * stops.MIB, "oversized or empty export receipt")
    manifest = m.read(seal)
    files = manifest["files"]
    need(set(manifest) == {"schema_version", "area", "key", "scope", "session", "files"}
         and type(manifest["schema_version"]) is int and manifest["schema_version"] == 1,
         "invalid export receipt shape")
    controller.portable_listing([export.RECEIPT, *files])
    need(bool(files) and all(controller.export_allowed("attempts", name) and set(row) == {"bytes", "sha256"}
         and type(row["bytes"]) is int and row["bytes"] >= 0 and reader.is_digest(row["sha256"])
         for name, row in files.items()), "unregistered export members")
    transfer = m.read(archive / "verified-transfer.json")
    need(all(transfer[k] == v for k, v in identity.items())
         and type(transfer["files_checked"]) is int and type(transfer["byte_limit"]) is int,
         "transfer identity or limit differs")
    checked, _, _ = independent.raw_transfer(folder, transfer["manifest_sha256"])
    m.same(checked, transfer, "transport record changed during replay")
    return transfer


def prefix_pins(controller, build, folder, spec, pins, registration, row, transfer):
    """Bind the actual launched position without claiming that the harness completed."""
    data = folder / "archive/data"
    outer = folder / "attempt-receipt.json"
    need(outer.read_bytes() == (data / "attempt-receipt.json").read_bytes(), "live and exported attempt receipts differ")
    receipt = m.read(outer)
    reader.native_only(receipt, "attempt receipt")
    m.same(receipt["attempt"], spec, "attempt receipt does not match the registered row")
    need(receipt["scope"] == spec["scope"] and receipt["order176e_registration_sha256"] == pins["registration_sha256"]
         and receipt["registration_sha256"] == pins["stage_registration_sha256"]
         and receipt["build_receipt_sha256"] == pins["build_receipt_sha256"],
         "attempt receipt scope, registration or build differs")
    config_path = data / "config.json"
    cfg, ns = m.read(config_path), m.read(data / "namespace.json")
    reader.native_only(cfg, "runtime config")
    config_keys = ("kind", "stage", "arm_a", "arm_b", "order", "schema_version", "quickack_variant",
                   "warmup_operations", "operations_per_block")
    m.same({k: cfg[k] for k in config_keys}, {k: spec[k] for k in config_keys}, "wrong launched A/A configuration")
    need(cfg["observation_sensors"] == "off" and cfg["control"]["pacer_cpu"] == 4
         and cfg["network"]["kind"] == "private_netns" and ns["controller_cpus"] == [0, 5, 6, 7]
         and ns["interfaces"] == ["lo"] and ns["private_inode"] == cfg["network"]["namespace_inode"]
         and ns["host_inode"] == cfg["network"]["host_namespace_inode"] != ns["private_inode"],
         "wrong launched namespace, sensors or CPU")
    cfg_sha, ref_sha = m.sha(config_path), spec["reference_sha256"]
    issue = controller.e_issue_document(spec, cfg_sha, ref_sha)
    result = pins | dict(schema="od7-176e-reader-v1", position=spec["attempt_id"],
                        config_sha256=cfg_sha, issue_sha256=ap.digest(issue), reference_sha256=ref_sha,
                        export_receipt_sha256=transfer["manifest_sha256"],
                        **{k: registration[k] for k in ("matrix_sha256", "source_sha256", "overlay_sha256", "build")})
    reader.require_pinned(result)
    reader.verify_launch_binding(data, result)
    command = m.read(data / "harness-command.json")
    argv = command["argv"]
    root = PurePosixPath("/dev/shm") / build["session"]
    source = root / ("source-" + build["source_lock_sha256"])
    stage = root / "campaigns" / spec["scope"] / "attempts" / spec["attempt_id"]
    executable = root / controller.portable(build["binaries"]["hc2_daemon_process"]["path"])
    need(argv[7:12] == ["taskset", "--cpu-list", "0,5,6,7", "env", "-i"] and command["cwd"] == str(source)
         and argv[-6:] == [str(executable), "--ignored", "--exact", ap.ISSUED, "--nocapture", "--test-threads=1"]
         and f"HYDRACACHE_OD7_H4_AX42_CONFIG={stage / 'config.json'}" in argv[12:-6]
         and f"HC_OD7_STAND_S2_DIR={stage / 'stand-s2'}" in argv[12:-6],
         "actual A/A harness launcher or target differs")
    expected = issue | dict(mode="issued-s2", synthetic=False, issue_sha256=result["issue_sha256"], plans=row["plans"])
    artifacts = [p for p in (data / "evidence/order176e-issue.json", data / "order176e-consumed.json") if p.is_file()]
    for path in artifacts:
        m.same(m.read(path), expected, "existing issue or consumed marker does not bind the actual launch")
    if len(artifacts) == 2:
        need(artifacts[0].read_bytes() == artifacts[1].read_bytes(), "native issue and consumed marker differ")
    return result


def collect_pins(adapter, controller, frozen, phase_dir, name, envelope):
    """Return pin, transfer and identity for an intact transfer of a full or technical prefix."""
    need(name in POSITIONS, "only the eight A/A positions are in scope")
    specs, pins = registered(adapter, controller, frozen, phase_dir, envelope)
    spec = specs[name]
    folder = phase_dir / "attempts" / name
    identity = dict(area="attempts", key=name, scope=spec["scope"], session=adapter.build["session"],
                    byte_limit=envelope["budget"]["local_peak_bytes"] // 3)
    transfer = verify_transfer(controller, folder, identity)
    pin = prefix_pins(controller, adapter.build, folder, spec, pins, adapter.registration, adapter.rows[name], transfer)
    return dict(pin=pin, transfer=transfer, identity=identity)


def verify_reserves(data, outcome, envelope):
    budget = envelope["budget"]
    peak, drain = budget["ext4_peak_bytes"], budget["drain_reserve_bytes"]
    rows = [json.loads(line) for line in (data / "resources.jsonl").read_bytes().splitlines()]
    need(bool(rows), "missing observed A/A resource samples")
    baseline = rows[0]["ext4_start_free_bytes"]
    rows.append(m.read(data / "storage-final.json"))
    need(type(baseline) is int and baseline >= 64 * stops.MIB + peak + drain, "initial A/A ext4 reserve differs")
    for row in rows:
        used = max(0, baseline - row["ext4_free_bytes"])
        left = peak - used + drain
        need(row["ext4_start_free_bytes"] == baseline and row["ext4_used_since_start"] == used <= peak
             and row["ext4_remaining_forecast"] == left
             and row["ext4_minimum_free"] == 64 * stops.MIB + left <= row["ext4_free_bytes"]
             and row["tmpfs_free_bytes"] >= 512 * stops.MIB, "monitored ext4 or tmpfs reserve differs")
    need(0 < outcome["elapsed_ns"] <= budget["max_seconds"] * stops.SECOND
         and 0 <= outcome["drain_ns"] <= budget["drain_seconds"] * stops.SECOND
         and 0 < outcome["peaks"]["temp"] <= envelope["scratch"]
         and 0 < outcome["peaks"]["raw"] <= budget["local_peak_bytes"] // 3, "A/A resource budget exceeded")
    active = m.read(data / "evidence/network-active.json")["sample_mono_ns"]
    cleared = m.read(data / "evidence/network-after.json")["active"]["sample_mono_ns"]
    need(all(active <= window["start_mono_ns"] <= window["drained_mono_ns"] <= cleared
             for window in outcome["windows"]), "active netem did not bracket all phase windows")


def check_rate(count, last_release, rate=reader.RATE):
    # Same tolerance as the previous campaign on measured releases, with exact comparisons.
    num, den = rate.as_integer_ratio()
    target = count * stops.SECOND * den
    observed = last_release * num + stops.SECOND * den
    need(99 * observed <= 100 * target <= 101 * observed, "measured release rate differs by over 1%")


def measure(data, order):
    """Recompute ranks from the four measurement windows per arm after validating raw phases."""
    arms = {arm: {role: {clock: [] for clock in reader.CLOCKS} for role in reader.POPS} for arm in reader.ARMS}
    ordering = []
    for i, arm in enumerate(order):
        block = m.read(data / f"evidence/block-{i:03}.json")
        for phase in reader.PHASES:
            raw = block[phase]["phase"]["attempts"]
            expected = 12288 if phase == "measurement" else 1024
            rows = sorted(raw, key=lambda x: x["id"])
            need([r["id"] for r in rows] == list(range(expected)), f"block {i} {phase} ID coverage differs")
            if phase == "measurement":
                check_rate(expected, max(r["released_ns"] for r in rows))
            stamps, owners = [], []
            for row in rows:
                owner = row["owner_slot"]
                start = row["primary"]["start_ns"]
                reply = row["primary"]["reply_ns"]
                need(type(owner) is int and 0 <= owner < 3 and type(start) is int and type(reply) is int
                     and start >= row["scheduled_ns"] and reply > start, f"block {i} has no valid SDK interval")
                stamps.append(start)
                owners.append(owner)
                if phase == "measurement":
                    for role in ("all", reader.POPS[owner + 1]):
                        arms[arm][role]["schedule"].append(reply - row["scheduled_ns"])
                        arms[arm][role]["sdk"].append(reply - start)
            ordering.append(dict(block=i, arm=arm, phase=phase, sdk=sdk_order.clocks(stamps, owners)))
    p99, ranks, tails = {}, {}, {}
    for arm, populations in arms.items():
        p99[arm], ranks[arm], tails[arm] = {}, {}, {}
        for role, clocks in populations.items():
            p99[arm][role], ranks[arm][role], tails[arm][role] = {}, {}, {}
            for clock, durations in clocks.items():
                need(len(durations) == COUNTS[role], f"wrong measured volume for {arm}/{role}/{clock}")
                rank = (99 * len(durations) + 99) // 100
                ranks[arm][role][clock] = rank
                p99[arm][role][clock] = sorted(durations)[rank - 1]
                tails[arm][role][clock] = sum(v >= 1_200_000 for v in durations)
    return dict(p99_ns=p99, denominator={a: dict(COUNTS) for a in arms}, rank=ranks,
                sdk_order=ordering, at_least_1_2ms=tails)


def precheck(adapter, controller, frozen, phase_dir, name, envelope):
    """Accept only a complete technical A/A. The paired ±5% decision is separate."""
    result = collect_pins(adapter, controller, frozen, phase_dir, name, envelope)
    folder = phase_dir / "attempts" / name
    data = folder / "archive/data"
    pin, transfer = result["pin"], result["transfer"]
    receipt = m.read(folder / "attempt-receipt.json")
    spec = receipt["attempt"]
    need(receipt["status"] == "completed" and type(receipt["exit_code"]) is int and receipt["exit_code"] == 0
         and receipt["stop_reason"] is None, "technical A/A stop in the attempt receipt")
    export.check_order_receipts(data)
    runtime_keys = ("authority_sha256", "registration_sha256", "stage_registration_sha256", "build_receipt_sha256")
    launch = calibration.launch_pins(controller, adapter.build, adapter.rows[name], phase_dir, folder,
                                     spec, {k: pin[k] for k in runtime_keys})
    m.same(launch, {k: pin[k] for k in launch}, "full launch differs from collected pins")
    outcome = reader.position(data, pin, frozen)
    need(outcome["reader_validated"] is True and outcome["qualification"] is False
         and outcome["status"] == "complete" and outcome["technical_result"] == "PASS"
         and outcome["blocks_attempted"] == 8 and outcome["cpu_windows"] == len(outcome["windows"]) == 16
         and outcome["final_boundary_accepted"] is True and outcome["first_execution_error"] is None
         and outcome["controller_stop_reason"] is None, "refused or incomplete A/A")
    calibration.verify_transcript(data, spec, pin["build"])
    verify_reserves(data, outcome, envelope)
    computed = measure(data, spec["order"])
    m.same({k: computed[k] for k in ("p99_ns", "denominator", "rank")},
           {k: outcome[k] for k in ("p99_ns", "denominator", "rank")}, "A/A p99 or rank disagrees with full measured IDs")
    witness = ap.s2.check_s2(folder)
    need(witness["result"] == "PASS" and witness["archive_sha256"] == transfer["archive_sha256"]
         and witness["export_sha256"] == transfer["manifest_sha256"], "S2 evidence missing")
    return result | dict(outcome=outcome | computed, witness=witness)
