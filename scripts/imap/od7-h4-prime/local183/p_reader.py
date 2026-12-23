"""Read the primary observations of one §183 P position to reconstruct a decision."""
from argparse import ArgumentParser
from collections import Counter
import csv
from hashlib import sha256
from pathlib import Path
import sys

from p_format import (
    CPU, CLOCKS, ROLES, EVIDENCE, MAP, MIB, RATE, REGISTRATION, digest, emit, encode, exact, fresh, integer,
    load, native_capture, need, open_in, owner_reference, position, prior,
)
from archive_replay import previous


def load_run(root):
    path = root/"evidence/run.json"
    run = load(path)
    if run.get("model") is True:
        need(not (root/"p-binding.json").exists(), "mixed model and native metadata")
        return run
    need(not {"model","position","registration_sha256"} & run.keys(), "native receipt was edited")
    binding = load(root/"p-binding.json")
    exact([binding["source_kind"],binding["run_sha256"],binding["space_sha256"]],
          ["native",digest(path),digest(root/"p-space.json")],"native run binding")
    return dict(run,model=False,position=binding["position"],registration_sha256=binding["registration_sha256"])


def blocks(root, row):
    """Repeatably decode one complete native block at a time."""
    for i in range(len(row["order"])):
        yield load(root / "evidence" / f"block-{i:03}.json")


def readings(root, row):
    for i in range(len(row["order"])):
        yield load(root / "evidence" / f"p-close-cpu-block-{i:03}.json")


def numbers(a, b):
    return sum(b[key] - a[key] for key in ("user_ticks","system_ticks"))


def ordering(values, label, floor=0):
    need(all(integer(n, floor) for n in values) and values == sorted(values), label)


def cpu_phase(run, phase, previous_by_role, close=None):
    hz = run["clk_tck"]
    need(type(hz) is int and hz == 100, "explicit 100 Hz CPU frequency")
    resources = phase["resources"]
    keys = ("before","window_end","after")
    exact(sorted(resources),sorted(keys),"CPU boundaries")
    frames = [resources[e] for e in keys]
    if close is not None:
        frames += [close["before"],close["after"]]
    clocks = phase["clock"]
    origin = clocks["bridge_before_ns"] + clocks["start_lead_ns"]
    result = {}
    for i, (role,proc, *samples) in enumerate(zip(CPU,run["processes"],*frames,strict=True)):
        samples = list(samples)
        require_role = ["generator",None] if i == 0 else ["member",i-1]
        exact([proc["role"],proc["slot"]],require_role,"wrong process role")
        need(integer(proc["pid"],1) and all(v["process"]==proc for v in samples),"CPU process identity")
        stamps = [v[k] for v in samples for k in ("read_begin_mono_ns","read_end_mono_ns")]
        ordering(stamps,"CPU snapshot order")
        need(stamps[1]<=clocks["bridge_before_ns"] and origin+phase["window_end_ns"]<=stamps[2]
             and origin+phase["phase"]["elapsed_ns"]<=stamps[4],"CPU clock seam")
        counters = []
        for v in samples:
            need(set(v["usage"])=={"Ok"},"missing CPU snapshot")
            items = v["usage"]["Ok"]
            exact(sorted(items),["start_ticks","system_ticks","user_ticks"],"wrong CPU counters")
            counters.append(items)
        start = counters[0]["start_ticks"]
        need(integer(start,1) and all(v["start_ticks"]==start for v in counters),
             "CPU process incarnation changed")
        if role in previous_by_role:
            old_start, stop, totals = previous_by_role[role]
            need(old_start==start and stop <= stamps[0],"CPU incarnation or overlapping phases")
        else:
            totals = counters[0]
        for field in ("user_ticks","system_ticks"):
            ordering([totals[field],*(v[field] for v in counters)], "CPU counter fell or is absent")
        previous_by_role[role] = start, stamps[-1], counters[-1]
        window = numbers(counters[0],counters[1])
        drain = numbers(counters[1],counters[2])
        result[role] = dict(window=window,drain=drain,total=window+drain,
                            gate=numbers(counters[3],counters[4]) if close is not None else None)
    return result


