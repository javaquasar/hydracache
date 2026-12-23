"""Run a single sealed §156 diagnostic or a predeclared consecutive range.

No release action. Every launch, verified export, independent native replay,
technical failure and transfer-bound disposition has its own immutable record.
"""
import argparse
from pathlib import Path
import importlib.util
import shutil
import subprocess
import sys
import traceback


def driver(path):
    spec=importlib.util.spec_from_file_location("od7_instrumented",path/"diagnostic156.py")
    h=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)
    return h


def binding(h,a):
    a.protocol=a.driver/"protocol.json"
    a.registration=a.driver/"registration.json"
    a.checker=Path(__file__).resolve().parents[1]
    passport, attempts=h.frozen_passport(a)
    build=h.load((a.build/"source-lock.json").read_bytes())
    h.need(h.file_sha(a.build/"source-lock.json")==passport["build"]["source_lock_sha256"]
           and build["diagnostic"]=={"h5":True,"member_io":True},"incorrect build binding")
    passport["launcher_sha256"]=h.file_sha(Path(__file__))
    return passport,attempts


def analyze(h,check,stage,attempt):
    data=stage/"archive/data"
    native=data/"evidence"
    transfer=h.load((data/"export-receipt.json").read_bytes())
    marker=transfer["files"]["evidence/manifest.json"]["sha256"]
    h.need(marker==h.file_sha(native/"manifest.json"),"native manifest mismatch")
    cmd=[sys.executable,"-I","-B",str(check/"od7-h56/fixture/verify_native.py"),"--native",str(native),
        "--manifest-sha256",marker,"--attempt",attempt["attempt_id"],"--stage",attempt["stage"],
        "--generator",attempt["arm_a"]["generator"],"--profile",attempt["profile"],
        "--output",str(stage/"analysis.json"),"--poll-ledger",str(stage/"poll.jsonl")]
    if attempt["profile"]=="instrumented":
        cmd.extend(["--diag",str(data/"diag")])
    h.create_file(stage/"replay-command.json",h.json_bytes({"argv":cmd,"utc":h.utc()}))
    done=subprocess.run(cmd,capture_output=True,timeout=900)
    h.create_file(stage/"replay.stdout",done.stdout)
    h.create_file(stage/"replay.stderr",done.stderr)
    h.create_file(stage/"replay.exit-code",str(done.returncode).encode())
    h.need(done.returncode==0,"native replay failed")
    report=h.load((stage/"analysis.json").read_bytes())
    h.need(report["attempt"]==attempt["attempt_id"] and report["native_integrity"]=="verified"
           and report["fixture_integrity"]=="verified",
           "native replay did not verify every block")
    h.need(report["qualification"] is False and not report["downstream_admitted"],"unexpected release claim")
    return report


def run(h,a,passport,attempt,permit):
    build=passport["build"]
    key=attempt["attempt_id"]
    stage=a.output/key
    budget=h.BUDGETS[attempt["stage"]]
    h.validate_budget(budget)
    free=h.disk_local(a.output,budget["local_peak_bytes"])
    stage.mkdir()
    result={"attempt_id":key,"slot":attempt["slot"],"utc":h.utc(),"status":"technical_stop"}
    try:
        req={"session":build["session"],"scope":a.scope,"build":build,"attempt":attempt,"budget":budget,
            "protocol_sha256":h.PROTOCOL_SHA,"registration_sha256":passport["registration_sha256"]}
        h.create_file(stage/"passport.json",h.json_bytes({"request":req,"permit_sha256":h.file_sha(permit),
            "started_utc":h.utc(),"local_free_bytes":free}))
        raw=h.remote_call(stage/"launch",req|{"action":"attempt"})
        h.create_file(stage/"attempt-receipt.json",raw)
        receipt=h.load(raw)
        h.need(receipt["attempt"]==attempt and receipt["scope"]==a.scope and
               receipt["registration_sha256"]==passport["registration_sha256"] and
               receipt["build_receipt_sha256"]==passport["build_receipt_sha256"],"launch identity differs")
        request={"session":build["session"],"scope":a.scope,"area":"attempts","key":key}
        transfer=h.local_fetch(stage/"archive",request)
        data=stage/"archive/data"
        h.need((data/"attempt-receipt.json").read_bytes()==raw,"export and launch receipts differ")
        h.need(receipt["host_qdisc_unchanged"] is True and receipt["status"]=="completed"
               and receipt["exit_code"]==0 and receipt["placement_before"] and receipt["placement_after"],
               "technical stop in measured fixture")
        h.need({name:h.file_sha(a.checker/name) for name in h.CHECKER_FILES}==passport["checker_files"],"checker drift")
        replay=analyze(h,a.checker,stage,attempt)
        result["native_integrity"]=replay["native_integrity"]
        result["export"]=transfer
        if attempt["profile"]=="instrumented":
            tcp=h.load((data/"tcp.json").read_bytes())
            result["tcp"]=tcp
            h.need(tcp["valid"] is True and tcp["dropped"]==0,"TCP delivery metadata incomplete")
            h.need(len(list((data/"diag").glob("h6-*.tsv")))==3 and
                   len(list((data/"diag").glob("h5-*.jsonl")))==4,
                   "H5/H6 process files missing")
        result["status"]="observed"
    except Exception as error:
        result["error"]=str(error)
        h.create_file(stage/"failure.log",traceback.format_exc().encode())
    finally:
        result["finished_utc"]=h.utc()
        h.create_file(stage/"outcome.json",h.json_bytes(result))
        print(key,result["status"],result.get("error",""),flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("seal","calibration","series"))
    for name in ("driver","build","preflight","output"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--scope",required=True)
    p.add_argument("--first",type=int,default=1)
    p.add_argument("--last",type=int,default=6)
    a=p.parse_args()
    h=driver(a.driver)
    passport,attempts=binding(h,a)
    frozen=a.output/"passport.json"
    if a.action=="seal":
        a.output.mkdir()
        h.create_file(frozen,h.json_bytes(passport))
        print("passport",h.file_sha(frozen))
        return 0
    h.need(frozen.read_bytes()==h.json_bytes(passport),"passport changed")
    if a.action=="calibration":
        start=end=0
        calibration=None
    else:
        start,end=a.first,a.last
        h.need(1<=start<=end<len(attempts),"out-of-range run")
        cal=a.output/attempts[0]["attempt_id"]
        approval=cal/"main-readiness.json"
        calibration=h.load(approval.read_bytes())
        h.need(calibration["scope"]==a.scope and calibration["approved"] is True and
               calibration["passport_sha256"]==h.file_sha(frozen) and
               calibration["calibration_sha256"]==h.file_sha(cal/"outcome.json") and
               h.load((cal/"outcome.json").read_bytes())["status"]=="observed",
               "verified calibration and reviewed margins required")
        for item in attempts[:start]:
            h.need((a.output/item["attempt_id"]/"outcome.json").is_file(),"earlier attempt missing")
    permit=a.output/f"permit-{start}-{end}.json"
    h.create_file(permit,h.json_bytes({"scope":a.scope,"passport_sha256":h.file_sha(frozen),
        "utc":h.utc(),"first":start,"last":end,"budgets":h.BUDGETS,"calibration":calibration,
        "diagnostic_only":True,"qualification":False}))
    results=[]
    for item in attempts[start:end+1]:
        out=run(h,a,passport,item,permit)
        results.append(out)
        if out["status"]!="observed":
            break
    return int(any(r["status"]!="observed" for r in results))


if __name__=="__main__":
    sys.exit(main())
