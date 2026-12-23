"""Read the §184 clean C1 v2 receipts offline, with explicit capture provenance."""
from argparse import ArgumentParser
from collections import Counter
import gzip
from hashlib import file_digest, sha256
import io
import json
from pathlib import Path, PurePosixPath
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
ROOT = REPO / "target/od7-pipeline-075"
OLD = ROOT / "section-184"
DEST = ROOT / "section-185/c1"
REGISTRATION = OLD / "analysis/matrix-01/registration.json"
REGISTRATION_PIN = "4e31e27026a16089e33ae1f2a4318397f0b7d1df10607b037ef82dc441c7c2c4"
PLANS = OLD / "c1/check-01/export/plans.json"
sys.path.insert(0, str(HERE.parent / "local184"))
import c1_receipt as native
from c1_receipt import require
sys.path.insert(0, str(HERE.parent / "local180"))
from c1_replay import projected as forecast_resources

MIB = 1 << 20
FLOOR = 64 * MIB
CAP = 64 * MIB
ROLES = ("generator", "F0", "F1", "L2")
METRICS = tuple(f"{role}/{clock}" for role in ("all", "F0", "F1") for clock in ("schedule", "sdk"))
STAGES = {"cal": "calibration", "aa": "aa", "pair": "policy_comparison"}
SCHEMA = "od7-c1-position-readback/v1"
PROFILE = {"generator": "c1", "marked": False}
RATE = 1745.185762579507
CLOCKS = ("before", "window_end", "after")
TICKS = ("window_ticks", "drain_ticks", "combined_ticks")


def expect(actual, expected, message):
    require(canonical(actual) == canonical(expected), message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def emit(path, value):
    with path.open("xb") as file:
        file.write(canonical(value) + b"\n")


def digest(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def natural(*values):
    return all(type(x) is int and x >= 0 for x in values)


def json_read(raw):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), "duplicate JSON key")
        return result

    def bad_number(value):
        raise ValueError(f"non-finite JSON value: {value}")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_number)


def read(path, size=CAP):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= size, "missing or unsafe JSON file")
    return json_read(path.read_bytes())


def binding():
    require(digest(REGISTRATION) == REGISTRATION_PIN, "sealed §184 registration")
    registration = read(REGISTRATION)
    specs = registration["branches"]["C1"]["positions"]
    require(len(specs) == 14 and registration["authority"] is False, "registered C1 roster")
    identity = specs[0]["binding"]
    require(identity["profile"] == "release-opt3" and identity["kind"] == "C1", "registered build profile")
    for spec in specs:
        expect(spec["binding"], identity, "mixed registered builds")
    build_path = OLD / identity["build_directory"]
    require(digest(build_path / "build.json") == identity["build_sha256"] and
            digest(build_path / "assembly184.json") == identity["assembly_sha256"] and
            digest(REPO / "Cargo.lock") == identity["lock_sha256"], "optimized build or lockfile")
    for name, pin in identity["binaries"].items():
        require(digest(build_path / name) == pin, "registered executable")
    for name, pin in identity["native_records"].items():
        require(digest(OLD / name) == pin, "registration test receipt")
    require(digest(native.OWNER_TABLE) == identity["owners_sha256"] == native.OWNER_TABLE_SHA256 and
            digest(PLANS) == identity["plan_sha256"], "owner table or 208 phase contracts")
    owners = read(native.OWNER_TABLE)
    expect(owners["primary"], specs[0]["primary"], "fixed owners")
    plans = read(PLANS)
    require(plans["issued"] == 0 and len(plans["phases"]) == 208, "sealed plan scope")
    phases = {(p["position"], p["part"]): p for p in plans["phases"]}
    require(len(phases) == 208, "duplicate phase contract")
    for spec in specs:
        for index, arm in enumerate(spec["order"]):
            for phase in ("warmup", "measurement"):
                part = f"block-{index:03}-{phase}"
                contract = phases[spec["position"], part]
                size = spec["warmup"] if phase == "warmup" else spec["measured"]
                expect([contract["count"], contract["label"], contract["payload_bytes"], contract["value_sha256"]],
                       [size, arm, 4096, identity["expected_value_sha256"]], "registered phase")
    return specs, phases, owners


