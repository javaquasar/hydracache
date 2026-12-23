"""Local-only boundary before reading a modeled position. There is deliberately no workload launcher."""
from hashlib import file_digest,sha256
import json
from pathlib import Path
import stat

from local_measures import need,uint,ROUTE_SHA

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]
BASE=ROOT/"target/od7-pipeline-075"
OLD=BASE/"section-182"
DOC=ROOT/"docs/testing/imap/0.75/od7-local-182"
PREVIOUS_SHA="16ff4cd0b7b5dfc4fd205a4e8c978774eb5d547608788cd30100498520767d07"
OWNER_SHA="c31ff32ce9783a554245eb8314722eb1a290751db764bc7ffc734edaaa124ce8"
BUILD_LOG={"P":"fdc8a2f227b77a0ec6adc17453be963d18f827b2d85011bb855a0d60be61bd85",
           "C1":"2f6e8de8730970f49f1e107c1b4eb4e3779ec5de77065b17e21ed6c9fd43be28"}
FLOOR=64*1024**2
GENERATIONS=[75001,75002,75003]
LANES=[1,2,3]


def digest(path):
    need(stat.S_ISREG(path.lstat().st_mode),"regular evidence file required")
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def encode(value):
    return json.dumps(value,ensure_ascii=True,sort_keys=True,allow_nan=False,separators=(",",":")).encode()


def equal(actual,expected,field):
    need(encode(actual)==encode(expected),field)


def unique(pairs):
    out={}
    for key,value in pairs:
        need(key not in out,"duplicate field")
        out[key]=value
    return out


def read(path,expected=None):
    raw=path.read_bytes()
    if expected is not None:
        need(sha256(raw).hexdigest()==expected,"sealed input hash "+path.name)
    return json.loads(raw,object_pairs_hook=unique)


def emit(path,data):
    with path.open("xb") as f:
        f.write(encode(data)+b"\n")


def owners():
    ref=read(HERE/"owners.json",OWNER_SHA)
    need(len(ref["primary"])==len(ref["owners"])==271 and
         sha256(bytes(ref["primary"])).hexdigest()==ROUTE_SHA and
         sorted(ref["partitions"])==list(range(271)) and
         ref["owners"]==[ref["primary"][p] for p in ref["partitions"]],"route")
    return ref


def bind_binaries(kind,folder,pins):
    names=("hc2-daemon-process","hydracache-server") if kind=="P" else ("harness","daemon")
    need(set(pins)==set(names),"binary roster")
    for name in names:
        f=folder/name
        need(digest(f)==pins[name],"binary hash "+name)
        with f.open("rb") as stream:
            need(stream.read(4)==b"\x7fELF","Linux asset")
    need(len(set(pins.values()))==2,"shared executable")


def builds():
    previous=read(DOC/"verification.json",PREVIOUS_SHA)
    source=BASE/"section-175c/source-s2-175c/source.tar.gz"
    need(digest(source)==previous["source_sha256"] and
         digest(ROOT/"Cargo.lock")==previous["protected_contracts"]["Cargo.lock"],"source or lock")
    result={}
    for kind in ("P","C1"):
        key=kind.lower()
        info=previous[key]
        root=OLD/key/info["build"]
        reg=read(DOC/"tables"/(key+"-registration.json"),info["registration_sha256"])
        need(reg["execution_authorized"] is False,"unexpected authority")
        if kind=="P":
            rows=reg["positions"][:15]
            need(not reg["issued"] and len(rows)==15 and all(r["profile"]=="P" for r in rows),"P scope")
            proof=read(root/"build-receipt.json",reg["build"])
            equal([proof["issued_gets"],proof["execution_authorized"]],[0,False],"P build scope")
            need(proof["assembly_sha256"]==reg["assembly"] and
                 all(digest(root/name)==pin for name,pin in reg["test_evidence"].items()),"test binding")
            binary={"hc2-daemon-process":reg["p_binaries"]["fixture"],
                    "hydracache-server":reg["p_binaries"]["server"]}
            equal(binary,{name:proof["files"][name] for name in binary},"P ELF receipt")
            build=reg["build"]
            log=root/"build-0.jsonl"
        else:
            rows=reg["positions"]
            need(len(rows)==14 and reg["issued_gets"]==0 and
                 digest(root/"export/plans.json")==reg["plans_sha256"],"clean profile")
            build=reg["build_sha256"]
            proof=read(root/"build.json",build)
            equal(proof["binaries"],reg["binaries"],"C1 ELF receipt")
            binary={name:item["sha256"] for name,item in proof["binaries"].items()}
            log=root/"build.jsonl"
        bind_binaries(kind,root,binary)
        asm=read(root/"assembly.json",proof["assembly_sha256"])
        need(asm["source_sha256"]==previous["source_sha256"] and
             asm["lock_sha256"]==previous["protected_contracts"]["Cargo.lock"] and
             asm.get("file_count",asm.get("source_files"))==1040,"S2 inputs")
        if kind=="P":
            changes={root/"assembled"/n:k["after"] for n,k in asm["changes"].items()}
        else:
            changes={root/"composed"/Path(n).name:k for n,k in asm["changed"].items()}
        need(all(digest(f)==v for f,v in changes.items()),"assembled sources")
        need(digest(log)==BUILD_LOG[kind],"build profile evidence")
        artifacts=[r for s in log.read_text("utf8").splitlines() if (r:=json.loads(s)).get("executable")]
        equal(sorted((r["target"]["name"],r["profile"]["test"],r["profile"]["opt_level"],r["features"])
                     for r in artifacts),[("hc2_daemon_process",True,"0",["od7-read-trace"]),
                                        ("hydracache-server",False,"0",["od7-read-trace"])],"profile")
        result[kind]=dict(kind=kind,registration_sha256=info["registration_sha256"],build_sha256=build,
                          source_sha256=previous["source_sha256"],map_sha256=previous["fixed_map_sha256"],
                          assembly_sha256=proof["assembly_sha256"],binaries=binary,profile="test-opt0",
                          positions=rows)
    return result


