"""Bind historical OD-7 runs to the frozen off/off selection. No live dependencies."""
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import tarfile

CONTROL = Path(__file__).resolve().parents[1] / "control"
sys.path.insert(0, str(CONTROL))
import blocks as original
import resources

require = original.require
RATE = 1745.185762579507
ONE = 1_000_000_000
DEADLINES = [round(Fraction.from_float(i / RATE) * ONE) for i in range(12288)]
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
PLAN = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"
PINS = {
    163: "c9e3da0790b2bd7a1296c5a60c775b2f39cb2c80666ffb49549eebf8ac43d120",
    164: "05a2b089173c8413837aab4ad26063de8cb168d455a2ba917068e085ca2bd65a",
    165: "3f80d908b9c24c330878972c7f4d82c148065153ee0b6907afe39af11c413647",
}
GROUPS = {"U": "U01 U02 U03 U04", "V": "V01 V04", "R": "R01 R04 R06 R07",
          "C1": "C01 C04 C06 C07", "C2": "C02 C03 C05 C08"}
LABELS = {label: group for group, labels in GROUPS.items() for label in labels.split()}
REGISTRATIONS = {163: ["registration-primary.json", "registration-supplement.json"],
                 164: ["registration.json"], 165: ["registration.json"]}
PHASES = ("warmup", "measurement")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")


def catalog(root):
    seen = set()
    for sec, digest in PINS.items():
        doc = root / f"docs/testing/imap/0.75/od7-local-{sec}/checks.json"
        src = root / f"target/od7-pipeline-075/section-{sec}"
        require(sha(doc) == digest, "historical checks pin")
        checks = read(doc)
        for reg_name in REGISTRATIONS[sec]:
            reg = src / reg_name
            require(sha(reg) == checks["registration_sha256"][reg_name], "registration digest")
            protocol = read(reg)
            require(protocol["capacity"] == protocol["warmup"] == 1024 and protocol["leader"] == 2
                    and protocol["floor"] == 64 * 1024**2 and not protocol["qualification"]
                    and not protocol.get("s2") and protocol["map_sha256"] == MAP, "registration scope")
            for case in protocol["cases"]:
                tag = case["tag"]
                label = tag.split("-")[0].upper()
                keep = not case.get("probe", False) and case.get("rate_percent", 100) == 100
                require(keep == (label in LABELS), "unexpected inclusion")
                if not keep:
                    continue
                require(label not in seen, "duplicate registration")
                seen.add(label)
                row, = [r for r in checks["trials"] if r["tag"] == tag]
                require(case["order"] == row["order"] and row["mode"] == "legacy"
                        and row["mask"] == "off" and not row["qualification"]
                        and row["min_space"] >= protocol["floor"], "wrong registered run")
                rec = read(src / "runs" / (tag + ".json"))
                # The historical public checks contain a projection of the sealed receipt.
                full = dict(rec["receipt"], **{n: rec[n] for n in ("bytes", "files", "sha256")})
                require(row == {k: full[k] for k in row}, "outer receipt differs from accepted inventory")
                row = full
                width = 2 if LABELS[label] == "C2" else 1
                require(case.get("connections_per_slot", 1) == row.get("connections_per_slot", 1) == width
                        and row.get("rate_percent", 100) == 100 and not row["barrier"]
                        and row["delays"] == "0,0,0", "treatment mismatch")
                for attr in ("harness_sha256", "server_sha256", "build"):
                    require(row[attr] == (case if sec == 163 else protocol)[attr], "binary registration")
                require(row.get("round") == case.get("round"), "round mismatch")
                row.setdefault("round", None)  # §163 predates paired round registration.
                yield src / "runs", dict(section=sec, series=LABELS[label], label=label, width=width, **row)
    require(seen == set(LABELS), "missing eligible position")


def metadata(path):
    needed = {"config.json", "reference.json", "evidence/run.json", "evidence/plan.json"}
    data = {}
    with tarfile.open(path, "r|gz") as t:
        for member in t:
            name = member.name
            require(name != "control/scheduler-163.json", "observer in native sample")
            if name in needed or name.startswith(("evidence/owners-block-", "evidence/cpu-block-")):
                with t.extractfile(member) as f:
                    data[name] = json.load(f)
    require(needed <= data.keys(), "missing metadata")
    return data


