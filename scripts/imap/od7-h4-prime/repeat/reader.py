"""Verify a sealed §161 attempt using the fixed-owner §160 evidence contracts."""

from collections import Counter
from functools import lru_cache
import hashlib
from pathlib import Path
import sys
import tarfile
from types import ModuleType


HERE = Path(__file__).resolve().parent
PAIR = HERE.parents[1] / "od7_verify_h4_ax42.py"
PRIME = HERE.parent / "tester/verify_prime.py"
PAIR_SHA = "9d101c208da3d10e90852be98f7f28c24a4e7699d7afd29c288c3e6f6867d183"
PRIME_SHA = "adf61ebb932cba1c46d71adb6ddb98bfc7f21324df2648c1cbb9bc96097432ce"
SENSOR_ENV = "HC_OD7_REPEAT_OBSERVATION"
SERVER_EVENTS = {"hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll",
                 "h2_get_read_index_context", "hc2_read_quorum"}
CPU_ROLES = (("generator", None), ("member", 0), ("member", 1), ("member", 2))
CPU_NAMES = ("generator", "member_slot_0", "member_slot_1", "member_slot_2")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sensor_flags(spec, arm, phase):
    active = phase == "measurement" and arm["marked"]
    sensors = spec["sensors"]
    return active and sensors in {"sdk", "both"}, active and sensors in {"server", "both"}


def validate_spec(spec, stage):
    require(stage == spec["stage"] and stage in {"calibration", "observation", "aa", "policy_comparison"},
            "unexpected repeat stage")
    require(spec["schema_version"] == 2 and spec["kind"] == "owner_get"
            and spec["map_sha256"] == "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77",
            "repeat requires the registered fixed owner map")
    sensors = spec["sensors"]
    require(sensors in {"off", "sdk", "server", "both"} and spec.get("profile", "plain") in {"plain", "instrumented"}
            and (spec.get("profile", "plain") != "instrumented" or sensors == "both"),
            "invalid repeat sensor profile")
    generator = spec["arm_a"]["generator"]
    require(generator in {"linux", "c1"} and spec["arm_a"] == {"generator": generator, "marked": False}
            and spec["arm_b"] == {"generator": generator, "marked": sensors != "off"}
            and isinstance(spec["arm_a"]["marked"], bool) and isinstance(spec["arm_b"]["marked"], bool),
            "repeat requires equal generators and marks confined to arm B")
    require((sensors != "off") is (stage in {"calibration", "observation"}),
            "stage does not permit the registered sensor selection")
    require(sensors not in {"sdk", "server"}
            or (generator == "linux" and spec["quickack_variant"] == "E"),
            "single-source controls are registered only for E/Linux")
    count = 16_384 if generator == "c1" else 12_288
    expected = (({"ABBA", "BAAB"}, 1024, 271) if stage == "calibration"
                else ({"ABBABAAB", "BAABABBA"}, count, 1024))
    order, measured, warmup = (spec[name] for name in ("order", "operations_per_block", "warmup_operations"))
    require(order in expected[0] and type(measured) is type(warmup) is int
            and (measured, warmup) == expected[1:], "repeat order or denominator differs")


def server_only(phase, seen, label):
    identity = phase.get("request_identities")
    require(isinstance(identity, dict) and set(identity) == {"rows", "repeated_stages"}
            and type(identity["repeated_stages"]) is int and identity["repeated_stages"] == 0,
            f"{label}: missing or repeated server-only request identity")
    rows = identity["rows"]
    requests = phase["phase"]["attempts"]
    require(len(rows) == len(requests) == phase["phase"]["planned"] > 0,
            f"{label}: incomplete server-only request identities")
    for index, (row, request) in enumerate(zip(rows, requests, strict=True)):
        require(set(row) == {"id", "generation", "correlation"}
                and all(type(value) is int for value in row.values())
                and row["id"] == request["id"] == index
                and type(request["endpoint_slot"]) is int and 0 <= request["endpoint_slot"] < 3
                and row["generation"] == 75_001 + request["endpoint_slot"] and row["correlation"] > 0,
                f"{label}: invalid server-only identity for ID {index}")
        key = row["generation"], row["correlation"]
        require(key not in seen, f"{label}: reused request identity for ID {index}")
        seen.add(key)
    return rows