def checked_phase(pair, phase, run, plan, n, marked, seen, label):
    generator = run["arm_a"]["generator"]
    expected = {**plan,"slots":plan["slots"][:n]}
    out = pair.verify_block_ledger(phase,generator,n,label,expected)
    want = dict(status="verified",planned=n,released=n,issued=n,reaped=n,unissued=0,terminal_failures=0)
    exact({k:out[k] for k in want},want,f"{label}: case incomplete")
    need(phase["passed"] is True and phase.get("request_identities") is None,f"{label}: partial issue")
    if generator=="linux":
        values = phase["releases"]
        a,b = values[0],values[-1]
        planned = b["deadline_mono_ns"]-a["deadline_mono_ns"]
        actual = b["producer_release_mono_ns"]-a["producer_release_mono_ns"]
        need(actual>0 and planned>0 and 100*abs(actual-planned)<=actual,f"{label}: release rate outside 1%")
        thread = phase["timer"]["thread"]
        need(thread["affinity"] == [4] and integer(thread["tid"],1)
             and thread["entered_mono_ns"] <= a["decision_mono_ns"]
             and thread["stopped_mono_ns"] >= b["producer_release_mono_ns"], f"{label}: Linux timer boundary")
    else:
        need(generator=="c1" and phase["timer"] is None,f"{label}: timer on C1")
    timer = pair.timer_lifecycle(phase,generator,True,label,prepared=True)
    transport = pair.verify_transport(phase,marked,True,seen,label)
    need(not marked or transport["complete_poll_joins"]==n,f"{label}: SDK missing GET")
    result = {k:out[k] for k in ("released","reaped","completed_in_window","completed_in_drain",
                                "window_ns","drain_ns","active_at_window_end")}
    result["timer"] = timer
    return result


def check_plan(run, row, plan):
    expected = dict(model=run["model"],registration_sha256=digest(REGISTRATION),position=row["key"],
        clk_tck=100, map_sha256=MAP, payload_bytes=128, partitions=271, kind="owner_get",
        order=row["order"],operations_per_block=row["samples_per_block"],
        warmup_operations=row["warmups_per_block"], quickack_variant=row["policy"], seed=75007,
        stage="calibration" if row["stage"]=="P-short" else "observation",
        observation_sensors="both", network_kind="private_netns", replication_factor=2,
        arm_a=dict(generator=row["generator"].lower(),marked=False),
        arm_b=dict(generator=row["generator"].lower(),marked=True),rate=RATE,tcp_wire=None,
        paced_in_flight_limit=1024)
    exact({k:run[k] for k in expected},expected,"profile or run registration differs")
    need(type(run["model"]) is bool,"synthetic/live origin absent")
    n = row["samples_per_block"]
    exact([len(run["processes"]),len(run["members"]),len(plan["slots"])],[4,3,n],"process and plan roster")
    need(len({p["pid"] for p in run["processes"]})==4,"duplicate CPU PID")
    place = plan["placement"]
    members = place["members"]
    need(len(members)==len({m["node_id"] for m in members})==3 and len(place["primary"])==271
         and set(place["primary"])=={0,1,2},"primary roster")
    exact([place["leader"]["node_id"],place["leader"]["term"]],[members[2]["node_id"],1],"leader or term changed")
    for slot, member in enumerate(run["members"]):
        exact([member["slot"],member["connection_generation"],member["node_id"],member["pid"],member["loopback"]],
              [slot,75001+slot,members[slot]["node_id"],run["processes"][slot+1]["pid"],True],"live member binding")
    exact([plan["family"],plan["route"],plan["payload_bytes"],plan["seed"],plan["phase"]],
          ["read","owner",128,75007,"h4-ax42"],"workload plan")
    canonical = owner_reference()
    exact(place["primary"],canonical["primary"],"primary map changed")
    for i, slot in enumerate(plan["slots"]):
        partition, = slot["partitions"]
        need(integer(partition) and partition==canonical["partitions"][i%271],"canonical partition order")
        exact([slot["id"],slot["owner"],slot["endpoint"],slot["operation"]],
              [i,canonical["owners"][i%271],canonical["owners"][i%271],"get"],"plan changed owner or ID")


