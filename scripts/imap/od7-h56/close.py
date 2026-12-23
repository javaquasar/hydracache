"""Verify the sealed AX42 session before taking a binary copy or retiring its scratch."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import od7_h4_ax42 as h4

LEGACY_SHA="bc0b40462f1c3cfcb6cb9c42a9b7cee88bb4daad2b257f8eb568481af5b23041"


def read(path):
    return h4.load(path.read_bytes())


def identity(root, registry):
    session=(root/"session.txt").read_text().strip()
    h4.need(h4.TOKEN.fullmatch(session),"invalid session")
    build=read(root/"build-evidence-03/data/build-receipt.json")
    h4.need(build["session"]==session and build["exit_code"]==0 and build["source_lock_sha256"]==
            "809a62f740e015145ab549c7c020eae6a6aa576ccd188fa93fc772d666acf17f","unbound build")
    namespaces=set()
    transfers=[]
    attempts={}
    for path in sorted([*root.glob("*/verified-transfer.json"),*root.glob("campaign-*/*/archive/verified-transfer.json")]):
        ref=read(path)
        key=ref["key"]
        h4.need(ref["session"]==session and ref["archive_sha256"]==h4.file_sha(path.parent/"evidence.tar.gz") and
                ref["manifest_sha256"]==h4.file_sha(path.parent/"data/export-receipt.json"),"export not verified")
        if ref["area"]=="attempts":
            stage=path.parents[1]
            row=read(stage/"attempt-receipt.json")
            h4.need(h4.ID.fullmatch(key) and stage.name==key and row["scope"]==ref["scope"] and
                    h4.ID.fullmatch(ref["scope"]) and row["host_qdisc_unchanged"] is True,"unknown remote attempt")
            remote=f"campaigns/{ref['scope']}/attempts/{key}"
            namespaces.add(row["netns_inode"])
            attempts[remote]=(stage,ref)
        else:
            h4.need(ref["area"]=="builds" and h4.HEX.fullmatch(key),"unknown receipt")
            remote="builds/"+key
        transfers.append({"session":session,"path":remote+"/export-receipt.json","sha256":ref["manifest_sha256"]})
    seen={k.name for k in root.glob("campaign-*/*/launch/remote-command.json")}
    h4.need(seen=={"remote-command.json"} and len(attempts)==len(list(root.glob("campaign-*/*/launch/remote-command.json")))
            and len(transfers)-len(attempts)==4,"not every launch has a receipt")
    verified=read(registry)
    confirmed={f'campaigns/{r["scope"]}/attempts/{r["attempt_id"]}':r["sha256"] for r in verified["audits"]}
    h4.need(verified["closed_to_further_runs"] is True and confirmed=={k:v[1]["manifest_sha256"] for k,v in attempts.items()}
            and len(confirmed)==len(verified["audits"]),"missing independent audit or open session")
    return {"sessions":[session],"build_session":session,"binaries":build["binaries"],
            "namespaces":sorted(namespaces),"exports":transfers,"verified_campaign_report_sha256":h4.file_sha(registry)},attempts


def binary_receipt(archive,spec):
    with tarfile.open(archive) as tar:
        rows=tar.getmembers()
        h4.need(len(rows)==3 and {m.name for m in rows}=={"binary-receipt.json",*spec["binaries"]} and
                all(m.isfile() and m.size>0 for m in rows) and sum(m.size for m in rows)<512*1024**2,"binary listing")
        seal=h4.load(tar.extractfile("binary-receipt.json").read())
        h4.need(seal.keys()==spec["binaries"].keys(),"binary receipt identity")
        for name,claim in seal.items():
            h4.need(claim["bytes"]==tar.getmember(name).size and claim["sha256"]==spec["binaries"][name]["sha256"]
                    ==h4.hashlib_digest(tar.extractfile(name)),"measured binary digest")
    return {"archive_sha256":h4.file_sha(archive),"binaries":seal}


def invoke(out,mode,spec,script):
    h4.need(not (out/(mode+".json")).exists(),"refuse to overwrite history")
    packet=base64.b64encode(json.dumps(spec,sort_keys=True).encode()).decode("ascii")
    cmd=[*h4.SSH,shlex.join(("python3","-I","-B","-u","-",mode,packet))]
    h4.create_file(out/(mode+"-command.json"),h4.json_bytes({"argv":cmd,"scope":spec,"input_sha256":h4.digest(script)}))
    filename="binaries.tar.gz" if mode=="binaries" else mode+".json"
    with (out/filename).open("xb") as stdout,(out/(mode+".stderr")).open("xb") as stderr:
        result=subprocess.run(cmd,input=script,stdout=stdout,stderr=stderr,timeout=600)
    h4.create_file(out/(mode+".exit"),str(result.returncode).encode())
    h4.need(result.returncode==0,"remote finalization failed")
    return out/filename


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("preserve","dispose"))
    for name in ("controller","registry","legacy","output"):
        parser.add_argument("--"+name,type=Path,required=True)
    a=parser.parse_args()
    h4.need(h4.file_sha(a.legacy)==LEGACY_SHA,"legacy closure guard changed")
    source=a.legacy.read_bytes()
    marker=b'len(set(spec["sessions"])) == 3'
    h4.need(source.count(marker)==1,"session-count anchor")
    script=source.replace(marker,marker[:-1]+b"1")
    spec,attempts=identity(a.controller,a.registry)
    if a.mode=="preserve":
        a.output.mkdir()
        h4.create_file(a.output/"remote.py.txt",script)
        result=read(invoke(a.output,"probe",spec,script))
        h4.need(result["export_receipts_checked"]==len(spec["exports"]),"remote receipt count")
        binaries=invoke(a.output,"binaries",spec,script)
        saved=binary_receipt(binaries,spec)
        h4.create_file(a.output/"verified-binaries.json",h4.json_bytes(saved))
        print(len(attempts),saved,flush=True)
        return
    h4.need((a.output/"remote.py.txt").read_bytes()==script and
            read(a.output/"probe-command.json")["scope"]==spec,"closure identity drift")
    saved=binary_receipt(a.output/"binaries.tar.gz",spec)
    h4.need(saved==read(a.output/"verified-binaries.json"),"binary archive changed")
    spec["verified_binary_archive_sha256"]=saved["archive_sha256"]
    for stage,ref in attempts.values():
        log=stage/"journal"
        if not (log/"journal-disposal.json").exists():
            request={k:ref[k] for k in ("session","area","key","scope","manifest_sha256")}
            raw=h4.remote_call(log,request|{"action":"cleanup-journal"})
            h4.create_file(log/"journal-disposal.json",raw)
        r=read(log/"journal-disposal.json")
        h4.need(r["journal_removed"] and r["transfer_manifest_sha256"]==ref["manifest_sha256"]
                and r["scope"]==ref["scope"] and r["attempt_id"]==ref["key"],"journal binding differs")
    r=read(invoke(a.output,"cleanup",spec,script))
    print(r,flush=True)


if __name__=="__main__":
    main()
