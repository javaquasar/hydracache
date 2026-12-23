"""Read the registered local profiles and retain their admitted ID timelines."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import tarfile

LOCAL = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LOCAL))
from control import blocks

REGISTRATIONS = (
    (163, "registration-primary.json", "runs"),
    (163, "registration-supplement.json", "runs"),
    (164, "registration.json", "runs"),
    (165, "registration.json", "runs"),
    (170, "registration.json", "runs"),
    (170, "registration-cal-01.json", "calibration"),
)
CHECKS_PINS = {
    163: "c9e3da0790b2bd7a1296c5a60c775b2f39cb2c80666ffb49549eebf8ac43d120",
    164: "05a2b089173c8413837aab4ad26063de8cb168d455a2ba917068e085ca2bd65a",
    165: "3f80d908b9c24c330878972c7f4d82c148065153ee0b6907afe39af11c413647",
    170: "7458f0e9ba38a621db91eb0ee0b0cb4061ec8e54890a4443ba7b5ab0aff16abb",
}
EXPECTED = {"U": 4, "V-plain": 2, "V-probe": 2, "R100": 4, "R50": 4,
            "C1": 4, "C2": 4, "P-base": 1, "P-off": 4, "P-on": 4, "CAL": 1}
BASE_RATE = 1745.185762579507
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"
ROLES = ("follower_0", "follower_1", "leader_2")
PHASES = ("warmup", "measurement")
need = blocks.require


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def group(section, case, registration):
    if section == 163:
        if registration == "registration-primary.json":
            return "U"
        return "V-probe" if case["probe"] else "V-plain"
    if section == 164:
        return "R" + str(case["rate_percent"])
    if section == 165:
        return "C" + str(case["connections_per_slot"])
    return {"baseline": "P-base", "off_off": "P-off", "off_on": "P-on", "smoke_on": "CAL"}[case["mode"]]


def catalog(root):
    counts = dict.fromkeys(EXPECTED, 0)
    seen = set()
    for sec, name, folder in REGISTRATIONS:
        docs = root / f"docs/testing/imap/0.75/od7-local-{sec}"
        data = root / f"target/od7-pipeline-075/section-{sec}"
        need(sha(docs / "checks.json") == CHECKS_PINS[sec], "historical checks pin")
        checks = read(docs / "checks.json")
        path = data / name
        digest = sha(path)
        key = "short" if folder == "calibration" else "registered"
        expected = checks[key] if sec == 170 else checks["registration_sha256"][name]
        need(digest == expected, "registration pin")
        document = read(path)
        need(document["map_sha256"] == MAP and document["leader"] == 2 and
             document["qualification"] is False, "registered scope")
        for spec in document["cases"]:
            tag = spec["tag"]
            need(tag not in seen and blocks.TAG.fullmatch(tag), "duplicate or invalid tag")
            seen.add(tag)
            mode = group(sec, spec, name)
            counts[mode] += 1
            cases = checks.get("trials", [])
            expected_archive = next((x["sha256"] for x in cases if x["tag"] == tag), None)
            if sec == 170:
                expected_archive = checks["calibration_archive"] if mode == "CAL" else checks["full_archives"].get(tag)
            need(bool(expected_archive) == (mode != "P-on"), "run inventory")
            yield dict(tag=tag, section=sec, profile=mode, order=spec["order"], archive_sha256=expected_archive,
                       registration_sha256=digest, rate_hz=spec.get("rate", BASE_RATE),
                       width=spec.get("connections_per_slot",1), probe=spec.get("probe", False),
                       **{attr: spec.get(attr, document.get(attr)) for attr in
                          ("build", "server_sha256", "harness_sha256")}), data/folder
    need(counts == EXPECTED, "registration counts")


def archive(case, folder):
    tag = case["tag"]
    package = folder / (tag + ".tar.gz")
    sidecar = folder / (tag + ".json")
    if case["profile"] == "P-on":
        need(not package.exists() and not sidecar.exists(), "an unissued position has an archive")
        return [], None, "unissued"
    digest, receipt, docs = blocks.archive(folder, tag)
    need(digest == case["archive_sha256"], "archive differs from historical inventory")
    for key in ("build", "server_sha256", "harness_sha256", "order"):
        need(receipt[key] == case[key], "archive " + key)
    need(receipt.get("registration_sha256",case["registration_sha256"]) == case["registration_sha256"] and
         receipt["mode"] == "legacy" and receipt["mask"] == "off", "run mode mismatch")
    verdict = docs["evidence/verdict.json"]
    raw = sorted((name, val) for name, val in docs.items() if blocks.BLOCK.fullmatch(name))
    need(len(raw) == verdict["attempted_blocks"] <= len(case["order"]) == verdict["planned_blocks"],
         "block inventory")
    if not raw:
        need(tag == "p04-off-off" and not verdict["passed"], "unexpected startup refusal")
        return [], None, "startup_stop"
    projected = {}
    with tarfile.open(package, "r|gz") as tar:
        for member in tar:
            if member.name in ("config.json", "evidence/run.json", "reference.json", "evidence/plan.json",
                               "evidence/preload.json"):
                with tar.extractfile(member) as inp:
                    projected[member.name] = json.load(inp)
            if member.name == "control/scheduler-163.json":
                projected["probe"] = True
    cfg, run, ref, plan = (projected[k] for k in ("config.json", "evidence/run.json",
                                                   "reference.json", "evidence/plan.json"))
    need(projected.get("probe",False) == case["probe"] and
         cfg["kind"] == run["kind"] == "owner_get" and
         cfg["quickack_variant"] == run["quickack_variant"] == "E" and
         cfg["network"] == {"kind": "local_loopback"} and
         cfg["observation_sensors"] == run["observation_sensors"] == "off" and
         cfg["arm_a"] == cfg["arm_b"] == {"generator": "linux", "marked": False} and
         cfg["order"] == run["order"] == case["order"] and run["rate"] == case["rate_hz"] and
         run["paced_in_flight_limit"] == 1024 and run["payload_bytes"] == 128 and
         projected["evidence/preload.json"]["value_sha256"] == VALUE and ref["leader_slot"] == 2 and
         ref["map_sha256"] == run["map_sha256"] == MAP and
         run.get("connections_per_slot",1) == case["width"],"fixture profile mismatch")
    slots = plan["slots"]
    require_count = 1024 if case["profile"]=="CAL" else 12288
    need(len(slots) == run["operations_per_block"] == require_count and
         all(r["id"] == i and r["owner"] == r["endpoint"] in range(3) and r["operation"] == "get"
             for i,r in enumerate(slots)), "unexpected owner plan")
    expected = 271 if case["profile"]=="CAL" else 1024
    need(run["warmup_operations"] == expected, "warmup census")
    for index, (name, b) in enumerate(raw):
        need(name == f"evidence/block-{index:03d}.json" and b["index"] == index and
             b["arm"] == case["order"][index] and b["generator"] == "linux" and
             not b["marked"] and (b["passed"] or index==len(raw)-1), "block order or scope")
    need(bool(verdict["passed"]) == (len(raw) == len(case["order"]) and all(b["passed"] for _,b in raw)),
         "run completion")
    return [b for _,b in raw], slots, "completed" if verdict["passed"] else "stopped"


@dataclass(frozen=True, slots=True)
class Call:
    ident: int
    slot: int
    admit: int
    worker: int
    start: int
    reply: int
    done: int
    reap: int


def phase_calls(unit, plan, planned, case):
    raw = unit["phase"]
    end, elapsed = unit["window_end_ns"], raw["elapsed_ns"]
    need(type(end) is int and type(elapsed) is int and 0 < end <= elapsed, "phase horizon")
    attempts = blocks.unique(raw["attempts"], "id")
    releases = blocks.unique(unit["releases"], "id")
    reaps = blocks.unique(unit["reaps"], "id")
    fail = raw["first_failure_id"]
    n = planned if fail is None else fail
    need(raw["planned"] == planned and planned <= len(plan) and 0 < n <= planned and
         attempts.keys() == releases.keys() and set(attempts) == set(range(n + (fail is not None))) and
         set(reaps) == set(range(n)), "phase ID census")
    if fail is not None:
        refusal = attempts[fail]
        need(not unit["passed"] and refusal["permit_ns"] is None and
             refusal["issue"] == {"kind": "in_flight_limit", "limit": 1024}, "phase refusal")
    else:
        need(unit["passed"], "phase missing refusal")
    bridge = blocks.clock_bridge(unit["clock"],releases)
    need(max((r["producer_release_ns"]-r["ticket_receive_ns"] for r in releases.values()),
             default=0) <= bridge["origin_right_ns"], "phase clock")
    depth, _, _ = blocks.queue_events(attempts,releases,reaps,end,unit["active_at_window_end"],raw["peak_active"])
    calls = []
    lane_positions = [0,0,0]
    for ident,row in attempts.items():
        due=round(ident / case["rate_hz"] * 1_000_000_000)
        need(abs(due-row["scheduled_ns"])<=1 and
             row["scheduled_ns"] == releases[ident]["deadline_mono_ns"]-unit["clock"]["start_mono_ns"],
             "request schedule")
    for ident in range(n):
        op = attempts[ident]
        slot = op["owner_slot"]
        need(slot == plan[ident]["owner"] and op["observed_value_sha256"]==VALUE, "call route or value")
        if case["section"]==165:
            need(op["connection_lane"]==lane_positions[slot] % case["width"],"connection lane")
        lane_positions[slot]+=1
        witness = blocks.operation(op,releases[ident],reaps[ident],depth[ident],None)
        need(witness is not None and witness["permit_ns"] <= end and witness["reap_ns"] <= elapsed,
             "missing accepted call or reap")
        calls.append(Call(ident,witness["slot"],witness["permit_ns"],witness["worker_start_ns"],
                          witness["start_ns"],witness["reply_ns"],witness["done_ns"],witness["reap_ns"]))
    return calls, end, elapsed, fail
