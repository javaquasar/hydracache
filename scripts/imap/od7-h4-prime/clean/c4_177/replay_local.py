"""Replay local C4 blocks, recalculate nearest ranks, CPU and depth. Never issues GETs."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from pathlib import Path
import tarfile
import hashlib

import check_block as ck
import contracts
import matrix
from matrix import need, p99, save
from loopback import read, sha

HERE = Path(__file__).resolve().parent
PROTOCOL = matrix.ROOT / "docs/testing/imap/0.75/od7-local-177/PROTOCOL.md"
ROLES = ("all", "F0", "F1", "L2")
PROCESSES = ("generator", "F0", "F1", "L2", "triple")


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def manifest(root, path, omit=()):
    lines = path.read_text("utf8").splitlines()
    actual = {f.relative_to(root).as_posix(): sha(f) for f in root.rglob("*")
              if f.is_file() and f not in omit}
    need(len(lines) == len(actual) and set(lines) == {s+"  "+p for p, s in actual.items()},
         "manifest, input contents or file list mismatch")
    return actual


def binding(series, build, rows):
    inputs = series / "inputs.json"
    seal = read(inputs)
    matrix.verify_s2()
    with tarfile.open(build / "binaries.tar.gz") as arc:
        files = {Path(m.name).name: hashlib.file_digest(arc.extractfile(m), "sha256").hexdigest()
                 for m in arc if m.isfile()}
    need(len(files) == 2 and files["hydracache-server"] ==
         (build.parent / "control.sha256").read_text().split()[0], "server differs")
    # The acquisition copy is immutable. A subsequent local-only launcher
    # additionally verifies exports before resuming the prefix.
    acquired = build.parent / "used/loopback.py"
    if acquired.is_file():
        need(sha(acquired) == "b3efa43e7859f392f143cbbfd7a078bb47801866db255e0090b976840da15cd8",
             "unknown acquisition copy")
    else:
        acquired = HERE / "loopback.py"
    expected = dict(protocol=sha(PROTOCOL), references=sha(build / "export.sha256"),
                    matrix=sha(HERE / "matrix.py"), build=files, tools=sha(acquired),
                    local_only=True, stand_authorized=False, qualification=False)
    need(seal == expected, "inputs changed")
    native = contracts.verify(build / "export")
    need(native["passed"] and native["phase_count"] == 160, "native contract check")
    refs = manifest(build / "export", build / "export.sha256")
    previous = None
    for row in rows:
        key = row.attempt_id
        root = series / key
        reserve = root / "reserved.json"
        need(read(reserve) == dict(attempt=key, plan=refs[key+".json"], inputs=sha(inputs),
                                   ordinal=row.ordinal, previous=previous), f"{key}: wrong reservation")
        confirmed = root / "confirmed.json"
        sums = root / "SHA256SUMS"
        closed = root / "evidence/closed.json"
        need(read(confirmed) == dict(reservation=sha(reserve), evidence=sha(sums),
                                     closed=sha(closed), exit_code=0, attempt=key)
             and (root / "result.code").read_text().strip() == "0"
             and b"1 passed" in (root / "output.log").read_bytes(), f"{key}: unconfirmed")
        previous = sha(confirmed)
    return previous


def active_at_entry(attempts):
    starts = Counter(t["primary"]["start_ns"] for t in attempts)
    active = []
    for t in sorted(attempts, key=lambda a: a["primary"]["start_ns"]):
        owner, start = t["owner_slot"], t["primary"]["start_ns"]
        active = [(o, end, s) for o, end, s in active if end > start]
        prior = [o for o, end, s in active if s < start]
        need(len(prior) <= 3, "more than four SDK calls")
        yield (t, len(prior), prior.count(owner), starts[start] > 1)
        active.append((owner, t["primary"]["reply_ns"], start))


def position(args):
    series, build, row = args
    key = row.attempt_id
    folder = series / key
    root = folder / "evidence"
    sums = folder / "SHA256SUMS"
    files = manifest(folder, sums, {sums, folder/"reserved.json", folder/"confirmed.json"})
    native = read(build / "export" / (key+".json"))
    startup = read(root / "s2-admission.json")["Ok"]
    s2 = {p.name: read(p) for p in (folder / "s2").iterdir()}
    need(s2 == dict(startup["proofs"], **{"roster.json": startup["roster"]}), "S2 on-disk proof mismatch")
    need({p.name for p in root.iterdir() if p.is_dir()} ==
         {f"block-{i:03d}" for i in range(len(row.order))}, "partial or extra block")
    closed = read(root / "closed.json")
    hz = closed["clock_ticks"]
    need(type(hz) is int and hz > 0 and
         closed == dict(blocks=len(row.order), clock_ticks=hz, order=row.order, passed=True,
                        network="loopback", qualification=False, position=key), "invalid closure")
    previous_ack = {}
    last_seq = [0]*3
    latency = defaultdict(list)
    cpu = Counter()
    depths = Counter()
    high = Counter()
    windows = []
    cpu_rows = []
    depth_times = []
    measured = warm = 0
    for index, arm in enumerate(row.order):
        block = root / f"block-{index:03d}"
        local = read(block / "local.json")
        need(local["position"] == key and local["order"] == row.order and local["clk_tck"] == hz
             and local["map_sha256"] == matrix.MAP and local["dispatch_scope"] == "planned_only"
             and local["warmup"] == native["warmup"] and local["measurement"] == native["measurement"]
             and read(block / "contracts-before.json") == native["contracts"][2*index:2*index+2],
             f"{key}: native contract mismatch")
        for shared in ("s2-admission", "owners-initial", "owners-preload", "preload"):
            name = shared+".json"
            need(sha(block/name) == sha(root/name), "position startup changed")
        result = ck.check_block(block, row.policy, row.payload_bytes, row.warmup_operations,
                                row.operations_per_block, index, previous_ack)
        for label in ("before", "before-issue", "after"):
            pages = read(block / f"owners-{label}.json")["Ok"]["observation"]["pages"]
            seq = [page["sequence"] for page in pages]
            need(len(seq) == 3 and all(a <= b for a, b in zip(last_seq, seq)), "owner sequence went backwards")
            last_seq = seq
        for phase in ("warmup", "measurement"):
            v = result["phases"][phase]
            raw = read(block / (phase+".json"))
            records = raw["phase"]["attempts"]
            for scope, hist in v["depths"].items():
                window = raw["window_end_ns"]
                need(sum(hist["window_ns"]) == window and
                     sum(hist["drain_ns"]) == raw["phase"]["elapsed_ns"]-window, "missing depth time")
                for level in range(5):
                    depth_times.append(dict(position=key,index=index,arm=arm,phase=phase,scope=scope,
                                            depth=level,window_ns=hist["window_ns"][level],
                                            drain_ns=hist["drain_ns"][level]))
            ack = v["quickack"]
            def total(kind, stat):
                return sum(slot[kind][stat] for slot in ack.values())
            windows.append(dict(position=key, index=index, arm=arm, phase=phase, count=len(records),
                                window_ns=raw["window_end_ns"], elapsed_ns=raw["phase"]["elapsed_ns"],
                                sdk_ge_1200us=v["metrics"]["all"]["sdk_ge_1200000"],
                                value_ok=total("value","successes"), value_skipped=total("value","skipped"),
                                update_ok=total("window_update","successes"),
                                update_skipped=total("window_update","skipped"), **v["continuous"]))
            for j, proc in enumerate(PROCESSES[:4]):
                w = v["cpu"]["window"]["processes"][j]
                tail = v["cpu"]["drain"]["processes"][j]
                ticks, drain = w["user_ticks"] + w["system_ticks"], tail["user_ticks"] + tail["system_ticks"]
                cpu_rows.append(dict(position=key, index=index, arm=arm, phase=phase, process=proc,
                                     clk_tck=hz, count=len(records), window_ticks=ticks, drain_ticks=drain))
                if phase == "measurement":
                    for p in ([proc, "triple"] if j else [proc]):
                        cpu[arm,p,"window"] += ticks
                        cpu[arm,p,"drain"] += drain
            if phase == "warmup":
                warm += len(records)
                continue
            measured += len(records)
            for item, depth, same, tied in active_at_entry(records):
                rpc = item["primary"]
                sample = (rpc["reply_ns"] - item["scheduled_ns"], rpc["reply_ns"] - rpc["start_ns"])
                for role in ("all", ck.ROLES[item["owner_slot"]]):
                    latency[arm,role].append(sample)
                    depths[arm,role,depth,same,tied] += 1
                    high[arm,role,depth,same,tied] += sample[1] >= ck.SDK_LIMIT_NS
    ranks = []
    cpus = []
    for arm in "AB":
        count = row.order.count(arm)*row.operations_per_block
        for role, expected in zip(ROLES, (49152,16500,16324,16328) if row.phase=="full" else (2048,694,680,674)):
            values = latency[arm,role]
            need(len(values) == expected, "role count differs")
            ranks.append(dict(position=key, arm=arm, role=role, count=expected, rank=(99*expected+99)//100,
                              schedule_ns=p99([x for x,y in values]), sdk_ns=p99([y for x,y in values]),
                              sdk_ge_1200us=sum(y >= ck.SDK_LIMIT_NS for x,y in values)))
        for proc in PROCESSES:
            ticks = cpu[arm,proc,"window"]
            cpus.append(dict(position=key, arm=arm, process=proc, clk_tck=hz, count=count, window_ticks=ticks,
                             drain_ticks=cpu[arm,proc,"drain"], ns_get=round(ticks*1e9/hz/count,6)))
    parallel = [dict(position=key,arm=a,role=r,active=d,same_owner=s,tied_start=int(t),
                     count=depths[a,r,d,s,t], sdk_ge_1200us=high[a,r,d,s,t]) for a,r,d,s,t in sorted(depths)]
    print(key, "verified", len(windows), "phases", flush=True)
    pos = dict(position=key, policy=row.policy, payload_bytes=row.payload_bytes, order=row.order,
               phases=len(windows), warmup=warm, measured=measured, exported=len(files),
               s2=sha(root/"s2-admission.json"), manifest=sha(sums))
    return startup["roster"]["id"], dict(positions=[pos], phases=windows, ranks=ranks,
                                         parallelism=parallel, depth_times=depth_times, cpu=cpus, cpu_windows=cpu_rows)


def comparisons(rows, tables):
    ranks = {(v["position"],v["arm"],v["role"]):v for v in tables["ranks"]}
    cpu = {(v["position"],v["arm"],v["process"]):v for v in tables["cpu"]}
    def payload(key):
        return {arm: {r: ranks[key,arm,r] for r in ROLES} for arm in "AB"}
    groups, costs = [], []
    for offset in range(4,len(rows),2):
        before, after = sorted(rows[offset:offset+2], key=lambda v: v.policy)
        b, e = before.attempt_id, after.attempt_id
        pair = matrix.compare_pair(before, payload(b), after, payload(e))
        for arm in "AB":
            tag = dict(payload_bytes=before.payload_bytes, traversal=before.replicate,
                       run_order="".join(p.policy for p in rows[offset:offset+2]), arm=arm)
            for role in ROLES:
                x, y = ranks[b,arm,role], ranks[e,arm,role]
                for clock in ("schedule","sdk"):
                    a, c = x[clock+"_ns"], y[clock+"_ns"]
                    primary = role == "all" and clock == "schedule"
                    limit = pair["arms"][arm]["bound_ns"]
                    groups.append(dict(**tag, role=role, clock=clock, count=x["count"], b_ns=a, e_ns=c,
                                       delta_ns=c-a, delta_pct=round(100*(c-a)/a,6),
                                       limit_ns=limit if primary else "",
                                       within_local_bound=int(pair["arms"][arm]["passed"]) if primary else ""))
            for proc in PROCESSES:
                base, end = cpu[b,arm,proc], cpu[e,arm,proc]
                need(base["clk_tck"] == end["clk_tck"] and base["count"] == end["count"], "different CPU units")
                x, y = base["window_ticks"], end["window_ticks"]
                costs.append(dict(**tag, process=proc, b_ns_get=base["ns_get"], e_ns_get=end["ns_get"],
                                  delta_ns_get=round((y-x)*1e9/base["clk_tck"]/base["count"],6),
                                  delta_pct=round((y-x)*100/x,6) if x else ""))
    return groups, costs


def replay(section, out, through, jobs):
    need(through in (4,6,8,10,12) and jobs > 0, "use a complete coverage prefix")
    rows = matrix.roster()[:through]
    series, build = section / "functional-01", section / "rust02"
    if through == 12:
        need({p.name for p in series.iterdir()} == {"inputs.json", *(r.attempt_id for r in rows)},
             "unexpected position")
    tip = binding(series,build,rows)
    tables = defaultdict(list)
    args = [(series,build,r) for r in rows]
    if jobs == 1:
        results = list(map(position,args))
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(position,args))
    need(len({uid for uid,t in results}) == len(rows), "S2 startup reused")
    for uid, data in results:
        for name, entries in data.items():
            tables[name].extend(entries)
    deltas, costs = comparisons(rows, tables)
    if deltas:
        tables.update(deltas=deltas, cpu_deltas=costs)
    checks = [r for r in deltas if r["within_local_bound"] != ""]
    need(len(checks) == through - 4, "incomplete comparisons")
    total = sum(v["measured"] for v in tables["positions"])
    warm = sum(v["warmup"] for v in tables["positions"])
    phases = tables["phases"]
    need(total + warm == sum(x["refills"]+4 for x in phases)
         == sum(x["value_ok"]+x["value_skipped"] for x in phases), "receipt totals")
    for v in tables["ranks"]:
        subset = [p for p in tables["parallelism"] if (p["position"],p["arm"],p["role"]) ==
                  (v["position"],v["arm"],v["role"])]
        need(all(sum(p[k] for p in subset) == v[k] for k in ("count","sdk_ge_1200us")), "overlap denominator")
    summary = dict(section=177, local_loopback=True, protocol=sha(PROTOCOL), chain=tip, checks=len(checks),
                   positions=len(rows), phases=len(phases), blocks=len(phases)//2, unique_s2=len(rows),
                   complete=through == 12, measured=total, warmup=warm,
                   refills=sum(x["refills"] for x in phases), drained=sum(x["drained_slots"] for x in phases),
                   value_successes=sum(x["value_ok"] for x in phases), value_skipped=sum(x["value_skipped"] for x in phases),
                   window_update_successes=sum(x["update_ok"] for x in phases),
                   window_update_skipped=sum(x["update_skipped"] for x in phases),
                   within_local_bound=sum(r["within_local_bound"] for r in checks),
                   stand_issued=0, stand_eligible=False, stand_result=None, qualification=False)
    out.mkdir()
    for name, data in tables.items():
        table(out / (name.replace("_","-")+".csv"), data)
    save(out / "summary.json", summary)
    print(summary,flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("out", type=Path)
    cli.add_argument("--through", type=int, default=12)
    cli.add_argument("--jobs", type=int, default=2)
    replay(**vars(cli.parse_args()))
