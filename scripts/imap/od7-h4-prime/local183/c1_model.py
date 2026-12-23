"""Generate reproducible C1 model receipts. No sockets or subprocesses."""
from argparse import ArgumentParser
from collections import Counter
import gzip
from pathlib import Path

import c1_controller as c

FLOOR = c.FLOOR
MIB = c.MIB


def cpu_sample(process, index, at, ticks):
    return dict(process=process,read_begin_mono_ns=at,read_end_mono_ns=at+1,
                usage={"Ok":dict(start_ticks=10+index,user_ticks=ticks*2,system_ticks=ticks)})


def snapshot(run, at, call_counts, free):
    return dict(generation=run["generations"],get_calls=call_counts,term=run["term"],mono_ns=at,
                free_bytes=free,memory_available=1536*MIB,temp_bytes=4*MIB,persistent_bytes=5*MIB)


def fake_phase(run, history, wanted, route, start_edge, corrupt_aa=False, short_space=False):
    count=wanted["get_count"]
    start=start_edge+200
    # The secondary model counter source walks the registered route separately.
    # It never reads the generated attempt, reply, or release lists.
    baseline=history["get_calls"]
    configured=Counter(phase_slot["endpoint"] for phase_slot in route[:count])
    get_calls=[baseline[i]+configured.get(i,0) for i in range(3)]
    before=snapshot(run,start_edge,baseline,384*MIB)
    attempts=[];releases=[];reaps=[];observations=[]
    done=0
    base=(900_000 if run["quickack_variant"]=="B" else 720_000)
    if corrupt_aa and wanted["label"]=="B":
        base+=100_000
    for i,planned in enumerate(route[:count]):
        owner=planned["owner"]
        scheduled=done
        delay=base+15_000*owner+(i%77)*100
        if run["stage"]=="pair" and wanted["part"].endswith("-measurement") and i==count-1:
            delay=43_000_000 if run["quickack_variant"]=="B" else 26_000_000
        sdk=scheduled+200
        reply=sdk+delay
        done=reply+10
        releases.append(dict(id=i,sequence=2*i,decision_ns=scheduled+25,wake_kind="closed",wake_ns=None))
        reaps.append(dict(id=i,sequence=2*i+1,reaped_ns=done, ))
        attempts.append(dict(id=i,owner_slot=owner,endpoint_slot=planned["endpoint"],scheduled_ns=scheduled,
                             released_ns=scheduled+30,permit_ns=scheduled+40,worker_start_ns=scheduled+90,
                             key_ready_ns=scheduled+110,done_ns=done,observed_value_sha256=c.PLAN.VALUE_DIGEST.hex(),
                             issue=None,restore=None,primary=dict(start_ns=sdk,reply_ns=reply,issue=None)))
        observations.append([i,run["generations"][owner],planned["partitions"][0],planned["use_index"],0])
    boundary=attempts[-1]["released_ns"]+1
    end=done+5
    after=snapshot(run,start+end+200,get_calls,384*MIB-1 if short_space else 384*MIB)
    # This separate CPU clock includes four processes and a nonzero drain in each phase.
    current=history["cpu"]
    middle=[x+5+i for i,x in enumerate(current)]
    finished=[x+1+(i==2) for i,x in enumerate(middle)]
    edge_ns=dict(before=start_edge+10,window_end=start+boundary+1,after=start+end+50)
    ticks=dict(before=current,window_end=middle,after=finished)
    resources={edge:[cpu_sample(process,i,stamp+i*2,ticks[edge][i])
                     for i,process in enumerate(run["processes"])] for edge,stamp in edge_ns.items()}
    history.update(get_calls=get_calls, cpu=finished, time=after["mono_ns"]+100)
    return dict(phase=dict(attempts=attempts,elapsed_ns=end,first_failure_id=None,peak_active=1,planned=count),
                clock=dict(start_mono_ns=start,bridge_before_ns=start-5,bridge_after_ns=start+5,start_lead_ns=0),
                releases=releases,reaps=reaps,resources=resources,
                active_at_window_end=1,window_end_ns=boundary,timer=None,transport=None,stop_reason=None,
                passed=True,c1_primary=dict(phase=wanted["part"],phase_plan_sha256=wanted["plan_sha256"],
                    contract_sha256=wanted["contract_sha256"], before=before,after=after,
                    observation_source="separate_test_input",observations=observations))


