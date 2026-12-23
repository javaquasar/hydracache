"""Generate complete byte-level P fixtures with synthetic timings and explicit provenance."""
import argparse
from collections import Counter
import gzip
from hashlib import sha256
from pathlib import Path
from p_format import (
    CPU, EVIDENCE, MAP, MIB, RATE, REGISTRATION, VALUE, deadline, digest, emit, encode, fresh, load, need, owner_reference,
)

KINDS = (
    "hc2_dispatch","h2_get_read_index_context","hc2_read_quorum","hc2_dispatch_done","hc2_reply_grpc_poll",
    "index_done","owner_read",
)


def roster(count):
    ref = owner_reference()
    primary = ref["primary"]
    members = [dict(node_id=f"model-slot-{i}",generation=1) for i in range(3)]
    placement = dict(members=members,leader=dict(node_id="model-slot-2",term=1,epoch=3),primary=primary)
    slots = [dict(id=i,owner=ref['owners'][i%271],endpoint=ref['owners'][i%271],partitions=[ref['partitions'][i%271]],
                  operation="get",use_index=i//271,predecessors=[]) for i in range(count)]
    return dict(family="read",route="owner",payload_bytes=128,seed=75007,phase="h4-ax42",
                placement=placement,slots=slots)


def snapshots(processes, stamp, counters):
    return [dict(process=proc,affinity={"Ok":"0,5-7"},threads=None,
                 read_begin_mono_ns=stamp+i*10,read_end_mono_ns=stamp+i*10+1,
                 usage={"Ok":dict(start_ticks=1110+i,system_ticks=20,user_ticks=ticks)})
            for i,(proc,ticks) in enumerate(zip(processes,counters,strict=True))]


def make_phase(run, plan, n, block, measurement, marked, counters, base):
    linux = run["arm_a"]["generator"] == "linux"
    lead = 5_000_000 if linux else 0
    start = base + 2000 + lead
    clock = dict(start_mono_ns=start,bridge_before_ns=base+1999,bridge_after_ns=base+2001,start_lead_ns=lead)
    attempts, releases, reaps, ids = [], [], [], []
    ordered = []
    done = 0
    for i,slot in enumerate(plan["slots"][:n]):
        owner = slot["owner"]
        scheduled = deadline(i) if linux else done
        release = scheduled + 1_000
        sdk = release + 200
        latency = 84_000 + (i*37)%6000 + owner*2000
        reply = sdk + latency
        done = reply + 100
        attempts.append(dict(id=i,owner_slot=owner,endpoint_slot=owner,scheduled_ns=scheduled,
            released_ns=release,permit_ns=release+10,worker_start_ns=release+20,key_ready_ns=release+50,
            primary=dict(start_ns=sdk,reply_ns=reply,issue=None),done_ns=done,issue=None,restore=None,
            key_return_ns=None,observed_value_sha256=VALUE))
        entry = dict(id=i,decision_ns=scheduled + 900,wake_kind="closed",wake_ns=None)
        if linux:
            entry.update(wake_kind="slept",wake_ns=scheduled+200,deadline_mono_ns=start+scheduled,
                         decision_mono_ns=start+scheduled-100,decision_ns=max(0,scheduled-100),
                         wake_mono_ns=start+scheduled+200,
                         producer_release_ns=scheduled+240,producer_release_mono_ns=start+scheduled+240,
                         ticket_receive_ns=scheduled+990)
        releases.append(entry)
        reaps.append(dict(id=i,reaped_ns=done+50))
        ordered += [(release,0,i),(done+50,1,i)]
        if marked:
            ids.append(dict(id=i,generation=75001+owner,correlation=(block+1)*20_000+i+1,
                            invoke_submit_ns=sdk+5,grpc_request_stream_poll_ns=sdk+10,
                            grpc_decoded_response_ns=reply-10,invoke_done_ns=reply-5))
    for sequence,(_,event,i) in enumerate(sorted(ordered)):
        (reaps if event else releases)[i]["sequence"] = sequence
    boundary = attempts[-1]["permit_ns"]
    elapsed = done + 300
    # Chosen totals make every modeled CPU comparison pass. The counters and
    # window boundaries remain primary evidence and are read independently.
    expense = 100 if measurement else 9
    mid = [x+expense for x in counters]
    tail = [x+1 for x in mid]
    frames = dict(before=snapshots(run["processes"],base,counters),
                  window_end=snapshots(run["processes"],start+boundary+20,mid),
                  after=snapshots(run["processes"],start+elapsed+100,tail))
    timer = dict(error=None,producer_terminal="completed",ticket_capacity=8,
                 thread={"affinity":[4],"entered_mono_ns":base+1000,"status_before":[0,1],
                         "status_after":[n+1,1],"stopped_mono_ns":start+boundary+30,"tid":500+block*2+measurement}) if linux else None
    return dict(schema_version=1,passed=True,clock=clock,phase=dict(attempts=attempts,elapsed_ns=elapsed,
                first_failure_id=None,peak_active=1,planned=n),active_at_window_end=1,window_end_ns=boundary,
                releases=releases,reaps=reaps,stop_reason=None,timer=timer,resources=frames,
                transport=dict(rows=ids,tcp_wire=None,repeated_stages=0) if marked else None), tail, start+elapsed+1000


def record(kind, relative, context, fields, slot):
    return dict(slot=slot,event=kind,context=context,server_mono_ns=relative,fields=fields)


def capture(phase, block, streams, hashes, byte_counts, row_counts):
    roster = phase["transport"]["rows"]
    output, receipts = [], []
    for slot, out in enumerate(streams):
        epoch_rows = 0
        for trace in roster:
            if trace["generation"] != 75001+slot:
                continue
            i = trace["id"]
            start = 10_000_000 + block*1_000_000_000 + i*50
            context = f"{(block+1)*100_000+i:032x}"
            pair = [str(trace["generation"]),str(trace["correlation"])]
            empty = "0"*32
            shapes = (
                ("begin",context,["true","1","1","1","1","1"],False),
                ("hc2_dispatch",empty,[*pair,""],True),
                ("index_done",context,["4"],True),
                ("h2_get_read_index_context",empty,[*pair,context],True),
                ("hc2_read_quorum",empty,[*pair,"4"],True),
                ("owner_read",context,["true","20","1","2","3","4","5"],True),
                ("hc2_dispatch_done",empty,[*pair,""],True),
                ("hc2_reply_enqueued",empty,pair,False),
                ("hc2_reply_grpc_poll",empty,pair,True),
                ("step",context,["MsgReadIndex","1","2","true","1","2","3","4","5"],False),
            )
            for offset,(kind,ctx,fields,keep) in enumerate(shapes):
                data = ("\t".join((str(start+offset),kind,ctx,*fields))+"\n").encode("ascii")
                out.write(data)
                hashes[slot].update(data)
                byte_counts[slot] += len(data)
                row_counts[slot] += 1
                epoch_rows += 1
                if keep:
                    output.append(record(kind,start+offset,ctx,fields,slot))
        receipts.append(dict(written=epoch_rows,dropped=0,total_file_bytes=byte_counts[slot]))
    return dict(scope="process_relative_monotonic_ns",rows=output,receipts=receipts,errors=[])

def quickack(run, phase, label, counters):
    values = Counter(r["owner_slot"] for r in phase["phase"]["attempts"])
    slots = []
    enabled = run["quickack_variant"] == "E"
    for slot in range(3):
        def stats(n, on):
            return dict(attempts=n if on else 0,successes=n if on else 0,failures=0,
                        unbound=0,skipped=0 if on else n)
        start = stats(counters[slot], enabled)
        counters[slot] += values[slot]
        finish = stats(counters[slot], enabled)
        slots.append(dict(slot=slot,variant=run["quickack_variant"],expected_values=values[slot],passed=True,
                          before=dict(value=start,window_update=stats(0,False)),
                          after=dict(value=finish,window_update=stats(0,False))))
    return dict(schema_version=2,planned=phase["phase"]["planned"],window=label,
                reference_sha256=run["reference_sha256"],map_sha256=MAP,
                quickack_variant=run["quickack_variant"],slots=slots,passed=True)


def make(row, target):
    target.mkdir()
    evidence, diag = target/"evidence", target/"diag"
    native = target/"native"
    for path in (evidence,diag,native):
        path.mkdir()
    processes = [dict(pid=400,role="generator",slot=None)] + [dict(pid=401+i,role="member",slot=i) for i in range(3)]
    def arm(marked):
        return dict(generator=row["generator"].lower(),marked=marked)
    config = dict(model=True,registration_sha256=digest(REGISTRATION),position=row["key"],kind="owner_get",
                  stage="calibration" if row["stage"]=="P-short" else "observation",
                  order=row["order"],arm_a=arm(False),arm_b=arm(True),processes=processes,
                  members=[dict(slot=i,pid=proc["pid"],node_id=f"model-slot-{i}",connection_generation=75001+i,
                                loopback=True,listeners=dict(member_slot=i,native_client_slot=3+i,admin_slot=6+i,hc2_slot=9+i))
                           for i,proc in enumerate(processes[1:])],
                  map_sha256=MAP,payload_bytes=128,operations_per_block=row["samples_per_block"],
                  warmup_operations=row["warmups_per_block"],partitions=271,seed=75007,network_kind="private_netns",
                  schema_version=2,quickack_variant=row["policy"],replication_factor=2,observation_sensors="both",
                  rate=RATE,paced_in_flight_limit=1024,clk_tck=100,reference_sha256="1"*64,tcp_wire=None)
    emit(evidence/"run.json",config)
    plan = roster(row["samples_per_block"])
    emit(evidence/"plan.json",plan)
    plan_hash = sha256(encode(plan)).hexdigest()
    epoch, base = 0, 1000000000
    byte_counts = [0]*3
    row_counts = [0]*3
    cpus = [50]*4
    sdk = [0]*3
    records = None
    peaks = []
    hashes = [sha256() for _ in range(3)]
    raw_files = [native/f"member-{i}"/"od7-read-trace.tsv.gz" for i in range(3)]
    from contextlib import ExitStack
    with ExitStack() as stack:
        streams = []
        for f in raw_files:
            f.parent.mkdir()
            out = stack.enter_context(f.open("xb"))
            streams.append(stack.enter_context(gzip.GzipFile(fileobj=out,filename="",mode="wb",mtime=0,compresslevel=2)))
        def gate(enabled, when, receipts, totals):
            nonlocal epoch
            epoch += 1
            doc = dict(schema_version=1,epoch=epoch,enabled=enabled,request_started_mono_ns=when,
                       ack_observed_mono_ns=when+2,prior_total_file_bytes=totals,receipts=receipts,issue=None)
            emit(diag/f"h4-gate-{epoch:03}.json",doc)
            return doc

        for index,letter in enumerate(row["order"]):
            active = letter == "B"
            sampled_at = base - 5
            warm, cpus, cursor = make_phase(config,plan,row["warmups_per_block"],index,False,False,cpus,base)
            emit(evidence/f"quickack-block-{index:03}-warmup.json",quickack(config,warm,f"block-{index:03}-warmup",sdk))
            marks, off = None, None
            before_sizes = byte_counts.copy()
            unchanged = [dict(written=0,dropped=0,total_file_bytes=n) for n in byte_counts]
            if active:
                gate(True,cursor+50,unchanged,before_sizes)
                cursor += 100
            phase, cpus, cursor = make_phase(config,plan,row["samples_per_block"],index,True,active,cpus,cursor)
            emit(evidence/f"quickack-block-{index:03}-measurement.json",quickack(config,phase,f"block-{index:03}-measurement",sdk))
            gate_start = cursor + 100
            before_close = snapshots(processes,cursor,cpus)
            cpus = [v + int(active) for v in cpus]
            after_close = snapshots(processes,cursor+150,cpus)
            if active:
                marks = capture(phase,index,streams,hashes,byte_counts,row_counts)
                records = gate(False,gate_start,marks["receipts"],before_sizes)
                marks["epoch"] = records["epoch"]
            else:
                records = gate(False,gate_start,unchanged,before_sizes)
                off = {"Ok":dict(epoch=records["epoch"],unchanged=True,receipts=unchanged,expected_total_file_bytes=before_sizes)}
            base = cursor + 1000
            c = dict(block=index,label=letter,marked=active,before=before_close,after=after_close)
            emit(evidence/f"p-close-cpu-block-{index:03}.json",c)
            block = dict(schema_version=1,arm=letter,index=index,generator=row["generator"].lower(),marked=active,
                         passed=True,measurement=phase,warmup=warm,issue=None,server_marks=marks,server_off=off,
                         placement_stable=True,placement=dict(before={"Ok":plan["placement"]},after={"Ok":plan["placement"]}),
                         write_counters_unchanged=True,write_counters={edge:{"Ok":[dict(ack_count=n,ack_failed=0)
                             for n in (91,90,90)]} for edge in ("before","after")},
                         warmup_count=row["warmups_per_block"],plan_sha256=plan_hash,
                         free_evidence_bytes=4*1024*MIB,free_root_bytes=4*1024*MIB)
            emit(evidence/f"block-{index:03}.json.gz",block,True)
            peaks.append(dict(index=index,raw=sum(byte_counts)+MIB,temp=20*MIB,persistent=MIB,
                              sampled_mono_ns=sampled_at,
                              native_available=dict(root=block["free_root_bytes"],evidence=block["free_evidence_bytes"]),
                              free=dict(local=4*1024*MIB,temp=4*1024*MIB,persistent=4*1024*MIB)))
        files = []
        for i in range(3):
            files.append(dict(slot=i,file=f"h4-member-{i}.tsv",bytes=byte_counts[i],rows=row_counts[i],
                              complete_last_row=True,sha256=hashes[i].hexdigest(),matches_final_ack=True,
                              last_ack=dict(epoch=epoch,enabled=False,receipt=records["receipts"][i])))
    emit(diag/"h4-native-seal.json",dict(schema_version=1,files=files,errors=[],fixture_passed=True,
                                         gate_receipts="h4-gate-NNN.json"))
    emit(evidence/"verdict.json",dict(passed=True,error=None,attempted_blocks=len(row["order"]),planned_blocks=len(row["order"])))
    emit(target/"p-space.json",dict(model=True,position=row["key"],calibration=row["cell"],
         observed_peak=dict(raw=sum(byte_counts)+MIB,temp=20*MIB,persistent=MIB) if row["stage"]=="P-short" else None,
         fresh_free=dict(local=4*1024*MIB,temp=4*1024*MIB,persistent=4*1024*MIB),
         clock="CLOCK_MONOTONIC",captured_before=999_999_000,per_block=peaks))
    print(row["key"],len(row["order"]),row["samples"],sum(byte_counts),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--index",type=int,action="append")
    args = parser.parse_args()
    output = fresh(args.out)
    output.mkdir()
    rows = load(REGISTRATION)["positions"]
    selected = args.index if args.index is not None else range(15)
    need(len(list(selected))==len(set(selected)), "duplicated position")
    for index in selected:
        row = rows[index]
        need(row["profile"]=="P", "model is restricted to P")
        make(row,output/row["key"])

if __name__=="__main__":
    main()