def profile(data, case):
    cfg, ref = data["config.json"], data["reference.json"]
    run, plan = data["evidence/run.json"], data["evidence/plan.json"]
    require(hashlib.sha256(json.dumps(plan, separators=(",", ":")).encode()).hexdigest() == PLAN,
            "different ordered keys, partitions or endpoints")
    require(ref["build"] == dict(harness_sha256=case["harness_sha256"], daemon_sha256=case["server_sha256"])
            and ref["map_sha256"] == run["map_sha256"] == MAP and ref["leader_slot"] == 2
            and ref["cpu"] == dict(harness="0,5-7", members=["0,5-7"] * 3, grid=["1", "2", "3"])
            and ref["quickack_variant"] == run["quickack_variant"] == cfg["quickack_variant"] == "E"
            and cfg["arm_a"] == cfg["arm_b"] == dict(generator="linux", marked=False)
            and cfg["observation_sensors"] == run["observation_sensors"] == "off"
            and cfg["order"] == run["order"] == case["order"] and run["kind"] == "owner_get"
            and run["network_kind"] == "local_loopback" and not run["qualification"]
            and run["paced_in_flight_limit"] == run["warmup_operations"] == 1024
            and run["operations_per_block"] == 12288 and run["payload_bytes"] == 128
            and run["rate"] == RATE and run.get("rate_percent", 100) == 100
            and run.get("connections_per_slot", 1) == ref.get("connections_per_slot", 1) == case["width"]
            and run["clk_tck"] == 100 and [(r["role"], r["slot"]) for r in run["processes"]] ==
            [("generator", None), ("member", 0), ("member", 1), ("member", 2)], "unmatched profile")
    require(len(ref["blocks"]) == 16, "registration length")
    for pos, entry in enumerate(ref["blocks"]):
        arm = entry["dispatch"]
        require(entry["name"] == f"block-{pos // 2:03d}-{PHASES[pos % 2]}"
                and entry["count"] == (1024, 12288)[pos % 2] and arm["label"] == case["order"][pos // 2]
                and arm["rate"] == RATE and arm["limit"] == 1024 and arm["arm"] == cfg["arm_a"]
                and arm["grid_cpus"] == ["1", "2", "3"] and arm["pacer_cpu"] == 4
                and arm["mode"] == "paced" and arm["stage"] == "aa"
                and not arm["server_request_events_observed"] and not arm["sdk_request_stages_observed"],
                "dispatch mismatch")
    return run, plan["slots"]


def check_block(b, j, case, data):
    require(b["index"] == j and b["arm"] == case["order"][j] and b["plan_sha256"] == PLAN
            and b["generator"] == "linux" and b["marked"] is False and b["placement_stable"]
            and b["write_counters_unchanged"] and b["warmup_count"] == 1024
            and b["server_marks"] is None, "block scope")
    for edge in ("before", "before-issue", "after"):
        rec = data[f"evidence/owners-block-{j:03d}-{edge}.json"]
        observed = rec["observation"]["Ok"]
        require(rec["passed"] and rec["map_sha256"] == MAP and observed["leader_slot"] == 2
                and observed["placement"]["leader"]["term"] == 1, "owner, term or leader changed")


def common_origin(bridge, events):
    # Receive = origin + delta + ticket_receive_ns, emission = origin + producer_release_ns.
    earliest = max([bridge["origin_left_ns"]] +
                   [x["producer_release_ns"] - x["ticket_receive_ns"] for x in events])
    require(earliest <= bridge["origin_right_ns"], "no feasible common origin")
    return earliest


def validate_phase(p, slots, count, width, record_lanes):
    raw = p["phase"]
    a = original.unique(raw["attempts"], "id")
    r = original.unique(p["releases"], "id")
    reaps = original.unique(p["reaps"], "id")
    require(count == raw["planned"] and a.keys() == r.keys() and set(a) == set(range(len(a)))
            and 0 < len(a) <= count, "ID mismatch")
    bridge = original.clock_bridge(p["clock"], r)
    origin = p["clock"]["start_mono_ns"]
    earliest = common_origin(bridge, r.values())
    index = raw["first_failure_id"]
    n = count if index is None else index
    require(set(reaps) == set(range(n)) and len(a) == n + (index is not None), "admitted prefix")
    if index is not None:
        require(a[n]["permit_ns"] is None and a[n]["issue"] == {"kind": "in_flight_limit", "limit": 1024}
                and raw["peak_active"] == 1024 and not p["passed"], "wrong stop")
    depth, _, _ = original.queue_events(a, r, reaps, p["window_end_ns"], p["active_at_window_end"],
                                         raw["peak_active"])
    seq = [0, 0, 0]
    for i in range(len(a)):
        row, event = a[i], r[i]
        require(row["scheduled_ns"] == DEADLINES[i] == event["deadline_mono_ns"] - origin
                and event["producer_release_ns"] >= DEADLINES[i]
                and (not i or r[i-1]["producer_release_ns"] <= event["producer_release_ns"]),
                "producer calendar or order")
        if i >= n:
            continue
        slot = row["owner_slot"]
        require(slot == row["endpoint_slot"] == slots[i]["owner"] == slots[i]["endpoint"]
                and slots[i]["id"] == i and slots[i]["operation"] == "get", "route or ID")
        if record_lanes:
            require(row["connection_lane"] == seq[slot] % width, "connection assignment")
        seq[slot] += 1
        require(original.operation(row, event, reaps[i], depth[i], None) is not None, "missing reply")
    return n, bridge, earliest, r


def cpu(p, witness, run, bridge, n):
    g = dict(clock_start_mono_ns=p["clock"]["start_mono_ns"], window_end_ns=p["window_end_ns"],
             drain_end_ns=p["phase"]["elapsed_ns"], clock_bridge=bridge)
    info = resources.native(g, p["resources"], witness, run["processes"])
    ticks = {period: [sum(r[period].values()) for r in info["process"].values()]
             for period in ("issue", "drain", "total")}
    require(all(i + d == t for i, d, t in zip(*ticks.values(), strict=True)), "CPU split")
    return dict(process_ticks=ticks, offsets_ns=[r["offsets_ns"] for r in info["process"].values()],
                full_phase_cpu_us_per_get=round(10000 * sum(ticks["total"]) / n, 6),
                first_second_cpu=None, missing=info["missing"],
                thread_deltas={k: {period: v[period] for period in ticks}
                               for k, v in info["scheduler"].items()})


def samples(root):
    for runs, case in catalog(root):
        tag = case["tag"]
        print("read", tag, flush=True)
        digest, _, docs = original.archive(runs, tag)
        require(digest == case["sha256"], "archive pin")
        data = metadata(runs / (tag + ".tar.gz"))
        run, slots = profile(data, case)
        blocks = sorted((name, v) for name, v in docs.items() if original.BLOCK.fullmatch(name))
        require(0 < len(blocks) == docs["evidence/verdict.json"]["attempted_blocks"] <= 8, "block inventory")
        for j, (name, b) in enumerate(blocks):
            require(name == f"evidence/block-{j:03d}.json", "block names")
            check_block(b, j, case, data)
            audits = {}
            for phase, count in zip(PHASES, (1024, 12288), strict=True):
                p = b[phase]
                n, bracket, earliest, events = validate_phase(p, slots, count, case["width"], case["section"] == 165)
                require(n == count or (phase == "measurement" and j == len(blocks)-1), "premature stop")
                witness = data[f"evidence/cpu-block-{j:03d}-{phase}.json"]
                require(witness["phase"] == phase and witness["block_index"] == j and
                        witness["map_sha256"] == MAP and witness["passed"], "CPU witness")
                first = events[0]["producer_release_ns"]
                last = events[n-1]["producer_release_ns"]
                audits[phase] = dict(successes=n, refusal_id=p["phase"]["first_failure_id"],
                                     cpu=cpu(p, witness, run, bracket, n), clock=bracket,
                                     compatible_left_ns=earliest, first_emit_ns=first,
                                     last_admitted_emit_ns=last, issue_end_ns=p["window_end_ns"],
                                     producer_hz=round((n-1)*ONE/(last-first), 6) if n > 1 and last > first else None)
            require((len(blocks) == 8 or j != len(blocks)-1 or
                     audits["measurement"]["refusal_id"] is not None), "unexpected absent blocks")
            yield case, b, audits
