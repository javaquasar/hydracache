"""§182. Bind the archived §179 experiment to a local diagnostic build. No launcher."""
from collections import Counter
import csv
from hashlib import file_digest
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE.parent/"prepare179"))
import ack

DOC = ROOT / "docs/testing/imap/0.75"
PARENT = DOC/"od7-local-179/tables/ack-draft.json"
DRAFT = "8a104047ffd607ecbfea241c5756e2512bdae5bcfec0b6a4ae4ee609930290e9"
SOURCE = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
CPU = ("generator", "F0", "F1", "L2")
CELLS = ("E/Linux","B/Linux","B/C1","D/C1","E/C1")
MIB = 1024**2
ROW_LIMIT = 1_000_000
NEED = ack.require


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(value,out,sort_keys=True,indent=2)
        out.write("\n")


def exact(left, right, reason):
    NEED(json.dumps(left,sort_keys=True,allow_nan=False)==json.dumps(right,sort_keys=True,allow_nan=False),reason)


def draft():
    NEED(digest(PARENT)==DRAFT,"§179 draft changed")
    old = read(PARENT)
    exact(old,ack.draft(old["scope"]),"§179 schedule cannot be reproduced")
    return ack.draft("od7-182-prepared-p")


NATIVE_CONTROLS = {
    "hc2-daemon-process": ("local182_p_admission","local182_p_stop_before_issue","local182_p_server_join"),
    "raft-tests": (
        "stops_admission_and_drains_only_after_all_writers_finish",
        "off_preserves_bytes_and_reopening_reuses_capacity",
        "unfinished_producer_rejects_close_and_cannot_append_late",
        "mismatched_epoch_overflow_and_unknown_shape_invalidate_the_window",
        "partial_write_and_flush_faults_cannot_release_a_positive_receipt",
    ),
}


def verify_controls(directory, proof):
    evidence={}
    expected={}
    for binary,names in NATIVE_CONTROLS.items():
        catalog=directory/(binary+"-catalog.log")
        evidence[catalog.name]=digest(catalog)
        roster=[s.removesuffix(": test") for s in catalog.read_text("utf8").splitlines()
                if s.endswith(": test")]
        for suffix in names:
            selected,=(s for s in roster if s.split("::")[-1]==suffix)
            expected[selected]=0
            log=directory/(suffix+".log")
            lines=log.read_text("utf8").splitlines()
            detail=("reserved_per_row=128\nok" if suffix=="off_preserves_bytes_and_reopening_reuses_capacity"
                    else "ok")
            NEED(("\n"+"\n".join(lines)+"\n").count(f"\ntest {selected} ... {detail}\n")==1 and
                 sum(line.startswith("test result: ok. 1 passed; 0 failed; 0 ignored;") for line in lines)==1
                 and not any("FAILED" in line for line in lines),"native control did not pass")
            evidence[log.name]=digest(log)
    exact(proof["tests"],expected,"missing or failed native controls")
    return evidence