def launch(ref,index):
    """The registered control surface. Observation of these settings is simulated locally."""
    need(uint(index) and index<len(ref["positions"]),"position index")
    row=ref["positions"][index]
    p=ref["kind"]=="P"
    generator=row["generator"].lower() if p else "c1"
    short=len(row["order"])==4
    return dict(binding={k:v for k,v in ref.items() if k!="positions"},
        position=row["key" if p else "position"],ordinal=index,order=row["order"],
        plan_hash=sha256(encode(row)).hexdigest(),policy=row["policy"],generator=generator,
        measured=row["samples_per_block"] if p else (1024 if short else 16384),
        warmup=271 if short else 1024,stage=row["stage"] if p else row["position"].split("-")[3],
        value_bytes=128 if p else 4096,operation="owner_get",seed=75007,slot_connections=1,
        linux_rate="1745185762579507/1000000000000" if generator=="linux" else None,
        max_active=1024 if generator=="linux" else 1,sensors="both_on_B" if p else "off",
        member_slots=[0,1,2],term=1,leader_slot=2,generations=GENERATIONS,primary=owners()["primary"],
        s2=True,reactors=LANES,reserved_pacer=4,background=[0,5,6,7],clk_tck=[100]*4,
        net_mode="private_netns",rtt_setting_ns=200000,
        routes=[[a,b,99968] for a in range(3) for b in range(3) if a!=b],
        free_floor=FLOOR,test_data=True,execution_authorized=False,issued_gets=0)


def verify_run(run,spec):
    binding=spec["binding"]
    common={"position":"position","quickack_variant":"policy","order":"order","kind":"operation",
            "operations_per_block":"measured","warmup_operations":"warmup","payload_bytes":"value_bytes",
            "network_kind":"net_mode"}
    for field,key in common.items():
        equal(run[field],spec[key],"run."+field)
    equal([run["partitions"],run["clk_tck"],run["map_sha256"]],[271,100,binding["map_sha256"]],"map/clock")
    procs=run["processes"]
    equal([(p["role"],p["slot"]) for p in procs],[("generator",None),("member",0),("member",1),("member",2)],"CPU processes")
    need(all(uint(p["pid"]) and p["pid"] for p in procs) and len({p["pid"] for p in procs})==4,"PIDs")
    if binding["kind"]=="P":
        equal([run["registration_sha256"],run["seed"],run["observation_sensors"],run["model"]],
              [binding["registration_sha256"],75007,"both",True],"P flags")
        equal([[m["slot"],m["connection_generation"],m["pid"]] for m in run["members"]],
              [[i,75001+i,procs[i+1]["pid"]] for i in range(3)],"P generations")
        for arm in "ab":
            equal(run["arm_"+arm],dict(generator=spec["generator"],marked=arm=="b"),"P arm")
        equal(run["stage"],"calibration" if spec["warmup"]==271 else "observation","P stage")
        equal([run["rate"],run["paced_in_flight_limit"]],[1745.185762579507,1024],"P pace")
    else:
        equal([run["stage"],run["leader_slot"],run["term"],run["generations"],run["rate"],
               run["concurrency"],run["observation_sensors"],run["placement_masks"]],
              [spec["stage"],2,1,GENERATIONS,None,1,"off",
               dict(generator="0,5-7",reactors=LANES,reserved_pacer=4)],"clean C1 run")
