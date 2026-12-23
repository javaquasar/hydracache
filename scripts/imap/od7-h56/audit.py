"""Verify native archive bytes, registration, launcher, placement and storage for §156."""
from pathlib import Path
import argparse
import sys
import json
sys.path.insert(0,str(Path(__file__).resolve().parent))
import compose
from od7_verify_h4_ax42 import (checked_transfer, verify_build, verify_launcher_preflight,
    verify_placement_transfer, verify_storage, require, file_sha, read_json)


def get(root,path):
    return read_json((root/path).read_bytes())


def check_stage(stage,spec,passport,build,source,build_sha,preflight,registration_sha):
    key=spec["attempt_id"]
    attempt=get(stage,"passport.json")
    data,files,export_sha=checked_transfer(stage,build["session"],key)
    req=attempt["request"]
    receipt=get(data,"attempt-receipt.json")
    launch=get(stage,"launch/remote-command.json")
    require(launch["controller_sha256"]==passport["controller_sha256"] and
            launch["request"]==req|{"action":"attempt"} and req["build"]==build and
            req["registration_sha256"]==registration_sha and req["protocol_sha256"]==passport["protocol_sha256"] and
            req["scope"]==receipt["scope"]==passport["scope"]==get(data,"export-receipt.json")["scope"] and
            req["attempt"]==spec==receipt["attempt"] and receipt==get(stage,"attempt-receipt.json") and
            receipt["registration_sha256"]==registration_sha and receipt["build_receipt_sha256"]==build_sha,
            key+": controller / scope / export mismatch")
    conf=get(data,"config.json")
    ns=get(data,"namespace.json")
    end=get(data,"namespace-final.json")
    method=get(data,"harness-command.json")
    args=method["argv"]
    private=f"/dev/shm/{build['session']}/campaigns/{passport['scope']}/attempts/{key}"
    env=passport["harness_environment"].copy()
    instrumented=spec["profile"]=="instrumented"
    if instrumented:
        env.update(passport["instrumented_only"])
    env={k:v.replace("<private-attempt>",private) for k,v in env.items()}
    prefix=args.index("env")
    values=args[prefix+2:-6]
    require(args[prefix+1]=="-i" and len(values)==len(env) and
            dict(item.split("=",1) for item in values)==env and args[-6:]==passport["harness_argv_tail"] and
            method["cwd"]==f"/dev/shm/{build['session']}/source-{build['source_lock_sha256']}" and
            all(spec[k]==conf[k] for k in ("kind","stage","order","arm_a","arm_b","operations_per_block","warmup_operations")),
            key+": executed workload or isolated environment differs")
    require(ns["host_inode"]==preflight["host_netns_inode"] and ns["private_inode"]==receipt["netns_inode"]!=ns["host_inode"]
            and ns["uid"]==receipt["uid"]>0 and ns["interfaces"]==["lo"] and ns["controller_cpus"]==[0,5,6,7]
            and ns["netem_hook_sha256"]==source["files"]["scripts/imap/od7-netem.sh"]["sha256"]
            and receipt["host_qdisc_before"]==receipt["host_qdisc_after"]==preflight["host_qdisc_before"]
            and receipt["host_qdisc_unchanged"] is True and [q["kind"] for q in end["qdisc"]]==["noqueue"],
            key+": invalid route or host identity")
    space=verify_storage(data,{"budget":req["budget"],"local_free_bytes":attempt["local_free_bytes"]},receipt,key)
    outcome=get(stage,"outcome.json")
    v=get(data,"evidence/verdict.json")
    result={"attempt_id":key,"scope":req["scope"],"sha256":export_sha,"export_count":len(files),
            "expanded_bytes":sum(row["bytes"] for row in files.values()),"storage":space,
            "fixture":v,"transferred":True,"controller_status":receipt["status"],"outcome":outcome["status"]}
    if receipt["status"]=="failed":
        require(not v["passed"] and outcome["status"]=="technical_stop","false acceptance of failed run")
        return result
    require(receipt["exit_code"]==0 and receipt["placement_before"] and receipt["placement_after"] and
            (data/"harness.stdout.log").read_text(encoding="utf-8").count("test result: ok. 1 passed; 0 failed")==1,
            "harness or placement failed")
    analysis=get(stage,"analysis.json")
    native=analysis["native_details"]
    require(analysis["manifest_sha256"]==files["evidence/manifest.json"]["sha256"] and
            native["network"]["private_inode"]==ns["private_inode"] and native["network"]["host_inode"]==ns["host_inode"],
            "Rust and controller namespace disagree")
    require(analysis["native_integrity"]==analysis["fixture_integrity"]=="verified" and
            analysis["downstream_admitted"] is False and analysis["qualification"] is False and
            v["passed"] and v["planned_blocks"]==v["attempted_blocks"]==len(spec["order"]),
            "invalid native or sidecar proof")
    result["placement"]=verify_placement_transfer(data,native["grid_request"],ns,key)
    if instrumented:
        tcp=get(data,"tcp.json")
        cmd=get(data,"tcp-command.json")
        require(cmd["private_inode"]==ns["private_inode"] and cmd["host_inode"]==ns["host_inode"] and
                cmd["ports"]==get(data,"diag/ports.json") and tcp["clock_identity"]==analysis["clock_identity"],
                "foreign clock or transport")
        result["tcp"]=tcp
        require(outcome["status"]!="observed" or tcp["valid"] is True and tcp["rows"]==tcp["captured"]>0 and
                tcp["dropped"]==tcp["unparsed"]==tcp["clock_rejected"]==0,"accepted incomplete TCP metadata")
    else:
        require(not any(k.startswith(("diag/","tcp.")) for k in files),"additional observer active in plain run")
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("build","driver","preflight","campaign","output"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--slots",type=int,nargs="+",required=True)
    a=p.parse_args()
    build,source,build_sha=verify_build(a.build)
    preflight=read_json(a.preflight.read_bytes())
    verify_launcher_preflight(a.preflight.read_bytes(),build,source,build_sha)
    roster=compose.roster((a.driver/"protocol.json").read_bytes())
    registration_sha=file_sha(a.driver/"registration.json")
    passport=get(a.campaign,"passport.json")
    require(passport["registration_sha256"]==registration_sha and get(a.driver,"registration.json")==roster and
            passport["controller_sha256"]==file_sha(a.driver/"diagnostic156.py") and
            passport["preflight_sha256"]==file_sha(a.preflight) and passport["scope"]==preflight["scope"] and
            passport["build_receipt_sha256"]==build_sha and passport["protocol_sha256"]==roster["protocol_sha256"],
            "foreign registration, launcher, scope or preflight")
    a.output.mkdir()
    for slot in a.slots:
        spec=roster["attempts"][slot]
        key=spec["attempt_id"]
        result=check_stage(a.campaign/key,spec,passport,build,source,build_sha,preflight,registration_sha)
        with (a.output/(key+".json")).open("x", encoding="utf-8") as f:
            json.dump(result,f,indent=2,sort_keys=True)
        print(key,result["outcome"],result["export_count"],flush=True)


if __name__=="__main__":
    main()