def verify_sensor_phase(raw, sdk, server, seen, label):
    if raw is None:
        return
    if server and not sdk and raw["passed"] is True:
        server_only(raw, seen, label)
    elif not server or sdk:
        require("request_identities" not in raw, f"{label}: server-only identities in the wrong window")
    if not sdk:
        require(raw["transport"] is None, f"{label}: SDK timestamp evidence while SDK observation is off")


def verify_server(pair, raw, phase, sdk, server, epochs, label):
    if not server:
        return pair.verify_server_marks(raw, phase, False, epochs, label)
    if raw is None or phase is None or phase["passed"] is not True:
        return {"complete": False, "joined": 0, "expected": None,
                "error": "server capture, identity or successful measurement absent"}
    rows = phase["transport"]["rows"] if sdk else phase["request_identities"]["rows"]
    expected = {(row["generation"] - 75_001, row["generation"], row["correlation"]) for row in rows}
    require(len(expected) == len(rows) == len(phase["phase"]["attempts"]) > 0,
            f"{label}: duplicate server correlation or missing measured GET")
    records = {event: Counter() for event in SERVER_EVENTS}
    observed = Counter()
    require(raw["errors"] == [] and len(raw["receipts"]) == 3, f"{label}: incomplete server marker export")
    for row in raw["rows"]:
        observed[row["slot"]] += 1
        event = row["event"]
        if event in records:
            generation, correlation = row["fields"][:2]
            records[event][(row["slot"], int(generation), int(correlation))] += 1
    require(all(set(counts) == expected and all(hits == 1 for hits in counts.values())
                for counts in records.values()),
            f"{label}: missing, extra or foreign server invocation")
    # Rust receipts count the raw lines, including background events omitted from
    # the fixture's allowlisted export. All request stages must still join exactly.
    require(all(row["written"] >= observed[i] and row["dropped"] == 0 for i, row in enumerate(raw["receipts"])),
            f"{label}: server capture count differs from raw rows")
    # The base verifier joins server clocks and ReadIndex by generation and correlation.
    phase_for_join = phase if sdk else {**phase, "transport": {"rows": rows}}
    joined = pair.verify_server_marks(raw, phase_for_join, True, epochs, label)
    require(joined["complete"], f"{label}: incomplete server ReadIndex join")
    by_slot = Counter(slot for slot, _, _ in expected)
    joined["joined_by_slot"] = [by_slot[slot] for slot in range(3)]
    return joined


def replace_once(source, old, new):
    require(source.count(old) == 1, f"repeat reader anchor changed: {old.strip().splitlines()[0]}")
    return source.replace(old, new)


