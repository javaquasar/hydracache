"""Frozen §179 inputs and versioned on-disk contract for the offline C1 adapter."""

import csv
from functools import lru_cache
from hashlib import file_digest, sha256
import json
from pathlib import Path
import shutil
from struct import Struct


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
PREVIOUS = HERE.parent / "prepare179"
TABLES = REPO / "docs/testing/imap/0.75/od7-local-179/tables"
BRANCH_OUTPUT = REPO / "target/od7-pipeline-075/section-180/c1"
PREVIOUS_ADAPTER = "b6fd12149e1d26f9c703be9942a6380560291cffb71cdb1d198112bdb54aebb1"
INPUTS = {
    "c1-plan.json": "bfaf9ec7392ff8691c5c249823ed7a2107883654460dd90cbfc995d34c8cb877",
    "c1-phases.csv": "434f1a6f7298463424cb723c8e8186964c266db98674df61c34f2ddb6630a783",
    "c1-roster.csv": "85b6e53d0e7eb59f8971b1952a6482457382abd0ded46dbdc53ee471c9f5fdb3",
}
SCHEMA = "local180-c1-4096/v1"
MODEL = "deterministic-under-test"
MIB = 1 << 20
FLOOR = 64 * MIB
CAP = 1024 * MIB
MAX_PHASE_BYTES = 2 * MIB
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
VALUE = (75007).to_bytes(8, "big") + bytes(4088)
VALUE_DIGEST = sha256(VALUE).digest()
SDK_MODEL = sha256(b"local180 synthetic SDK completion contract v1").hexdigest()
ROLES = ("F0", "F1", "L2")
METRICS = tuple(f"{role}/{scale}" for role in ("all", "F0", "F1")
                for scale in ("schedule", "sdk"))
COUNTS = dict(all_=65536, F0=22020, F1=21768, L2=21748)
CONFIRMED, REFUSED = 1, 2
# ID, partition, use index, owner, endpoint, generation, outcome, schedule, SDK, reply, done,
# observed Value length and SHA-256. Little-endian, fixed-width, no implicit padding.
ROW = Struct("<IHHBBIBQQQQH32s")


def require(ok, code):
    if not ok:
        raise ValueError(code)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def seal(value):
    return sha256(canonical(value)).hexdigest()


def equal(actual, expected, code):
    require(canonical(actual) == canonical(expected), code)


def unique(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "duplicate JSON key")
        value[key] = item
    return value


def read(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2 * MIB,
            "missing or oversized JSON receipt")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def write(path, value):
    with path.open("x", encoding="ascii", newline="\n") as out:
        json.dump(value, out, sort_keys=True, indent=2, allow_nan=False)
        out.write("\n")


def config():
    return {
        "schema": SCHEMA, "execution": MODEL, "stand": False, "qualification": False,
        "issued_gets": 0, "source": "sealed179-c1", "payload_bytes": 4096,
        "generator": "c1", "load_source": "previous_done", "limit": 1, "rate": None,
        "marked": False, "sensors": "off", "sdk": SDK_MODEL, "map_sha256": MAP,
        "leader": 2, "seed": 75007, "partitions": 271, "order": "original",
        "policy_settings": {"B": "disabled", "E": "value_and_eligible_window_update"},
        "reactors": [1, 2, 3], "reserved_pacer": 4, "background": [0, 5, 6, 7],
        "connections_per_slot": 1, "network_setting_us": 200, "member_rtt_qualified": False,
        "max_read_wait_ms": 500, "reserved_bytes": FLOOR, "branch_cap_bytes": CAP,
    }


def validate_config(value):
    equal(value, config(), "incompatible C1 4 KiB model configuration")


