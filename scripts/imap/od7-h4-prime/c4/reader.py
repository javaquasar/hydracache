"""Verify one sealed continuous C4 owner GET attempt offline."""

from functools import lru_cache
import hashlib
from pathlib import Path
import sys
import tarfile
from types import ModuleType


HERE = Path(__file__).resolve().parent
PAIR = HERE.parents[1] / "od7_verify_h4_ax42.py"
PRIME = HERE.parent / "tester/verify_prime.py"
PAIR_SHA256 = "9d101c208da3d10e90852be98f7f28c24a4e7699d7afd29c288c3e6f6867d183"
PRIME_SHA256 = "adf61ebb932cba1c46d71adb6ddb98bfc7f21324df2648c1cbb9bc96097432ce"
PAYLOAD_SIZES = (128, 4096)
SLOTS = 4
LOAD = "closed_replenishment"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def integer(value):
    return type(value) is int and value >= 0


def c4_registration(spec, stage):
    require(type(spec["schema_version"]) is int and spec["schema_version"] == 2
            and spec["kind"] == "owner_get" and spec["network"]["kind"] == "private_netns"
            and spec["quickack_variant"] in {"A", "B"} and stage == spec["stage"],
            "C4 requires a schema 2 private owner GET registration for A or B")
    for arm in (spec["arm_a"], spec["arm_b"]):
        require(set(arm) == {"generator", "marked"} and arm["generator"] == "c4" and arm["marked"] is False,
                "C4 requires identical unmarked arms")
    size = spec["payload_bytes"]
    require(integer(size) and size in PAYLOAD_SIZES, "C4 payload must be 128 or 4096 bytes")
    order, warmup, measured = (spec[name] for name in ("order", "warmup_operations", "operations_per_block"))
    require(all(integer(value) for value in (warmup, measured))
            and ((stage == "calibration" and (order, warmup, measured) == ("ABBA", 271, 1024))
                 or (stage == "policy_comparison" and order in {"ABBABAAB", "BAABABBA"}
                     and (warmup, measured) == (1024, 12_288))),
            "C4 registration has the wrong order or phase denominator")
    return size


def verify_four_slots(block, count, size, label):
    """Prove observable admissions and replacements using the dispatcher sequence."""
    phase = block["phase"]
    rows, releases, reaps = phase["attempts"], block["releases"], block["reaps"]
    require(count >= SLOTS and len(rows) == len(releases) == len(reaps) == count
            and phase["planned"] == count and phase["first_failure_id"] is None
            and block["stop_reason"] is None and block["passed"] is True,
            f"{label}: C4 requires a complete successful attempt and drain")
    require(block["timer"] is None and block["transport"] is None
            and phase["peak_active"] == block["active_at_window_end"] == SLOTS,
            f"{label}: C4 requires four admissions at the boundary, unmarked and without a timer")
    window, elapsed = block["window_end_ns"], phase["elapsed_ns"]
    require(integer(window) and integer(elapsed) and 0 < window <= elapsed, f"{label}: invalid C4 drain boundaries")
    release_ids = [record["id"] for record in releases]
    reap_ids = [record["id"] for record in reaps]
    require(all(integer(value) for value in release_ids + reap_ids)
            and release_ids == list(range(count)) and set(reap_ids) == set(release_ids),
            f"{label}: foreign, reordered, missing or repeated C4 ID")
    active = set()
    refill_gaps = []
    for index, (row, release) in enumerate(zip(rows, releases)):
        at = f"{label}/ID {index}"
        require(integer(row["id"]) and row["id"] == index and integer(row.get("observed_value_bytes"))
                and row["observed_value_bytes"] == size, f"{at}: wrong GET ID or actual value length")
        require(row["issue"] is None and row["primary"]["issue"] is None and row["restore"] is None,
                f"{at}: C4 did not return a successful GET")
        require(integer(release["sequence"]) and release["wake_kind"] == "closed" and release["wake_ns"] is None,
                f"{at}: foreign C4 release sequence or pacing evidence")
        if index < SLOTS:
            require(release["sequence"] == index and row["scheduled_ns"] == 0,
                    f"{at}: first four C4 slots must be issued at the initial schedule")
        else:
            sequence = 2 * index - (SLOTS - 1)
            reap = reaps[index - SLOTS]
            old_id, reaped = reap["id"], reap["reaped_ns"]
            require(release["sequence"] == sequence and integer(reap["sequence"])
                    and reap["sequence"] == sequence - 1 and old_id in active and len(active) == SLOTS,
                    f"{at}: C4 must alternate one reap and one replenishment")
            done = rows[old_id]["done_ns"]
            timing = (done, reaped, release["decision_ns"], row["released_ns"])
            require(all(integer(value) for value in timing) and tuple(sorted(timing)) == timing
                    and row["scheduled_ns"] == done,
                    f"{at}: C4 refill does not follow the observed GET settlement")
            active.remove(old_id)
            refill_gaps.append(row["released_ns"] - reaped)
        active.add(index)
    drain = reaps[count - SLOTS:]
    first_drain_sequence = 2 * count - SLOTS
    require(len(active) == SLOTS and {reap["id"] for reap in drain} == active
            and all(integer(reap["sequence"]) and reap["sequence"] == first_drain_sequence + offset
                    and integer(reap["reaped_ns"]) and window <= reap["reaped_ns"] <= elapsed
                    for offset, reap in enumerate(drain)),
            f"{label}: C4 drain must reap the last four active GETs")
    return {"initial_slots": SLOTS, "refills": len(refill_gaps), "drained_slots": len(drain),
            "last_reap_ns": drain[-1]["reaped_ns"], "max_reap_to_refill_ns": max(refill_gaps, default=0)}