def pair_source(source):
    edits = (
        ('expected_counts = (1024, PARTITIONS) if short else (12_288, 1024)',
         'expected_counts = ((1024, PARTITIONS) if short\n'
         '                       else (16_384 if spec["arm_a"]["generator"] == "c1" else 12_288, 1024))'),
        ('                            sdk_request_stages_observed=arm["marked"] and phase == "measurement",',
         '                            sdk_request_stages_observed=sensor_flags(spec, arm, phase)[0],\n'
         '                            server_request_events_observed=sensor_flags(spec, arm, phase)[1],\n'
         '                            observation_sensors=spec["sensors"],'),
        ('            if arm["marked"] and phase == "measurement":',
         '            if sensor_flags(spec, arm, phase)[0]:'),
        ('    fields = ("kind", "stage", "order", "arm_a", "arm_b", "operations_per_block", "warmup_operations")',
         '    require(run.get("observation_sensors") == spec["sensors"], f"{label}: run used different sensors")\n'
         '    fields = ("kind", "stage", "order", "arm_a", "arm_b", "operations_per_block", "warmup_operations")'),
        ('        parts = {}\n        for name, count, observed in (',
         '        sdk_marked, server_marked = sensor_flags(spec, dimensions, "measurement")\n'
         '        parts = {}\n        for name, count, observed in ('),
        ('("measurement", spec["operations_per_block"], marked)):', '("measurement", spec["operations_per_block"], sdk_marked)):'),
        ('            measurement = measured_phase(phase, generator, count, plan, run, observed, correlations, f"{at}/{name}")',
         '            verify_sensor_phase(phase, observed, server_marked and name == "measurement", correlations, f"{at}/{name}")\n'
         '            measurement = measured_phase(phase, generator, count, plan, run, observed, correlations, f"{at}/{name}")'),
        ('        server = verify_server_marks(block["server_marks"], block["measurement"], marked, marker_epochs, at)',
         '        server = verify_repeat_server(block["server_marks"], block["measurement"], sdk_marked, server_marked, marker_epochs, at)'),
        ('            block, marker_epoch, marker_sizes, "private_roots_retained" in raw_verdict, plan is not None, at,',
         '            {**block, "marked": server_marked}, marker_epoch, marker_sizes,\n'
         '            "private_roots_retained" in raw_verdict, plan is not None, at,'),
    )
    for old, new in edits:
        source = replace_once(source, old, new)
    return source


def prime_source(source):
    source = replace_once(source, "import od7_verify_h4_ax42 as pair", "pair = private_pair")
    source = replace_once(source, 'stage in {"calibration", "observation", "aa"}',
                          'stage in {"calibration", "observation", "aa", "policy_comparison"}')
    anchor = '    allowed = set(required) | {'
    launch = '''    require(config.get("observation_sensors") == spec["sensors"],
            "executed config differs from repeat sensors")
    required[SENSOR_ENV] = spec["sensors"]
    if spec.get("profile", "plain") == "instrumented":
        required.update({
            "OD7_156_DIR": str(attempt / "diag"),
            "OD7_156_PORT_GATE": "1",
            "HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR": str(attempt / "diag"),
        })
'''
    return replace_once(source, anchor, launch + anchor)


def pinned_source(path, expected):
    value = path.read_text(encoding="utf-8")
    require(hashlib.sha256(value.encode()).hexdigest() == expected, f"repeat base changed: {path.name}")
    return value


def private_module(name, path, source, **bindings):
    mod = ModuleType(name)
    mod.__file__ = str(path)
    vars(mod).update(bindings)
    exec(compile(source, str(path), "exec"), vars(mod))
    return mod


@lru_cache(maxsize=1)
def private_readers():
    paths = sys.path[:]
    try:
        pair = private_module("_repeat_pair", PAIR, pair_source(pinned_source(PAIR, PAIR_SHA)),
                              sensor_flags=sensor_flags, verify_sensor_phase=verify_sensor_phase)
        pair.verify_repeat_server = lambda *args: verify_server(pair, *args)
        prime = private_module("_repeat_prime", PRIME, prime_source(pinned_source(PRIME, PRIME_SHA)),
                               private_pair=pair, SENSOR_ENV=SENSOR_ENV)
    finally:
        sys.path[:] = paths
    return pair, prime


def measured_cpu(report, spec):
    ticks = {"A": 0, "B": 0}
    by_process = {arm: dict.fromkeys(CPU_NAMES, 0) for arm in ticks}
    count = Counter(spec["order"])
    require(count["A"] == count["B"] > 0, "CPU arms differ in length")
    for arm, block in zip(spec["order"], report["blocks"], strict=True):
        processes = block["measurement"]["cpu"]["combined"]
        require(tuple((e["process"]["role"], e["process"]["slot"]) for e in processes) == CPU_ROLES
                and all(e["cpu_clock_ticks_per_sec"] == 100 for e in processes),
                "repeat process CPU coverage differs")
        for name, process in zip(CPU_NAMES, processes, strict=True):
            delta = process["user_ticks"] + process["system_ticks"]
            ticks[arm] += delta
            by_process[arm][name] += delta
    return ticks, by_process, 4 * count["A"] * 2


