"""Read local C1 test receipts without starting a cluster or issuing work."""
from argparse import ArgumentParser
from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
sys.path.insert(0, str(HERE.parent / "local182"))
import c1_admission as prev

PLAN = prev.plan
MIB = 1 << 20
FLOOR = 64 * MIB
ROLES = ("generator", "F0", "F1", "L2")
METRICS = PLAN.METRICS
SCHEMA = "od7-c1-primary-test/v1"
TERM = 1
GENERATIONS = [75001,75002,75003]
OWNERS = HERE / "owners.json"
REGISTRATION = REPO / "docs/testing/imap/0.75/od7-local-182/tables/c1-registration.json"
NATIVE_PLANS = REPO / "target/od7-pipeline-075/section-182/c1/build-04/export/plans.json"
SUPPLEMENT_MISSING = (
    "missing c1_primary: require independent per-slot GET counters, per-ID generation and Value bytes, "
    "numerical free space after each phase and complete resource samples"
)


def need(ok, message):
    if not ok:
        raise ValueError(message)


def digest(blob):
    return sha256(blob).hexdigest()


def canonical(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def json_bytes(blob):
    return json.loads(blob, object_pairs_hook=PLAN.unique)


def within(path, root):
    return path.resolve().is_relative_to(root.resolve()) and not path.is_symlink()


def read(path, limit=64 * MIB):
    need(path.is_file() and not path.is_symlink() and path.stat().st_size <= limit, "unsafe input file")
    return json_bytes(path.read_bytes())


def read_gzip(path, receipt):
    need(path.is_file() and not path.is_symlink() and path.stat().st_size == receipt["gzip_bytes"]
         and 0 < receipt["raw_bytes"] <= 64*MIB and 0 < receipt["gzip_bytes"] <= 64*MIB,
         "invalid packed block dimensions")
    packed = path.read_bytes()
    need(digest(packed) == receipt["gzip_sha256"], "packed block digest")
    import io
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        raw = stream.read(receipt["raw_bytes"] + 1)
    need(len(raw) == receipt["raw_bytes"] and digest(raw) == receipt["raw_sha256"], "raw block seal")
    return json_bytes(raw)


def natural(*numbers):
    return all(type(n) is int and n >= 0 for n in numbers)


def frozen():
    registration = read(REGISTRATION)
    need(digest(REGISTRATION.read_bytes())=="b5a2945b5a16cc9e318a4b9a24cd4cfb23980c9cc2e6063b4484d6f7b26ac4ec"
         and registration["plans_sha256"] == digest(NATIVE_PLANS.read_bytes()), "§182 registration and phase SHA")
    native = read(NATIVE_PLANS)
    _, roster, reference, slots = PLAN.source()
    need(len(roster) == len(registration["positions"]) == 14 and len(native["phases"]) == 208
         and registration["map_sha256"] == PLAN.MAP and native["issued"] == 0
         and registration["planned_counts"] == [100472, 1581056], "C1 registration")
    expected = {}
    for position, declaration in zip(roster, registration["positions"], strict=True):
        name = position["position"]
        need((declaration["position"], declaration["order"], declaration["policy"], declaration["phase_count"])
             == (name, position["order"], position["policy"], 2 * position["block_count"]), "position registration")
        # The source roster is cached across attempts. Attach evidence only to this read.
        expected[name] = {observed["part"]: dict(observed) for observed in reference[name]}
    for item in native["phases"]:
        row = expected[item["position"]][item["part"]]
        need((item["plan"],item["count"],item["label"],item["payload_bytes"],item["value_sha256"])
             == (row["plan_sha256"],row["get_count"],row["label"],4096,PLAN.VALUE_DIGEST.hex()), "phase binding")
        need([item["contract"][name+"_sha256"] for name in ("ordered_keys","ordered_endpoints","schedule")] ==
             [row[name+"_sha256"] for name in ("keys","endpoints","schedule")], "native phase schedule")
        need("contract_sha256" not in row,"reused phase")
        row["contract_sha256"] = digest(canonical(item["contract"]))
    need(all("contract_sha256" in row for group in expected.values() for row in group.values()),"missing phase")
    return registration, roster, expected, slots


def native_refusal_inputs(block):
    # The historic C1 layout is consumed only through primary fields it actually contains.
    need(all(key in block for key in ("arm","index","plan_sha256","warmup","measurement")), "native block shape")
    for phase in ("warmup", "measurement"):
        if block[phase] is not None:
            need("c1_primary" in block[phase], SUPPLEMENT_MISSING)
            need(block[phase].get("transport") is None, "clean C1 transport capture enabled")


def snapshot(snapshot):
    needed={"generation","get_calls","free_bytes","memory_available","temp_bytes","persistent_bytes","term","mono_ns"}
    need(type(snapshot) is dict and set(snapshot) == needed, "numeric C1 resource and counter snapshot required")
    generation,calls = snapshot["generation"],snapshot["get_calls"]
    need(len(generation) == len(calls) == 3 and natural(*generation,*calls) and min(generation) > 0,
         "per-slot generation and independent GET counts")
    need(natural(*(snapshot[key] for key in needed - {"generation", "get_calls"})),
         "numeric C1 resource snapshot")


def process_cpu(raw, run, start, end_window, end, previous):
    rows = raw["resources"]
    need(set(rows) == {"before","window_end","after"},
         "three CPU boundaries required")
    names = run["processes"]
    need(run["clk_tck"] == 100 and type(run["clk_tck"]) is int and len(names) == 4
         and all(natural(p["pid"]) and p["pid"]>0 for p in names)
         and len({p["pid"] for p in names})==4
         and [(p["role"],p["slot"]) for p in names]==[("generator",None),("member",0),("member",1),("member",2)],
         "four process identities and explicit 100 Hz")
    output, tails = {}, []
    for edge in ("before","window_end","after"):
        need(len(rows[edge]) == len(names), "incomplete CPU edge")
    for i,role in enumerate(ROLES):
        samples = [rows[edge][i] for edge in ("before","window_end","after")]
        begin, window, after = samples
        need(all(p["process"] == names[i] and natural(p["read_begin_mono_ns"],p["read_end_mono_ns"])
                 and p["read_begin_mono_ns"] <= p["read_end_mono_ns"] for p in samples)
             and begin["read_end_mono_ns"] <= start
             and start + end_window <= window["read_begin_mono_ns"]
             and window["read_end_mono_ns"] <= after["read_begin_mono_ns"]
             and start + end <= after["read_begin_mono_ns"],"CPU sample clock or process mismatch")
        if previous is not None:
            need(previous[i]["process"] == names[i] and
                 previous[i]["read_end_mono_ns"] <= begin["read_begin_mono_ns"],"CPU phase continuity")
        guards = ([previous[i]] if previous is not None else []) + samples
        raw_counts = [r["usage"]["Ok"] for r in guards]
        need(len({p["start_ticks"] for p in raw_counts}) == 1 and
             all(natural(*p.values()) and set(p)=={"start_ticks","user_ticks","system_ticks"}
                     and p["start_ticks"]>0 for p in raw_counts)
             and all(all(s[f] <= t[f] for f in ("user_ticks","system_ticks"))
                     for s,t in zip(raw_counts,raw_counts[1:])), "CPU counter reset or process restart")
        a,b,c = [d["user_ticks"]+d["system_ticks"] for d in raw_counts[-3:]]
        output[role] = dict(window_ticks=b-a,drain_ticks=c-b,combined_ticks=c-a)
        tails.append(after)
    return output, tails


def reconcile_phase(raw, wanted, run, slot_plan, value_sha, previous, prior_cpu):
    extra = raw["c1_primary"]
    before, after = extra["before"], extra["after"]
    snapshot(before)
    snapshot(after)
    expected_connections = run["generations"]
    start, boundary = raw["clock"]["start_mono_ns"], raw["window_end_ns"]
    phase = raw["phase"]
    end = phase["elapsed_ns"]
    count = wanted["get_count"]
    need(raw["active_at_window_end"] == 1 and raw["timer"] is None and raw["transport"] is None
         and raw["stop_reason"] is None and phase["first_failure_id"] is None and phase["peak_active"] == 1
         and phase["planned"] == count,"closed-loop phase or technical stop")
    need(extra["phase"] == wanted["part"] and extra["contract_sha256"] == wanted["contract_sha256"]
         and extra["phase_plan_sha256"] == wanted["plan_sha256"]
         and extra["observation_source"] == "separate_test_input","phase binding or observation type")
    need(before["term"] == after["term"] == run["term"] and
         before["generation"] == after["generation"] == expected_connections, "term or generation discontinuity")
    need(all(edge["free_bytes"] >= FLOOR for edge in (before,after)), "protected free space below 64 MiB")
    clock = raw["clock"]
    need(natural(start,boundary,end,clock["bridge_before_ns"],clock["bridge_after_ns"]) and
         clock["start_lead_ns"] == 0 and clock["bridge_before_ns"] <= start <= clock["bridge_after_ns"]
         and clock["bridge_after_ns"]-clock["bridge_before_ns"] <= 100_000 and
         0 < boundary <= end and before["mono_ns"] <= start < start+end <= after["mono_ns"],
         "clock/measurement/drain ordering")
    if previous is not None:
        need(previous["get_calls"] == before["get_calls"] and previous["mono_ns"] <= before["mono_ns"]
             and previous["generation"] == before["generation"] and previous["term"] == before["term"],
             "interphase counter or clock continuity")
    attempts, releases, reaps = phase["attempts"],raw["releases"],raw["reaps"]
    obs = extra["observations"]
    need(len(attempts) == len(releases) == len(reaps) == len(obs) == count, "GET ledger or dispatch missing")
    group = {name: [] for name in METRICS}
    p25,p40 = [],[]
    complete_by_window = 0
    previous_done, previous_reap = 0,0
    populations = [0]*3
    for i,(r,release,reap,observation) in enumerate(zip(attempts,releases,reaps,obs,strict=True)):
        slot = slot_plan[i]
        owner = slot["owner"]
        need(r["id"] == release["id"] == reap["id"] == i and
             (r["owner_slot"],r["endpoint_slot"]) == (owner,slot["endpoint"]) and owner == slot["endpoint"],
             "duplicate ID or changed owner endpoint")
        need(observation == [i,expected_connections[owner],slot["partitions"][0],slot["use_index"],0] and
             r["observed_value_sha256"] == value_sha and
             r["issue"] is None and r["primary"]["issue"] is None and r["restore"] is None, "GET generation, plan, outcome or Value")
        scheduled, released = r["scheduled_ns"],r["released_ns"]
        sdk, reply, done = r["primary"]["start_ns"],r["primary"]["reply_ns"],r["done_ns"]
        ordering = [scheduled, release["decision_ns"],released,r["permit_ns"],r["worker_start_ns"],r["key_ready_ns"],
                    sdk,reply,done,reap["reaped_ns"]]
        need(natural(*ordering) and ordering==sorted(ordering) and scheduled == previous_done
             and previous_reap <= released <= boundary and sdk < reply and reap["reaped_ns"] <= end
             and release["sequence"] == 2*i and reap["sequence"] == 2*i+1
             and release["wake_kind"] == "closed" and release["wake_ns"] is None,
             "invalid C1 release, overlap or completion")
        previous_done,previous_reap = done,reap["reaped_ns"]
        populations[owner] += 1
        complete_by_window += done <= boundary
        times = (reply-scheduled,reply-sdk)
        for group_name in ("all",ROLES[owner+1]) if owner < 2 else ("all",):
            for clock_name, duration in zip(("schedule","sdk"),times,strict=True):
                group[group_name+"/"+clock_name].append(duration)
        if times[1] >= 25_000_000:
            p25.append(i)
        if times[1] >= 40_000_000:
            p40.append(i)
    need((after["get_calls"][0]-before["get_calls"][0],
          after["get_calls"][1]-before["get_calls"][1],
          after["get_calls"][2]-before["get_calls"][2]) == tuple(populations), "independent GET count by slot")
    need(complete_by_window + raw["active_at_window_end"] == count, "completion accounting at window boundary")
    cpu, tail = process_cpu(raw,run,start,boundary,end,prior_cpu)
    recheck = dict(start_ns=before["mono_ns"],finish_ns=after["mono_ns"],drain_ns=end-boundary,
                   resources=[{k:edge[k] for k in ("free_bytes","memory_available","temp_bytes","persistent_bytes")}
                              for edge in (before,after)], raw_bytes=len(canonical(raw))+1)
    return group, cpu, p25, p40, after, tail, recheck


def quantile(xs, numerator=99, denominator=100):
    need(bool(xs), "empty population")
    return sorted(xs)[(len(xs)*numerator+denominator-1)//denominator-1]


def add_cpu(total, one):
    for proc,ticks in one.items():
        total.setdefault(proc, dict(window_ticks=0,drain_ticks=0,combined_ticks=0))
        for field,value in ticks.items():
            total[proc][field] += value


def summary_arm(values, cpu, pauses, status):
    if status == "cal":
        return dict(counts={k:len(v) for k,v in values.items()},cpu=cpu)
    need([len(values[k]) for k in METRICS] == prev.COUNTS, "full arm counts")
    return dict(counts={k:len(v) for k,v in values.items()},ranks=dict(zip(METRICS,prev.RANKS,strict=True)),
                p99_ns={k:quantile(v) for k,v in values.items()},sdk_p9999_ns=quantile(values["all/sdk"],9999,10000),
                sdk_ge25_ids=pauses[0],sdk_ge40_ids=pauses[1],
                cpu=dict(processes=cpu,**{k:sum(p[k] for p in cpu.values()) for k in
                                       ("window_ticks","drain_ticks","combined_ticks")}),cpu_hz=100)


def stop_block(block, phase_result):
    info = block.get("controller_stop")
    need(type(info) is dict and set(info) == {"at","reason","candidate_id","issued","retry","prepared_mono_ns","stop_mono_ns"}
         and info["reason"] == "operator_stop" and info["retry"] is False
         and block.get("issue")=="operator_stop", "missing durable stop")
    at=info["at"]
    need(at in ("before_warmup","between","first_id_preparation"),"unknown stop boundary")
    need(natural(info["issued"]) and info["issued"] == 0 and block["measurement"] is None and natural(info["stop_mono_ns"]),
         "stop after unexpected measurement issue")
    if at == "before_warmup":
        need(info["candidate_id"] is None and block["warmup"] is None and phase_result is None,"pre-warmup stop issued")
    else:
        need(phase_result is not None and info["candidate_id"] == (0 if at == "first_id_preparation" else None)
             and info["stop_mono_ns"] >= phase_result[4]["mono_ns"],
             "stop without preserved warmup or wrong preparation id")
    if at == "first_id_preparation":
        need(natural(info["prepared_mono_ns"]) and phase_result[4]["mono_ns"] <= info["prepared_mono_ns"]
             <= info["stop_mono_ns"],"first ID preparation clock")
    else:
        need(info["prepared_mono_ns"] is None,"unexpected preparation before selected stop")
    return info


def position_summary(path, entry, wanted, registered, slots, value_sha, owners):
    name = wanted["position"]
    run = entry["run"]
    need(run["position"] == name and run["order"] == wanted["order"] and run["quickack_variant"] == wanted["policy"]
         and run["stage"]==wanted["stage"]
         and run["payload_bytes"] == 4096 and run["partitions"] == 271 and run["leader_slot"] == 2
         and run["map_sha256"] == PLAN.MAP and type(run["term"]) is int and run["term"] == TERM
         and run["generations"] == GENERATIONS and run["network_kind"] == "private_netns"
         and run["observation_sensors"] == "off" and run["kind"] == "owner_get"
         and run["warmup_operations"] == wanted["warmup"] and run["operations_per_block"] == wanted["measured"]
         and run["concurrency"] == 1 and run["rate"] is None and run["tcp_wire"] is None
         and run["placement_masks"] == {"generator":"0,5-7","reactors":[1,2,3],"reserved_pacer":4},
         "position run profile")
    need(type(entry["blocks"]) is list and 0 < len(entry["blocks"]) <= wanted["block_count"], "position block count")
    measures={a: {name:[] for name in METRICS} for a in "AB"}
    cpu={a:{} for a in "AB"}
    warmup_cpu={a:{} for a in "AB"}
    pauses={a:[[],[]] for a in "AB"}
    prior, prior_cpu = None,None
    calibration, phase_count = [],0
    position_start=None
    stop=None
    planned=[0,0]
    write_snapshot=None
    for i,packed in enumerate(entry["blocks"]):
        expected_name=f'p{wanted["ordinal"]:02}/block-{i:03}.json.gz'
        need(packed["file"] == expected_name and within(path/expected_name,path),"wrong block or position file")
        block=read_gzip(path/expected_name,packed)
        native_refusal_inputs(block)
        # Recompute phase metrics independently. A conflicting source verdict still vetoes acceptance.
        need(block.get("passed") is (block.get("controller_stop") is None), "missing or conflicting block result")
        need(all(p is None or p.get("passed") is True for p in (block["warmup"],block["measurement"])),
             "missing or conflicting phase result")
        writes=block["write_counters"]
        need(set(writes)=={"before","after"} and (write_snapshot is None or writes["before"]==write_snapshot),
             "mutation between blocks")
        write_snapshot=writes["after"]
        label=wanted["order"][i]
        need(block["index"]==i and block["generator"]=="c1" and block["arm"]==label
             and block["marked"] is False and block["server_marks"] is None
             and block["warmup_count"]==wanted["warmup"]
             and block["plan_sha256"]==registered[f"block-{i:03}-measurement"]["plan_sha256"]
             and block["placement"]["before"]==block["placement"]["after"]==dict(
                leader_slot=2,term=run["term"],map_sha256=PLAN.MAP,primary=owners)
             and block["write_counters"]["before"]==block["write_counters"]["after"]
             and all(natural(*r) and len(r)==3 for r in block["write_counters"].values()),
             "block profile, term, owner map or mutation counters")
        warm_result=None
        if block["warmup"] is not None:
            current=block["warmup"]
            warm_result=reconcile_phase(current,registered[f"block-{i:03}-warmup"],run,slots,
                                        value_sha,prior,prior_cpu)
            _,warm_ticks,_,_,prior,prior_cpu,resource=warm_result
            if position_start is None:
                position_start=resource["start_ns"]
            add_cpu(warmup_cpu[label],warm_ticks)
            phase_count+=1
            planned[0]+=len(current["phase"]["attempts"])
            calibration.append(forecast_sample(resource,position_start))
        if block.get("controller_stop") is not None:
            need(i+1==len(entry["blocks"]), "observations after stop")
            stop=stop_block(block,warm_result)
            break
        need(warm_result is not None and block["measurement"] is not None and block["issue"] is None,
             "missing measurement, warmup or explicit stop")
        current=block["measurement"]
        metrics, ticks, p25, p40, prior, prior_cpu,resource = reconcile_phase(
            current,registered[f"block-{i:03}-measurement"],run,slots,value_sha,prior,prior_cpu)
        calibration.append(forecast_sample(resource,position_start))
        phase_count+=1
        planned[1]+=len(current["phase"]["attempts"])
        for metric, series in measures[label].items():
            series.extend(metrics[metric])
        add_cpu(cpu[label],ticks)
        pauses[label][0].extend([i,n] for n in p25)
        pauses[label][1].extend([i,n] for n in p40)
    need(stop is not None or len(entry["blocks"]) == wanted["block_count"],"truncated position with no stop")
    arms={a:summary_arm(measures[a],cpu[a],pauses[a],wanted["stage"]) for a in "AB"} if not stop else {}
    return dict(position=name,stage=wanted["stage"],round=wanted["round"],policy=wanted["policy"],
                phases=phase_count, blocks=len(entry["blocks"]), counts=planned, arms=arms,
                warmup_cpu=warmup_cpu,stop=stop,calibration=calibration if wanted["stage"]=="cal" else None)


def forecast_sample(resource, first):
    edges=resource["resources"]
    return dict(ended_ns=resource["finish_ns"]-first,drain_ns=resource["drain_ns"],
                raw_bytes=resource["raw_bytes"],refusals=0,model_resources=dict(
                    temp=max(a["temp_bytes"] for a in edges),
                    persistent=max(a["persistent_bytes"] for a in edges),
                    mem=min(a["memory_available"] for a in edges),
                    free=min(a["free_bytes"] for a in edges)))


def bound_manifest(path):
    m=read(path / "manifest.json",8*MIB)
    cfg, roster, expected, slots=frozen()
    need(m["schema"]==SCHEMA and m["test_data"] is True and natural(m["issued_gets"]) and m["issued_gets"]==0 and
         m["execution_authorized"] is False and m["registration_sha256"]==digest(REGISTRATION.read_bytes())
         and m["plans_sha256"]==cfg["plans_sha256"] and m["build_sha256"]==cfg["build_sha256"]
         and m["source"]==cfg["source"] and m["binaries"]==cfg["binaries"],
         "scope or source/build/phase registration changed")
    value_path=path/"value.bin"
    need(within(value_path,path) and value_path.is_file() and value_path.stat().st_size==4096,"full Value required")
    value=value_path.read_bytes()
    need(value==PLAN.VALUE and m["value_sha256"]==digest(value),"full Value bytes")
    owners=[None]*271
    for slot in slots[:271]:
        owners[slot["partitions"][0]]=slot["owner"]
    base = read(OWNERS)
    need(set(owners)=={0,1,2} and sorted(s["partitions"][0] for s in slots[:271])==list(range(271))
         and base==dict(primary=owners,owners=[s["owner"] for s in slots[:271]],
                        partitions=[s["partitions"][0] for s in slots[:271]])
         and base["owners"][0]==2 and all(s["endpoint"]==s["owner"]==owners[s["partitions"][0]]
                                         for s in slots), "271-owner roster or shared ID map differs")
    return m, roster, expected, slots, owners


def analyze(path):
    m, roster, expected, slots, owners = bound_manifest(path)
    entries=m["positions"]
    need(isinstance(entries,list) and 0<len(entries)<=len(roster),"invalid position count")
    observations=[]; aa=[];calibrations=[];contrasts=[];pair={}
    passes={"B":0,"E":0}
    rejected=set()
    next_index=0
    stop=None
    forecast=None
    consumed=set()
    for wanted in roster:
        if stop or next_index==len(entries):
            break
        policy,stage=wanted["policy"],wanted["stage"]
        if stage=="aa" and policy in rejected:
            continue
        need(stage=="cal" or forecast is not None,"A/A before complete forecast")
        need(stage!="pair" or passes=={"B":4,"E":4},"pair before complete A/A")
        entry=entries[next_index]
        need(entry["position"]==wanted["position"],"unexpected repeat or skipped position")
        result=position_summary(path,entry,wanted,expected[wanted["position"]],slots,m["value_sha256"],owners)
        for block in entry["blocks"]:
            need(block["file"] not in consumed,"duplicate block file")
            consumed.add(block["file"])
        observations.append(result)
        next_index+=1
        if result["stop"] is not None:
            stop=dict(position=wanted["position"],**result["stop"])
        elif stage=="cal":
            calibrations.append(result["calibration"])
            if len(calibrations)==2:
                forecast,reason=prev.forecast(calibrations)
                if reason:
                    stop={"position":wanted["position"],"at":"forecast","reason":reason,"retry":False}
        elif stage=="aa":
            arms=result["arms"]
            left,right=([arms[a]["p99_ns"][key] for key in METRICS] for a in "AB")
            admitted=[x>0 and 20*abs(y-x)<=x for x,y in zip(left,right,strict=True)]
            aa.append(dict(position=wanted["position"],policy=policy,passed=admitted,a_ns=left,b_ns=right))
            if all(admitted):
                passes[policy]+=1
            else:
                rejected.add(policy)
        else:
            pair[wanted["round"],policy]=result["arms"]
    need(next_index==len(entries),"input present after forbidden transition or durable stop")
    expected_files={"manifest.json","value.bin"}|consumed
    actual={p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()}
    need(expected_files==actual,"manifest or output coverage differs")
    if len(pair)==4:
        contrasts=[dict(round=round_,arm=a,metric=k,b_ns=pair[round_,"B"][a]["p99_ns"][k],
                        e_ns=pair[round_,"E"][a]["p99_ns"][k],
                        delta_ns=pair[round_,"E"][a]["p99_ns"][k]-pair[round_,"B"][a]["p99_ns"][k])
                   for round_ in (1,2) for a in "AB" for k in METRICS]
    sums=[sum(p["counts"][i] for p in observations) for i in range(2)]
    state="stop" if stop else "model_complete" if len(contrasts)==24 else "aa_blocked" if rejected else "incomplete"
    return dict(schema=SCHEMA, state=state,test_data=True,issued_gets=0,execution_authorized=False,
                manifest_sha256=digest((path/"manifest.json").read_bytes()),
                observed_rows=sums,phase_count=sum(p["phases"] for p in observations),
                positions=observations,forecast=forecast,aa=aa,aa_admitted=passes,contrasts=contrasts,stop=stop)


def historical(path):
    # The named retained archive is accepted as evidence only, never as the input for this model.
    need(prev.build.sha(path)==prev.build.PLACEMENT_SHA, "unknown historical archive")
    with tarfile.open(path) as archive:
        row=json.load(archive.extractfile("evidence/block-000.json"))
    native_refusal_inputs(row)
    raise ValueError("historical payload and runtime cannot admit a clean 4 KiB position")


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("input",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--historical",action="store_true")
    args=parser.parse_args()
    require_path=args.output.resolve()
    scope=REPO/"target/od7-pipeline-075/section-183/c1"
    need(require_path.is_relative_to(scope.resolve()),"report path scope")
    try:
        if args.historical:
            historical(args.input)
        result=analyze(args.input)
    except (ValueError,OSError,EOFError,KeyError,TypeError) as error:
        prev.build.save(args.output,dict(state="rejected",reason=str(error),issued_gets=0,execution_authorized=False))
        return 2
    prev.build.save(args.output,result)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
