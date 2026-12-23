"""Recompute unmarked ranks and C1 pause counts. Historical controls cannot emit new records."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import controller as ctl
import bridge

need = ctl.need


def rank(values, basis_points=9900):
    need(values and all(type(x) is int and x>0 for x in values),"missing or invalid samples")
    position = (len(values)*basis_points+9999)//10000
    return position,sorted(values)[position-1]


def observations(read, spec, labels):
    """Use only the requested unmarked arms. The reference replay separately verifies clock evidence."""
    n = spec["operations_per_block"]
    policy, mode = spec["quickack_variant"],spec["arm_a"]["generator"]
    run, plan = read("run.json"),read("plan.json")
    need(run["seed"]==plan["seed"]==75007 and run["payload_bytes"]==plan["payload_bytes"]==128
         and plan["route"]=="owner" and plan["family"]=="read" and len(plan["slots"])==n
         and run["map_sha256"]==spec["map_sha256"]==ctl.MAP and run["network_kind"]=="private_netns"
         and run["observation_sensors"]==spec["sensors"] and policy in ctl.POLICIES
         and mode in ctl.MODES and n==(12288 if mode=="linux" else 16384)
         and all(run[k]==spec[k] for k in ("arm_a","arm_b","order","stage","quickack_variant",
                                           "warmup_operations","operations_per_block")),"run identity")
    need(spec["warmup_operations"]==1024 and len(spec["order"])==8 and
         all(spec["arm_"+a.lower()]=={"generator":mode,"marked":False} for a in labels),"arm identity")
    need(all(row["id"]==i and row["owner"]==row["endpoint"] and row["operation"]=="get"
             for i,row in enumerate(plan["slots"])),"owner plan")
    expected = [r["owner"] for r in plan["slots"]]
    groups = {a:[] for a in labels}
    selected = {a:[] for a in labels}
    for i,arm in enumerate(spec["order"]):
        if arm not in labels:
            continue
        name = f"block-{i:03}"
        for tag in ("before","before-issue","after"):
            own=read(f"owners-{name}-{tag}.json")
            need(own["passed"] is True and own["observation"]["Ok"]["leader_slot"]==2
                 and own["map_sha256"]==ctl.MAP and own["adapter_variants"]==[policy]*3
                 and own["quickack_variant"]==policy and own["reference_sha256"]==spec["reference_sha256"],
                 "leader, adapter, map or reference changed")
        block = read(name+".json")
        need(block["index"]==i and block["generator"]==mode and block["arm"]==arm and block["passed"] is True
             and block["marked"] is False and block["server_marks"] is None
             and block["server_off"]["Ok"]["unchanged"] is True and block["write_counters_unchanged"] is True,
             "marked or incomplete block")
        for phase,count in (("warmup",1024),("measurement",n)):
            raw=block[phase]
            rows=raw["phase"]["attempts"]
            need(raw["passed"] is True and raw["phase"]["planned"]==len(rows)==count
                 and raw["transport"] is None and "request_identities" not in raw and not raw["stop_reason"],
                 "missing work or unexpected SDK observations")
            owners=Counter()
            done=0
            for j,r in enumerate(rows):
                p=r["primary"]
                s,t,u,v=r["scheduled_ns"],p["start_ns"],p["reply_ns"],r["done_ns"]
                need(r["id"]==j and r["issue"] is None and p["issue"] is None and r["restore"] is None
                     and r["endpoint_slot"]==r["owner_slot"]==expected[j]
                     and 0<=s<=r["released_ns"]<=t<=u<=v and (mode!="c1" or (s==done if j else s==0)),
                     "wrong ID, owner, outcome or clock")
                done=v
                owners[r["owner_slot"]]+=1
                if phase=="measurement":
                    groups[arm].append((r["owner_slot"],u-s,u-t))
            quick=read(f"quickack-{name}-{phase}.json")
            need(quick["passed"] is True and quick["window"]==name+"-"+phase and quick["planned"]==count
                 and quick["map_sha256"]==ctl.MAP and quick["quickack_variant"]==policy and
                 quick["reference_sha256"]==spec["reference_sha256"] and len(quick["slots"])==3,"window")
            for j,item in enumerate(quick["slots"]):
                need(item["slot"]==j and item["expected_values"]==owners[j] and item["passed"] is True
                     and item["variant"]==policy,"slot receipt")
                for trigger in ("value","window_update"):
                    before,after=item["before"][trigger],item["after"][trigger]
                    delta={k:after[k]-before[k] for k in ("attempts","successes","failures","unbound","skipped")}
                    need(all(v>=0 for v in delta.values()) and delta["failures"]==delta["unbound"]==0 and
                         delta["attempts"]==delta["successes"] and (policy!="B" or delta["attempts"]==0),
                         "QUICKACK failure or unexpected attempt")
                    if trigger=="value":
                        need(delta["successes"]==(owners[j] if policy=="E" else 0)
                             and delta["skipped"]==(owners[j] if policy=="B" else 0),"Value accounting")
        selected[arm].append(i)
    output={}
    for arm,values in groups.items():
        need(len(values)==4*n,"wrong measured denominator")
        ranks={}
        for pop,slot in zip(ctl.POPS,(None,0,1),strict=True):
            ranks[pop]={}
            for ix,clock in enumerate(ctl.CLOCKS,1):
                times=[v[ix] for v in values if slot is None or v[0]==slot]
                place,q=rank(times)
                ranks[pop][clock]=dict(n=len(times),rank=place,p99_ns=q)
        rare=None
        if mode=="c1":
            sdk=[v[2] for v in values]
            place,q=rank(sdk,9999)
            rare=dict(sdk_n=len(sdk),sdk_ge_25_ms=sum(v>=25_000_000 for v in sdk),
                      sdk_ge_40_ms=sum(v>=40_000_000 for v in sdk),sdk_p9999_ns=q,sdk_rank_9999=place)
        output[arm]=dict(blocks=selected[arm],ranks=ranks,rare=rare)
    return output


def metrics(arms,report):
    ranks,rare={},{}
    for arm,x in arms.items():
        ranks[arm]={}
        if x["rare"] is not None:
            rare[arm]={k:x["rare"][k] for k in ctl.RARE}
        for pop,clocks in x["ranks"].items():
            ranks[arm][pop]={}
            for name,r in clocks.items():
                ref=report["six_p99"][pop][name]
                need(r["n"]==ref["count_per_arm"] and r["p99_ns"]==ref[arm.lower()+"_p99_ns"],
                     "recomputed rank or denominator disagrees")
                ranks[arm][pop][name]=r["p99_ns"]
    return ranks,rare or None


def source(folder,manifest_sha):
    ev=folder/"archive/data/evidence"
    need(ctl.file_sha(ev/"manifest.json")==manifest_sha,"changed manifest")
    manifest=ctl._read(ev/"manifest.json")["files"]
    def read(name):
        raw=(ev/name).read_bytes()
        need(hashlib.sha256(raw).hexdigest()==manifest[name],"changed evidence "+name)
        return json.loads(raw)
    return read


def archive_record(plan,slot,stage_dir,build,reference_sha256,archive_sha256):
    """For a future independently pinned diagnostic receipt. No run or calibration is issued here."""
    bridge.check_plan(plan)
    need(plan["calibration_sha256"] is not None and type(slot) is int and 0<=slot<len(plan["slots"]),
         "missing external calibration or unknown slot")
    stage="aa" if plan["slots"][slot]["phase"]=="aa" else "policy_comparison"
    row=next(s for s in bridge.specs(plan,stage) if s["slot"]==slot)
    folder=stage_dir/"attempts"/row["attempt_id"]
    spec=dict(row,reference_sha256=reference_sha256)
    registration=ctl._read(stage_dir/"registration.json")
    need(registration["scope"]==row["scope"] and registration["protocol_sha256"]==plan["protocol_sha256"]
         and registration["qualified"] is False and
         [r for r in registration["attempts"] if r["attempt_id"]==row["attempt_id"]]==[spec],
         "attempt missing from scoped registration")
    need(ctl.digest(ctl._read(folder/"passport.json")["attempt"])==ctl.digest(spec) and
         ctl.file_sha(folder/"archive/evidence.tar.gz")==archive_sha256,"wrong attempt or archive")
    report=bridge.audit_full(stage_dir,spec,build)
    need(report["comparison"]["equivalence_required"] is (stage=="aa") and
         (report["status"]=="verified" or (stage=="aa" and report["status"]=="not_admitted")),
         "unusable observation")
    arms=observations(source(folder,report["manifest_sha256"]),spec,ctl.ARMS)
    ranks,rare=metrics(arms,report)
    signed=ctl.record(plan,slot,archive_sha256,ranks,rare=rare,origin="archive")
    return signed,dict(cpu=report["cpu_ticks_by_process"],pace=report["prime_blocks"],
                       drain_ns=[x["measurement"]["drain_ns"] for x in report["blocks"]],
                       started_utc=report["started_utc"],finished_utc=report["finished_utc"],
                       network_windows=report["traffic"]["block_counts"],arms=arms)


def history(repo):
    """Use 12 immutable §161 controls, isolating the unmarked half of mixed observations."""
    ledger=ctl._read(repo/"docs/testing/imap/0.75/od7-local-161/accounting.json")["details"]
    base=repo/"target/od7-pipeline-075/section-161"
    output={}
    for r in ledger:
        name,scope=r["attempt"],r["scope"]
        if scope=="raa-01-p":
            labels=ctl.ARMS
        elif scope=="rplain-01-p" and name.startswith(("plain-b-","plain-e-")) and "-both-" in name:
            labels=("A",)
        else:
            continue
        folder=base/scope/"attempts"/name
        need(ctl.file_sha(folder/"analysis.json")==r["analysis_sha256"] and
             ctl.file_sha(folder/"archive/evidence.tar.gz")==r["archive_sha256"],"different historical receipt")
        spec=ctl._read(folder/"passport.json")["attempt"]
        report=ctl._read(folder/"analysis.json")
        need(report["attempt_id"]==spec["attempt_id"]==name and report["execution_scope"]==spec["scope"]==scope,
             "different attempt")
        arms=observations(source(folder,report["manifest_sha256"]),spec,labels)
        metrics(arms,report)
        output[name]=dict(mode=spec["arm_a"]["generator"],policy=spec["quickack_variant"],scope=scope,
                          archive_sha256=r["archive_sha256"],manifest_sha256=report["manifest_sha256"],arms=arms)
        print(name,labels,flush=True)
    need(len(output)==12 and sum(len(r["arms"]) for r in output.values())==16,"wrong archived population")
    return dict(historical_only=True, admitted_to_new_series=False, qualification=False, rows=output)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    args=cli.parse_args()
    ctl._write(args.out,history(ctl.ROOT))
