"""Recount and bind §212 model receipts. The output is local-only."""

from pathlib import Path
from hashlib import sha256
import sys

PRIME = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PRIME / name) for name in ("local211", "local189", "local188")]

import d1_211 as d1
import read_grid as grid
from i5_cells import FRACTIONS, saturation_report
from i5_common import ACTIVE_LIMIT, LEVELS, MIN_SAMPLES, SLOT_LIMIT, Evidence, digest, need, same_fields, uint
from i5_native import phase_report


KEYS = tuple(f"{size}-{load}" for size in d1.SIZES for load in d1.LOADS)
CANONICAL = "write-128-util_50-on"
WINDOWS = ("idle", CANONICAL, *(f"read-{key}-on" for key in KEYS))
SCOPE = "local_212_model"


def _digest_rows(rows):
    digest = sha256()
    for row in rows:
        digest.update(d1.byte_json(row))
    return digest.hexdigest()


def inventory(root):
    paths = sorted(root.rglob("*"))
    need(root.is_dir() and
         all(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
             for path in [root, *paths]),
         "invalid evidence root or link in evidence")
    return {path.relative_to(root).as_posix(): d1.sha(path)
            for path in paths if path.is_file() and path != root / "manifest.json"}


def _campaign(root, build_dir, binding):
    pin = binding["d1"]["completed_sha256"]
    completed = d1.read_pin(root / "completed.json", pin)
    need(completed.get("schema_version") == d1.VERSION, "D1 v2 allocation receipts required")
    plan = d1.read_pin(root / "plan.json", completed["plan_sha256"])
    need(binding["d1"] == {
        "completed_sha256": pin, "plan_sha256": completed["plan_sha256"],
        **{key: plan[key] for key in ("build_sha256", "machine_id_sha256", "boot_id_sha256", "binaries")},
    }, "D1 plan, source, role or build mismatch")
    registered = uint(binding["registered_unix_ns"], "binding registration time")
    need(uint(completed["end_unix_ns"], "D1 completion time") <= registered,
         "D1 must finish before the binding registration")
    same_fields(binding, {field: plan[field] for field in ("machine_id_sha256", "boot_id_sha256")},
                "D1 host or boot")
    need(binding["executable_sha256"] not in plan["binaries"].values(),
         "E executable substituted for a D1 role")
    return d1.inspect_campaign(root, build_dir, pin)


def _clock(root, binding, executable):
    topology = grid.read(root / "grid.json")
    same_fields(topology, {"build_sha256": executable,
                            "registration_sha256": binding["r9_registration_sha256"]}, "E registration")
    clock = binding["clock"]
    mono = uint(clock["mono_ns"], "monotonic anchor")
    unix = uint(clock["unix_ns"], "Unix anchor")
    registered = binding["registered_unix_ns"]
    validity = [topology[key] * 1_000_000 for key in ("not_before_unix_ms", "expires_unix_ms")]
    need(0 < registered <= validity[0] <= unix < validity[1], "binding or clock outside registration")
    same_fields(grid.read(root / "machine.json"),
                {field: binding[field] for field in ("machine_id_sha256", "boot_id_sha256", "clock")},
                "process machine, boot or clock")
    end = grid.read(root / "end.json")
    finish = uint(end["finished_mono_ns"], "group finish")
    need(end["status"] in ("complete", "stopped") and
         ((end["status"] == "complete" and end["reason"] is None) or
          (end["status"] == "stopped" and type(end["reason"]) is str and bool(end["reason"]))),
         "missing group terminal evidence")

    def bounded(value):
        value = uint(value, "receipt monotonic time")
        need(mono <= value <= finish and validity[0] <= unix + value - mono < validity[1],
             "receipt or drain outside registration")
        return value

    bounded(finish)
    placement = {
        "members": [{k: row[k] for k in ("node_id", "generation")} for row in topology["members"]],
        "primary": [row["primary"] for row in topology["owners"]],
        "leader": dict(node_id=topology["members"][2]["node_id"], term=topology["term"], epoch=topology["epoch"]),
    }
    valid_mono = tuple(mono + wall - unix for wall in validity)
    return bounded, end, placement, valid_mono