@lru_cache(maxsize=1)
def source():
    # Import by file without putting the draft on the CLI module search path.
    from importlib.util import module_from_spec, spec_from_file_location
    prior_path = PREVIOUS / "c1.py"
    require(sha(prior_path) == PREVIOUS_ADAPTER, "source adapter hash differs")
    spec = spec_from_file_location("c1_frozen179", prior_path)
    prior = module_from_spec(spec)
    spec.loader.exec_module(prior)
    for name, digest in INPUTS.items():
        require(sha(TABLES / name) == digest, f"source receipt hash differs for {name}")
    document = read(TABLES / "c1-plan.json")
    positions = prior.roster()
    equal(document["positions"], positions, "previous plan roster differs")
    with (TABLES / "c1-roster.csv").open(newline="", encoding="utf-8") as file:
        equal(list(csv.DictReader(file)), [{key: str(value) for key, value in p.items()}
                                          for p in positions], "previous CSV roster differs")
    with (TABLES / "c1-phases.csv").open(newline="", encoding="utf-8") as file:
        phases = list(csv.DictReader(file))
    for phase in phases:
        phase["get_count"] = int(phase["get_count"])
    require(prior.digest(phases) == document["phases_sha256"], "previous phase inventory differs")
    planner = prior.frozen_planner()
    slots, contracts, archives = prior.archived_inputs(planner)
    equal(archives, document["source_archives"], "previous plan archive lineage differs")
    require(document["map_sha256"] == MAP and document["value_sha256"] == VALUE_DIGEST.hex(),
            "previous map or Value differs")
    phases_by_position = {}
    for position in positions:
        wanted = prior.expected(planner, position, slots, contracts)
        name = position["position"]
        rows = [phase for phase in phases if phase["position"] == name]
        require(len(rows) == 2 * position["block_count"], "previous phases are incomplete")
        for row, item in zip(rows, wanted["contracts"], strict=True):
            part, contract = item["block"], item["contract"]
            bound = {
                "position": name, "part": part["name"], "label": part["dispatch"]["label"],
                "get_count": part["count"], "plan_sha256": contracts[part["count"]][0],
                "keys_sha256": contract["ordered_keys_sha256"],
                "endpoints_sha256": contract["ordered_endpoints_sha256"],
                "schedule_sha256": contract["schedule_sha256"],
                "export_sha256": row["export_sha256"],
            }
            equal(row, bound, "reconstructed phase differs from the native draft")
        phases_by_position[name] = rows
    require((len(positions), len(phases), sum(p["get_count"] for p in phases))
            == (14, 208, 1681528), "source shape differs")
    return prior, positions, phases_by_position, slots


def registration(settings):
    validate_config(settings)
    _, positions, phases, _ = source()
    return {
        "schema": SCHEMA, "configuration": settings, "source_sha256": INPUTS,
        "parent_adapter_sha256": PREVIOUS_ADAPTER,
        "parent_native_phase_sha256": seal(phases), "row_bytes": ROW.size,
        "adapter_sha256": sha(HERE / "c1_run.py"), "reader_sha256": sha(HERE / "c1_replay.py"),
        "contract_sha256": sha(Path(__file__)), "positions": positions,
    }


def generation(position, owner):
    return 100 + position["ordinal"] * 3 + owner


def placement(position):
    return {"map_sha256": MAP, "leader": 2, "term": position["ordinal"] + 1,
            "generations": [generation(position, slot) for slot in range(3)]}


def phase_file(index, suffix):
    return f"phase-{index:03}.{suffix}"


def branch_usage(output):
    # All scenario subdirectories under the owned branch count, including earlier rehearsals.
    actual = output.resolve()
    root = BRANCH_OUTPUT if actual.is_relative_to(BRANCH_OUTPUT) else actual.parent
    return sum(path.stat().st_size for path in root.rglob("*")
               if path.is_file() and not path.is_symlink())


def storage_snapshot(output):
    free = shutil.disk_usage(output).free
    used = branch_usage(output)
    return {"free_before": free, "branch_before": used, "phase_budget": MAX_PHASE_BYTES}


def reserve_shape(record):
    require(isinstance(record, dict) and record.keys() == {"free_before", "branch_before", "phase_budget"},
            "wrong reserve receipt fields")
    require(all(type(value) is int and value >= 0 for value in record.values())
            and record["phase_budget"] == MAX_PHASE_BYTES, "invalid reserve receipt")


def reserve_admits(record):
    reserve_shape(record)
    return (record["free_before"] >= FLOOR + MAX_PHASE_BYTES
            and record["branch_before"] + MAX_PHASE_BYTES <= CAP)


def validate_reserve(record, export_bytes):
    require(reserve_admits(record) and 0 < export_bytes <= MAX_PHASE_BYTES,
            "bad protected reserve or local branch cap")