class Bundle:
    def __init__(self, path, pin):
        self.path = path
        require(path.is_dir() and not path.is_symlink(), "bundle directory")
        manifest = path / "manifest.json"
        self.pin = digest(manifest)
        self.manifest = read(manifest, 8*MIB)
        self.scope = self.manifest["scope"]
        require(self.scope in ("format_fixture", "native_capture"), "bundle scope")
        if self.scope == "native_capture":
            require(native.digest(pin) and pin == self.pin, "external native manifest pin required")
        elif pin is not None:
            require(pin == self.pin, "manifest pin")
        expect([self.manifest["schema"], self.manifest["registration_sha256"]],
               [SCHEMA, REGISTRATION_PIN], "publication registration")
        if self.scope == "format_fixture":
            require(self.manifest.get("provenance", {}).get("mode") == "transcoded_from_183",
                    "fixture origin")
        self.files = self.manifest["files"]
        members = list(path.rglob("*"))
        require(all(not p.is_symlink() and (p.is_dir() or p.is_file()) for p in members), "unsafe bundle entry")
        actual = {f.relative_to(path).as_posix() for f in members if f.is_file() and f != manifest}
        require(actual == self.files.keys(), "bundle manifest coverage")
        self.used = set()

    def member(self, name):
        label = PurePosixPath(name)
        require(not label.is_absolute() and ".." not in label.parts and "\\" not in name
                and label.as_posix() == name and name not in self.used, "unsafe or reused bundle path")
        f = self.path / name
        require(f.resolve().is_relative_to(self.path.resolve()), "bundle path escape")
        pin = self.files[name]
        require(f.is_file() and natural(pin["bytes"]) and 0 < pin["bytes"] <= CAP
                and f.stat().st_size == pin["bytes"], "bundle file size")
        raw = f.read_bytes()
        require(sha256(raw).hexdigest() == pin["sha256"], "bundle file checksum")
        self.used.add(name)
        if name.endswith(".gz"):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(CAP + 1)
        require(len(raw) <= CAP, "expanded data limit")
        return json_read(raw), len(raw)


def run_profile(run, spec):
    fields = dict(schema_version=2, seed=spec["seed"], payload_bytes=4096, partitions=271,
                  order=spec["order"], kind="owner_get", stage=STAGES[spec["stage"]],
                  quickack_variant=spec["policy"], map_sha256=spec["binding"]["map_sha256"],
                  network_kind=spec["net_mode"], observation_sensors="off", arm_a=PROFILE, arm_b=PROFILE,
                  clk_tck=100, operations_per_block=spec["measured"], warmup_operations=spec["warmup"],
                  tcp_wire=None, replication_factor=2, paced_in_flight_limit=1024, rate=RATE)
    for name, expected in fields.items():
        expect(run.get(name), expected, "native run " + name)
    require(native.digest(run["reference_sha256"]), "native run reference")
    procs = run["processes"]
    require(len(procs) == 4 and len({p["pid"] for p in procs}) == 4
            and all(natural(p["pid"]) and p["pid"] > 0 for p in procs), "four process identities")
    expect([[p["role"], p["slot"]] for p in procs],
           [["generator", None], ["member", 0], ["member", 1], ["member", 2]], "process roles")
    members = run["members"]
    require(len(members) == 3 and len({p["node_id"] for p in members}) == 3
            and all(type(p["node_id"]) is str and p["node_id"] for p in members), "member identities")
    for slot, member in enumerate(members):
        expect([member["slot"], member["pid"], member["connection_generation"]],
               [slot, procs[slot+1]["pid"], spec["generations"][slot]], "run member")
    return procs


