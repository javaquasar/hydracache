"""Freeze and dispatch at most one position of the §177c full C4 campaign per call."""
import argparse
import importlib
import json
from pathlib import Path
import shutil
import sys
import tarfile
import time
import uuid
import zipfile

HERE = Path(__file__).resolve().parent
CLEAN = HERE.parent
sys.path[:0] = [str(CLEAN/"c4_177a"), str(CLEAN)]
import adapter as prev
from adapter import native, matrix, witness, sha, read, save, digest, need, json_bytes
from c4_177c import compose, transport, reader, decision
from c4_177c.endpoint import write, ORDER, PORTS, MIB
from c4_177a import netns
ROOT = matrix.ROOT
D = matrix.SECTION/"section-177c"
CAL = matrix.SECTION/"section-177b/stand"
DOCS = ROOT/"docs/testing/imap/0.75"
BUILD = D/"rust01"


def hashes(folder):
    return {p.relative_to(folder).as_posix():sha(p) for p in sorted(folder.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def pin_set():
    files = [D/"boundary.json", D/"control.sha256", native.PLACING, native.PROTOCOL,
             DOCS/"od7-local-177a/PROTOCOL.md", CLEAN.parent.parent/"od7_h4_ax42.py",
             CLEAN/"order176b/sdk_order.py"]
    files.extend([CAL/"through-4.json", CAL/"plan.json", DOCS/"od7-local-177b/NEXT.md",
                  DOCS/"od7-local-177b/tables/forecast.json", DOCS/"od7-local-177b/tables/summary.json"])
    files.extend(CAL/"journal"/row.attempt_id/"confirmation.json" for row in matrix.roster()[:4])
    files.extend(CLEAN.parent.parent.glob("od7_verify*.py"))
    files.extend((CLEAN.parent/"tester").glob("*.py"))
    for folder in (HERE, CLEAN/"c4_177b", compose.BASE, native.BASE, CLEAN.parent/"c4"):
        files.extend(p for p in folder.iterdir() if p.suffix in (".rs",".py") and not p.name.startswith("test_"))
    result = {p.relative_to(ROOT).as_posix():sha(p) for p in sorted(files)}
    result.update({(BUILD.relative_to(ROOT)/p).as_posix():h for p,h in hashes(BUILD).items()})
    return result


def check_authority():
    boundary = read(D/"boundary.json")
    need(sha(D/"session.txt")==boundary["session_hash"] and boundary["order"]==ORDER
         and sha(DOCS/"od7-local-177a/PROTOCOL.md")==boundary["protocol"]
         and sha(DOCS/"od7-local-177b/NEXT.md") == boundary["next"]
         and sha(DOCS/"od7-local-177b/tables/forecast.json") == boundary["forecast"]
         and sha(CAL/"plan.json") == boundary["prior_plan"] and boundary["maximum"] == 8
         and boundary["calibrations"] == read(CAL/"through-4.json")["hashes"]
         == [sha(CAL/"journal"/r.attempt_id/"confirmation.json") for r in matrix.roster()[:4]]
         and boundary["full"] is True and boundary["qualification"] is boundary["production_changes"] is False,
         "unauthorized session or protocol")
    return "c4-full-"+(D/"session.txt").read_text().strip()[-24:]


def ready(root):
    session = read(root/"session.json")
    record = read(D/"ready.json")
    need(record["passed"] is True and session["session"]==record["session"]==check_authority()
         and record["approval"]==sha(D/"boundary.json") and record["order"]==ORDER
         and record["local_gate"]==sha(D/"local-gate.json") and record["pins"]==sha(root/"pins.json")
         and record["probe"]==sha(root/"io/probe/stdout.json") and record["files"]==session["files"]
         and record["receipt"]==sha(D/record["folder"]/"stdout.jsonl")
         and record["qualification"] is False and record["full"] is True, "stand readiness not confirmed")


def kit(root, lane):
    check_authority()
    need(lane in ("stand","local") and __debug__, "diagnostic lane")
    if lane == "stand":
        gate = read(D/"local-gate.json")
        need(gate["passed"] and gate["inputs"] == pin_set() and gate["approved"] == ORDER
             and gate["approval"] == sha(D/"boundary.json") and root.name == "stand", "missing local gate")
    root.mkdir()
    generated = root/"generated"
    compose.materialize(generated)
    need(sha(BUILD/"tools/entry.rs") == sha(HERE/"entry.rs") and sha(BUILD/"tools/entry.py") == sha(HERE/"entry.py")
         and read(BUILD/"entry.json")["parent_manifest_sha256"] == sha(BUILD/"c4-177a.json")
         and read(BUILD/"entry.json")["positions"] == ORDER, "wrong executable overlay")
    # Use the old plan and policy comparison as a read-only reference, never its dispatch methods.
    requests, pairs = native.prepare(BUILD, "reference", controller=prev.controller(), private=True)
    need(len(requests)==12 and len(pairs)==6 and [r["attempt_id"] for r in requests[4:]] == ORDER,
         "unexpected native roster")
    binaries = requests[0]["inputs"]["binaries"]
    payload = {"engine.py":generated/"engine.py", "run.py":native.PLACING,
               "worker.py":HERE/"worker.py", "endpoint.py":HERE/"endpoint.py",
               "loopback.py":native.BASE/"loopback.py", "matrix.py":native.BASE/"matrix.py",
               "netns.py":compose.BASE/"netns.py"}
    payload.update({"export/"+key+".json":BUILD/"export"/(key+".json") for key in ORDER})
    raw = {name:p.read_bytes() for name,p in payload.items()}
    # Only the standalone roster and serialization helpers travel with the worker.
    template = raw["matrix.py"].decode()
    before = template.index("def verify_s2(")
    after = template.index("def json_bytes(")
    support = (template[:before] + template[after:template.index("class Journal:")])
    raw["matrix.py"] = compose.change(support, [("resolve().parents[5]", "resolve().parent")]).encode()
    raw["loopback.py"] = raw["loopback.py"].split(b"def validate_export(",1)[0]
    with tarfile.open(BUILD/"binaries.tar.gz","r:gz") as src:
        need(len(src.getmembers())==2, "executable index")
        for p in src.getmembers():
            name = Path(p.name).name
            content = src.extractfile(p).read()
            need(p.isfile() and digest(content) == binaries[name]
                 and p.name == (name if name=="hydracache-server" else "deps/"+name), "executable SHA")
            raw["release/"+p.name] = content
    need(len(raw)==17, "runtime file count")
    index = {name:[len(value),digest(value)] for name,value in raw.items()}
    save(root/"files.json", index)
    raw["files.json"] = json_bytes(index)
    archive = root/"worker.zip"
    with zipfile.ZipFile(archive,"x") as z:
        for name,value in sorted(raw.items()):
            z.writestr(zipfile.ZipInfo(name),value,compress_type=zipfile.ZIP_DEFLATED,compresslevel=3)
    if lane=="stand":
        need(sha(archive)==gate["worker"] and sha(root/"files.json")==gate["files"], "different stand runtime")
    session = "c4-full-" + ((D/"session.txt").read_text().strip()[-24:] if lane=="stand" else uuid.uuid4().hex[:24])
    save(root/"session.json",dict(lane=lane, session=session, endpoint=sha(HERE/"endpoint.py"), files=sha(root/"files.json")))
    save(root/"pins.json",dict(inputs=pin_set(), generated=hashes(generated), payload=sha(archive),
                               session=sha(root/"session.json"), references=pairs))
    print("prepared",lane,len(raw),archive.stat().st_size,sha(archive))


def check_kit(root):
    pins = read(root/"pins.json")
    need(__debug__ and pins["inputs"] == pin_set() and pins["session"] == sha(root/"session.json")
         and pins["generated"] == hashes(root/"generated") and pins["payload"] == sha(root/"worker.zip")
         and read(root/"session.json")["files"] == sha(root/"files.json"), "changed transport, reader or build")
    if read(root/"session.json")["lane"] == "stand":
        need(read(root/"session.json")["session"]==check_authority(),"stand session changed")
        gate = read(D/"local-gate.json")
        need(root == D/"stand" and gate["passed"] and gate["worker"]==pins["payload"]
             and gate["inputs"]==pins["inputs"] and gate["approval"]==sha(D/"boundary.json")
             and gate["approved"]==ORDER and gate["files"]==sha(root/"files.json"), "stand not admitted")
    sys.path.insert(0,str(root/"generated"))
    return importlib.import_module("full_journal"), importlib.import_module("verifier")


def probe_check(root, probe):
    test = probe["check"]
    net, sample = test["network"], test["sample"]
    files = read(root/"files.json")
    need(test["ids"] == ORDER and test["passed"] and probe["server"] == files["release/hydracache-server"][1]
         and probe["binary"] == next(v[1] for n,v in files.items() if n.startswith("release/deps/"))
         and probe["hz"]>0 and probe["available"]>=8 and probe["space"]["raw_free"] >= 2592*MIB
         and probe["space"]["binary_free"] >= 64*MIB, "incompatible host or binaries")
    if read(root/"session.json")["lane"]=="stand":
        need(probe["allowed"] == [0,5,6,7] and probe["uid"]>0, "stand scheduling")
    s = net["setup"]
    need(s["ports"] == PORTS and s["private_inode"] == net["private_inode"] != net["parent_inode"]
         and s["parent_inode"] == net["parent_inode"], "isolated network profile")
    for reading in (s["initial"],sample):
        need(netns._check_sample(reading,net["private_inode"],PORTS,netns._psched(reading["psched"])) == 99968,
             "wrong configured delay")
    return True


def register(root, stop):
    journal, _ = check_kit(root)
    session = read(root/"session.json")
    stand = session["lane"]=="stand"
    need(not stand or stop=="never", "no injected faults on the stand")
    if stand:
        ready(root)
    installed = read(root/"io/install/stdout.json")
    probe = read(root/"io/probe/stdout.json")
    need(installed["installed"] and installed["files"]==session["files"] and probe_check(root,probe),
         "unchecked installation")
    auth = dict(campaign=session["session"],lane=session["lane"],scope="full-comparison",order=ORDER,
                qualification=False,full=True,calibrations=read(D/"boundary.json")["calibrations"],
                files_sha256=session["files"],approval=sha(D/"boundary.json"),
                protocol=sha(DOCS/"od7-local-177a/PROTOCOL.md"),pins=sha(root/"pins.json"),
                entry=sha(BUILD/"entry.json"),profile="P",map_sha256=matrix.MAP,
                local_gate=sha(D/"local-gate.json") if stand else None,
                readiness=sha(D/"ready.json") if stand else None,
                probe=sha(root/"io/probe/stdout.json"),installation=sha(root/"io/install/stdout.json"),
                source_pins=matrix.verify_s2(),phase_contracts=160,controller_limit_s=360)
    requests, pairs = native.prepare(BUILD,auth["campaign"],stop_at=stop,controller=auth["pins"],private=True)
    reqs, pairs = requests[4:], pairs[2:]
    for r in reqs:
        del r["key"]
        r.update(local_only=False,stand_authorized=True,runtime="s2-c4-full")
        r["inputs"].update(authorization=digest(json_bytes(auth)),overlay=auth["entry"],
                           native_controller=sha(root/"generated/engine.py"))
        r["key"] = digest(json_bytes(r))
    for j in range(0,8,2):
        pairs[j//2]["configuration_sha256"] = native.same_config(reqs[j],reqs[j+1])
    ledger = None
    if stop=="never":
        registry = journal._requests(reqs,0)
        ledger = digest(json_bytes(dict(schema=2,local_only=False,stand_authorized=True,
                                        full=True,qualification=False,positions=registry)))
    doc = dict(authorization=auth,requests=reqs,pairs=pairs,registry_sha256=ledger)
    save(root/"plan.json",doc)
    receipt = transport.exchange(root,"register",(root/"plan.json").read_bytes())
    need(receipt==dict(registered=8,registration=sha(root/"plan.json"),full=True), "registration response")
    (root/"raw").mkdir()
    print("registered",len(reqs),sha(root/"plan.json"))


def manifest(root):
    plan = read(root/"plan.json")
    session = read(root/"session.json")
    auth = plan["authorization"]
    need(auth["pins"]==sha(root/"pins.json") and auth["approval"]==sha(D/"boundary.json")
         and auth["campaign"]==session["session"] and auth["lane"]==session["lane"]
         and auth["calibrations"] == read(D/"boundary.json")["calibrations"]
         and auth["order"]==ORDER and auth["full"] is True and auth["qualification"] is False
         and auth["probe"]==sha(root/"io/probe/stdout.json") and auth["installation"]==sha(root/"io/install/stdout.json")
         and read(root/"io/register/stdout.json")==dict(registered=8,registration=sha(root/"plan.json"),full=True)
         and all(r["inputs"]["authorization"]==digest(json_bytes(auth)) for r in plan["requests"]),
         "registration or readiness changed")
    if session["lane"]=="stand":
        ready(root)
        need(auth["local_gate"]==sha(D/"local-gate.json") and auth["readiness"]==sha(D/"ready.json"),
             "stand readiness changed")
    return plan


def replay(journal, folder, requests, through, validate):
    """No registration, refusal, key creation or changes to evidence on a read."""
    for name in ("lock","ledger.jsonl","registry.json"):
        journal._regular(folder/name)
    with journal._locked(folder):
        ledger = journal._Ledger(folder,journal._requests(requests,through))
        need(len(ledger.raw.splitlines()) == 2*through, "replay requires the exact confirmed prefix")
        records,_ = journal._resume(ledger,through,validate)
        ledger.check()
        return records


def advance(root, through, live):
    journal, v = check_kit(root)
    plan = manifest(root)
    seen, sent = set(), []
    def transmit(req, folder):
        need(live and not sent and req["row"]["ordinal"]==read(folder/"reservation.json")["ordinal"]+4 and sha(root/"journal/registry.json")==plan["registry_sha256"],
             "unregistered attempt or replay tried to issue")
        sent.append(req["attempt_id"])
        src = transport.send(root,req,folder)
        return v.pack(req,src,folder/"export",witness.make_model(native.ROWS[req["attempt_id"]],src))

    def verify(req,folder,reply):
        src = root/"raw"/req["attempt_id"]
        report = transport.check_return(root,req,folder,src)
        need((src/"confirmed.json").is_file() or req["attempt_id"] in sent, "secondary confirmation missing")
        metrics = v.audit(BUILD,src,req,folder,reply,seen)
        independent = reader.check(src,req,folder,reply)
        obs = read(src/"evidence/resources.json")
        free = obs["binary_space"]
        need(len(free)==len(obs["samples"]) and all(b[0]==s[0] and b[0]<=b[1]<=s[1] and b[2]>=64*MIB
             for b,s in zip(free,obs["samples"])), "binary volume protection")
        mem = obs["available_memory"]
        need(obs["required"] == 2592*MIB and len(mem) == len(obs["samples"])
             and all(x[0] == y[0] and x[1] >= obs["required"] for x, y in zip(mem,obs["samples"])),
             "memory check or reserve missing")
        span = obs["samples"][-1][1]-obs["samples"][0][0]
        need(0 < span < 360_000_000_000 and independent["passed"] and independent["confirmed_phases"]==16
             and independent["ranks"]==metrics["ranks"]
             and independent["network"]==metrics["traffic"]["tc"] and len(independent["network"]["windows"])==8
             and metrics["position"]["measured"]==98304 and metrics["position"]["warmup"]==8192,
             "independent count, timing or network changed")
        target = root/"returned"/(req["attempt_id"]+".json")
        if req["attempt_id"] in sent:
            save(target,independent)
        need(target.read_bytes()==json_bytes(independent), "independent replay differs")
        print("verified",req["attempt_id"],metrics["files"],"files",span,"ns",flush=True)
        return metrics | dict(stand_reader=sha(target),transport=report["sha256"],
                              binary_free=min(x[2] for x in free),control_span_ns=span)

    if live:
        previous = None if through == 1 else read(root/f"through-{through-1}.json")
        if previous is not None:
            need(previous["passed"] and previous["confirmed"] == through-1 and not previous["decision"]["finished"],
                 "closed prefix")
        need(shutil.disk_usage(root).free >= (2592 + 1792*(8-through if root.name == "stand" else 0))*MIB,
             "receiver reserve before issue")
        records = journal.advance(root/"journal",plan["requests"],through,transmit,verify)
    else:
        records = replay(journal,root/"journal",plan["requests"],through,verify)
    for record in records:
        source = root/"raw"/record["attempt_id"]
        if record["attempt_id"] in sent:
            save(source/"confirmed.json", v.derived(source))
        need(read(source/"confirmed.json")==v.derived(source), "secondary receipt differs")
    need(len(records)==len(seen)==through and len(sent)==int(live), "receipt or invocation count")
    result = dict(confirmed=through, sent=sent, passed=True, unique_s2=len(seen), qualification=False,
                  hashes=[sha(root/"journal"/row["attempt_id"]/"confirmation.json") for row in records])
    result["decision"] = decision.decide(records)
    result["indices"] = [x["ordinal"] for x in records]
    if live:
        save(root/f"through-{through}.json", result)
    else:
        stored = read(root/f"through-{through}.json")
        need(stored == dict(result, sent=[records[-1]["attempt_id"]]), "replay summary differs")
    print(json.dumps(result["decision"],sort_keys=True),flush=True)
    print("accepted",through,"sent",len(sent))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series")
    parser.add_argument("action",choices=("prepare","install","probe","register","issue","replay","stop"))
    parser.add_argument("--through",type=int,choices=range(1,9))
    parser.add_argument("--stop",choices=("never","warmup","measurement"), default="never")
    opt = parser.parse_args()
    need(opt.series=="stand" or opt.series.startswith("local-") and Path(opt.series).name==opt.series
         and ".." not in opt.series, "unexpected series name")
    root = D/opt.series
    if opt.action=="prepare":
        return kit(root,"stand" if opt.series=="stand" else "local")
    if opt.action=="register":
        return register(root,opt.stop)
    if opt.action in ("issue","replay"):
        need(opt.through is not None, "explicit ordinal required")
        return advance(root,opt.through,opt.action=="issue")
    check_kit(root)
    if opt.action=="stop":
        plan = manifest(root)
        req = plan["requests"][0]
        need(plan["authorization"]["lane"]=="local" and req["stop_at"] in ("warmup","measurement"),"local stops only")
        ticket = dict(attempt_id=ORDER[0],ordinal=0,key=req["key"],request_sha256=digest(json_bytes(req)),
                      previous_confirmation_sha256=None, registry_sha256=None)
        save(root/"reservation.json",ticket)
        response = transport.exchange(root,"issue",json_bytes(ticket),0)
        path = transport.exchange(root,"fetch",index=0)
        raw = root/"raw"/ORDER[0]
        transport.incoming(path,response,raw,root/"returned"/ORDER[0])
        need(response["exit"]!=0 and (raw/"result.code").read_text().strip()!="0", "injected stop appeared successful")
        block = raw/"evidence/block-000"
        need(read(block/("gate-"+req["stop_at"]+".json"))["proceed"] is False and not (block/"measurement.json").exists()
             and not (raw/"evidence/block-001").exists()
             and (block/"warmup.json").is_file()==(req["stop_at"]=="measurement"), "wrong stop boundary")
        print("stopped",req["stop_at"])
        return
    reply = transport.exchange(root,opt.action,(root/"worker.zip").read_bytes() if opt.action=="install" else b"")
    if opt.action=="probe":
        probe_check(root,reply)
    print("passed", opt.action)


if __name__=="__main__":
    main()
