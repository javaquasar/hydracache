"""Read-only validation of one sealed §177c full position before confirmation."""

from collections import defaultdict
from dataclasses import asdict
import json
from pathlib import Path
import re
import struct
import tarfile
import zlib

from c4_177 import matrix
from c4_177.check_block import check_block, check_boundary, check_s2
from c4_177a import edges, independent as raw, netns, placement, witness
from c4_177b.reader import check_export


ROWS = {row.attempt_id: row for row in matrix.roster() if row.phase == "full"}
PORTS = [18525, 26211, 24747]
RUNTIME = "s2-c4-full"
SCOPE = "external_full_controller"
PHASES = ("warmup", "measurement")
HEX = re.compile(r"[a-f0-9]{64}")
MIB = 1 << 20
MINIMUM_SPACE = 2592 * MIB
CONTROLLER_LIMIT_NS = 360_000_000_000
ROLES = ("F0", "F1", "L2")
GETS_PER_ARM = 49_152
need = raw.need
read = raw.read


def check_request(source, request, folder):
    name = request["attempt_id"]
    need(name in ROWS and source.name == folder.name == name, "only the eight ordered full positions can be checked")
    row = ROWS[name]
    expected = matrix.expected_inputs(row)
    del expected["row"]
    need(raw.canonical(expected) == raw.canonical(request["configuration"])
         and raw.canonical(asdict(row)) == raw.canonical(request["row"]),
         "request configuration or full workload differs")
    need(request["runtime"] == RUNTIME and request["profile"] == "P" and request["stop_at"] == "never"
         and request["network_evidence"] == "private_lo_tc" and request["local_only"] is False
         and request["stand_authorized"] is True and request["qualification"] is False,
         "unexpected full-series request scope")
    need(request["key"] == raw.digest(raw.canonical({k: v for k, v in request.items() if k != "key"}))
         and HEX.fullmatch(request["native_sha256"]), "invalid canonical key or native contract hash")
    sha = raw.digest(raw.canonical(request))
    reserve = read(folder / "reservation.json")
    previous = reserve["previous_confirmation_sha256"]
    ordinal = row.ordinal - 4
    need(reserve["attempt_id"] == name and reserve["key"] == request["key"]
         and type(reserve["ordinal"]) is int and reserve["ordinal"] == ordinal
         and reserve["request_sha256"] == sha and HEX.fullmatch(reserve["registry_sha256"])
         and (previous is None if ordinal == 0 else
              isinstance(previous, str) and HEX.fullmatch(previous)),
         "reservation is not bound to the full request")
    need(raw.canonical(read(source / "reserved.json")) == raw.canonical(request), "primary reservation differs")
    return row, sha


def check_maps(evidence, plan, order):
    paths = [evidence / f"owners-{label}.json" for label in ("initial", "preload", "settled")]
    for index in range(len(order)):
        block = evidence / f"block-{index:03d}"
        for label in ("initial", "preload"):
            name = f"owners-{label}.json"
            need(raw.sha(block / name) == raw.sha(evidence / name), "copied owner startup differs")
        paths.extend(block / f"owners-{label}.json" for label in ("before", "before-issue", "after"))
    owners = read(paths[0])["Ok"]["observation"]["owners"]
    ref = dict(map_sha256=matrix.MAP, leader_slot=2, owners=owners)
    prev = [0, 0, 0]
    for path in paths:
        record = read(path)
        sequence = check_boundary(record, plan, ref)
        for page in record["Ok"]["observation"]["pages"]:
            ages = page["page_ages_ms"]
            need(type(page["conflicts"]) is int and page["conflicts"] == 0,
                 f"{path.name}: owner pagination retried")
            need(len(ages) == 5 and all(type(age) is int and 0 <= age <= 3000 for age in ages),
                 f"{path.name}: incomplete or stale owner pagination")
        need(all(type(b) is int and 0 < b and a <= b for a, b in zip(prev, sequence, strict=True)),
             f"{path.name}: owner sequence regressed")
        prev = sequence
    return len(paths)