def position_observation(data, scope, spec, run, pin):
    expect([data["scope"], data["position"], data["run_sha256"], data["bind_sha256"]],
           [scope, spec["position"], pin, spec["binding"]["build_sha256"]], "independent position binding")
    expect(data["binaries"], spec["binding"]["binaries"], "observed binary roster")
    expect(data["map_sha256"], spec["binding"]["map_sha256"], "observed fixed map")
    expect(data["reference_sha256"], run["reference_sha256"], "reference observation")
    require(data["position_complete"] in (True, False) and type(data["position_complete"]) is bool,
            "position terminal observation")
    if scope == "native_capture":
        network = data["network"]
        require(type(network) is dict, "missing native network observation")
        expect([network["kind"], network["configured_rtt_ns"], network["route_settings"]],
               [spec["net_mode"], spec["rtt_setting_ns"], spec["routes"]], "network settings")
        require(natural(network["inode"], network["host_inode"])
                and network["inode"] > 0 and network["host_inode"] > 0
                and network["inode"] != network["host_inode"], "namespace observation")
        samples = network["reciprocal_tcp"]
        require(len(samples) == 6 and all(natural(r["source"], r["destination"], r["rtt_ns"])
                    and r["rtt_ns"] > 0 for r in samples)
                and sorted((r["source"],r["destination"]) for r in samples)
                    == sorted((a,b) for a,b,_ in spec["routes"]), "reciprocal network observations")
        placement = data["placement"]
        require(type(placement) is dict, "missing native placement observation")
        expect(placement["generator_allowed"], spec["background"], "observed generator placement")
        expect([r["cpu"] for r in placement["reactors"]], spec["reactors"], "observed reactor placement")
        expect([r["pid"] for r in placement["reactors"]],
               [m["pid"] for m in run["members"]], "reactor process binding")
        require(len({r["tid"] for r in placement["reactors"]}) == 3
                and all(natural(r["tid"],r["start_ticks"]) and min(r["tid"],r["start_ticks"]) > 0
                        for r in placement["reactors"]), "reactor identities")
    else:
        expect([data["network"], data["placement"]],
               [None,None], "fixture must not impersonate stand network or placement")


def check_placement(writes, readiness, placement, spec, run, continuity, scope="format_fixture"):
    observed = placement["before"]["Ok"]
    expect(placement["after"]["Ok"], observed, "block placement changed")
    expect(observed["primary"], spec["primary"], "block fixed primary")
    if scope == "native_capture":
        # Membership generations belong to S2. They are independent of HC/2 connections.
        path = OLD / "c1/build-03/composed/c1_inputs.json"
        require(digest(path) == "7e3efcb13674babfd7e48f2a712c29121d64a0d26aa2b5bc7cb3cdb6d051b28b",
                "registered placement changed")
        expect(observed, read(path)["placement"], "registered S2 placement")
        names = [m["node_id"] for m in run["members"]]
        expect([m["node_id"] for m in observed["members"]], names, "S2 roster")
        leader = observed["leader"]
        expect([leader["node_id"],leader["term"]],[names[spec["leader_slot"]],spec["term"]],"S2 leader")
        require(set(readiness) == {"before","at_window","after"}, "readiness boundaries")
        consensus = readiness["before"]["Ok"][0]["consensus"]
        for group in readiness.values():
            members = group["Ok"]
            expect([m["slot"] for m in members], [0,1,2], "readiness order")
            for row in members:
                expect([row["status"],row["imap"]["ready"],row["imap"]["reason"],row["imap"]["epoch"]],
                       [200, True, "ready", leader["epoch"]], "S2 readiness")
                expect(row["consensus"],consensus,"S2 consensus changed")
        expect([consensus[k] for k in ("source","members","voters","leader","epoch","term","quorum_ok")],
               ["live",3,3,leader["node_id"],leader["epoch"],leader["term"],True],"live consensus")
        expect(sorted(consensus["member_ids"]),sorted(names),"S2 member names")
        voters = consensus["voter_ids"]
        require(natural(*voters) and len(voters) == len(set(voters)) == 3 and
                all(0 < v < 2**64 for v in voters), "S2 voter IDs")
        counters = writes["before"]["Ok"]
        require(len(counters) == 3 and all(type(m) is dict and natural(m["ack_count"],m["ack_failed"])
                                           for m in counters), "S2 mutation counters")
        expect(writes["after"]["Ok"], counters, "S2 mutation within block")
        state = [observed, counters, consensus]
        if continuity is not None:
            expect(state, continuity, "S2 identity or mutation between blocks")
        return state
    require(scope == "format_fixture", "unknown placement scope")
    # The archived §183 format controls use scalar counters and string voter IDs.
    expected = [{"node_id": m["node_id"], "generation": m["connection_generation"]} for m in run["members"]]
    expect(observed["members"], expected, "block placement generations")
    leader = observed["leader"]
    expect([leader["node_id"], leader["term"]],
           [run["members"][spec["leader_slot"]]["node_id"], spec["term"]], "block leader or term")
    require(natural(leader["epoch"]), "placement epoch")
    for group in readiness.values():
        members = group["Ok"]
        require(len(members) == 3, "readiness roster")
        for row in members:
            require(type(row["status"]) is int and row["status"] == 200 and row["imap"]["reason"] == "ready"
                    and row["consensus"]["quorum_ok"] is True, "block readiness")
            expect(row["consensus"], members[0]["consensus"], "readiness not unanimous")
            expect([row["consensus"]["members"], row["consensus"]["voters"], row["consensus"]["epoch"],
                    row["imap"]["epoch"], sorted(row["consensus"]["voter_ids"])],
                   [3,3,leader["epoch"],leader["epoch"],sorted(m["node_id"] for m in run["members"])],
                   "readiness voters or epoch")
    counters = writes["before"]["Ok"]
    require(len(counters) == 3 and natural(*counters), "mutation counter roster")
    expect(writes["after"]["Ok"], counters, "mutation within block")
    if continuity is not None:
        expect([observed, counters], continuity, "placement or mutation between blocks")
    return [observed, counters]


