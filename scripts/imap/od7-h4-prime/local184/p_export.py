"""Copy and verify native P receipts without starting a fixture."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0,str(HERE.parent/"local183"))
import p_reader as reader

BASE = ROOT/"target/od7-pipeline-075"
REGISTRATION = BASE/"section-182/analysis/protocol-02/registration.json"
S2 = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
BUILD_FILES = {"hc2-daemon-process": True, "hydracache-server": False, "raft-tests": True}
MIB = 1 << 20
FLOOR = 64*MIB
VOLUMES = {"evidence", "scratch", "trace", "diagnostic"}


def need(ok,message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def read(path):
    def records(pairs):
        result = dict(pairs)
        need(len(result)==len(pairs), f"duplicate JSON key in {path.name}")
        return result
    return json.loads(path.read_bytes(),object_pairs_hook=records)


def write(path,doc):
    with path.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(doc,f,indent=2,sort_keys=True,allow_nan=False)
        f.write("\n")


def integer(number,minimum=0):
    return type(number) is int and number>=minimum


def exact(left,right,message):
    def canonical(value):
        return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)
    need(canonical(left)==canonical(right),message)


def manifest(root):
    files = {}
    for path in sorted(root.rglob("*")):
        need(not path.is_symlink() and (path.is_dir() or path.is_file()), "unsupported receipt entry")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = {
                "sha256":digest(path),"bytes":path.stat().st_size,
            }
    return files


def copy_primary(source,root):
    for group in ("evidence","diag"):
        original = source/group
        need(original.is_dir() and not original.is_symlink(),f"missing {group} directory")
        exported = root/group
        exported.mkdir()
        entries = manifest(original)
        for key,proof in entries.items():
            dest = exported/key
            dest.parent.mkdir(parents=True,exist_ok=True)
            with (original/key).open("rb") as src, dest.open("xb") as out:
                shutil.copyfileobj(src,out)
            need(dest.stat().st_size==proof["bytes"] and digest(dest)==proof["sha256"],
                 f"{group} changed while copying")
        need(manifest(exported)==entries and manifest(original)==entries,
             f"{group} changed while exporting")


def optimized(path):
    build = read(path)
    need(build["source_sha256"]==S2 and build["issued_gets"]==0 and
         build["execution_authorized"] is False,"S2 optimized build authority")
    need(set(build["files"])==set(build["profiles"])==set(BUILD_FILES),"binary roster")
    need(digest(path.parent/"commands.json")==build["commands_sha256"] and
         digest(path.parent/"assembly.json")==build["assembly_sha256"],"unbound optimized recipe")
    assembly = read(path.parent/"assembly.json")
    expected_tools = {"p_build.py","p_stage.py","p_receipts.rs","p_first_stop.rs"}
    tools = assembly["input_scripts_184"]
    need(assembly["source_sha256"]==S2 and assembly["file_count"]==1040 and set(tools)==expected_tools
         and all(digest(HERE/name)==pin for name,pin in tools.items()),"changed composition inputs")
    staged = manifest(path.parent/"assembled")
    need({k:v["sha256"] for k,v in staged.items()}==
         {k:v["after"] for k,v in assembly["changes"].items()},"changed P source overlay")
    recipes = read(path.parent/"commands.json")
    need(len(recipes)==2 and all(r[:5]==["cargo","test","--release","--locked","--offline"] and
         "--no-run" in r and "od7-read-trace" in r for r in recipes),"unexpected Cargo command")
    for exe,test in BUILD_FILES.items():
        profile = build["profiles"][exe]
        f = path.parent/exe
        with f.open("rb") as stream:
            need(stream.read(4)==b"\x7fELF", "missing ELF")
        need(not f.is_symlink() and digest(f)==build["files"][exe],f"changed executable {exe}")
        need(profile["opt_level"]=="3" and profile["debug_assertions"] is False and
             profile["test"] is test,f"unexpected optimized profile {exe}")
    need(len(build["tests"])==13 and all(code==0 for code in build["tests"].values()) and
         sum("local184_p_" in key for key in build["tests"])==5,"incomplete build tests")
    return build


def check_evidence(directory):
    proof = read(directory/"manifest.json")
    need(proof["schema_version"]==1,"native evidence manifest version")
    files = manifest(directory)
    del files["manifest.json"]
    need({key:note["sha256"] for key,note in files.items()}==proof["files"],"native evidence manifest differs")


def streams(diag):
    seal = read(diag/"h4-native-seal.json")
    need(seal["schema_version"]==1 and seal["fixture_passed"] is True and seal["errors"]==[],
         "incomplete native TSV export or late marker fault")
    need(len(seal["files"])==3,"missing native TSV slots")
    result = []
    for slot,item in enumerate(seal["files"]):
        name = f"h4-member-{slot}.tsv"
        ack = item["last_ack"]
        need([item["slot"],item["file"],item["matches_final_ack"],item["complete_last_row"]] ==
             [slot,name,True,True],"TSV slot or close boundary")
        h = hashlib.sha256()
        n = rows = 0
        last = b""
        with (diag/name).open("rb") as file:
            while chunk := file.read(1 << 20):
                h.update(chunk)
                n += len(chunk)
                rows += chunk.count(b"\n")
                last = chunk[-1:]
        need([h.hexdigest(),n,rows] == [item["sha256"],item["bytes"],item["rows"]] and
             (n==0 or last==b"\n"),"native TSV bytes or rows differ")
        need(ack["enabled"] is False and ack["receipt"]["total_file_bytes"]==n and
             ack["receipt"]["dropped"]==0,"native TSV terminal receipt")
        result.append(n)
    return result


def sample(record):
    proof = record["sample"]
    need(integer(proof["begin_ns"],1) and integer(proof["end_ns"],proof["begin_ns"]),
         "storage observation time")
    need(set(proof["free"])==VOLUMES,"volume roster")
    for volume in proof["free"].values():
        need(integer(volume["device"]) and integer(volume["available"],FLOOR),
             "volume below protected floor or missing observation")
    observations = proof["logical_bytes"]
    need(len(observations["raw_per_slot"])==3,"missing raw size roster")
    need(all(x is None or integer(x) for x in observations["raw_per_slot"])
         and all(integer(observations[group]) for group in ("diagnostic","evidence","scratch")),
         "invalid byte observations")
    return proof


def cpu_snapshot(before,after):
    need(len(before)==len(after)>0,"incomplete CPU group")
    for a,b in zip(before,after):
        need(a["process"]==b["process"],"CPU process binding")
        st = [x[field] for x in (a,b) for field in ("read_begin_mono_ns","read_end_mono_ns")]
        need(all(integer(n,1) for n in st) and st==sorted(st),"CPU reading clock")
        a,b = (x["usage"]["Ok"] for x in (a,b))
        need(a["start_ticks"]==b["start_ticks"] and integer(a["start_ticks"],1) and
             all(integer(a[k]) and integer(b[k],a[k]) for k in ("user_ticks","system_ticks")),
             "CPU counter incarnation or order")


def captured_bytes(proof,allow_missing=False):
    observed = proof["logical_bytes"]
    slots = observed["raw_per_slot"]
    need(all(integer(n) or (allow_missing and n is None) for n in slots),"three raw sizes")
    # None explicitly means the raw writer has not created its file. Keep this
    # separate from an observed file with byte count zero.
    tsv = sum(n for n in slots if n is not None)
    return dict(raw=observed["evidence"]+tsv,temp=observed["diagnostic"]+tsv,
                persistent=observed["evidence"]+observed["scratch"])


def block_peak(start,finish,first=False):
    begin,end = captured_bytes(start,allow_missing=first),captured_bytes(finish)
    return {role:max(begin[role],end[role]) for role in begin}


def native_storage(root,row,raw):
    evidence = root / "evidence"
    observations = []
    last = first = 0
    for i in range(len(row["order"])):
        prefix = evidence/f"p-storage-{i:03}"
        before,after = (read(prefix.with_name(prefix.name+f"-{edge}.json")) for edge in ("before","after"))
        need([before["index"],before["boundary"],after["index"],after["boundary"]]==
             [i,"before_warmup",i,"after_close"],"storage position or boundary")
        start,finish = map(sample,(before,after))
        m,b = (read(evidence/f"{key}-{i:03}.json") for key in ("block","p-close-cpu-block"))
        begin = min(i["read_begin_mono_ns"] for i in m["warmup"]["resources"]["before"])
        close = max(i["read_end_mono_ns"] for i in b["after"])
        need(last <= start["begin_ns"] <= start["end_ns"] <= begin <= close <= finish["begin_ns"],
             "non-fresh storage observations")
        first = first or start["begin_ns"]
        last = finish["end_ns"]
        raw_sizes = finish["logical_bytes"]["raw_per_slot"]
        records = block_peak(start,finish,first=i==0)
        original = before["native_available"]
        need(original == {"root":m["free_root_bytes"],"evidence":m["free_evidence_bytes"]},
             "different native free space")
        free = start["free"]
        observations.append(dict(index=i,**records,tsv_bytes=sum(raw_sizes),
                                 tsv_missing_before=[i for i,n in enumerate(start["logical_bytes"]["raw_per_slot"])
                                                     if n is None],
                                 sampled_mono_ns=start["end_ns"],
                                 native_available=original,free={
                                     "local":free["evidence"]["available"],
                                     "temp":min(free[k]["available"] for k in ("diagnostic","trace")),
                                     "persistent":min(free[k]["available"] for k in ("evidence","scratch")),
                                 }))
    need(observations[-1]["tsv_bytes"]==sum(raw),"final raw size differs from terminal TSV")
    final = read(evidence/"p-storage-final.json")
    terminal = sample(final)
    need(final["boundary"]=="after_native_export" and terminal["begin_ns"]>=last,
         "invalid final export volume observation")
    current = terminal["logical_bytes"]
    need(current["raw_per_slot"]==raw,"final raw sizes differ by slot")
    payload = sum(note["bytes"] for group in ("evidence","diag")
                  for note in manifest(root/group).values())
    observations[-1]["raw"] = max(observations[-1]["raw"],payload)
    observations[-1]["temp"] = max(observations[-1]["temp"],current["diagnostic"]+sum(raw))
    observations[-1]["persistent"] = max(observations[-1]["persistent"],
                                         current["evidence"]+current["scratch"])
    free = dict(observations[-1]["free"])
    now = terminal["free"]
    free["temp"] = min(now[k]["available"] for k in ("diagnostic","trace"))
    free["persistent"] = min(now[k]["available"] for k in ("evidence","scratch"))
    free["local"] = shutil.disk_usage(root).free
    need(free["local"]>=FLOOR,"local preservation reserve")
    peak = {key:max(s[key] for s in observations) for key in ("raw","temp","persistent")}
    return dict(model=False,position=row["key"],calibration=row["cell"],per_block=observations,
                observed_peak=peak if row["stage"]=="P-short" else None,
                fresh_free=free,clock="CLOCK_MONOTONIC",captured_before=first,
                final_observation=final)


def audit_selftest(evidence,root,raw,key):
    run = read(evidence/"run.json")
    need(key=="local-no-issue" and run["kind"]=="native_export_selftest" and
         run["issued_gets"]==0 and run["missing_members"]==3,"not a native self-test")
    need(run["clk_tck"]==100 and len(run["processes"])==1,"unexpected local CPU roster")
    block = read(evidence/"block-000.json")
    close = read(evidence/"p-close-cpu-block-000.json")
    needs = [block["cpu"][key] for key in ("before","window_end","after")] + [close["before"],close["after"]]
    need(all(len(v)==1 and v[0]["process"]==run["processes"][0] for v in needs),"missing true local CPU sample")
    for i,(before,after) in enumerate(zip(needs,needs[1:])):
        if i==2: # Recorder close begins at the same recorded process reading.
            need(before==after,"recorder boundary changed")
        else:
            cpu_snapshot(before,after)
    a = read(evidence/"p-storage-000-before.json")
    b = read(evidence/"p-storage-000-after.json")
    need(a["index"]==b["index"]==0 and a["boundary"]=="before_warmup" and
         b["boundary"]=="after_close" and block["passed"] is True and block["issue"] is None,
         "unexpected local checklist")
    start,finish = map(sample,(a,b))
    final = read(evidence/"p-storage-final.json")
    terminal = sample(final)
    need(final["boundary"]=="after_native_export" and terminal["begin_ns"]>=finish["end_ns"] and
         terminal["logical_bytes"]["raw_per_slot"]==raw,"local final observation")
    need(start["end_ns"]<=needs[1][0]["read_begin_mono_ns"] and
         needs[-1][0]["read_end_mono_ns"]<=finish["begin_ns"],"local CPU/filesystem order")
    need(start["logical_bytes"]["raw_per_slot"]==[0,0,0] and
         finish["logical_bytes"]["raw_per_slot"]==raw and all(raw),
         "local native byte reading")
    return dict(model=False,position=key,qualification=False,
                calibration=None,observed_peak=None,scope="native_export_selftest",
                fresh_free=dict(local=shutil.disk_usage(root).free),
                snapshots=[a,b,final],capacity_forecast_authorized=False)


def exact_build_producer(evidence,build,local):
    producer = read(evidence/"p-producer.json")
    need(producer["fixture"]==build["files"]["hc2-daemon-process"] and
         producer["server"]==(None if local else build["files"]["hydracache-server"]) and
         producer["debug_assertions"] is False and integer(producer["sampled_mono_ns"],1),
         "raw receipt producer differs from optimized build")


def status_doc(key,local):
    return {"position":key,"scope":"native_local" if local else "native",
            "execution_authorized":False,"qualification":False}


def verify_package(root,registration,key,local=False,*,build=None):
    """Reconstruct a short decision. Never accept a cached successful flag."""
    manifest_doc = read(root/"manifest.json")
    actual = manifest(root)
    actual.pop("manifest.json")
    exact(manifest_doc,dict(version=1,position=key,files=actual),"published P manifest differs")
    evidence = root/"evidence"
    check_evidence(evidence)
    exact_build_producer(evidence,optimized(registration) if build is None else build,local)
    raw = streams(root/"diag")
    status = status_doc(key,local)
    binding = read(root/"p-binding.json")
    exact(binding,dict(source_kind="native",scope=status["scope"],position=key,
                       registration_sha256=digest(REGISTRATION),optimized_build_sha256=digest(registration),
                       run_sha256=digest(evidence/"run.json"),space_sha256=digest(root/"p-space.json"),
                       producer_sha256=digest(evidence/"p-producer.json")),"published P binding differs")
    if local:
        original_space = read(root/"p-space.json")
        restored = audit_selftest(evidence,root,raw,key)
        old_local = original_space["fresh_free"]["local"]
        need(integer(old_local,FLOOR),"missing original local volume observation")
        restored["fresh_free"]["local"] = old_local
        exact(original_space,restored,"published storage summary differs from native observations")
        outcome = None
    else:
        row = reader.position(key)
        need(root.name==key and row["stage"]=="P-short","published position must be a short")
        # The local drive free counter is a point observation from the original
        # copy. Keep it anchored in the manifest instead of pretending it is fresh.
        original_space = read(root/"p-space.json")
        recounted_space = native_storage(root,row,raw)
        recounted_space["fresh_free"]["local"] = original_space["fresh_free"]["local"]
        exact(original_space,recounted_space,"published storage summary differs from native observations")
        outcome = reader.read_position(root,row)
        status["decision"] = outcome["decision"]
    status.update(raw_bytes_by_slot=raw,passed=True)
    exact(read(root/"receipt.json"),status,"published P terminal summary differs from native data")
    return outcome


def package(source,root,registration,key,local):
    need(source.is_dir() and not source.is_symlink() and root not in source.parents
         and source not in root.parents,"source and output must be distinct")
    root.mkdir()
    status = status_doc(key,local)
    try:
        copy_primary(source,root)
        build = optimized(registration)
        evidence = root/"evidence"
        check_evidence(evidence)
        exact_build_producer(evidence,build,local)
        raw = streams(root/"diag")
        if local:
            space = audit_selftest(evidence,root,raw,key)
        else:
            need(root.name==key,"position directory")
            row = reader.position(key)
            space = native_storage(root,row,raw)
        write(root/"p-space.json",space)
        binding = dict(source_kind="native",scope=status["scope"],position=key,
                       registration_sha256=digest(REGISTRATION),optimized_build_sha256=digest(registration),
                       run_sha256=digest(evidence/"run.json"),space_sha256=digest(root/"p-space.json"),
                       producer_sha256=digest(evidence/"p-producer.json"))
        write(root/"p-binding.json",binding)
        if not local:
            # The §182 registration supplies the immutable schedule. The
            # independent optimized build binding is checked above.
            shorts = None
            if row["stage"]=="P-full":
                shorts = []
                for registered in read(REGISTRATION)["positions"][:5]:
                    short_root = root.parent/registered["key"]
                    shorts.append(verify_package(short_root,registration,registered["key"],build=build))
            checked = reader.read_position(root,row,shorts)
            status["decision"] = checked["decision"]
        status["raw_bytes_by_slot"] = raw
        status["passed"] = True
    except (OSError,ValueError,TypeError,KeyError,AttributeError,AssertionError) as error:
        status["passed"] = False
        status["reason"] = str(error)
    write(root/"receipt.json",status)
    write(root/"manifest.json",{"version":1,"position":key,"files":manifest(root)})
    need(status["passed"],status.get("reason","native export refused"))
    return status


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--registration",type=Path,required=True)
    parser.add_argument("--position",required=True)
    parser.add_argument("--local-selftest",action="store_true")
    args = parser.parse_args()
    status = package(args.source.absolute(),args.output.absolute(),args.registration.absolute(),
                     args.position,args.local_selftest)
    print(json.dumps(status,sort_keys=True))


if __name__=="__main__":
    main()