def verify_build(directory):
    assembly = read(directory/"assembly.json")
    proof = read(directory/"build-receipt.json")
    NEED(assembly["source_sha256"]==SOURCE and assembly["issued_gets"]==proof["issued_gets"]==0 and
         proof["execution_authorized"] is False, "source or authority")
    NEED(assembly["file_count"]==1040 and assembly["lock_sha256"]==
         "8e1ab3040ad2a3da10514520f851490ab2636ade8b0feb7ce4b7d52a774ad153", "S2 roster or Cargo.lock")
    NEED(proof["assembly_sha256"]==digest(directory/"assembly.json") and
         proof["commands_sha256"]==digest(directory/"commands.json"),"build receipt")
    commands=read(directory/"commands.json")
    exact(commands,[["cargo","test","--locked","--offline","-p",package,"--features","od7-read-trace",
                     *args,"--no-run","--message-format=json-render-diagnostics"]
                    for package,args in (("hydracache-server",["--test","hc2_daemon_process"]),
                                         ("hydracache-cluster-raft",["--lib"]))],"build profile")
    exact(sorted(proof["files"]),["hc2-daemon-process","hydracache-server","raft-tests"],"ELF roster")
    for name,pin in proof["files"].items():
        NEED(digest(directory/name)==pin,"receipt does not bind binary")
    verify_controls(directory,proof)
    sources=directory/"assembled"
    expected=assembly["changes"]
    exact(sorted(f.relative_to(sources).as_posix() for f in sources.rglob("*") if f.is_file()),
          sorted(expected), "unexpected diagnostic overlay member")
    for key,entry in expected.items():
        NEED(digest(sources/key)==entry["after"], "assembled source differs")
    exact(sorted(assembly["input_scripts"]),["p_correlate.rs","p_driver.rs","p_fixture.py","p_gate.rs",
          "p_hc2.py","p_install.py","p_native.py","p_overlay.py"],"overlay source roster")
    for name,pin in assembly["input_scripts"].items():
        NEED(Path(name).name==name and digest(HERE/name)==pin, "different overlay revision")
    for name in ("p_window.rs","test_p_window.rs","test_p_admission.rs"):
        record,=(entry for key,entry in expected.items() if Path(key).name==name)
        NEED(digest(HERE/name)==record["after"], "control revision differs")
    return proof


def registration(directory):
    proof=verify_build(directory)
    native_evidence=verify_controls(directory,proof)
    for name in ("assembly.json", "build-receipt.json", "hydracache-server", "hc2-daemon-process"):
        path = directory/name
        NEED(path.is_file() and not path.is_symlink() and path.stat().st_size>0,"build evidence")
    binaries = {}
    for key, name in (("server","hydracache-server"), ("fixture","hc2-daemon-process")):
        path = directory/name
        with path.open("rb") as stream:
            NEED(stream.read(4) == b"\x7fELF","Linux build required")
        binaries[key] = digest(path)
    NEED(len(set(binaries.values())) == 2, "server and driver must differ")
    base = draft()
    return dict(schema="od7-182-p-preparation-v1", source_sha256=SOURCE, draft_parent=DRAFT,
                assembly=digest(directory/"assembly.json"), build=digest(directory/"build-receipt.json"),
                test_evidence=native_evidence, p_binaries=binaries, positions=base["sequence"], controls=base["control"],
                maximum=base["matrix_maximum"], stop_rules=base["stops"], prerequisites=base["prereq_semantics"],
                release_authority=False, execution_authorized=False, issued=[], i_binaries=None,
                fresh_calibrations=[], p_admitted=False, i_admitted=False, qualification=False,
                buffer=dict(row_limit=ROW_LIMIT, row_bytes=128, error_text_max=4096,
                            aggregate_error_bytes=MIB, reserve_per_member=128*ROW_LIMIT+MIB,
                            three_members=3*(128*ROW_LIMIT+MIB), prepare_before_capture=True,
                            reuse=True, off_in_warmup=True, both_sensors_in_B=True),
                p_gate=dict(arms=["A","B"],clock_hz=100,roles=list(CPU),drain="before-to-after",
                            gate_close_cpu="separate",rounding_ticks_each=32,latencies=list(ack.METRICS),
                            p99="20*abs(b-a)<=a",cpu="a>32 and 5*(b+32)<=6*(a-32)",
                            missing_or_dropped=0,required_traversals=[1,2]))


def verify_registration(document, build):
    exact(document,registration(build),"different registration, build or authorization")


def positive(x):
    return type(x) is int and x>0


def integer(x):
    return type(x) is int and x>=0


def budget(generator, peak, free):
    # Three volumes and process memory are independent. In particular, numeric
    # free space from a short run must never be treated as a fresh observation.
    exact(sorted(peak),["persistent","raw","temp"],"calibration peaks")
    exact(sorted(free),["local","persistent","temp"],"free volumes")
    return ack.space(generator,peak["raw"],peak["temp"],peak["persistent"],
                     free["temp"],free["persistent"],free["local"])