def _probes(root, bounded, registration, finished):
    r9 = grid.read_grid(root, partial=True)
    need(r9["registration_sha256"] == registration, "foreign R9 registration")
    indices = sorted(root.glob("index-*.json"), key=lambda path: int(path.stem.removeprefix("index-")))
    active, primary = [], {}
    for sequence, index in enumerate(indices):
        mark = grid.read(index)
        need(sequence // 3 < len(WINDOWS) and mark["label"] == WINDOWS[sequence // 3],
             "foreign or out-of-order R9 window")
        bounded(mark["published_ns"])
        command = root / "commands" / f"{sequence}.json"
        if command.exists():
            issued = grid.read(command)
            start = bounded(issued["start_ns"])
            receipts = [grid.read(result) for result in (root / "results").glob(f"{sequence}-*.json")]
            finishes = [bounded(row["finish_ns"]) for row in receipts]
            active.append((start, max(finishes) if len(finishes) == 3 else finished))
            samples = sorted((sample for row in receipts for sample in row["series"]["samples"]),
                             key=lambda sample: sample["id"])
            primary[str(issued["run"])] = _digest_rows([
                [mark["label"], issued["stage"], issued["run"], issued["loaded"], start, sorted(finishes)],
                *([sample["id"], sample["from"], sample["to"], start + sample["planned_ns"],
                   start + sample["sent_ns"], start + sample["received_ns"],
                   bytes(sample["request"]).hex(), bytes(sample["response"]).hex(), sample["issue"]]
                  for sample in samples),
            ])
    windows = r9["windows"]
    for window in windows.values():
        bounded(window["start_ns"] + grid.WINDOW)
    return r9, active, primary