def marker_contrast(ticks, rounding, metrics):
    p99 = {scope + "/" + clock: {
                "old_ns": row["a_p99_ns"], "new_ns": row["b_p99_ns"],
                "within_5_percent": row["within_5_percent"],
            }
            for scope, clocks in metrics.items() for clock, row in clocks.items()}
    a, b = ticks["A"], ticks["B"]
    bounded = a > rounding and 5 * (b + rounding) <= 6 * (a - rounding)
    return dict(p99=p99, old_cpu_ticks=a, new_cpu_ticks=b, cpu_rounding_ticks_per_arm=rounding,
                cpu_within_20_percent=bounded,
                passed=bounded and all(row["within_5_percent"] for row in p99.values()))


def verify_attempt(reference_path, spec, stage, transfer_dir, build):
    """Report separate source coverage, six exact p99 and process CPU from a sealed attempt."""
    try:
        validate_spec(spec, stage)
        pair, prime = private_readers()
        result = prime.verify_attempt(reference_path, spec, stage, transfer_dir, build)
        require(not result["qualification"] and len(result["blocks"]) == len(spec["order"]),
                "repeat attempt did not finish")
        raw_ref = Path(reference_path).read_bytes()
        require(hashlib.sha256(raw_ref).hexdigest() == spec["reference_sha256"],
                "repeat reference changed during verification")
        leader_slot = pair.read_json(raw_ref)["leader_slot"]
        require(leader_slot == 2, "repeat registered a different leader slot")
        evidence = Path(transfer_dir) / "data/evidence"
        get, _, _ = pair.manifest_sources(evidence, result["manifest_sha256"])
        metrics = prime.six_p99(get, spec, leader_slot)
        for scope, clocks in metrics.items():
            for clock, row in clocks.items():
                reported = result["comparison"]["p99"][scope][clock]
                require(all(reported[key] == row[key] for key in ("a_p99_ns", "b_p99_ns", "count_per_arm")),
                        f"{scope}/{clock}: repeat p99 differs from raw nearest ranks")
        for index, block in enumerate(result["blocks"]):
            name = f"block-{index:03}-measurement"
            mask = sensor_flags(spec, spec["arm_" + spec["order"][index].lower()], "measurement")
            receipt = result["fixed_owners"]["windows"][name]
            sdk_counts = None
            if mask[0]:
                observed = receipt["observed"]
                sdk_counts = [sum(observed[str(slot)]["k_histogram"].values()) + 1 for slot in range(3)]
                require(sum(sdk_counts) == spec["operations_per_block"], f"{name}: SDK owner coverage differs")
            server_counts = block["server_marks"]["joined_by_slot"] if mask[1] else None
            require(not (mask[0] and mask[1]) or sdk_counts == server_counts, f"{name}: sensor owner coverage differs")
            block["sensor_coverage"] = {"sdk_by_slot": sdk_counts, "server_by_slot": server_counts}
        ticks, by_process, rounding = measured_cpu(result, spec)
        result.update(six_p99=metrics, cpu_ticks_by_arm=ticks, cpu_ticks_by_process=by_process,
                      sensors=spec["sensors"])
        if spec["sensors"] != "off":
            contrast = marker_contrast(ticks, rounding, metrics)
            result["marker_admission"] = {"marker_effect": contrast, "applied": stage == "observation"}
            if stage == "observation" and not contrast["passed"]:
                result["status"] = "not_admitted"
        return result
    except (OSError, EOFError, KeyError, TypeError, IndexError, tarfile.TarError) as error:
        raise ValueError(f"{spec.get('attempt_id', '<unknown>')}: incomplete or invalid repeat evidence: {error}") from error