def short_roster(rows, short):
    NEED(len(short)==5, "all five P calibrations required")
    result = {}
    for row, receipt in zip(rows[:5],short,strict=True):
        exact(receipt["key"],row["key"],"calibration order or reuse")
        NEED(receipt["technical"] is True and receipt["completed"] is True and
             row["stage"]=="P-short", "incomplete calibration")
        exact(receipt["blocks"],4,"short blocks")
        exact(receipt["joined"],2048,"short marker join")
        peaks = receipt["peak"]
        NEED(set(peaks)=={"persistent","temp","raw"} and all(positive(v) for v in peaks.values()),
             "missing calibration resources")
        result[row["cell"]]=peaks
    return result


def compare(arms, generator):
    NEED(generator in ack.PER_BLOCK and set(arms)=={"A","B"}, "unknown profile")
    for record in arms.values():
        hz=record["ticks_per_second"]
        exact(hz,100,"explicit CPU frequency")
        exact(record["frequency_by_process"],dict.fromkeys(CPU,100),"missing individual clocks")
        exact(record["n"],4*ack.PER_BLOCK[generator],"per-arm size")
    return ack.neutral(arms["A"], arms["B"])


def validate_close(witness, row):
    """Check normalized close receipts separately from the four combined GET CPU deltas."""
    NEED(len(witness)==len(row["order"]),"missing gate close")
    epochs = set()
    for i,(closure,arm) in enumerate(zip(witness,row["order"],strict=True)):
        exact([closure["index"],closure["arm"],closure["enabled"]],[i,arm,arm=="B"],"wrong close")
        NEED(closure["fault"] is False and closure["pending"]==0 and integer(closure["pending"]),
             "recorder integrity")
        NEED(positive(closure["epoch"]) and closure["epoch"]>max(epochs,default=0),"repeated epoch")
        epochs.add(closure["epoch"])
        after = closure["combined_end_ns"]
        start, stop = closure["gate_start_ns"],closure["gate_end_ns"]
        NEED(all(integer(x) for x in (after,start,stop)) and after<=start<=stop,"close clocks")
        cpu = closure["close_ticks"]
        NEED(set(cpu)==set(CPU) and all(integer(v) for v in cpu.values()),"missing close ticks")
        NEED(len(closure["members"])==3, "missing member receipt")
        for slot, member in enumerate(closure["members"]):
            exact(member["slot"],slot,"member order")
            exact(member["dropped"],0,"record lost")
            if arm=="B":
                NEED(member["flushed"] is True and positive(member["written"]) and
                     member["written"]<=ROW_LIMIT, "incomplete flush")
            else:
                exact(member["written"],0,"OFF recorded events")


def full(row, receipt, shorts, registration):
    # This is an offline decision on normalized evidence. It cannot grant an issue.
    NEED(row["stage"]=="P-full" and row["profile"]=="P","wrong phase")
    exact(row,registration["positions"][row["index"]],"unregistered row")
    peak=short_roster(registration["positions"],shorts)[row["cell"]]
    for item in [*shorts,receipt]:
        exact(item["build"],registration["build"],"mixed producer")
    exact(receipt["key"],row["key"],"wrong attempt")
    exact(receipt["owner_map"],registration["controls"]["fixed_owner_map_sha256"],"owner map")
    exact(receipt["leader"],2,"leader")
    exact(receipt["joined"],row["n_each_arm"],"missing GET")
    NEED(receipt["technical"] is True and receipt["completed"] is True,"failed position")
    NEED(budget(row["generator"],peak,receipt["free"])["passed"],"insufficient fresh space")
    validate_close(receipt["close"],row)
    result = compare(receipt["arms"],row["generator"])
    return dict(key=row["key"], cell=row["cell"],traversal=row["traversal"],gates=result)


def eligible_for_short_i(rows, cell, results):
    expected = [r for r in rows if r["cell"]==cell and r["stage"]=="P-full"]
    if len(results)!=2 or len(expected)!=2:
        return False
    for target, actual in zip(expected, results, strict=True):
        if (actual["cell"],actual["traversal"],actual["key"]) != (
                target["cell"],target["traversal"],target["key"]):
            return False
        gates = actual["gates"]
        if (gates["passed"] is not True or gates["cpu"] is not True or
                gates["p99"] != dict.fromkeys(ack.METRICS,True)):
            return False
    return True