def _native(process, manifest, binding, pin, campaign, bounded, placement, end):
    evidence = Evidence(process)
    registration = binding["r9_registration_sha256"]
    counts = binding["samples_per_key"]
    ladder_counts = binding["samples_per_ladder"]
    need(set(counts) == set(KEYS) and
         all(MIN_SAMPLES <= uint(count, "planned GET count") <= SLOT_LIMIT for count in counts.values()),
         "invalid six-key GET sample registration")
    need(set(ladder_counts) == set(map(str, d1.SIZES)) and
         all(MIN_SAMPLES <= uint(count, "planned ladder count") <= SLOT_LIMIT for count in ladder_counts.values()),
         "invalid ladder sample registration")
    native_root = process / "i5-native"
    directories = {path.name for path in native_root.glob("*") if path.is_dir()}
    ladder_dirs = {f"{size}-saturation-{level}" for size in d1.SIZES for level in LEVELS}
    keys = [key for key in KEYS if key in directories]
    need(directories == set(keys) | (directories & ladder_dirs) and keys == list(KEYS[:len(keys)]),
         "missing, extra or non-prefix GET key")
    need(end["status"] == "stopped" or tuple(keys) == KEYS, "incomplete GET group")
    cells, ladders, active = {}, {}, []
    observed_rungs = set()
    previous = 0
    for key in keys:
        size, load = key.split("-", 1)
        profile = dict(run_id=registration, seed=d1.SEED, payload_bytes=int(size), placement=placement)
        if size not in ladders:
            rate, ladder = saturation_report(evidence, profile, ladder_counts[size])
            ladder_end = 0
            for rung in ladder["rungs"]:
                name = f"{size}-saturation-{rung['workers']}"
                observed_rungs.add(name)
                level = evidence.read(f"i5-native/{name}/level.json")
                need(ladder_end <= bounded(level["started_ns"]) < bounded(level["ended_ns"]),
                     "stale GET ladder")
                measurement = evidence.read(f"i5-native/{name}/phase.json")["measurement"]
                started = bounded(measurement["clock"]["start_mono_ns"])
                drained = bounded(started + measurement["ledger"]["elapsed_ns"])
                need(level["started_ns"] <= started < drained <= level["ended_ns"],
                     "GET ladder phase outside its rung interval")
                ladder_end = level["ended_ns"]
                active.append((level["started_ns"], ladder_end))
            need(bounded(ladder["absolute_end_ns"]) <= ladder_end, "ladder drains after its terminal receipt")
            ladders[size] = rate, ladder_end
        rate, ladder_end = ladders[size]
        prefix = f"i5-native/{key}"
        admission = evidence.read(f"{prefix}/admission.json")
        phase = evidence.read(f"{prefix}/phase.json")
        cell = campaign["cells"][key]
        consumed_phase = next(name for name in (f"{prefix}/phase.json", f"{prefix}/phase.json.gz")
                              if name in evidence.files)
        same_fields(admission, {"binding": {
            "registration_sha256": pin, "d1_role": "L", "d1_reference": cell["reference"],
            "phase_sha256": manifest[consumed_phase],
        }}, "GET source or D1 L reference")
        paced = load in FRACTIONS
        get = phase_report(evidence, profile, load, counts[key], ACTIVE_LIMIT if paced else 1,
                           rate * FRACTIONS[load] if paced else None)
        start = bounded(get["clock_start_ns"])
        launched = bounded(phase["measurement"]["clock"]["bridge_before_ns"])
        drained = bounded(start + get["drained_elapsed_ns"])
        need(max(previous, ladder_end) <= start < drained, "GET time overlaps ladder or previous drain")
        if paced:
            thread = phase["measurement"]["timer"]["thread"]
            need(launched <= bounded(thread["entered_mono_ns"]) <= start <=
                 bounded(thread["stopped_mono_ns"]) <= drained, "R8 timer outside its own GET window")
        previous = drained
        active.append((start, drained))
        attempts = phase["measurement"]["ledger"]["attempts"]
        rows = ([row.get("source_id", row["id"]), start + row["scheduled_ns"], start + row["permit_ns"],
                 start + row["primary"]["reply_ns"], start + row["done_ns"], "ok"] for row in attempts)
        cells[key] = dict(get=get, get_phase_sha256=manifest[consumed_phase],
                          get_primary_sha256=_digest_rows(rows),
                          get_plan_sha256=phase["plan_sha256"], d1_reference=cell["reference"],
                          d1_p99_ns=cell["observed_p99_ns"], d1_rank=cell["rank"],
                          d1_samples=cell["candidate_samples"], withheld=list(cell["withheld"]),
                          local_p99_ns=None, budget_ns=None, margin_ns=None, verdict=None)
    ordered = sorted(active)
    need(all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:])), "native GET scopes overlap")
    need(end["status"] == "stopped" or directories & ladder_dirs == observed_rungs,
         "extraneous GET ladder rung")
    need(all(manifest[name] == pin for name, pin in evidence.files.items()), "native evidence changed")
    return cells, active


def inspect_binding(campaign_root, build_dir, process_root, *, registration_sha256, manifest_sha256):
    """Recount a preregistered D1 campaign and the sealed GET/R9 group from primary rows."""
    manifest = d1.read_pin(process_root / "manifest.json", manifest_sha256)
    need(inventory(process_root) == manifest, "incomplete or substituted process evidence")
    binding = d1.read_pin(process_root / "binding.json", registration_sha256)
    same_fields(binding, {"schema_version": 1, "scope": SCOPE, "release_eligible": False,
                          "operation": "get", "route": "owner", "candidate": "E"}, "binding registration")
    executable = digest(binding["executable_sha256"], "E executable")
    registration = digest(binding["r9_registration_sha256"], "R9 registration")
    campaign = _campaign(campaign_root, build_dir, binding)
    bounded, end, placement, validity = _clock(process_root, binding, executable)
    cells, get_active = _native(process_root, manifest, binding, registration_sha256, campaign,
                                bounded, placement, end)
    r9, probe_active, r9_primary = _probes(process_root, bounded, registration, end["finished_mono_ns"])
    need(all(get_end <= probe_start or probe_end <= get_start for get_start, get_end in get_active
             for probe_start, probe_end in probe_active), "native GET overlaps R9")
    windows = r9["windows"]
    complete = end["status"] == "complete"
    r9_complete = r9["complete"] and tuple(windows) == WINDOWS
    need(not complete or r9_complete, "incomplete R9 group")
    need(set(windows) <= {"idle", CANONICAL, *(f"read-{key}-on" for key in cells)},
         "R9 window without a GET cell")
    idle = windows.get("idle")
    canonical = windows.get(CANONICAL)
    need(idle is None or idle["loaded"] is False, "loaded R9 claimed as idle")
    need(canonical is None or canonical["loaded"] is True, "idle R9 claimed as canonical write")
    for key, cell in cells.items():
        loaded = windows.get(f"read-{key}-on")
        need(loaded is None or loaded["loaded"] is True, "idle R9 claimed as loaded")
        cell.update(r9_idle=idle, r9_loaded=loaded)
        cell["withheld"].append("observer_cost_not_admitted")
        if not complete:
            cell["withheld"].append("stopped_group")
        if idle is None or loaded is None:
            cell["withheld"].append("missing_r9_window")
    need(inventory(process_root) == manifest and d1.sha(process_root / "manifest.json") == manifest_sha256,
         "process evidence changed during replay")
    return dict(schema_version=1, scope=SCOPE, status=end["status"], reason=end["reason"],
                release_eligible=False, publishable=False, registration_sha256=registration,
                binding_sha256=registration_sha256,
                manifest_sha256=manifest_sha256, executable_sha256=executable, cells=cells,
                machine_id_sha256=binding["machine_id_sha256"], boot_id_sha256=binding["boot_id_sha256"],
                valid_from_ns=validity[0], expires_ns=validity[1],
                d1_source=campaign["source"], secondary_c1=campaign["secondary_c1"],
                interruption=r9.get("interruption"), r9_complete=r9_complete, r9_canonical=canonical,
                r9_primary_sha256=r9_primary)


