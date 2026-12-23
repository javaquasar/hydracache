"""Validate the clean C1 build and rehearse its admission without issuing requests."""
from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local180"))
import c1_contract as plan
from c1_replay import projected
import c1_build as build

CASES = {name: "imap_od7::h4_ax42::local_c1_182::" + name for name in build.CASES}
ICS = ("stamp", "position", "phase", "plan_sha256", "before", "after", "completed", "reserved_end", "error")
COUNTS = [65536, 65536, 22020, 22020, 21768, 21768]
RANKS = [(99 * n + 99) // 100 for n in COUNTS]
SHA256 = set("0123456789abcdef")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(text):
    return isinstance(text, str) and len(text) == 64 and set(text) <= SHA256


def load(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 16 * plan.MIB,
            "missing or excessive JSON input")
    return json.loads(path.read_bytes(), object_pairs_hook=plan.unique)


def build_registration(directory, compile_only=False):
    assembly = load(directory / "assembly.json")
    binaries = load(directory / "build.json")
    build_seal = build.sha(directory / "build.json")
    require(binaries["assembly_sha256"] == build.sha(directory / "assembly.json"), "build chain")
    require(build.sha(build.SOURCE) == build.SOURCE_SHA == assembly["source_sha256"]
            and build.sha(build.PLACEMENT) == build.PLACEMENT_SHA == assembly["placement_sha256"],
            "sealed source or placement differs")
    changed = {"imap_od7_ax42.rs", "imap_od7_fixed_owners.rs", "c1_clean.rs", "c1_inputs.json","c1_bundle.rs"}
    entry = "crates/hydracache-server/tests/hc2_daemon_process.rs"
    require(set(assembly["changed"]) == {str(build.SUPPORT / n).replace("\\","/") for n in changed} | {entry},
            "overlay scope")
    composed = directory / "composed"
    require({p.name for p in composed.iterdir()} == changed | {"c1_build.py", Path(entry).name}
            and all(p.is_file() and not p.is_symlink() for p in composed.iterdir()), "overlay roster")
    for path, digest_ in assembly["changed"].items():
        require(build.sha(composed / Path(path).name) == digest_, "overlay digest")
    require(build.sha(composed / "c1_build.py") == assembly["installer_sha256"]
            == build.sha(HERE / "c1_build.py")
            and all(build.sha(composed / n) == build.sha(HERE / n)
                    for n in ("c1_clean.rs","c1_bundle.rs")), "changed recipe")
    with tarfile.open(build.SOURCE) as src:
        declared = {m.name for m in src if m.isfile()}
        mapped = {str(build.SUPPORT / n).replace("\\", "/") for n in build.PINNED_RUNTIME}
        sdk = {path for path in declared if path.startswith("crates/hydracache-client-hc2/")}
        require(len(declared) == assembly["source_files"] == 1040 and sdk
                and sdk == set(assembly["unchanged_sdk"])
                and mapped == set(assembly["unchanged_runtime"]), "input coverage")
        tokens = assembly["unchanged_sdk"] | assembly["unchanged_runtime"] | {"Cargo.lock":assembly["lock_sha256"]}
        for path, digest_ in tokens.items():
            require(sha256(src.extractfile(path).read()).hexdigest() == digest_, "pinned runtime or SDK")
        before = src.extractfile(entry).read().decode().replace("\r\n","\n")
        after = (composed / Path(entry).name).read_text(encoding="utf-8")
        require(before.replace('Path::new(env!("CARGO_BIN_EXE_hydracache-server"))', "c1_bundle::daemon()")
                .replace("fn daemon_command(", '#[path = "support/c1_bundle.rs"]\nmod c1_bundle;\n\nfn daemon_command(')
                == after and after.count("c1_bundle::daemon()") == 3, "portable daemon launchers")
    owner_support = (composed / "imap_od7_fixed_owners.rs").read_text(encoding="utf-8")
    harness_support = (composed / "imap_od7_ax42.rs").read_text(encoding="utf-8")
    require("binary(crate::c1_bundle::daemon())?" in owner_support
            and "crate::c1_bundle::bind().expect" in harness_support
            and "cfg.kind == Kind::OwnerGet && cfg.payload_bytes.is_none()" in harness_support
            and "ax42_read_trace: trace_root.map(Path::to_owned)" in harness_support,
            "fixture package provenance or no-trace route")
    with tarfile.open(build.PLACEMENT) as source:
        placement = json.load(source.extractfile("evidence/plan.json"))["placement"]
        roster = json.load(source.extractfile("evidence/owners-reference.json"))["reference"]["roster"]
        require(load(composed / "c1_inputs.json") == dict(placement=placement, roster=roster), "owners input")
    require(set(binaries["binaries"]) == {"harness", "daemon"}
            and binaries["cases"] == CASES, "test selection")
    require("--offline" in binaries["cargo"] and "--locked" in binaries["cargo"]
            and "--no-run" in binaries["cargo"], "build recipe")
    for binary, tokens in binaries["binaries"].items():
        file = directory / binary
        require(file.is_file() and not file.is_symlink() and file.stat().st_size == tokens["bytes"]
                and build.sha(file) == tokens["sha256"], "binary digest")
        with file.open("rb") as stream:
            require(stream.read(4) == b"\x7fELF", "binary format")
    require((directory / "toolchain.log").read_text().startswith("rustc 1.94.0 "), "toolchain")
    if compile_only:
        return dict(schema="od7-c1-4096-compile/v1",build_sha256=build_seal,source=build.SOURCE_SHA,
                    binaries=binaries["binaries"], issued_gets=0, execution_authorized=False,
                    runtime_verified=False)
    tested = load(directory / "outcomes.json")
    require(tested["build_sha256"] == build_seal and tested["outcomes"] == dict.fromkeys(CASES, 0)
            and tested["issued_gets"] == 0, "test outcome binding")
    for name in CASES:
        require("test result: ok. 1 passed" in (directory/(name+".log")).read_text(), name)

    export = directory / "export"
    expected = {"plans.json","legacy128.json","refusals.json","bundle.json"}
    require({p.name for p in export.iterdir()} == expected == set(tested["exports"])
            and all(build.sha(export / n) == h for n,h in tested["exports"].items()), "export coverage")
    require(load(export / "bundle.json") ==
            dict(daemon_sha256=binaries["binaries"]["daemon"]["sha256"],relative_path="daemon",
                 checked_without_child=True,issued_gets=0), "native sibling ELF")
    native = load(export / "plans.json")
    prior, positions, phases, _ = plan.source()
    require(native["planned"] == [100472,1581056] and native["blocks"] == 104
            and native["issued"] == 0 and not native["admitted"] and len(native["phases"]) == 208
            and native["transport"] == "native SDK", "native roster")
    expected = [dict(position=p["position"], policy=p["policy"], order=p["order"], phase_count=2*p["block_count"])
                for p in positions]
    require(native["proposals"] == expected, "native position order")
    for row, wanted in zip(native["phases"], (r for p in positions for r in phases[p["position"]]), strict=True):
        require((row["position"],row["part"],row["label"],row["count"],row["plan"],row["payload_bytes"],row["value_sha256"])
                == (wanted["position"],wanted["part"],wanted["label"],wanted["get_count"],
                    wanted["plan_sha256"],4096,plan.VALUE_DIGEST.hex()), "native phase identity")
        require([row["contract"][k + "_sha256"] for k in ("ordered_keys","ordered_endpoints","schedule")]
                == [wanted[k + "_sha256"] for k in ("keys","endpoints","schedule")], "native phase contracts")
    legacy = load(export / "legacy128.json")
    planner = prior.frozen_planner()
    original_place, ports, _ = planner.reference_placement(planner.REFERENCE)
    slots, endpoints = planner.original_workload(original_place, ports)
    legacy_plan, _ = planner.plan_for(original_place, planner.keys_for(128), slots, endpoints, 128, 271)
    expected_value = sha256((75007).to_bytes(8, "big") + bytes(120)).hexdigest()
    require([legacy[k] for k in ("rows","size","native_plan_sha256","value_sha256","issued_gets")]
            == [271,128,legacy_plan,expected_value,0], "legacy 128 B")
    refused = load(export / "refusals.json")
    require(refused["issued_gets"] == 0 and len(set(refused["rejected"])) == 13
            and "stop_before_phase" in refused["rejected"], "native refusal cases")
    return dict(schema="od7-c1-4096-preissue/v1",source=build.SOURCE_SHA,build_sha256=tested["build_sha256"],
                binaries=binaries["binaries"], plans_sha256=tested["exports"]["plans.json"],
                phase_inputs=plan.INPUTS, phase_reader_sha256=build.sha(Path(__file__)),
                map_sha256=plan.MAP,value_sha256=plan.VALUE_DIGEST.hex(),
                positions=expected, total_plan_phases=208, planned_counts=native["planned"],
                warmup_and_measurement_sensors="off", sdk="S2 native Hc2Client",
                actual_issue_receipts=0, issued_gets=0, execution_authorized=False,
                qualification=False, legacy128_rows=271, native_refusals=len(refused["rejected"]))


def integer(value, message, low=0):
    require(type(value) is int and value >= low, message)


def boundary(edge):
    require(set(edge) == {"generation", "calls", "time_ns"}, "boundary fields")
    for label in ("generation", "calls"):
        require(isinstance(edge[label],list) and len(edge[label]) == 3, label)
        for value in edge[label]:
            integer(value,label,1 if label=="generation" else 0)
    integer(edge["time_ns"],"boundary time")


def admitted_phase(expected, receipt, prior, expected_stamp):
    require(set(receipt) == set(ICS) and receipt["phase"] == expected["part"]
            and receipt["position"] == expected["position"]
            and receipt["plan_sha256"] == expected["plan_sha256"]
            and receipt["stamp"] == expected_stamp, "phase identity")
    before, after = receipt["before"], receipt["after"]
    boundary(before)
    boundary(after)
    require(before["generation"] == after["generation"], "changed member generation")
    require(prior is None or before == prior, "inter-phase generation, counter or clock continuity")
    integer(receipt["completed"], "completed")
    require(receipt["error"] is None and receipt["completed"] == expected["get_count"], "technical stop")
    deltas = [end - start for start,end in zip(before["calls"],after["calls"],strict=True)]
    require(deltas == expected["slot_counts"] and sum(deltas) == receipt["completed"], "phase request counters")
    require(before["time_ns"] < after["time_ns"], "phase clock")
    integer(receipt["reserved_end"], "protected floor", plan.FLOOR)
    return after


def passes_aa(a, b):
    require(set(a) == set(b) == {"p99", "counts", "ranks"}, "A/A fields")
    require(a["counts"] == b["counts"] == COUNTS and a["ranks"] == b["ranks"] == RANKS
            and len(a["p99"]) == len(b["p99"]) == 6, "A/A populations")
    for point in a["p99"] + b["p99"]:
        integer(point,"p99 latency",1)
    return all(20 * abs(y - x) <= x for x,y in zip(a["p99"],b["p99"],strict=True))


@dataclass
class Gate:
    """Offline controller checks on normalized receipts. This object cannot issue a request."""
    roster: list
    phase_roster: dict
    stamp: str
    failed: bool = False
    forecast_result: dict | None = None
    index: int = 0
    passed_b: int = 0
    passed_e: int = 0
    blocked_b: bool = False
    blocked_e: bool = False

    def __post_init__(self):
        require(digest(self.stamp), "registration stamp")

    def calibrate(self, resources):
        require(not self.failed and self.index == 2 and self.forecast_result is None, "forecast boundary")
        try:
            budget, reason = forecast(resources)
            require(reason is None, reason)
        except (ValueError, TypeError, KeyError):
            self.failed = True
            raise
        self.forecast_result = budget

    def next(self):
        while self.index < len(self.roster):
            target = self.roster[self.index]
            kind, policy = target["stage"],target["policy"]
            blocked = self.blocked_b if policy == "B" else self.blocked_e
            may_continue = not self.failed and (kind == "cal" or self.forecast_result is not None)
            if not may_continue or (kind == "pair" and (self.passed_b,self.passed_e) != (4,4)):
                return None
            if kind == "aa" and blocked:
                self.index += 1
                continue
            return target
        return None

    def accept(self, expected, receipts, stats=None):
        try:
            require(self.next() is not None and self.next() == expected, "position not admitted")
            known = self.phase_roster[expected["position"]]
            require(len(receipts) == len(known) == 2*expected["block_count"], "missing phase")
            require(all(row["position"] == expected["position"] for row in known), "unexpected position")
            prior = None
            for phase,item in zip(known,receipts,strict=True):
                prior = admitted_phase(phase,item,prior,self.stamp)
            if expected["stage"] == "aa":
                require(isinstance(stats,(tuple,list)) and len(stats) == 2, "missing A/A populations")
                passed = passes_aa(*stats)
                if expected["policy"] == "B":
                    self.passed_b += int(passed)
                    self.blocked_b = not passed
                else:
                    self.passed_e += int(passed)
                    self.blocked_e = not passed
        except (ValueError, TypeError, KeyError):
            self.failed = True
            raise
        self.index += 1


def frozen_gate(stamp):
    _, roster, phases, slots = plan.source()
    totals = {}
    for count in {phase["get_count"] for rows in phases.values() for phase in rows}:
        counts = Counter(row["endpoint"] for row in slots[:count])
        totals[count] = [counts[slot] for slot in range(3)]
    return Gate(roster, {p:[dict(row,slot_counts=totals[row["get_count"]]) for row in v]
                         for p,v in phases.items()}, stamp)


def forecast(calibrations):
    require(len(calibrations) == 2 and all(len(item) == 8 for item in calibrations), "incomplete calibration")
    for rows in calibrations:
        previous = -1
        for row in rows:
            require(set(row) == {"ended_ns","drain_ns","raw_bytes","refusals","model_resources"},
                    "calibration receipt fields")
            for name in ("ended_ns","drain_ns","raw_bytes","refusals"):
                integer(row[name],name,1 if name in ("ended_ns","raw_bytes") else 0)
            require(previous < row["ended_ns"] and row["drain_ns"] <= row["ended_ns"], "calibration time")
            previous = row["ended_ns"]
    return projected(calibrations)


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--build", type=Path, required=True)
    cli.add_argument("--register", type=Path, required=True)
    cli.add_argument("--compile-only", action="store_true")
    opts = cli.parse_args()
    require(opts.register.resolve().is_relative_to(build.BRANCH), "registration output scope")
    build.save(opts.register, build_registration(opts.build, opts.compile_only))