def history():
    # §161 is only an arithmetic/stop control. Its CPU records predate the new
    # drain boundary. Never supply invented tick frequencies or closing samples.
    q = read(DOC/"od7-local-161/observations.json")["rows"]
    cal = read(DOC/"od7-local-161/calibration.json")["rows"]
    checks, volumes = [], []
    for cell in CELLS:
        label = cell.lower().replace("/","-")+"-both"
        gen = cell.split("/")[1]
        short, = (r["peak"] for r in cal if r["cell"]==label)
        peaks = {k:short[k] for k in ("raw","temp","persistent")}
        # Extract required values with placeholder available space. This is
        # deliberately no admission and historical free space is not reused.
        cap = budget(gen,peaks,dict.fromkeys(("local","temp","persistent"),1))
        cap.pop("passed")
        volumes.append(dict(cell=cell,**peaks,**cap))
        historical = [r for r in q if r["cell"]==label]
        NEED([r["replicate"] for r in historical] == [1,2],"old traversals")
        for r in historical:
            gate = r["gates"]["marker_effect"]
            scores = {scope+"/"+clock: values["within_5_percent"]
                      for scope,group in r["p99"].items() for clock,values in group.items()}
            a,b = (sum(r["cpu_by_process"][x].values()) for x in "AB")
            cpu = a>32 and 5*(b+32)<=6*(a-32)
            NEED(len(scores)==6 and cpu == gate["cpu_within_20_percent"] and
                 all(20*abs(v["b_p99_ns"]-v["a_p99_ns"])<=v["a_p99_ns"] if v["within_5_percent"]
                     else 20*abs(v["b_p99_ns"]-v["a_p99_ns"])>v["a_p99_ns"]
                     for group in r["p99"].values() for v in group.values()),"prior gates")
            result = all(scores.values()) and cpu
            NEED(result == gate["passed"] == (r["status"]=="verified"),"prior decision")
            checks.append(dict(cell=cell,traversal=r["replicate"],old_p99_pass=sum(scores.values()),
                               old_ticks_A=a,old_ticks_B=b,old_cpu_pass=cpu,old_pass=result,
                               new_admission=False))
    return checks,volumes

def normalize_close(run, block, reading):
    """Normalize native p-close-cpu-block and original combined-end observations.
    A success is the recorder's post-flush acknowledgement, verified before use.
    A dropped capture, failed block or missing close never produces this receipt.
    """
    exact(run["clk_tck"],100,"wrong Linux clock frequency")
    exact([reading["block"],reading["label"],reading["marked"]],
          [block["index"],block["arm"],block["arm"]=="B"],"wrong close binding")
    exact(block["marked"],reading["marked"],"capture mask")
    NEED(block["passed"] is True and block["measurement"]["passed"] is True, "failed measurement")
    frames=[block["measurement"]["resources"]["after"],reading["before"],reading["after"]]
    ends,starts,finish,ticks=[],[],[],{}
    for index,(proc,a,b,c) in enumerate(zip(run["processes"],*frames,strict=True)):
        role=CPU[index]
        exact([proc["role"],proc["slot"]],["generator",None] if not index else ["member",index-1],
              "wrong CPU role")
        NEED(positive(proc["pid"]) and all(p["process"]==proc for p in (a,b,c)),"PID change")
        stamps=[p[field] for p in (a,b,c) for field in ("read_begin_mono_ns","read_end_mono_ns")]
        NEED(all(integer(i) for i in stamps) and stamps==sorted(stamps),"inverted CPU interval")
        usage=[p["usage"]["Ok"] for p in (a,b,c)]
        NEED(len({x["start_ticks"] for x in usage})==1 and positive(usage[0]["start_ticks"]),
             "PID reused")
        ticks[role]=0
        for field in ("user_ticks","system_ticks"):
            x,y,z=[s[field] for s in usage]
            NEED(all(integer(u) for u in (x,y,z)) and x<=y<=z,"invalid close counters")
            ticks[role]+=z-y
        ends.append(stamps[1])
        starts.append(stamps[2])
        finish.append(stamps[-1])
    NEED(set(ticks)==set(CPU) and len({p["pid"]for p in run["processes"]})==4 and
         max(ends)<=min(starts),"incomplete or overlapping close")
    if reading["marked"]:
        marks=block["server_marks"]
        NEED(marks["errors"]==[] and block.get("server_off") is None,"server error")
    else:
        marks=block["server_off"]["Ok"]
        NEED(block.get("server_marks") is None and marks["unchanged"] is True,"OFF changed")
        exact([r["total_file_bytes"] for r in marks["receipts"]],
              marks["expected_total_file_bytes"],"OFF length drift")
    members=[]
    for slot,item in enumerate(marks["receipts"]):
        NEED(integer(item["total_file_bytes"]) and integer(item["written"])
             and item["written"]<=ROW_LIMIT and item["dropped"]==0 and integer(item["dropped"]),
             "invalid write counters")
        NEED((item["written"]>0)==reading["marked"],"unexpected capture count")
        members.append(dict(slot=slot,written=item["written"],dropped=item["dropped"],
                            flushed=reading["marked"]))
    NEED(len(members)==3 and positive(marks["epoch"]),"missing native receipt")
    return dict(index=block["index"],arm=block["arm"],enabled=reading["marked"],
                combined_end_ns=max(ends),gate_start_ns=min(starts),gate_end_ns=max(finish),
                close_ticks=ticks,members=members,epoch=marks["epoch"],pending=0,fault=False)