def sdk_counts(path, phase, run, label, previous_counts):
    receipt = load(path)
    owner_counts = Counter(a["owner_slot"] for a in phase["phase"]["attempts"])
    variant = run["quickack_variant"]
    exact([receipt["schema_version"],receipt["map_sha256"],receipt["reference_sha256"],
           receipt["quickack_variant"],receipt["planned"],receipt["window"],len(receipt["slots"])],
          [2,MAP,run["reference_sha256"],variant,sum(owner_counts.values()),label,3],"SDK receipt binding")
    for slot,item in enumerate(receipt["slots"]):
        expected = owner_counts[slot]
        exact([item["slot"],item["variant"],item["expected_values"]],[slot,variant,expected],"SDK receipt slot")
        for family in ("value","window_update"):
            before, after = (item[e][family] for e in ("before","after"))
            keys = ("attempts","successes","failures","unbound","skipped")
            old = previous_counts.get((slot,family),before)
            delta = {}
            for key in keys:
                ordering([old[key],before[key],after[key]],"SDK counter fell")
                delta[key] = after[key]-before[key]
            need(before["attempts"]==before["successes"] and after["attempts"]==after["successes"]
                 and before["failures"]==after["failures"]==before["unbound"]==after["unbound"]==0,"QUICKACK failed")
            if family=="value":
                wanted = expected if variant=="E" else 0
                exact([delta["attempts"],delta["skipped"]],[wanted,expected-wanted],"wrong Value QUICKACK count")
            elif variant=="B":
                exact([before["attempts"],after["attempts"]],[0,0],"disabled WINDOW_UPDATE call")
            previous_counts[slot,family] = after


def receipts_for(block):
    return block["server_marks"] if block["marked"] else block["server_off"]["Ok"]


def gate_reader(root, row):
    files = sorted((root/"diag").glob("h4-gate-*.json"))
    epoch = 0
    before_bytes = [0]*3
    for index,(arm,block,close) in enumerate(zip(row["order"],blocks(root,row),readings(root,row),strict=True)):
        marked = arm == "B"
        phase = block["measurement"]
        if marked:
            epoch += 1
            g = load(root/"diag"/f"h4-gate-{epoch:03}.json")
            exact([g["epoch"],g["enabled"],g["issue"],g["prior_total_file_bytes"]],
                  [epoch,True,None,before_bytes],"missing or corrupt open gate")
            unchanged = [dict(written=0,dropped=0,total_file_bytes=n) for n in before_bytes]
            exact(g["receipts"],unchanged,"open gate changed capture")
            warm_finished = max(s["read_end_mono_ns"] for s in block["warmup"]["resources"]["after"])
            ordering([warm_finished,g["request_started_mono_ns"],g["ack_observed_mono_ns"],
                      phase["clock"]["bridge_before_ns"]],"open clock or markers on warmup")
        epoch += 1
        g = load(root/"diag"/f"h4-gate-{epoch:03}.json")
        marks = receipts_for(block)
        exact([g["epoch"],g["enabled"],g["issue"],g["prior_total_file_bytes"],g["receipts"],marks["epoch"]],
              [epoch,False,None,before_bytes,marks["receipts"],epoch],"missing, wrong or partial close gate")
        ordering([max(v["read_end_mono_ns"] for v in close["before"]),g["request_started_mono_ns"],
                  g["ack_observed_mono_ns"],min(v["read_begin_mono_ns"] for v in close["after"])],
                  "close gate timestamps")
        before_bytes = [r["total_file_bytes"] for r in marks["receipts"]]
        yield g
    exact([f.name for f in files],[f"h4-gate-{i:03}.json" for i in range(1,epoch+1)],"additional or missing gate")
    need(not any(root.glob("**/local-buffer-faults.json")) and
         not any(root.glob("**/od7-local-buffer-fault")),"late recorder fault")


def native_streams(root, run, seal, terminal):
    exact([seal["schema_version"],seal["errors"],seal["gate_receipts"],len(seal["files"])],
          [1,[],"h4-gate-NNN.json",3],"native seal or late fault")
    sizes = [item["bytes"] for item in seal["files"]]
    need(all(integer(n,1) for n in sizes) and 3*sum(sizes)<=4096*MIB,"native capture exceeds the three-export cap")
    for slot, info in enumerate(seal["files"]):
        filename = f"h4-member-{slot}.tsv"
        exact([info["slot"],info["file"]],[slot,filename],"native member order")
        path = root/"native"/f"member-{slot}"/"od7-read-trace.tsv" if run["model"] else root/"diag"/filename
        size = info["bytes"]
        with open_in(path) as stream:
            raw = stream.read(size+1)
        need(len(raw)==size and raw.endswith(b"\n"),"truncated or oversized TSV")
        exact([len(raw),raw.count(b"\n"),sha256(raw).hexdigest()],
              [info["bytes"],info["rows"],info["sha256"]],"native TSV differs from seal")
        exact(info["last_ack"],dict(epoch=terminal["epoch"],enabled=False,receipt=terminal["receipts"][slot]),
              "final acknowledgement differs from last gate")
        need(terminal["receipts"][slot]["total_file_bytes"]==len(raw),"last gate does not cover native TSV")
        yield raw