def match_cycle(recount, cycle):
    """Compare two independently replayed views under the same model registration."""
    identity = ("registration_sha256", "executable_sha256", "machine_id_sha256", "boot_id_sha256",
                "status", "reason", "release_eligible", "valid_from_ns", "expires_ns")
    same_fields(cycle, {key: recount[key] for key in identity}, "virtual controller binding")
    same_fields(cycle, {"scope": "pilot", "route": "owner", "rtt_us": 200}, "virtual controller profile")
    cells = recount["cells"]
    need(cycle["cells"].keys() == cells.keys(), "virtual controller GET keys")

    def compare_r9(actual, expected):
        if expected is None:
            need(actual is None, "virtual controller R9 prefix")
        else:
            same_fields(actual, {"clock_start_ns": expected["start_ns"],
                                 **{key: expected[key] for key in ("first_ns", "last_ns", "p99_ns")}},
                        "virtual controller R9")

    compare_r9(cycle["r9_canonical"], recount["r9_canonical"])
    for key, cell in cells.items():
        other = cycle["cells"][key]
        fields = ("clock_start_ns", "drained_elapsed_ns", "p99_ns", "successful")
        same_fields(other["get"], {field: cell["get"][field] for field in fields}, "virtual controller GET")
        for field in ("r9_idle", "r9_loaded"):
            compare_r9(other[field], cell[field])


def match_primary(recount, raw):
    """Compare every common primary GET and R9 field from a verified complete clock receipt."""
    need(recount["status"] == raw["status"] == "complete", "complete primary reconciliation required")
    getters, probes = {}, {}
    for event in raw["events"]:
        label, _, stage = event["label"].partition("/")
        body = event["body"]
        if stage == "get" and label.startswith("read-"):
            key = label.removeprefix("read-")
            start = recount["cells"][key]["get"]["clock_start_ns"]
            end = event["end_ns"] - 1
            getters[key] = _digest_rows(row for row in body["attempts"] if start <= row[1] < end)
        if stage in grid.STAGES:
            window = label if label == "idle" else f"{label}-on"
            run = body["run"]
            need(str(run) not in probes, "duplicate virtual R9 run")
            probes[str(run)] = _digest_rows([
                [window, stage, run, body["loaded"], event["start_ns"], [body["drain"]["observed_ns"]] * 3],
                *body["probes"],
            ])
    need(getters == {key: cell["get_primary_sha256"] for key, cell in recount["cells"].items()},
         "virtual controller primary GET disagrees")
    need(probes == recount["r9_primary_sha256"], "virtual controller primary R9 disagrees")
