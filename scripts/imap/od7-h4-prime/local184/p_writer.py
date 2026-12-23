"""Read the actual P recorder's inert file-gate receipts without launching a daemon."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from p_build import BASE,HERE,p,recipe_env,require,save


def drive(build,output):
    output.mkdir()
    assembly = json.loads((build/"assembly.json").read_bytes())
    proof = json.loads((build/"build-receipt.json").read_bytes())
    require(proof["assembly_sha256"]==p.sha(build/"assembly.json"),"recorder assembly differs")
    inputs = {}
    receipt = {}
    with tempfile.TemporaryDirectory(prefix="od7-184-p-writer-") as raw:
        temp = Path(raw)
        for name in ("od7_read_trace.rs","typed_buffer.rs","p_window.rs"):
            rel = p.old.RAFT+name
            source = build/"assembled"/rel
            require(p.sha(source)==assembly["changes"][rel]["after"],f"changed recorder source {name}")
            inputs[name] = p.sha(source)
            shutil.copyfile(source,temp/name)
        driver = HERE.parent/"local182/p_process.rs"
        shutil.copyfile(driver,temp/"main.rs")
        (temp/"od7_h6_trace.rs").write_text(
            "use std::time::Instant;\npub fn capture_origin()->Instant{Instant::now()}\n"
            "pub fn open_block(_:u64,_:Instant){}\npub fn close_block(_:u64){}\n",
            encoding="utf-8")
        env = recipe_env(temp/"no-cargo")
        command = ["rustc","--edition=2024","-D","warnings","-C","opt-level=3","-C",
                   "debug-assertions=no","main.rs","-o","file-gate"]
        save(output/"compile-command.json",command)
        with (output/"compile.log").open("xb") as log:
            subprocess.run(command,cwd=temp,env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
        for name in ("main.rs","od7_h6_trace.rs","file-gate"):
            shutil.copyfile(temp/name,output/name)
        for case in ("member-0","member-1","member-2","late-writer"):
            destination = output/case
            scenario = "timeout" if case=="late-writer" else "valid"
            with (output/f"{case}.log").open("xb") as log:
                subprocess.run([temp/"file-gate",destination,scenario],cwd=temp,env=env,
                               stdout=log,stderr=subprocess.STDOUT,check=True)
            acks = [list(map(int,path.read_text(encoding="utf-8").split("\t")))
                    for path in sorted(destination.glob("ack-?.txt"))]
            require([ack[0] for ack in acks]==list(range(1,len(acks)+1)),"gate epoch sequence")
            raw = (destination/"od7-read-trace.tsv").read_bytes()
            projection = [line.split(b"\t")[1].decode("ascii") for line in raw.splitlines()]
            if case=="late-writer":
                require(acks==[[1,0,0,0,0],[2,1,0,0,0],[3,0,0,1,0],[4,1,0,1,0]]
                        and not raw,"late writer did not refuse and remain closed")
            else:
                first_bytes = acks[2][-1]
                require(0<first_bytes<len(raw) and raw[:first_bytes].endswith(b"\n"),"raw bytes")
                require(acks==[[1,0,0,0,0],[2,1,0,0,0],[3,0,4,0,first_bytes],
                               [4,0,0,0,first_bytes],[5,1,0,0,first_bytes],[6,0,1,0,len(raw)]],
                        "OFF/ON gate receipts")
                require(projection==["send_started","index_done","hc2_reply_grpc_poll",
                                      "send_finished","index_done"],"missing recorder event")
            receipt[case] = dict(gates=acks,raw_bytes=len(raw),rows=projection,
                                 sha256=p.sha(destination/"od7-read-trace.tsv"))
    save(output/"verification.json",dict(inputs=inputs,driver=p.sha(driver),
         file_gate=p.sha(output/"file-gate"),captures=receipt,issued_gets=0,execution_authorized=False))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--build",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    require(os.name=="posix" and os.geteuid()!=0,"unprivileged Linux required")
    build,output = [x.resolve() for x in (args.build,args.output)]
    require(build.parent==output.parent==BASE,"use §184 P evidence paths")
    drive(build,output)


if __name__=="__main__":
    main()