def block_file(path,relative,value):
    raw=c.canonical(value)
    with path.joinpath(relative).open("xb") as stream:
        packed=gzip.compress(raw,compresslevel=1,mtime=0)
        stream.write(packed)
    return dict(file=relative,raw_bytes=len(raw),raw_sha256=c.digest(raw),
                gzip_bytes=len(packed),gzip_sha256=c.digest(packed))


def make(folder, scenario="full"):
    registration, roster, expected, slots=c.frozen()
    folder.mkdir()
    with (folder/"value.bin").open("xb")as f:
        f.write(c.PLAN.VALUE)
    manifest=dict(schema=c.SCHEMA, test_data=True, issued_gets=0, execution_authorized=False,
                  registration_sha256=c.digest(c.REGISTRATION.read_bytes()),plans_sha256=registration["plans_sha256"],
                  source=registration["source"],build_sha256=registration["build_sha256"],binaries=registration["binaries"],
                  value_sha256=c.PLAN.VALUE_DIGEST.hex(),positions=[])
    owners=[None]*271
    for route in slots[:271]:
        owners[route["partitions"][0]]=route["owner"]
    for ix,wanted in enumerate(roster):
        name=wanted["position"]
        stage=wanted["stage"]
        if scenario=="aa_failure" and ((ix>2 and wanted["policy"]=="B") or stage=="pair"):
            continue
        term=c.TERM
        placement=dict(leader_slot=2,term=term,map_sha256=c.PLAN.MAP,primary=owners)
        generators=[dict(role="generator",slot=None,pid=2000+10*ix)] + [
                    dict(role="member",slot=i,pid=2001+10*ix+i)for i in range(3)]
        run=dict(position=name,order=wanted["order"],stage=stage,quickack_variant=wanted["policy"],
                 payload_bytes=4096,partitions=271,leader_slot=2,map_sha256=c.PLAN.MAP,term=term,
                 generations=c.GENERATIONS,network_kind="private_netns",
                 observation_sensors="off",kind="owner_get",warmup_operations=wanted["warmup"],
                 operations_per_block=wanted["measured"],concurrency=1,rate=None,tcp_wire=None,
                 placement_masks=dict(generator="0,5-7",reactors=[1,2,3],reserved_pacer=4),
                 processes=generators,clk_tck=100)
        event=dict(position=name,run=run,blocks=[])
        manifest["positions"].append(event)
        (folder/f"p{ix:02}").mkdir()
        history=dict(cpu=[10,20,30,40],get_calls=[12,13,14],time=10_000_000_000_000+ix*1_000_000_000_000)
        for bi,label in enumerate(wanted["order"]):
            stub=f"block-{bi:03}"
            warm=expected[name][stub+"-warmup"]
            measured=expected[name][stub+"-measurement"]
            block=dict(index=bi,arm=label,generator="c1",marked=False,warmup_count=warm["get_count"],
                       plan_sha256=measured["plan_sha256"],server_marks=None, issue=None,passed=True,
                       placement=dict(before=placement,after=placement),
                       write_counters=dict(before=[7,8,9],after=[7,8,9]),warmup=None,measurement=None)
            early = scenario in ("before_warmup","between","first_id_preparation")
            if scenario != "before_warmup":
                block["warmup"]=fake_phase(run,history,warm,slots,history["time"])
            if early:
                stopping = history["time"]+10
                block.update(issue="operator_stop",passed=False,
                             controller_stop=dict(at=scenario,reason="operator_stop",issued=0,retry=False,
                                                  stop_mono_ns=stopping,
                                                  prepared_mono_ns=stopping-1 if scenario=="first_id_preparation" else None,
                                                  candidate_id=0 if scenario=="first_id_preparation" else None))
            else:
                block["measurement"]=fake_phase(run,history,measured,slots,history["time"],
                        corrupt_aa=scenario=="aa_failure" and ix==2,
                        short_space=scenario=="forecast_free" and ix==1 and bi==3)
            event["blocks"].append(block_file(folder,f"p{ix:02}/{stub}.json.gz",block))
            if early:
                break
        print(name,len(event["blocks"]),flush=True)
        if scenario in ("before_warmup","between","first_id_preparation") or (scenario=="forecast_free" and ix==1):
            break
    c.prev.build.save(folder/"manifest.json",manifest)


if __name__=="__main__":
    cli=ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("--scenario",default="full",choices=["full","before_warmup","between","first_id_preparation",
                                                         "forecast_free","aa_failure"])
    opt=cli.parse_args()
    c.need(opt.out.resolve().is_relative_to((c.REPO/"target/od7-pipeline-075/section-183/c1").resolve()),"model output scope")
    make(opt.out,opt.scenario)