def nearest(values):
    need(values and all(integer(v[0],1) for v in values),"no positive p99 population")
    ordered = sorted(values)
    rank = (99*len(values)+99)//100
    return len(ordered),rank,ordered[rank-1][0],ordered[rank:]


def latency_gate(a,b):
    return integer(a,1) and integer(b,1) and 20*abs(b-a)<=a


def tick_gate(a,b):
    return integer(a,33) and integer(b) and 5*(b+32)<=6*(a-32)


def gates(samples, full):
    results, tail = [], []
    for group in ROLES:
        for clock in CLOCKS:
            row = dict(group=group,clock=clock)
            for letter in "AB":
                part = samples[letter,clock]
                if group!="all":
                    part = [r for r in part if r[-1]==int(group[1])]
                n, rank, ns, out = nearest(part)
                tail.extend(dict(arm=letter,group=group,clock=clock,ns=t,block=b,id=i,slot=slot,
                                 tied_with_p99=t==ns) for t,b,i,slot in out)
                row.update({f"count_{letter.lower()}":n,f"rank_{letter.lower()}":rank,
                            f"p99_{letter.lower()}_ns":ns})
            row["gate"] = latency_gate(row["p99_a_ns"],row["p99_b_ns"]) if full else None
            results.append(row)
    return results,tail


def short_roster(short, row, run, campaign=None):
    from p_format import CELLS
    need(short is not None and len(short)==5, "all five successful short P positions are required")
    exact([s["cell"] for s in short],list(CELLS),"short P roster or order")
    expected = load(REGISTRATION)["positions"][:5]
    for s,r in zip(short,expected,strict=True):
        exact([s["position"],s["stage"],s["source_kind"],s["registration_sha256"]],
              [r["key"],"P-short","model" if run["model"] else "native",digest(REGISTRATION)],
              "different short registration or source kind")
        need(s["decision"]["calibration_passed"] is True and s["joined"]==2048 and s["coverage"]["blocks"]==4,
             "unsuccessful short P")
        if campaign is not None:
            checked = read_position(campaign/r["key"],r)
            exact(s,checked,"short primary data do not reproduce the supplied summary or peak")
    peak, = [s["space"]["peak"] for s in short if s["cell"]==row["cell"]]
    return peak


def space_data(root, run, row, short, raw_bytes):
    doc = load(root/"p-space.json")
    exact([doc["model"],doc["position"],doc["calibration"]],[run["model"],row["key"],row["cell"]],"volume position")
    observations = doc["per_block"]
    exact([s["index"] for s in observations],list(range(len(row["order"]))),"missing volume sample")
    keys = ("raw","temp","persistent")
    need(doc["clock"]=="CLOCK_MONOTONIC" and integer(doc["captured_before"],1),
         "space clock witness missing")
    prev_stamp = doc["captured_before"]
    for s,block,close in zip(observations,blocks(root,row),readings(root,row),strict=True):
        warmup = min(x["read_begin_mono_ns"] for x in block["warmup"]["resources"]["before"])
        ordering([prev_stamp,s["sampled_mono_ns"],warmup],"space sample not fresh before issue")
        # The free-space sample precedes issue. Peaks describe the completed
        # block and are deliberately accounted outside that sample interval.
        prev_stamp = max(v["read_end_mono_ns"] for v in close["after"])
        exact(s["native_available"],dict(root=block["free_root_bytes"],evidence=block["free_evidence_bytes"]),
              "space evidence differs from original block")
        need(all(integer(value,64*MIB) for value in s["native_available"].values()),"original space below 64 MiB")
        need(all(integer(s[k],1) for k in keys),"invalid volume counters")
        need(all(integer(s["free"][v],64*MIB) for v in ("local","temp","persistent")) and
             (row["stage"]=="P-short" or s["free"]["persistent"]>=128*MIB),"protected volume reserve")
    need(observations[-1]["raw"]>=raw_bytes,"recorded raw peak excludes retained TSV")
    free=doc["fresh_free"]
    exact(sorted(free),["local","persistent","temp"],"fresh volume roster")
    need(all(integer(n,64*MIB) for n in free.values()),"fresh space below 64 MiB")
    if row["stage"]=="P-short":
        peak = {k:max(s[k] for s in observations) for k in keys}
        exact(doc["observed_peak"],peak,"calibration peaks disagree")
        return dict(peak=peak,free=free,forecast=None)
    exact(doc["observed_peak"],None,"full position cannot declare a calibration peak")
    peak = short_roster(short,row,run)
    forecast = prior.budget(row["generator"],peak,free)
    need(forecast["passed"],"insufficient fresh storage")
    return dict(peak=peak,free=free,forecast=forecast)


