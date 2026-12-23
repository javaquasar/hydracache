"""Read the pinned S2 evidence and §184 local refusals. Never starts an issue."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local184"))
import observation_audit
import register
from register import DATA as OLD, ROOT, need, equal, digest, read, encode, emit, prior

DOC = ROOT / "docs/testing/imap/0.75/od7-local-184"
ARCHIVE = OLD.parent / "section-175c/s2-175c-be/attempts/comparison-e-c1-1/archive/evidence.tar.gz"
ARCHIVE_SHA = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"
ROSTER = OLD / "analysis/matrix-01/registration.json"
SEAL = "46a3a03c048982a1e717e2c55d2e2855ee4411d073f072b49306471f5211e12b"
S2_OWNERS = "f30ace65d8256d6fd67744849af7382c39c155a70f25a867d704640cfcbd3253"
FLOOR = 64 << 20


def uint(x):
    return type(x) is int and x >= 0


def registration():
    meta = read(DOC / "verification.json", SEAL)
    for name, pin in meta["artifacts"].items():
        need(digest(ROOT / name) == pin, "source or table changed " + name)
    expected = read(ROSTER, meta["registration_sha256"])
    equal(register.matrix(read(DOC / "tables/builds.json")), expected, "registration changed")
    specs = list(register.summary({"branches": {k: expected["branches"][k] for k in ("P", "C1")}}))
    with (DOC / "tables/positions.csv").open(encoding="utf8") as src:
        equal(list(csv.DictReader(src)), [{k: str(v) for k, v in row.items()} for row in specs],
              "position table")
    return expected


def roster(run, admission, control, attempt, spec):
    procs, members = run["processes"], run["members"]
    names = [m["node_id"] for m in members]
    pids = [p["pid"] for p in procs]
    need(len(set(pids)) == 4 and len(set(names)) == 3 and all(uint(p) and p for p in pids), "roster")
    equal([(p["role"], p["slot"]) for p in procs],
          [("generator", None), ("member", 0), ("member", 1), ("member", 2)], "roles")
    equal([run["network_kind"], run["partitions"], run["map_sha256"], run["clk_tck"]],
          [spec["net_mode"], 271, spec["binding"]["map_sha256"], 100], "map/clock")
    equal([[m["slot"], m["pid"], m["connection_generation"], m["listeners"]["hc2_slot"]]
           for m in members], [[i, pids[i+1], gen, 9+i] for i, gen in spec["expected_connections"]],
          "submitted generations")
    group = admission["roster"]
    equal([group["parent"], admission["order"], control["ok"], attempt["host_qdisc_unchanged"]],
          [pids[0], [2, 0, 1], True, True], "leader-first admission")
    for i, (member, reactor) in enumerate(zip(group["members"], control["after"], strict=True)):
        equal([member["pid"], member["slot"], reactor["pid"], reactor["netns_inode"], reactor["mask"]],
              [pids[i+1], i, pids[i+1], attempt["netns_inode"], [i+1]], "member namespace or placement")
        for stage in (["ready", "release-tick", "release-campaign"] if i == 2 else ["ready", "release-tick"]):
            equal(admission["proofs"][f"{stage}-{i}.json"],
                  dict(member, id=group["id"], parent=group["parent"]), "S2 identity")
    need(len(group["members"]) == 3, "missing member")
    return group


def placement(run, plan, stamp, spec, boundary):
    x = stamp["observation"]["Ok"]
    equal([stamp["passed"], stamp["error"], stamp["boundary"], stamp["harness_pid"],
           stamp["member_pids"], stamp["map_sha256"], x["leader_slot"], x["placement"]],
          [True, None, boundary, run["processes"][0]["pid"], [m["pid"] for m in run["members"]],
           run["map_sha256"], spec["leader_slot"], plan["placement"]], "placement boundary")
    equal(stamp["runtime"]["Ok"], dict(grid=["1","2","3"], harness="0,5-7", members=["0,5-7"]*3),
          "reactor placement")
    owners, grid = x["owners"], x["placement"]
    equal([m["node_id"] for m in grid["members"]], [m["node_id"] for m in run["members"]], "slot order")
    equal([grid["leader"]["node_id"], grid["leader"]["term"], grid["primary"]],
          [run["members"][2]["node_id"], spec["term"], spec["primary"]], "leader, term or primary")
    need(sha256(encode(owners)).hexdigest() == S2_OWNERS, "S2 primary/backup map")
    equal([o["primary"] for o in owners], grid["primary"], "owner data")
    need(len(x["pages"]) == 3, "owner pages")
    for slot, page in enumerate(x["pages"]):
        equal(page["conflicts"], 0, "conflict")
        for role in ("primary", "backup"):
            equal(page[role], [i for i, pair in enumerate(owners) if pair[role] == slot], "owner page " + role)


def shaping(data, ports):
    """Check the three port pairs, not a measured per-route RTT."""
    q, = [v for v in data["qdisc"] if v["kind"] == "netem"]
    equal([q["parent"], q["drops"], q["options"]["delay"]], ["1:4",0,
          dict(delay=0.000099968, correlation=0, jitter=0)], "network delay or drops")
    pairs = []
    for row in data["filters"]:
        opt = row.get("options", {})
        if "match" not in opt:
            continue
        x = opt["match"]
        equal([row["protocol"], row["kind"], opt["flowid"], x["off"]], ["ip","u32","1:4",20], "filter")
        pairs.append((int(x["mask"], 16), int(x["value"], 16)))
    equal(sorted(pairs), sorted([(65535, p) for p in ports] +
                                [(65535 << 16, p << 16) for p in ports]), "source/destination filters")
    return q["packets"]


def observe_phase(spec, run, phase, cpu, proof, group, control, prior_usage, n):
    equal([cpu["passed"], cpu["issue"], cpu["map_sha256"], cpu["clock"], cpu["window_end_ns"]],
          [True, None, run["map_sha256"], phase["clock"], phase["window_end_ns"]], "phase cpu identity")
    ticks = []
    for edge in ("before", "window_end", "after"):
        total = 0
        for proc, frame in zip(run["processes"], phase["resources"][edge], strict=True):
            equal(proc, frame["process"], "process identity")
            pid, now = proc["pid"], frame["usage"]["Ok"]
            if proc["role"] == "member":
                equal(group["members"][proc["slot"]]["start"], now["start_ticks"], "member incarnation")
            current = (now["start_ticks"], now["user_ticks"], now["system_ticks"])
            previous = prior_usage.get(pid, current)
            need(all(uint(t) for t in current) and current[0] == previous[0] and
                 all(x >= y for x, y in zip(current[1:], previous[1:])), "counter regression")
            prior_usage[pid] = current
            total += sum(current[1:])
        ticks.append(total)
        for i, (frame, link) in enumerate(zip(cpu["boundaries"][edge]["reactors"], control["after"], strict=True)):
            x = frame["Ok"]
            equal([x[k] for k in ("pid","tid","start_ticks","affinity")],
                  [link["pid"], link["tid"], link["start_ticks"], str(spec["reactors"][i])], "reactor identity")
    rows = phase["phase"]["attempts"]
    equal([phase["passed"], phase["stop_reason"], len(rows), proof["planned"], proof["passed"]],
          [True, None, n, n, True], "phase size")
    slots = Counter(r["endpoint_slot"] for r in rows)
    need(len(proof["slots"]) == 3, "counter roster")
    for i, obs in enumerate(proof["slots"]):
        equal([obs["slot"], obs["passed"], obs["expected_values"],
               obs["after"]["value"]["successes"] - obs["before"]["value"]["successes"]],
              [i, True, slots[i], slots[i]], "per-connection value receipt")
    return ticks[1]-ticks[0], ticks[2]-ticks[1]


def replay(out):
    target = registration()
    for section in target["branches"].values():
        for spec in section["positions"]:
            observation_audit.tally(spec, OLD / "analysis/preissue-01")
    spec = target["branches"]["C1"]["positions"][1]
    need(digest(ARCHIVE) == ARCHIVE_SHA, "prior archive")
    rows = []
    with tarfile.open(ARCHIVE) as archive:
        def data(name):
            return json.load(archive.extractfile(name + ".json"), object_pairs_hook=prior.unique)

        def evidence(name):
            return data("evidence/" + name)

        run, plan = evidence("run"), evidence("plan")
        control = data("control/placement_ready")
        group = roster(run, evidence("s2-admission"), control, data("attempt-receipt"), spec)
        ports = [int(x["node_id"].rsplit("-", 1)[1]) for x in run["members"]]
        placement(run, plan, evidence("owners-before-preload"), spec, "before-preload")
        start = evidence("network-active")
        finish = evidence("network-after")
        first, last = shaping(start, ports), shaping(finish["active"], ports)
        need(last > first and not finish["cleared"]["filters"], "network close")
        timeline = [json.loads(line) for line in archive.extractfile("resources.jsonl")]
        times = [r["monotonic_ns"] for r in timeline]
        need(all(t > s for s,t in zip(times,times[1:])), "resource timeline")
        minima = {key: min(r[key] for r in timeline) for key in ("tmpfs_free_bytes", "ext4_free_bytes")}
        need(min(minima.values()) >= FLOOR, "historical floor")
        prior_usage = {}
        for i, arm in enumerate(run["order"]):
            key = f"block-{i:03}"
            block = evidence(key)
            equal([block["index"], block["arm"], block["passed"], block["placement_stable"],
                   block["write_counters_unchanged"]], [i, arm, True, True, True], "block")
            equal(block["write_counters"]["before"], block["write_counters"]["after"], "mutation")
            for edge in ("before", "before-issue", "after"):
                placement(run, plan, evidence("owners-" + key + "-" + edge), spec, key + "-" + edge)
            for tag in ("warmup", "measurement"):
                phase = block[tag]
                name = key + "-" + tag
                expected = run["warmup_operations" if tag == "warmup" else "operations_per_block"]
                cpu = evidence("cpu-" + name)
                equal([cpu["phase"], cpu["block_index"]], [tag, i], "cpu name")
                w, drain = observe_phase(spec, run, phase, cpu, evidence("quickack-" + name),
                                         group, control, prior_usage, expected)
                begin = phase["clock"]["start_mono_ns"]
                end = begin + phase["phase"]["elapsed_ns"]
                need(times[0] <= begin < end <= times[-1], "resource coverage")
                need(start["sample_mono_ns"] <= begin and end <= finish["active"]["sample_mono_ns"],
                     "network coverage")
                attempts = phase["phase"]["attempts"]
                for j, (row, slot, submit, reap) in enumerate(zip(attempts, plan["slots"][:expected],
                                                                  phase["releases"], phase["reaps"], strict=True)):
                    equal([row["id"], row["issue"], row["endpoint_slot"], row["owner_slot"],
                           submit["id"], submit["sequence"], reap["id"], reap["sequence"]],
                          [j, None, slot["endpoint"], slot["owner"], j, 2*j, j, 2*j+1], "closed order")
                    need(row["done_ns"] <= reap["reaped_ns"], "collect before done")
                equal(phase["active_at_window_end"], 1, "last release precedes final collect")
                rows.append(dict(block=i, arm=arm, phase=tag, count=expected, window_ticks=w, drain_ticks=drain,
                                 final_done_at_window=int(attempts[-1]["done_ns"] <= phase["window_end_ns"]),
                                 still_owned_by_runner=phase["active_at_window_end"]))
    out.mkdir()
    with (out / "phases.csv").open("x", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    result = dict(scope="section_175c_archived_128B_C1_only", archive_sha256=ARCHIVE_SHA,
                  owner_pair_sha256=S2_OWNERS, boundaries=1+3*len(run["order"]), member_count=3,
                  member_generation_fields=run["members"] and [m["connection_generation"] for m in run["members"]],
                  full_map_pairs=271, submitted_generation_is_live_ack=False, network_filters=6,
                  delay_ns=99968, netem_packets_delta=last-first, individual_rtt_measured=False,
                  resource_samples=len(times), minima=minima, observed_phases=len(rows),
                  ids=sum(r["count"] for r in rows), window_ticks=sum(r["window_ticks"] for r in rows),
                  drain_ticks=sum(r["drain_ticks"] for r in rows),
                  done_before_collect=sum(r["final_done_at_window"] for r in rows),
                  prior_refusals_reopened=0, prior_refusals_checked=29,
                  actual_calibrations=0, execution_authorized=False, issued_gets=0)
    emit(out / "control.json", result)
    print(result)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    replay(cli.parse_args().out)