def cpu_clocks(raw, procs, start, window, end, prior):
    ticks = {}
    tails = []
    expect(sorted(raw), sorted(CLOCKS), "CPU boundaries")
    require(all(len(raw[edge]) == len(procs) for edge in CLOCKS), "CPU process count")
    for i, role in enumerate(ROLES):
        samples = [raw[edge][i] for edge in CLOCKS]
        for sample in samples:
            expect(sample["process"], procs[i], "CPU process identity")
        a,b,c = samples
        times = tuple(s[key] for s in samples for key in ("read_begin_mono_ns", "read_end_mono_ns"))
        require(natural(*times) and tuple(sorted(times)) == times and a["read_end_mono_ns"] <= start
                and start+window <= b["read_begin_mono_ns"] and start+end <= c["read_begin_mono_ns"],
                "CPU observation chronology")
        if prior is not None:
            require(prior[i]["read_end_mono_ns"] <= a["read_begin_mono_ns"], "overlapping CPU phases")
            samples.insert(0, prior[i])
        series = [sample["usage"]["Ok"] for sample in samples]
        require(all(set(s) == {"start_ticks","user_ticks","system_ticks"} and natural(*s.values())
                    and s["start_ticks"] > 0 for s in series)
                and len({s["start_ticks"] for s in series}) == 1, "CPU incarnation")
        for key in ("user_ticks", "system_ticks"):
            sequence = [s[key] for s in series]
            require(sequence == sorted(sequence), "CPU counter decreased")
        a,b,c = [s["user_ticks"]+s["system_ticks"] for s in series[-3:]]
        ticks[role] = dict(zip(TICKS, (b-a, c-b, c-a), strict=True))
        tails.append(raw["after"][i])
    return ticks, tails


def observations(context, part, clock, window, end, previous, primary, block_pin, scope):
    start = clock["start_mono_ns"]
    require(natural(start, window, end, clock["bridge_before_ns"], clock["bridge_after_ns"])
            and clock["start_lead_ns"] == 0 and 0 < window <= end
            and clock["bridge_before_ns"] <= start <= clock["bridge_after_ns"]
            and clock["bridge_after_ns"] - clock["bridge_before_ns"] <= 100_000,
            "native C1 clock bridge or drain")
    expect([context["source"], context["part"], context["block_sha256"]],
           [scope, part, block_pin], "phase observation source or raw binding")
    a,b = (context[key] for key in ("before","after"))
    fields = ("mono_ns","mem_available_bytes")
    require(all(set(row) == set(fields) and natural(*(row[f] for f in fields))
                and row["mem_available_bytes"] > 0 for row in (a,b)),
            "independent numeric MemAvailable and timestamps required")
    require(a["mono_ns"] <= start < start+end <= b["mono_ns"]
            and (previous is None or previous <= a["mono_ns"]), "phase observation chronology")
    resources = primary["resources"]
    free = min(resources[time]["evidence"]["Ok"]["available_bytes"] for time in ("before","after"))
    peaks = resources["sampled_peak"]
    require(free >= FLOOR and natural(peaks["scratch"], peaks["evidence"]), "sampled resource floor or peaks")
    return a["mono_ns"], b["mono_ns"], dict(
        temp=peaks["scratch"], persistent=peaks["evidence"], free=free,
        mem=min(a["mem_available_bytes"],b["mem_available_bytes"]),
    )