def pinned_source(path, expected):
    source = path.read_text(encoding="utf-8")
    require(hashlib.sha256(source.encode()).hexdigest() == expected, f"C4 base reader changed: {path.name}")
    return source


def change(source, old, new):
    require(source.count(old) == 1, f"C4 private-reader anchor changed: {old.strip().splitlines()[0]}")
    return source.replace(old, new)


def pair_source(source):
    """Adapt only the pinned scheduler and workload contracts in the private copy."""
    changes = (
        ('lead == (0 if generator == "c1" else 5_000_000)', 'lead == (0 if generator in {"c1", "c4"} else 5_000_000)'),
        ('require(generator in {"c1", "tokio", "linux"},', 'require(generator in {"c1", "c4", "tokio", "linux"},'),
        ('        if generator == "c1":\n            require(kind == "closed" and wake is None, f"{at}: timer in C1")\n'
         '            require(scheduled == (previous_done if i else 0), f"{at}: wrong C1 settlement schedule")',
         '        if generator in {"c1", "c4"}:\n            require(kind == "closed" and wake is None, f"{at}: timer in closed mode")\n'
         '            if generator == "c1":\n'
         '                require(scheduled == (previous_done if i else 0), f"{at}: wrong C1 settlement schedule")'),
        ('    limit = LIMITS["c1" if generator == "c1" else "paced"]',
         '    limit = SLOTS if generator == "c4" else LIMITS["c1" if generator == "c1" else "paced"]'),
        ('mode = {"kind": "closed"} if generator == "c1" else {"kind": "paced", "rate": RATE}',
         'mode = {"kind": "closed"} if generator in {"c1", "c4"} else {"kind": "paced", "rate": RATE}'),
        ('    result = verify_block_ledger(raw, generator, count, label, actual_plan)\n',
         '    continuous = verify_four_slots(raw, count, actual_plan["payload_bytes"], label)\n'
         '    result = verify_block_ledger(raw, generator, count, label, actual_plan)\n'
         '    result["continuous_c4"] = continuous\n'),
        ('arm["generator"] in {"c1", "tokio", "linux"}', 'arm["generator"] in {"c1", "c4", "tokio", "linux"}'),
        ('a["generator"] in {"c1", "linux"}', 'a["generator"] in {"c1", "c4", "linux"}'),
        ('"map_sha256", "blocks", "plans", "cpu", "build"} and',
         '"map_sha256", "blocks", "plans", "cpu", "build", "payload_bytes"} and'
         '\n            reference["payload_bytes"] == spec["payload_bytes"] == PAYLOAD and'),
        ('        closed = arm["generator"] == "c1"', '        closed = arm["generator"] in {"c1", "c4"}'),
        ('limit=1 if closed else LIMITS["paced"]', 'limit=SLOTS if arm["generator"] == "c4" else (1 if closed else LIMITS["paced"])'),
        ('            block = dict(name=name, phase="h4-ax42", count=count, prefix=phase == "warmup",',
         '            dispatch.update(payload_bytes=PAYLOAD, load_source=LOAD)\n'
         '            block = dict(name=name, phase="h4-ax42", count=count, prefix=phase == "warmup",'),
        ('            == (SEED, PARTITIONS, PAYLOAD, RATE, LIMITS["paced"]) and run["tcp_wire"] is None,',
         '            == (SEED, PARTITIONS, PAYLOAD, None, None) and run["tcp_wire"] is None\n'
         '            and integer(run["closed_in_flight_limit"]) and run["closed_in_flight_limit"] == SLOTS\n'
         '            and run["load_source"] == LOAD,'),
    )
    for old, new in changes:
        source = change(source, old, new)
    return source