def validate_replay(directory, replay):
    proof = read(replay/"result.json")
    prefix = directory/"assembled/crates/hydracache-cluster-raft/src"
    for name in ("typed_buffer.rs","p_window.rs"):
        NEED(proof["source"]["sources"][name]==digest(prefix/name), "different replay window")
    with (replay/"captures.csv").open("r",encoding="utf-8") as f:
        captures=list(csv.DictReader(f))
    with (replay/"joins.csv").open("r",encoding="utf-8") as f:
        joins=list(csv.DictReader(f))
    with (DOC/"od7-local-181/tables/windows.csv").open("r",encoding="utf-8") as f:
        expected={(r["attempt"],r["block"],r["slot"]):r for r in csv.DictReader(f)}
    NEED(len(expected)==len(captures)==proof["windows"]==72, "missing slots")
    by_block=Counter()
    for r in captures:
        key=r["tag"],r["block"],r["slot"]
        old=expected.pop(key)
        exact((r["sha256"],r["bytes"],r["rows"],r["epoch"]),
              (old["sha256"],old["input_bytes"],old["input_rows"],old["epoch"]),"window digest")
        by_block[key[:2]]+=1
    NEED(len(joins)==len(by_block)==24 and set(by_block.values())=={3}, "block coverage")
    for r in joins:
        NEED(by_block.pop((r["tag"],r["block"]))==3 and int(r["missing"])==0 and
             int(r["joined"])==sum(int(r[v])for v in CPU[1:])==12288,"incomplete joins")
    NEED(proof["joined"]==294912 and proof["live_traffic"] is False,"archive boundary")
    return {f:digest(replay/f) for f in ("result.json","joins.csv","captures.csv")}


def write_protocol(directory, replay, dest):
    document=registration(directory)
    verify_registration(document,directory)
    verified=validate_replay(directory,replay)
    checks,volumes=history()
    dest.mkdir()
    emit(dest/"registration.json",document)
    for name,rows in (("old-controls",checks),("old-space",volumes)):
        with (dest/(name+".csv")).open("x",encoding="utf8",newline="") as out:
            writer=csv.DictWriter(out,fieldnames=list(rows[0]),lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    emit(dest/"status.json",dict(registration=digest(dest/"registration.json"),replay=verified,
             local_only=True,real_receipts=0,forecast="historical inputs only",
             p_pending="fresh approval and technical calibrations",
             i_pending="both P directions per cell, short I, separate observer build and authority"))
    print("prepared P only", document["p_binaries"], len(document["positions"]))


if __name__=="__main__":
    write_protocol(*map(Path,sys.argv[1:]))