def phase_summary(raw, registered, procs, members, links, context, block_pin, scope, prior):
    part = registered["part"]
    require(raw["schema_version"] == 1 and raw["passed"] is True
            and raw["transport"] is None and raw["timer"] is None and raw["stop_reason"] is None,
            "closed C1 phase verdict")
    require(raw.get("request_identities") is None, "server marks unexpectedly enabled")
    count = registered["count"]
    primary = raw["c1_primary"]
    checked = native.phase(primary, "native_sdk", raw)
    expect([checked["planned"],checked["accepted"],checked["complete"]], [count,count,True], "native phase cardinality")
    expect([c["connection_generation"] for c in primary["connections"]],
           [m["connection_generation"] for m in members], "SDK connection vs native run")
    if links is not None:
        expect(primary["connections"], links, "connection observation changed")
    phase = raw["phase"]
    expect([phase["planned"],phase["peak_active"],phase["first_failure_id"]], [count,1,None], "closed C1 ledger")
    ledger = zip(phase["attempts"], raw["releases"], raw["reaps"], strict=True)
    by_metric = {metric:[] for metric in METRICS}
    pauses = [[],[]]
    window, end = raw["window_end_ns"], phase["elapsed_ns"]
    start, finish, capacities = observations(context, part, raw["clock"], window, end,
                                             prior["clock"], primary, block_pin, scope)
    previous_done = previous_reap = 0
    outstanding = 0
    terminal = [None]*3
    distances = [Counter() for _ in range(3)]
    for i,(attempt,release,reap) in enumerate(ledger):
        sdk, reply = (attempt["primary"][f] for f in ("start_ns","reply_ns"))
        scheduled, released = (attempt[f] for f in ("scheduled_ns","released_ns"))
        done = attempt["done_ns"]
        times = (scheduled, release["decision_ns"],released,attempt["permit_ns"],attempt["worker_start_ns"],
                 attempt["key_ready_ns"],sdk,reply,done,reap["reaped_ns"])
        require(natural(*times,attempt["id"],release["id"],reap["id"],release["sequence"],reap["sequence"])
                and attempt["id"] == release["id"] == reap["id"] == i
                and release["sequence"] == 2*i and reap["sequence"] == 2*i+1
                and times == tuple(sorted(times)) and scheduled == previous_done and i < count
                and previous_reap <= released <= window and sdk < reply and times[-1] <= end,
                "closed dispatch, SDK or reap sequence")
        require(release["wake_kind"] == "closed" and all(release.get(k) is None for k in (
                "wake_ns","producer_release_ns","ticket_receive_ns","ticket"))
                and attempt["issue"] is None and attempt["primary"]["issue"] is None
                and attempt["restore"] is None, "closed dispatch flags or failed attempt")
        # A completed task remains in JoinSet at the cutoff until the join is recorded.
        outstanding += reap["reaped_ns"] > window
        previous_done, previous_reap = done, times[-1]
        owner = attempt["owner_slot"]
        require(natural(owner,attempt["endpoint_slot"]) and owner < 3, "attempt slot type")
        if terminal[owner] is not None:
            distances[owner][str(i-terminal[owner])] += 1
        terminal[owner] = i
        for group in ("all", f"F{owner}") if owner < 2 else ("all",):
            by_metric[f"{group}/schedule"].append(reply-scheduled)
            by_metric[f"{group}/sdk"].append(reply-sdk)
        for limit, bucket in zip((25_000_000,40_000_000),pauses,strict=True):
            if reply-sdk >= limit:
                bucket.append(i)
    contract = registered["contract"]
    expect(terminal,contract["terminal_ids_by_endpoint"],"phase terminal IDs")
    expect(distances,contract["k_histogram_by_endpoint"],"phase endpoint spacings")
    expect([outstanding,raw["active_at_window_end"]], [1,1], "reap-based activity at cutoff")
    cpu, tails = cpu_clocks(raw["resources"], procs, raw["clock"]["start_mono_ns"], window, end, prior["cpu"])
    volumes = [primary["resources"]["after"][role]["Ok"] for role in native.VOLUMES]
    identities = [(vol["device"],vol["inode"]) for vol in volumes]
    require(prior.get("volumes",identities) == identities,"storage device or directory changed between phases")
    prior.update(clock=finish, cpu=tails, volumes=identities)
    return dict(metrics=by_metric, cpu=cpu, pauses=pauses, start_ns=start, finish_ns=finish, drain_ns=end-window,
                capacities=capacities,calls=checked["calls"],connections=primary["connections"])