def prime_source(source):
    source = change(source, "import od7_verify_h4_ax42 as pair", "pair = private_pair")
    source = change(source, '"operations_per_block", "warmup_operations", "quickack_variant",',
                    '"operations_per_block", "warmup_operations", "quickack_variant", "payload_bytes",')
    source = change(source, 'for field in ("map_sha256", "quickack_variant")),',
                    'for field in ("map_sha256", "quickack_variant", "payload_bytes")),')
    source = change(source, '"external reference policy or owner map differs"',
                    '"external reference policy, owner map or payload differs"')
    return change(source, 'stage in {"calibration", "observation", "aa"}',
                  'stage in {"calibration", "policy_comparison"}')


def private_module(name, path, source, **bindings):
    value = ModuleType(name)
    value.__file__ = str(path)
    value.__dict__.update(bindings)
    exec(compile(source, str(path), "exec"), value.__dict__)
    return value


@lru_cache(maxsize=len(PAYLOAD_SIZES))
def private_readers(size):
    require(integer(size) and size in PAYLOAD_SIZES, "invalid C4 reader payload")
    paths = sys.path[:]
    try:
        pair = private_module("_c4_pair_reader", PAIR, pair_source(pinned_source(PAIR, PAIR_SHA256)),
                              LOAD=LOAD, SLOTS=SLOTS, verify_four_slots=verify_four_slots)
        pair.PAYLOAD = size
        prime = private_module("_c4_prime_reader", PRIME, prime_source(pinned_source(PRIME, PRIME_SHA256)),
                               private_pair=pair)
    finally:
        sys.path[:] = paths
    return pair, prime


def verify_attempt(reference_path, spec, stage, transfer_dir, build):
    """Use the verify_prime result contract and independently confirm all six p99."""
    try:
        size = c4_registration(spec, stage)
        pair, prime = private_readers(size)
        report = prime.verify_attempt(reference_path, spec, stage, transfer_dir, build)
        require(report["status"] == "verified" and report["qualification"] is False
                and report["comparison"]["equivalence_required"] is False
                and len(report["blocks"]) == len(spec["order"]),
                "C4 did not complete as a verified diagnostic")
        raw_reference = Path(reference_path).read_bytes()
        require(hashlib.sha256(raw_reference).hexdigest() == spec["reference_sha256"],
                "C4 reference changed during verification")
        reference = pair.read_json(raw_reference)
        get, _, _ = pair.manifest_sources(Path(transfer_dir) / "data/evidence", report["manifest_sha256"])
        metrics = prime.six_p99(get, spec, reference["leader_slot"])
        require(len(metrics) == 3 and all(len(clocks) == 2 for clocks in metrics.values()),
                "missing independent C4 p99 scopes")
        for scope, clocks in metrics.items():
            for clock, row in clocks.items():
                published = report["comparison"]["p99"][scope][clock]
                require(all(row[key] == published[key] for key in ("a_p99_ns", "b_p99_ns", "count_per_arm"))
                        and row["a_p99_ns"] > 0 and row["b_p99_ns"] > 0,
                        f"C4 p99 differs for {scope}/{clock}")
        report.update(payload_bytes=size, generator="c4", load_source=LOAD, six_p99=metrics)
        return report
    except (OSError, EOFError, KeyError, TypeError, IndexError, tarfile.TarError) as error:
        raise ValueError(f"{spec.get('attempt_id', '<unknown>')}: incomplete or invalid C4 evidence: {error}") from error