def read_position(root, row, short=None, *, include_details=False):
    """Read independently. Passing measurements never grant execution authority."""
    root = Path(root)
    exact(row,position(row["key"]),"unregistered position")
    full = row["stage"]=="P-full"
    need(not full or (short is not None and len(short)==5),"all five successful short P positions are required")
    run = load_run(root)
    if full:
        short_roster(short,row,run,root.parent)
    observed = [f.name.removesuffix(".gz") for f in (root/"evidence").glob("block-*.json*")]
    exact(sorted(observed),[f"block-{i:03}.json" for i in range(len(row["order"]))],"block file roster")
    plan = load(root/"evidence/plan.json")
    plan_hash = sha256(encode(plan)).hexdigest()
    check_plan(run,row,plan)
    pair, _ = previous.private_readers()
    if not run["model"]:
        pair.verify_shared_get_plan(encode(plan),row["samples_per_block"])
    gate_data = list(gate_reader(root,row))
    seal = load(root/"diag/h4-native-seal.json")
    streams = tuple(native_streams(root,run,seal,gate_data[-1]))
    evidence = native_capture(run,row,blocks(root,row),readings(root,row),streams)
    space = space_data(root,run,row,short,sum(evidence["bytes_by_slot"]))
    del streams
    samples = {(arm,clock):[] for arm in "AB" for clock in CLOCKS}
    cpu = {arm:{role:dict(total=0,window=0,drain=0,gate=0) for role in CPU} for arm in "AB"}
    report, phase_cpu, phase_sdk, seen, prior_writes = [], {}, {}, set(), None
    for i,(arm,block,close) in enumerate(zip(row["order"],blocks(root,row),readings(root,row),strict=True)):
        label = f"block-{i:03}"
        marked = arm=="B"
        exact([block["index"],block["arm"],block["generator"],block["marked"],block["issue"],
               block["warmup_count"],block["plan_sha256"]],
              [i,arm,row["generator"].lower(),marked,None,row["warmups_per_block"],plan_hash],"block or plan binding")
        exact(block["placement"],dict(before={"Ok":plan["placement"]},after={"Ok":plan["placement"]}),"block owner placement changed")
        writes = block["write_counters"]
        exact(writes["before"],writes["after"],"mutation during read")
        need(set(writes["before"])=={"Ok"} and block["write_counters_unchanged"] is True,
             "missing mutation counters")
        counts = writes["before"]["Ok"]
        need(isinstance(counts,list) and len(counts)==3,"missing mutation counter slots")
        for counter in counts:
            need(set(counter)=={"ack_count","ack_failed"} and all(integer(v) for v in counter.values()),
                 "invalid mutation counter")
        if prior_writes is not None:
            exact(counts,prior_writes,"mutation count drift between blocks")
        prior_writes = counts
        for stage,n in (("warmup",row["warmups_per_block"]),("measurement",row["samples_per_block"])):
            name = f"{label}-{stage}"
            part = block[stage]
            is_measurement = stage=="measurement"
            clocks = checked_phase(pair,part,run,plan,n,is_measurement and marked,seen,name)
            usage = cpu_phase(run,part,phase_cpu,close if is_measurement else None)
            sdk_counts(root/"evidence"/f"quickack-{name}.json",part,run,name,phase_sdk)
            report.append(dict(label=name,index=i,arm=arm,phase=stage,marked=is_measurement and marked,
                               clock=clocks,cpu=usage))
            if not is_measurement:
                continue
            for role,details in usage.items():
                for segment,value in details.items(): cpu[arm][role][segment] += value
            for get in part["phase"]["attempts"]:
                reply = get["primary"]["reply_ns"]
                identity = i,get["id"],get["owner_slot"]
                samples[arm,"schedule"].append((reply-get["scheduled_ns"],*identity))
                samples[arm,"sdk"].append((reply-get["primary"]["start_ns"],*identity))
    n = row["n_each_arm"]
    exact([len(samples[arm,clock]) for arm in "AB" for clock in CLOCKS],[n]*4,"wrong p99 denominators")
    metrics,tail = gates(samples,full)
    need(all(r["count_a"]==r["count_b"] for r in metrics),"wrong per-role denominators")
    totals = {arm:{k:sum(v[k] for v in cpu[arm].values()) for k in ("window","drain","total","gate")} for arm in "AB"}
    for arm in "AB":
        totals[arm]["by_role"] = cpu[arm]
    passed = all(i["gate"] for i in metrics) if full else None
    cpu_passed = tick_gate(totals["A"]["total"],totals["B"]["total"]) if full else None
    verdict = load(root/"evidence/verdict.json")
    exact([verdict["passed"],verdict["error"],verdict["attempted_blocks"],verdict["planned_blocks"],
           seal["fixture_passed"]],[True,None,len(row["order"]),len(row["order"]),True],"native terminal verdict")
    summary = dict(schema="od7-183-primary-p/v1",source_kind="model" if run["model"] else "native",
                   position=row["key"],registration_sha256=digest(REGISTRATION),stage=row["stage"],cell=row["cell"],
                   generator=row["generator"],order=row["order"],traversal=row["traversal"],joined=evidence["joined"],
                   coverage=dict(warmup=row["warmups"],measurements=row["samples"],blocks=len(row["order"]),
                                 native_bytes=evidence["bytes_by_slot"],gates=len(gate_data)),
                   metrics=metrics,cpu=totals,space=space,
                   decision=dict(technical_valid=True,calibration_passed=not full,
                                 p99_passed=passed,cpu_passed=cpu_passed,
                                 position_passed=(passed and cpu_passed) if full else None,
                                 execution_authorized=False))
    return (summary,report,tail) if include_details else summary