def empty_releases(raw):
    require(type(raw) is dict, "first ID refusal requires a measurement receipt")
    expect([raw["passed"], raw["releases"], raw["reaps"], raw["phase"]["peak_active"],
            raw["active_at_window_end"], raw["phase"]["attempts"]], [False, [], [], 0, 0, []],
           "active request or attempt during refusal")
    require(type(raw["stop_reason"]) is str and raw["stop_reason"], "missing measurement stop reason")
    primary = raw["c1_primary"]
    native.phase(primary, "native_sdk", raw)
    expect([primary["complete"], primary["accepted"], primary["calls_before"], primary["calls_after"]],
           [False, 0, [0,0,0], [0,0,0]], "SDK call during refusal")


def rank(series, n=99, d=100):
    require(bool(series), "empty C1 sample")
    return sorted(series)[(len(series)*n+d-1)//d-1]


def arm_result(metrics, cpu, pauses, count):
    if count == 16_384:
        expect([len(metrics[name]) for name in METRICS],
               [65536,65536,22020,22020,21768,21768], "full arm populations")
    return dict(counts={k:len(v) for k,v in metrics.items()},
                ranks={k:(len(v)*99+99)//100 for k,v in metrics.items()},
                p99_ns={k:rank(v) for k,v in metrics.items()},
                sdk_p9999_ns=rank(metrics["all/sdk"],9999,10000),
                sdk_ge25_ids=pauses[0],sdk_ge40_ids=pauses[1],
                cpu=dict(processes=cpu,**{k:sum(v[k] for v in cpu.values()) for k in TICKS}),cpu_hz=100)


def add_ticks(target, cpu):
    for role, counts in cpu.items():
        total = target.setdefault(role, dict.fromkeys(TICKS, 0))
        for key, ticks in counts.items():
            total[key] += ticks


def position(bundle, entry, spec, contracts):
    name = spec["position"]
    expect(entry["position"], name, "position order")
    folder = f"p{spec['ordinal']:02}"
    expect([entry["run"],entry["observations"]], [f"{folder}/run.json",f"{folder}/observations.json"], "position path")
    run,_ = bundle.member(entry["run"])
    procs = run_profile(run,spec)
    observed,_ = bundle.member(entry["observations"])
    position_observation(observed,bundle.scope,spec,run,bundle.files[entry["run"]]["sha256"])
    declared = observed["phases"]
    used = set()
    measures = {a:{k:[] for k in METRICS} for a in "AB"}
    cpu, warm_cpu = ({a:{} for a in "AB"} for _ in range(2))
    pauses = {a:[[],[]] for a in "AB"}
    counts = [0,0]
    by_phase, calibration = [], []
    prior = dict(clock=None,cpu=None)
    continuity = first_ns = links = stop = None
    blocks = entry["blocks"]
    require(type(blocks) is list and 0 <= len(blocks) <= len(spec["order"]), "block list")
    for i, block_name in enumerate(blocks):
        stem = f"block-{i:03}"
        choices = [f"{folder}/{stem}.json",f"{folder}/{stem}.json.gz"]
        require(block_name in choices, "wrong or missing block path")
        block, raw_size = bundle.member(block_name)
        pin = bundle.files[block_name]["sha256"]
        label = spec["order"][i]
        plan = contracts[name, stem+"-measurement"]["plan"]
        expect([block["schema_version"],block["index"],block["arm"],block["plan_sha256"]],
               [1,i,label,plan], "block plan or label")
        require(type(block["passed"]) is bool, "block verdict type")
        if block["passed"]:
            expect([block["generator"],block["marked"],block["server_marks"],block["server_off"],
                    block["warmup_count"],block["issue"],block["placement_stable"],block["write_counters_unchanged"]],
                   ["c1",False,None,None,spec["warmup"],None,True,True], "native block status")
            require(set(block["readiness"]) == {"before","at_window","after"}, "missing readiness boundary")
            require(natural(block["free_root_bytes"],block["free_evidence_bytes"])
                    and min(block["free_root_bytes"],block["free_evidence_bytes"]) >= FLOOR,"numeric block storage floor")
            continuity = check_placement(block["write_counters"],block["readiness"],block["placement"],spec,run,continuity,bundle.scope)
        for j, stage in enumerate(("warmup","measurement")):
            part = f"{stem}-{stage}"
            raw = block[stage]
            if raw is not None and raw.get("passed") is True:
                result = phase_summary(raw,contracts[name,part],procs,run["members"],links,
                                       declared[part],pin,bundle.scope,prior)
                if continuity is not None:
                    expect(declared[part]["block_effects"],continuity[1],"independent mutation boundary")
                used.add(part)
                links = result["connections"]
                totals = warm_cpu if stage=="warmup" else cpu
                add_ticks(totals[label],result["cpu"])
                count = contracts[name,part]["count"]
                counts[j] += count
                first_ns = result["start_ns"] if first_ns is None else first_ns
                by_phase.append(dict(part=part, arm=label, count=count,calls=result["calls"],
                                     drain_ns=result["drain_ns"],cpu=result["cpu"],
                                     resources=result["capacities"]))
                if spec["stage"]=="cal":
                    # Count each uncompressed block exactly once. Attribute its enclosing
                    # bytes to measurement and retain nonzero serialized warmup bytes.
                    warm_bytes = len(canonical(block["warmup"]))
                    attributed = warm_bytes if stage=="warmup" else raw_size-warm_bytes
                    require(attributed > 0, "block serialization size")
                    calibration.append(dict(ended_ns=result["finish_ns"]-first_ns,drain_ns=result["drain_ns"],
                                            raw_bytes=attributed,refusals=0,model_resources=result["capacities"]))
                if stage == "measurement":
                    for metric, series in result["metrics"].items():
                        measures[label][metric].extend(series)
                    for target,source in zip(pauses[label],result["pauses"],strict=True):
                        target.extend([i,index] for index in source)
            else:
                require(not block["passed"] and i == len(blocks)-1, "missing or failed phase before further data")
                if raw is not None:
                    require(stage == "measurement" and observed["stop"]["at"] == "first_id_preparation",
                            "unexpected partial phase")
                if stage == "warmup":
                    require(block["measurement"] is None, "measurement after warmup refusal")
                break
        if not block["passed"]:
            detail = observed["stop"]
            require(i == len(blocks)-1, "blocks after refusal")
            stop = stop_record(detail,block,bundle.scope,counts,prior["clock"],i)
            break
    if not blocks:
        stop = stop_record(observed["stop"],None,bundle.scope,counts,None,0)
    require(set(declared) == used, "unused phase observations")
    if stop is None:
        require(observed["position_complete"] is True and observed["stop"] is None and len(blocks) == len(spec["order"]),
                "missing blocks or terminal verdict")
        expect(counts,[spec["warmup"]*len(blocks),spec["measured"]*len(blocks)],"position counts")
    else:
        require(observed["position_complete"] is False, "terminal success over refusal")
    arms = {a:arm_result(measures[a],cpu[a],pauses[a],spec["measured"]) for a in "AB"} if not stop else {}
    return dict(position=name, policy=spec["policy"], stage=spec["stage"],round=int(name.split("-")[-2]),
                block_count=len(blocks),phase_count=len(by_phase),counts=counts,phases=by_phase,arms=arms,
                warmup_cpu=warm_cpu,calibration=calibration if spec["stage"]=="cal" else None,stop=stop)


def stop_record(event, block, scope, counts, previous, index):
    point = event["at"]
    require(point in ("before_warmup","between_phases","first_id_preparation")
            and event["source"] == scope and event["index"] == index
            and type(event["reason"]) is str and event["reason"]
            and event["repeat_claim_refused"] is True, "missing stop observations")
    require(natural(event["stop_mono_ns"]) and (previous is None or event["stop_mono_ns"] >= previous), "stop order")
    if point == "before_warmup":
        require(block is None or (block["warmup"] is None and block["measurement"] is None), "unexpected warmup")
    else:
        require(block is not None and block["warmup"]["passed"] is True, "warmup missing after stop")
    if point == "first_id_preparation":
        empty_releases(block["measurement"])
        expect(event["candidate_id"],0,"stop candidate")
        require(natural(event["prepared_mono_ns"]) and previous <= event["prepared_mono_ns"] <= event["stop_mono_ns"],
                "stop after ID preparation")
    else:
        expect([event["candidate_id"],event["prepared_mono_ns"]],[None,None],"unexpected ID preparation")
    if block is not None:
        expect(block["issue"], event["reason"], "stop reason")
        if point == "between_phases":
            require(block["measurement"] is None, "measurement started before gate refusal")
    expect(event["counts"],counts,"stop counts")
    if scope == "native_capture":
        claim = event["second_claim"]
        expect([claim["state"],claim["position"],claim["attempt"]],["refused",event["position"],event["attempt"]],
               "missing independent duplicate claim receipt")
        require(natural(claim["mono_ns"]) and claim["mono_ns"] >= event["stop_mono_ns"]
                and native.digest(claim["journal_sha256"]), "duplicate claim chronology or journal")
    return dict(at=point,index=index,reason=event["reason"],counts=counts,repeat_claim_refused=True)


def analyze(path, pin=None):
    specs, contracts, _ = binding()
    bundle = Bundle(path,pin)
    entries = iter(bundle.manifest["positions"])
    pending = next(entries,None)
    summaries, aa, calibrations = [],[],[]
    passes = Counter({"B":0,"E":0})
    rejected = set()
    pair = {}
    stop = None
    forecast = None
    for spec in specs:
        if pending is None or stop is not None:
            break
        name,stage,policy = (spec[n] for n in ("position","stage","policy"))
        if stage == "aa" and policy in rejected:
            continue
        require(stage == "cal" or forecast is not None, "A/A attempted before forecast")
        require(stage != "pair" or passes == {"B":4,"E":4}, "comparison attempted before A/A")
        require(pending["position"] == name, "skipped, repeated or unregistered position")
        result = position(bundle,pending,spec,contracts)
        summaries.append(result)
        pending = next(entries,None)
        if result["stop"] is not None:
            stop = dict(position=name,**result["stop"])
        elif stage == "cal":
            calibrations.append(result["calibration"])
            if len(calibrations) == 2:
                forecast, reason = forecast_resources(calibrations)
                if reason:
                    stop = dict(position=name,at="forecast",reason=reason)
        elif stage == "aa":
            arms = result["arms"]
            left,right = [value["p99_ns"] for value in (arms["A"],arms["B"])]
            gates = {k:20*abs(right[k]-left[k]) <= left[k] for k in METRICS}
            aa.append(dict(position=name, policy=policy, a_ns=left, b_ns=right, passed=gates))
            if all(gates.values()):
                passes[policy] += 1
            else:
                rejected.add(policy)
        else:
            pair[result["round"],policy] = result["arms"]
    require(summaries and pending is None and bundle.used == bundle.files.keys(),
            "evidence after refusal or outside registered position")
    contrast = []
    if len(pair) == 4:
        for cycle in (1,2):
            for arm in "AB":
                b,e = (pair[cycle,p][arm] for p in "BE")
                for k in METRICS:
                    bv,ev = b["p99_ns"][k],e["p99_ns"][k]
                    contrast.append(dict(round=cycle,arm=arm,metric=k,b_ns=bv,e_ns=ev,delta_ns=ev-bv))
    return dict(schema=SCHEMA,scope=bundle.scope,manifest_sha256=bundle.pin,registration_sha256=REGISTRATION_PIN,
                observed_rows=[sum(r["counts"][i] for r in summaries) for i in range(2)],
                phase_count=sum(r["phase_count"] for r in summaries),positions=summaries,
                forecast=forecast,aa=aa,aa_admitted=dict(passes),contrasts=contrast,stop=stop,
                state="stop" if stop else "complete" if contrast else "aa_blocked" if rejected else "incomplete",
                issued_gets=0,execution_authorized=False)


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("bundle",type=Path)
    cli.add_argument("receipt",type=Path)
    cli.add_argument("--manifest-sha256")
    args = cli.parse_args()
    require(args.receipt.resolve().parent == DEST.resolve(), "use a fresh §185 C1 receipt")
    require(not args.receipt.exists(), "receipt already claimed")
    try:
        result = analyze(args.bundle,args.manifest_sha256)
    except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as error:
        emit(args.receipt,dict(state="refused",reason=str(error),issued_gets=0,execution_authorized=False))
        raise SystemExit(2)
    emit(args.receipt,result)
    print(result["scope"],result["state"],result["phase_count"],result["observed_rows"])


if __name__ == "__main__":
    main()
