"""Join registered builds, source blocks, an independent readback and each controller's decisions.

This is an offline consistency check over local test fixtures. It has no grant or launch path.
"""
from collections import Counter
import csv
import gzip
from hashlib import sha256
from pathlib import Path
import sys
from binding import builds,read,emit,digest,launch,encode,equal,need
from journal import verify_journal
from local_measures import within,cpu_limit
from readback import compare,inputs


def gate_audit(kind,source,summaries,replay,dest):
    dest.mkdir()
    ref=builds()[kind]
    raw=read(summaries)
    controls=raw if kind=="P" else raw["positions"]
    totals=Counter()
    chain={}
    scores=[]
    accepted=Counter()
    reciprocal=[]
    c1_pairs={}
    for i,(r,proof) in enumerate(zip(ref["positions"],controls,strict=True)):
        spec=launch(ref,i)
        name=spec["position"]
        root=replay/name
        j=verify_journal(root)
        equal(j["state"],"local_complete","incomplete journal")
        equal(j["input_ids_accounted"],len(spec["order"])*(spec["warmup"]+spec["measured"]),"input size")
        attestation=read(root/"simulated-launch.json")
        equal(attestation["observed"],spec,"unregistered local simulation")
        events=[__import__("json").loads(s) for s in (root/"events.jsonl").read_bytes().splitlines()]
        equal([row["sample"] for row in events[1:]],attestation["checks"],"crossed observations")
        equal(events[0]["launch_sha256"],sha256(encode(spec)).hexdigest(),"different local admission")
        equal(events[0]["run_sha256"],sha256(encode(inputs(ref,i,source))).hexdigest(),"changed run")
        audit=read(root/"audit.json")
        chain[name]=dict(receipt=digest(root/"result.json"),events=digest(root/"events.jsonl"),
                         readback=digest(root/"audit.json"),launch=digest(root/"simulated-launch.json"),
                         source_sha256={})
        for b,pin in enumerate(audit["input_sha256"]):
            f=(source/name/"evidence" if kind=="P" else source/f"p{i:02}") / f"block-{b:03}.json.gz"
            require_pin=sha256(gzip.decompress(f.read_bytes())).hexdigest()
            equal(pin,require_pin,"changed primary block")
            chain[name]["source_sha256"][f.name]=digest(f)
        equal(len(audit["input_sha256"]),len(spec["order"]),"missing input")
        totals["checked_latencies"]+=compare(kind,proof,audit["arms"],spec)
        left,right=[audit["arms"][side] for side in "AB"]
        tests={n:within(v,right["p99"][n]) for n,v in left["p99"].items()}
        cpu=cpu_limit(left["combined"],right["combined"])
        totals["model_ids"]+=j["input_ids_accounted"]
        totals["blocks"]+=len(spec["order"])
        row=dict(scope="model",kind=kind,position=name,order=spec["order"],policy=spec["policy"],
                 stage=spec["stage"],inputs=j["input_ids_accounted"],latency_checks=0,
                 cpu_control=None,A_total=left["combined"],B_total=right["combined"],
                 A_drain=left["drain"],B_drain=right["drain"],A_close=None,B_close=None,
                 joined=None,issued=0)
        if kind=="P":
            equal(proof["source_kind"],"model","primary source")
            equal(proof["decision"]["execution_authorized"],False,"authority")
            equal(proof["joined"],r["n_each_arm"],"missing linked request")
            row.update(joined=proof["joined"],A_close=proof["cpu"]["A"]["gate"],B_close=proof["cpu"]["B"]["gate"])
            totals["joined"]+=row["joined"]
            for tag in "AB":
                phase=proof["cpu"][tag]
                equal(phase["gate"],sum(v["gate"] for v in phase["by_role"].values()),"gate accounting")
            if r["stage"]=="P-short":
                need(proof["decision"]["calibration_passed"] is True and
                     all(x["gate"] is None for x in proof["metrics"]),"calibration receipt")
                totals["short"]+=1
            else:
                need(totals["short"]==5 and proof["space"]["forecast"]["passed"] is True,"short roster or space")
                for metric in proof["metrics"]:
                    equal(metric["gate"],tests[metric["group"]+"/"+metric["clock"]],"p99 rule")
                equal([proof["decision"][k] for k in ("p99_passed","cpu_passed","position_passed")],
                      [all(tests.values()),cpu,cpu and all(tests.values())],"P decision")
                row.update(latency_checks=sum(tests.values()),cpu_control=cpu)
                accepted[r["cell"]]+=int(cpu and all(tests.values()))
        else:
            if spec["stage"]=="cal":
                totals["short"]+=1
            elif spec["stage"]=="aa":
                need(totals["short"]==2,"premature C1 A/A")
                result,=(s for s in raw["aa"] if s["position"]==name)
                order=[g+"/"+c for g in ("all","F0","F1") for c in ("schedule","sdk")]
                equal([result["a_ns"],result["b_ns"],result["passed"]],
                      [[arm["p99"][key] for key in order] for arm in (left,right)]+
                      [[tests[key] for key in order]],"A/A readback")
                row.update(latency_checks=sum(tests.values()))
                accepted[spec["policy"]]+=int(all(tests.values()))
            else:
                equal(dict(accepted),{"B":4,"E":4},"incomplete A/A")
                c1_pairs[proof["round"],spec["policy"]]=audit["arms"]
        scores.append(row)
    if kind=="C1":
        equal([raw["execution_authorized"],raw["issued_gets"],raw["test_data"]],[False,0,True],"scope")
        for direction in (1,2):
            for side in "AB":
                b,e=[c1_pairs[direction,k][side]["p99"] for k in ("B","E")]
                for g in ("all","F0","F1"):
                    for clock in ("schedule","sdk"):
                        k=g+"/"+clock
                        reciprocal.append(dict(round=direction,arm=side,metric=k,b_ns=b[k],
                                               e_ns=e[k],delta_ns=e[k]-b[k]))
        equal(raw["contrasts"],reciprocal,"orientation or number of reciprocal contrasts")
    else:
        matrix=read(summaries.parent/"matrix.json")
        equal(matrix,{cell:dict(condition_met=count==2,execution_authorized=False)
                     for cell,count in accepted.items()},"per-cell eligibility")
    with (dest/"decisions.csv").open("x",encoding="utf8",newline="") as out:
        writer=csv.DictWriter(out,fieldnames=list(scores[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(scores)
    emit(dest/"bindings.json",dict(cases=chain,controller_output=digest(summaries),
                                   sealed_registration=ref["registration_sha256"]))
    result=dict(totals,positions=len(scores),kind=kind,reciprocal=len(reciprocal),model_only=True,
                simulated_pass_counts=dict(accepted),issued_gets=0,execution_authorized=False,
                real_admissions=0,phase_count=totals["blocks"]*2)
    emit(dest/"result.json",result)
    print(result)


if __name__=="__main__":
    gate_audit(sys.argv[1],*map(Path,sys.argv[2:]))