def check_resources(evidence, grid, windows, pids, ports):
    record = read(evidence / "netns.json")
    namespace = record["private_inode"]
    need(record["scope"] == SCOPE and record["local_only"] is False and record["stand_authorized"] is True
         and ("qualification" not in record or record["qualification"] is False)
         and record["processes"] == {side: [[pid, namespace] for pid in pids] for side in ("before", "after")}
         and record["setup"]["private_inode"] == namespace
         and record["setup"]["parent_inode"] == record["parent_inode"],
         "private namespace does not match the full scope and all four S2 processes")
    observation = read(evidence / "resources.json")
    samples = observation["samples"]
    threshold = raw.counter(observation["required"])
    need(observation["network"] == "loopback" and observation["isolated"] is True
         and observation["measured_r9"] is False and observation["counter_source"] == "thread-self/net/dev"
         and observation["counter_inode"] == namespace and observation["pid"] == pids[0]
         and observation["handshakes"] == 2 and threshold >= MINIMUM_SPACE and len(samples) >= 2,
         "invalid space, placement or namespace counter source")
    need(observation["fields"] == ["begin_ns", "end_ns", "tx_packets", "tx_bytes", "scratch_free", "export_free"]
         and all(len(s) == 6 and all(type(v) is int and v >= 0 for v in s)
                 and s[0] <= s[1] and min(s[4:]) >= threshold for s in samples)
         and all(a[1] <= b[0] and a[2] <= b[2] and a[3] <= b[3] for a, b in zip(samples, samples[1:]))
         and samples[0][1] <= grid["admitted_mono_ns"] and grid["post_mono_ns"] <= samples[-1][0],
         "space or namespace sample coverage lost before issue or during drain")
    binary_space = observation["binary_space"]
    need(len(binary_space) == len(samples) and
         all(len(b) == 3 and all(type(v) is int for v in b)
             and s[0] == b[0] <= b[1] <= s[1] and b[2] >= 64 * MIB
             for b, s in zip(binary_space, samples)),
         "binary volume reserve or observation coverage lost")
    span = samples[-1][1] - samples[0][0]
    need(0 < span < CONTROLLER_LIMIT_NS, "controller duration exceeds the full-position deadline")
    for lo, hi in windows:
        inside = [s for s in samples if lo <= s[0] and s[1] <= hi]
        need(len(inside) >= 2 and all(inside[-1][i] > inside[0][i] for i in (2, 3)),
             "no observed loopback packet and byte growth inside the issue window")
    tc = netns.verify(record["setup"], record["samples"], windows, ports)
    return tc, dict(minimum_free_bytes=min(min(s[4:]) for s in samples), required_bytes=threshold,
                    samples=len(samples), binary_free_bytes=min(s[2] for s in binary_space),
                    control_span_ns=span)


def collect_gets(samples, arm, data):
    """Use every measured ID, including GETs that finish after issuance ends."""
    for attempt in data["phase"]["attempts"]:
        primary = attempt["primary"]
        record = (primary["reply_ns"] - attempt["scheduled_ns"],
                  primary["reply_ns"] - primary["start_ns"],
                  attempt["done_ns"] > data["window_end_ns"])
        need(record[0] >= record[1] > 0, "invalid response timing")
        samples[arm, "all"].append(record)
        samples[arm, ROLES[attempt["owner_slot"]]].append(record)


def get_metrics(position, samples):
    ranks, drain = [], {arm: {} for arm in "AB"}
    for arm in "AB":
        need(len(samples[arm, "all"]) == GETS_PER_ARM, "incorrect full GET denominator")
        for role in ("all", *ROLES):
            values = samples[arm, role]
            need(bool(values), "empty full-path GET role")
            schedule, sdk, after = zip(*values)
            count = len(values)
            rank = (99 * count + 99) // 100
            ranks.append(dict(position=position, arm=arm, role=role, count=count, rank=rank,
                              schedule_ns=sorted(schedule)[rank-1], sdk_ns=sorted(sdk)[rank-1],
                              sdk_ge_1200us=sum(latency >= 1_200_000 for latency in sdk)))
            drain[arm][role] = dict(count=count, completed_after_window=sum(after))
    return ranks, drain