def eligible_for_short_i(rows, cell, results):
    expected = [r for r in rows if r["cell"]==cell and r["stage"]=="P-full"]
    if len(expected)!=2 or len(results)!=2 or len({s["source_kind"] for s in results})!=1:
        return False
    for s,r in zip(results,expected,strict=True):
        metrics = s["metrics"]
        checks = {(m["group"],m["clock"]) for m in metrics}
        if (s["position"],s["order"],s["joined"],s["decision"]["position_passed"]) != (
                r["key"],r["order"],r["n_each_arm"],True):
            return False
        if len(metrics)!=6 or checks != {(role,clock) for role in ROLES for clock in CLOCKS}:
            return False
        if not all(m["gate"] is True and latency_gate(m["p99_a_ns"],m["p99_b_ns"]) for m in metrics):
            return False
        if not tick_gate(s["cpu"]["A"]["total"],s["cpu"]["B"]["total"]):
            return False
    return True


def table(path, result):
    with path.open("x",encoding="utf-8",newline="") as out:
        writer=csv.DictWriter(out,fieldnames=list(result[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(result)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--index",type=int,action="append")
    args = parser.parse_args()
    out = fresh(args.out)
    out.mkdir()
    rows = load(REGISTRATION)["positions"]
    selected = args.index if args.index is not None else range(15)
    need(sorted(set(selected))==list(selected) and all(0<=i<15 for i in selected),"invalid P order")
    collected = []
    summary = []
    need(not any(i>=5 for i in selected) or list(selected)[:5]==list(range(5)),
         "a full P replay must begin with the five short inputs")
    short = []
    for index in selected:
        row=rows[index]
        output=out/row["key"]
        output.mkdir()
        try:
            result,details,tail=read_position(args.root/row["key"],row,short,include_details=True)
        except (ValueError,TypeError,KeyError,OSError) as exc:
            emit(output/"refused.json",dict(position=row["key"],reason=str(exc),execution_authorized=False))
            raise
        if row["stage"]=="P-short":
            short.append(result)
        emit(output/"summary.json",result)
        emit(output/"blocks-summary.json",details)
        table(output/"tails.csv",tail)
        summary.append(result)
        print(row["key"],result["decision"],flush=True)
    emit(out/"summaries.json",summary)
    emit(out/"shorts.json",short)
    for result in summary:
        if result["stage"]=="P-full":
            collected.append(result)
    from p_format import CELLS
    emit(out/"matrix.json",{cell:dict(condition_met=eligible_for_short_i(rows,cell,[r for r in collected if r["cell"]==cell]),
                                    execution_authorized=False) for cell in CELLS})

if __name__=="__main__":
    main()
