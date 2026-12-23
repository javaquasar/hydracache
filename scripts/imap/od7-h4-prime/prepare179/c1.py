"""§179 C1 4 KiB offline registration draft and native-contract cross-check.

This program never issues a GET, authorizes a stand or converts a model into a receipt.
Run in a new interpreter. The frozen §177 planner is loaded from this tree.
"""
from collections import Counter
import csv
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
OLD = HERE.parent / "clean/c4_177"
TOP = REPO / "target/od7-pipeline-075"
DOCS = REPO / "docs/testing/imap/0.75"
MIB = 1 << 20
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
VALUE = sha256((75007).to_bytes(8, "big") + bytes(4088)).hexdigest()
PRIOR = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"
CONTROL = "4cccb281048861d61ec74f22fa4a29bfff44f2551fdd363d994369289b210a9f"
PINS = {
    OLD/"contracts.py": "5aef9e6e8e07605f4dae1c157308377597abd8daf9ac40f4b98954e4fc939ed4",
    OLD/"matrix.py": "2bb457e21b864824ab5679e3440a09f1765e107d07996b0526df1c92ef12ea70",
    REPO/"scripts/imap/od7_verify_h32.py": "314185081c9220f70afdd74df8f08e6b54fed4c7b9a9e2ae0c23c7b2d4f88577",
}
ORDERS = ("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB")
N = {"all":65536, "F0":22020, "F1":21768, "L2":21748}
SIX = tuple(f"{role}/{scale}" for role in ("all","F0","F1") for scale in ("schedule","sdk"))


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def digest(doc):
    return sha256(json.dumps(doc,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def save(path, doc):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(doc,f,sort_keys=True,indent=2,allow_nan=False)
        f.write("\n")


def table(path, rows):
    with path.open("x",encoding="utf-8",newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0],lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def roster():
    entries = []
    def add(phase, number, policies, order):
        for policy in policies:
            name = f"draft179-c1-4096-{phase}-{number}-{policy}"
            entries.append(dict(position=name, ordinal=len(entries), stage=phase, round=number,
                                policy=policy, order=order, payload_bytes=4096, generator="c1",
                                arm_a_marked=False, arm_b_marked=False, sensors="off",
                                block_count=len(order), warmup=271 if phase=="cal" else 1024,
                                measured=1024 if phase=="cal" else 16384, status="unissued"))
    add("cal",1,"BE","ABBA")
    for number,order in enumerate(ORDERS,1):
        add("aa",number,"BE" if number in (1,4) else "EB",order)
    add("pair",1,"BE",ORDERS[0])
    add("pair",2,"EB",ORDERS[1])
    return entries


def rank(n, numerator=99, denominator=100):
    need(type(n) is int and n>0,"invalid sample count")
    return (n*numerator+denominator-1)//denominator


def sdk_summary(durations):
    """Report each full arm from primary SDK times, with the two inclusive thresholds."""
    ordered = sorted(durations)
    need(len(ordered)==65536 and all(type(x) is int and x>0 for x in ordered),"C1 SDK samples")
    return dict(n=len(ordered), p99_ns=ordered[rank(len(ordered))-1],
                p9999_ns=ordered[rank(len(ordered),9999,10000)-1],
                ge25=sum(x>=25_000_000 for x in ordered), ge40=sum(x>=40_000_000 for x in ordered))


def gate(a,b):
    return type(a) is int and type(b) is int and min(a,b)>0 and 20*abs(b-a)<=a


def aa(base, repeat):
    need(set(base)==set(repeat)==set(SIX),"six p99 values required")
    return {name:gate(base[name],repeat[name]) for name in SIX}


def estimate(rows):
    """Resource arithmetic for exactly two future controls. No dispatch decision."""
    need(len(rows)==2 and [r["position"] for r in rows]==[x["position"] for x in roster()[:2]],
         "calibration order")
    fields = ("raw","temp","persistent","free","mem","elapsed_ns","drain_ns")
    for row in rows:
        need(type(row["payload_bytes"]) is int and row["payload_bytes"]==4096 and row["map"]==MAP and row["passed"] is True,"control scope")
        need(all(type(row[f]) is int and row[f]>=(0 if f=="drain_ns" else 1) for f in fields),
             "control resources")
        need(row["drain_ns"]<=row["elapsed_ns"],"drain exceeds elapsed")
        need(32*row["elapsed_ns"]<=600_000_000_000 and 32*row["drain_ns"]<=30_000_000_000,
             "time or drain forecast")
    def ceil_mib(n):
        return ((n+MIB-1)//MIB)*MIB
    projected = 32*max(x["raw"] for x in rows)
    cap = 4096*MIB
    scratch = max(1024*MIB,ceil_mib(40*max(x["temp"] for x in rows)))
    persistent = max(256*MIB,ceil_mib(48*max(x["persistent"] for x in rows)))
    need(3*projected<=cap, "export bound")
    need(min(x["free"] for x in rows)>=persistent+128*MIB,"persistent plus drain and floor")
    need(min(x["mem"] for x in rows)>=scratch+512*MIB,"scratch reserve")
    return dict(raw=projected,scratch=scratch,persistent=persistent,
                local_peak=max(2048*MIB,min(cap,ceil_mib(4*projected))),
                protected_bytes=64*MIB,drain_reserved_bytes=64*MIB,execution_authorized=False)


def controls():
    return [dict(position=x["position"],payload_bytes=4096,map=MAP,passed=True,raw=MIB,
                 persistent=2*MIB,temp=MIB,free=384*MIB,mem=1536*MIB,
                 elapsed_ns=18_750_000_000,drain_ns=937_500_000) for x in roster()[:2]]


def exercise(fault=None):
    """Virtual boundary examples. Retain all unissued keys on a stop."""
    rows = roster()
    state = {r["position"]:"unissued" for r in rows}
    pairs = Counter()
    blocked = set()
    simulated = controls()
    if fault=="forecast":
        simulated[-1]["drain_ns"] += 1
    for i,r in enumerate(rows):
        name = r["position"]
        if fault=="technical" and i==1:
            state[name]="technical_stop"
            break
        if r["stage"]=="cal":
            state[name]="model_only"
            if i==1:
                try:
                    estimate(simulated)
                except ValueError:
                    state[name]="forecast_stop"
                    break
        elif r["stage"]=="aa":
            x = dict.fromkeys(SIX,1_000_000)
            y = dict.fromkeys(SIX,1_050_000)
            if fault=="repeatability" and i==2:
                y[SIX[-1]] += 1
            if r["policy"] in blocked:
                continue
            if all(aa(x,y).values()):
                pairs[r["policy"]] += 1
                state[name]="model_only"
            else:
                state[name]="aa_stop"
                blocked.add(r["policy"])
        elif pairs=={"B":4,"E":4}:
            state[name]="model_only"
    return dict(state=state,model_pairs=dict(pairs),issued=0,real_pairs=0,measured_effect=None,
                synthetic=True,execution_authorized=False)


def frozen_planner():
    for path,expected in PINS.items():
        need(sha(path)==expected,"planner seal: "+path.name)
    sys.path.insert(0,str(OLD))
    import contracts as c
    need(Path(c.__file__).resolve()==OLD/"contracts.py","planner path")
    return c


def get_json(tar, name):
    member = tar.getmember("evidence/"+name+".json")
    need(member.isfile(),"unexpected archive member")
    return json.load(tar.extractfile(member))


def archived_inputs(c):
    placement,ports,leader = c.reference_placement(c.REFERENCE)
    need(leader==2 and c.MAP==MAP,"map/leader")
    short,endpoint_prefix = c.original_workload(placement,ports)
    control = TOP/"section-175c/s2-175c-be/attempts/comparison-e-c1-1/archive/evidence.tar.gz"
    c4 = TOP/"section-177c/stand/journal/full-c4-e-4096-1/export/evidence.tar.gz"
    need(sha(control)==PRIOR and sha(c4)==CONTROL,"prior archive SHA-256")
    with tarfile.open(control) as t:
        ref = get_json(t,"owners-reference")["reference"]
        plan = get_json(t,"plan")
        native = get_json(t,"block-000")["plan_sha256"]
    need(ref["map_sha256"]==MAP and plan["placement"]==placement and
         plan["payload_bytes"]==128 and native==c.compact_sha(plan),"C1 reference")
    # Keep the original FNV order, unroll it to the full 16,384 C1 slots.
    slots = [dict(short[i%271],id=i,use_index=i//271) for i in range(16384)]
    eps = [endpoint_prefix[i%271] for i in range(16384)]
    c.equal(plan["slots"],slots,"original GET identity")
    need(c.keys_for(128)==plan["keys"],"old keys")
    for b in ref["blocks"]:
        canonical = {f:b[f] for f in ("name","phase","count","prefix","dispatch")}
        _,contract = c.plan_for(placement,plan["keys"],slots,eps,128,b["count"])
        contract["schedule_sha256"] = c.compact_sha([canonical,slots[:b["count"]]])
        c.equal(contract,ref["plans"][b["name"]],"old C1 schedule")
    keys = c.keys_for(4096)
    with tarfile.open(c4) as t:
        base = get_json(t,"block-000/plan")
        ops = get_json(t,"block-000/measurement")["phase"]["attempts"]
        need(len(ops)==12288 and all(x["observed_value_bytes"]==4096 and
             x["observed_value_sha256"]==VALUE for x in ops),"4 KiB value")
    c.equal(base["placement"],placement,"C4 placement")
    c.equal(base["slots"],slots[:12288],"C4 prefix")
    c.equal(base["keys"],keys,"C4 keys")
    need(base["payload_bytes"]==4096 and all(a!=b for a,b in zip(keys,plan["keys"],strict=True)),
         "payload-specific keys")
    contacts = {n:c.plan_for(placement,keys,slots,eps,4096,n) for n in (271,1024,12288,16384)}
    need(contacts[12288][0]==c.compact_sha(base),"C4 native plan")
    need(contacts[16384][0]=="68ca47f23fe9de51bc027faf1315b1766e593b459d94f6dd9473e58e2c617733",
         "4 KiB complete plan")
    return slots,contacts,dict(original_c1=PRIOR,c4_reference=CONTROL,owner_archive=c.REFERENCE_SHA256,
                               keys_sha256=c.compact_sha(keys),legacy_128=native)


def expected(c, entry, slots, plans):
    stage = {"cal":"calibration","aa":"aa","pair":"policy_comparison"}[entry["stage"]]
    docs = []
    for i,arm in enumerate(entry["order"]):
        for kind, count in (("warmup",entry["warmup"]),("measurement",entry["measured"])):
            dispatch = dict(arm=dict(generator="c1",marked=False),grid_cpus=["1","2","3"],
                            kind="owner_get",label=arm,limit=1,mode="closed",namespace_isolated=True,
                            observation_sensors="off",pacer_cpu=4,payload_bytes=4096,rate=None,
                            sdk_request_stages_observed=False,server_request_events_observed=False,stage=stage)
            block = dict(name=f"block-{i:03}-{kind}",phase=c.PHASE,count=count,prefix=kind=="warmup",
                         dispatch=dict(sorted(dispatch.items())))
            contract = dict(plans[count][1],schedule_sha256=c.compact_sha([block,slots[:count]]))
            docs.append(dict(block=block,contract=contract))
    return dict(position=entry["position"],policy=entry["policy"],payload_bytes=4096,value_sha256=VALUE,
                contracts=docs,qualification=False,execution_authorized=False,
                warmup=plans[entry["warmup"]][0],measurement=plans[entry["measured"]][0])


def verify_native(base, c, items, slots, plans):
    assembly = c.read_json((base/"assembly.json").read_bytes(),"test inputs")
    checks = c.read_json((base/"verified.json").read_bytes(),"test output")
    need(assembly["source_sha256"]=="728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
         and assembly["placement_sha256"]==PRIOR and assembly["issued_gets"]==checks["issued_gets"]==0
         and assembly["execution_authorized"] is False and checks["qualification"] is False
         and assembly["delivered_build"] is False and assembly["member_rtt_qualified"] is False,"native scope")
    need(len(checks["tests"])==3 and {t.split("::")[-1] for t in checks["tests"]}==
         {"local179_reject","local179_c1","local179_r9"},"test list")
    need(assembly["changed_test_files"]["crates/hydracache-server/tests/support/c1_export.rs"]==
         sha(HERE/"c1_export.rs"),"native exporter changed")
    files = {f.name:sha(f) for f in (base/"export").iterdir()}
    need(files==checks["contract_export"] and len(files)==18,"native export set")
    phases = []
    for row in items:
        name = row["position"]
        source = base/"export"/(name+".json")
        actual = c.read_json(source.read_bytes(),name)
        wanted = expected(c,row,slots,plans)
        c.equal(actual,wanted,name)
        for part in actual["contracts"]:
            block,record = part["block"],part["contract"]
            phases.append(dict(position=name,part=block["name"],label=block["dispatch"]["label"],
                               get_count=block["count"],plan_sha256=plans[block["count"]][0],
                               keys_sha256=record["ordered_keys_sha256"],
                               endpoints_sha256=record["ordered_endpoints_sha256"],
                               schedule_sha256=record["schedule_sha256"],export_sha256=files[source.name]))
    return phases


def preview(native, out):
    c = frozen_planner()
    items = roster()
    slots,plans,sources = archived_inputs(c)
    phases = verify_native(native,c,items,slots,plans)
    populations = []
    for n in (271,1024,12288,16384):
        roles = Counter(s["owner"] for s in slots[:n])
        parts = Counter(s["partitions"][0] for s in slots[:n])
        need(len(parts)==271 and max(parts.values())-min(parts.values())<=1,"partition quotas")
        populations.append(dict(n=n,role_counts=[roles[j] for j in range(3)],plan_sha256=plans[n][0],
                                ordered_keys_sha256=plans[n][1]["ordered_keys_sha256"],
                                ordered_endpoints_sha256=plans[n][1]["ordered_endpoints_sha256"],
                                control_only=n==12288))
    need([4*x for x in populations[-1]["role_counts"]]==[N["F0"],N["F1"],N["L2"]],"role counts")
    warm = sum(x["get_count"] for x in phases if x["part"].endswith("-warmup"))
    measured = sum(x["get_count"] for x in phases if x["part"].endswith("-measurement"))
    need((len(items),len(phases),warm,measured)==(14,208,100472,1581056),"matrix")
    need(len(set(p["position"] for p in phases))==14,"duplicate position")
    ref = dict(schema="draft179-c1-4096", source_archives=sources, profiles=populations,
               map_sha256=MAP,leader_slot=2,partitions=271,seed=75007,kind="owner_get",
               policy="B=disabled E=value_and_eligible_window_update",payload_bytes=4096,
               value_sha256=VALUE,placement_strategy="S2",connections_per_slot=1,
               reactors=[1,2,3],reserved_pacer=4,background=[0,5,6,7],rtt_setting_us=200,
               generator="c1",limit=1,rate=None,release="previous_done",
               protected_bytes=64*MIB,positions=items,phases_sha256=digest(phases),
               build_receipt_sha256=None,execution_authorized=False,qualification=False)
    overview = dict(stage="179",kind="contract_export",registration_sha256=digest(ref),
                    native_phases=len(phases),positions=len(items),blocks=len(phases)//2,
                    planned_including_calibrations=dict(measured=measured,warmup=warm),
                    ranks={k:dict(n=v,p99=rank(v)) for k,v in N.items()},
                    sdk_all_p9999=rank(N["all"],9999,10000),
                    planned_aa_inequalities=48,planned_effect_contrasts=24,
                    issued_gets=0,issued_positions=0,real_calibrations=0,real_aa_passes=0,
                    forecast_available=False,member_rtt_qualified=False,qualification=False,
                    execution_authorized=False,observed_effect=None)
    out.mkdir()
    table(out/"roster.csv",items)
    table(out/"phases.csv",phases)
    save(out/"plan.json",ref)
    save(out/"summary.json",overview)
    save(out/"virtual.json",{str(f):exercise(f) for f in (None,"technical","forecast","repeatability")})
    print(json.dumps(overview,sort_keys=True))


if __name__=="__main__":
    preview(Path(sys.argv[1]),Path(sys.argv[2]))