def check_primary(source, request, row, request_sha):
    evidence = source / "evidence"
    need(not (evidence / "final-sample-error.json").exists(), "final resource sampling failed")
    issue = read(evidence / "issue-consumed.json")
    need(issue == dict(issue_sha256=request_sha, key=request["key"], profile="P", position=row.attempt_id,
                       runtime=RUNTIME, stand_authorized=True), "native consumption differs from reservation")
    expected = {f"block-{i:03d}" for i in range(len(row.order))}
    need({p.name for p in evidence.glob("block-*")} == expected, "missing or extra block")
    initial_s2 = read(evidence / "s2-admission.json")
    processes = check_s2(initial_s2)
    s2 = initial_s2["Ok"]
    s2_files = {"roster.json": s2["roster"], **s2["proofs"]}
    need({p.name for p in (source / "s2").iterdir()} == set(s2_files)
         and all(read(source / "s2" / name) == value for name, value in s2_files.items()),
         "S2 on-disk proof mismatch")
    pids = [p["pid"] for p in processes]
    starts = {m["pid"]: m["start"] for m in s2["roster"]["members"]}
    closure = read(evidence / "closed.json")
    hz = raw.counter(closure["clock_ticks"])
    need(hz > 0 and closure == dict(blocks=len(row.order), clock_ticks=hz, order=row.order, passed=True,
                                    network="loopback", qualification=False, position=row.attempt_id),
         "invalid native closure or clock")
    first = evidence / "block-000"
    plan = read(first / "plan.json")
    ports = read(first / "local.json")["roster"]["ports"][:3]
    need(ports == PORTS and read(evidence / "preload.json") == {"Ok": 271}, "member ports or preload differ")
    map_checks = check_maps(evidence, plan, row.order)
    phases, windows, contracts = [], [], []
    previous_ack = {}
    measured = defaultdict(list)
    for index, arm in enumerate(row.order):
        block = evidence / f"block-{index:03d}"
        local = read(block / "local.json")
        need(local["clk_tck"] == hz and local["position"] == row.attempt_id and local["order"] == row.order
             and read(block / "s2-admission.json") == initial_s2, "wrong clock, order, position or S2 identity")
        check_block(block, row.policy, row.payload_bytes, row.warmup_operations,
                    row.operations_per_block, index, previous_ack)
        contracts.extend(read(block / "contracts-before.json"))
        marker = dict(epoch=index+1, unchanged=True, expected_total_file_bytes=[0]*3,
                      receipts=[dict(written=0, dropped=0, total_file_bytes=0)]*3)
        need(read(block / "sensors-off.json") == marker, "server observation was not off")
        for phase in PHASES:
            need(read(block / f"gate-{phase}.json") == dict(key=request["key"], block=index, phase=phase, proceed=True),
                 "phase gate is missing or bound to another key")
            data = read(block / f"{phase}.json")
            planned = row.warmup_operations if phase == "warmup" else row.operations_per_block
            need(data["phase"]["planned"] == planned, "phase GET population differs")
            procs, margins, per_proc, window = raw.inspect_cpu(data, hz, processes, starts, strict=True)
            phases.append(dict(index=index, arm=arm, phase=phase, count=planned, strict=True,
                               margins_ns=margins, per_process_margins_ns=per_proc, processes=procs))
            if phase == "measurement":
                windows.append(window)
                collect_gets(measured, arm, data)
    native = dict(contracts=contracts, local_plan_only=True, map_sha256=matrix.MAP,
                  warmup=raw.sha(first / "warmup-plan.json"), measurement=raw.sha(first / "plan.json"),
                  payload_bytes=row.payload_bytes, policy=row.policy, position=row.attempt_id,
                  qualification=False, stand_authorized=False)
    native_bytes = json.dumps(native, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    need(raw.digest(native_bytes) == request["native_sha256"], "raw block contracts differ from the sealed native plan")
    checked = edges.verify(row, source)
    grid = placement.verify(row, source)
    traffic, space = check_resources(evidence, grid, windows, pids, ports)
    ranks, drain = get_metrics(row.attempt_id, measured)
    return dict(attempt_id=row.attempt_id, key=request["key"], confirmed_phases=len(phases), clk_tck=hz,
                phases=phases, s2_id=s2["roster"]["id"], network=traffic, grid=grid, space=space,
                map_observations=map_checks, measured_arms=checked["measured_arms"], ranks=ranks, drain=drain)


def check(source: Path, request: dict, folder: Path, response: dict) -> dict:
    """Verify one full response and its retained raw evidence without reading a confirmation."""
    source, folder = Path(source).absolute(), Path(folder).absolute()
    try:
        need(source.resolve() == source and folder.resolve() == folder, "redirected source or reservation")
        row, request_sha = check_request(source, request, folder)
        exported = check_export(source, request, folder, response, request_sha)
        result = check_primary(source, request, row, request_sha)
        model = witness.verify(row, source, read(folder / "export/model.json"))
        return result | dict(passed=True, export=exported, model=model, local_only=False,
                             stand_authorized=True, qualification=False)
    except (OSError, KeyError, TypeError, IndexError, struct.error, tarfile.TarError, zlib.error) as error:
        raise ValueError(f"{source.name}: incomplete or invalid full evidence: {error}") from error
