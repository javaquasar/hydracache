"""Run one positive control and four isolated fault controls on the unchanged S2 gate."""
from contextlib import ExitStack
from pathlib import Path
import json
import os
import secrets
import select
import shutil
import subprocess
import time

import experiment as ex

CASES = ("ready","departed","expired","stale","foreign")
HERE = Path(__file__).resolve().parent


def read_line(p, timeout=9):
    ex.need(select.select([p.stdout],[],[],timeout)[0], "no child reply")
    return p.stdout.readline().strip()


def end(p):
    p.stdin.close()
    ex.need(p.wait(5)==0, "probe stopped abnormally")


def case(kind, folder, binary):
    group=folder/kind
    group.mkdir(mode=0o700)
    gate=group/"s2"
    gate.mkdir(mode=0o700)
    uid=secrets.token_hex(16)
    parent=os.getpid()
    children={}
    with ExitStack() as stack:
        for i in [2,0,1]:
            cmd=[str(binary)]
            if i==0 and kind!="ready":
                cmd=["/usr/bin/cat"] if kind=="foreign" else [str(binary),"hold"]
            env=dict(HC_OD7_S2_ID=uid,HC_OD7_S2_PARENT=str(parent),HC_OD7_S2_DIR=str(gate),HC_OD7_S2_SLOT=str(i))
            log=stack.enter_context((group/f"child-{i}.log").open("xb"))
            p=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,env=env,text=True)
            stack.callback(end,p)
            children[i]=p
        if kind in ("expired","stale","departed"):
            ex.need(read_line(children[0])=="holding","slot zero must wait")
        members=[]
        for i in range(3):
            pid=children[i].pid
            stat=Path(f"/proc/{pid}/stat").read_text().rsplit(") ",1)[1].split()
            ex.need(int(stat[1])==parent,"wrong probe parent")
            members.append(dict(slot=i,pid=pid,start=int(stat[19])))
        if kind=="stale":
            ex.save(gate/"ready-0.json",dict(members[0],id=("a" if uid[0]!="a" else "b")+uid[1:],parent=parent))
        ex.save(gate/"roster.incoming",dict(id=uid,parent=parent,members=members))
        os.link(gate/"roster.incoming",gate/"roster.json")
        (gate/"roster.incoming").unlink()
        if kind=="departed":
            until=time.monotonic()+3
            while not all((gate/f"ready-{i}.json").exists() for i in (1,2)):
                ex.need(time.monotonic()<until,"missing sibling before planned departure")
                time.sleep(.002)
            children[0].stdin.close()
            ex.need(children[0].wait(2)==0, "departure not observed")
        answers={}
        for i in ([0,1,2] if kind=="ready" else [1,2]):
            value=json.loads(read_line(children[i]))
            ex.save(group/f"result-{i}.json",value)
            answers[str(i)]=value
        release=sorted(p.name for p in gate.glob("release-*.json"))
        if kind=="ready":
            ex.need(all(v["success"] for v in answers.values()) and
                    release==["release-campaign-2.json",*[f"release-tick-{i}.json" for i in range(3)]],
                    "positive control did not release all points")
        else:
            needle=dict(departed="is unavailable",expired="timed out waiting for release-tick",
                        stale="ready-0.json does not match",foreign="different executable")[kind]
            ex.need(not release and all(not v["success"] and needle in v["error"] for v in answers.values()),
                    "wrong refusal for "+kind)
            if kind=="expired":
                ex.need(all(v["elapsed_us"]>=4000000 for v in answers.values()),"premature deadline")
        return dict(case=kind,answers=answers,releases=release)


def main():
    scratch=Path("/var/tmp/hydracache-od7-175b-20261217")
    ex.need(scratch.resolve()==scratch and os.getuid()==scratch.stat().st_uid!=0
            and (scratch/"owned-175b").read_text().strip()=="hc175b-20261217","wrong local workspace")
    trial=os.environ["TRIAL"]
    ex.need(trial in ("01","02","03"),"wrong attempt")
    target=ex.WORK/("probe-"+trial)
    folder=scratch/("probe-"+trial)
    target.mkdir()
    folder.mkdir()
    output=[]
    try:
        diagnostic=ex.read(ex.WORK/"clean01-receipt.json")
        ex.need(ex.sha(HERE/"gate.rs")==diagnostic["tools"]["gate.rs"]==
                diagnostic["files"]["crates/hydracache-server/src/od7_s2_gate.rs"],"gate bytes")
        deps=scratch/"clean01/target/release/deps"
        binary=folder/"probe"
        command=["rustc","--edition=2021",str(HERE/"gate_probe.rs"),"-o",str(binary),
                 "-L","dependency="+str(deps)]
        for library in ("hydracache","tokio","serde","serde_json"):
            choice=max(deps.glob("lib"+library+"-*.rlib"),key=lambda p:p.stat().st_size)
            command.extend(["--extern",library+"="+str(choice)])
        ex.save(target/"rustc.json",command)
        subprocess.run(command,check=True)
        for label in CASES:
            result=case(label,folder,binary)
            output.append(result)
            print(label,"release files",len(result["releases"]),"verified",flush=True)
        ex.save(target/"summary.json",dict(gate_sha256=ex.sha(HERE/"gate.rs"),probe_sha256=ex.sha(binary),
                                           workload=False,full_cluster=False,rows=output))
    finally:
        shutil.copytree(folder,target/"artifacts")


if __name__=="__main__":
    main()
