"""Verify the assembled P source, offline binaries and file-gate evidence."""
from argparse import ArgumentParser
import json
from pathlib import Path
import tarfile

import p_install as p

BASE = p.ROOT / "target/od7-pipeline-075/section-182/p"

def require(ok, message):
    if not ok:
        raise ValueError(message)

def read(path):
    return json.loads(path.read_bytes())

def verify(native, process):
    a = read(native / "assembly.json")
    b = read(native / "build-receipt.json")
    r = read(process / "process-receipt.json")
    require(a["file_count"] == 1040 and a["source_sha256"] == p.sha(p.SOURCE) == p.SOURCE_SHA, "S2 source")
    require(b["assembly_sha256"] == p.sha(native / "assembly.json"), "assembly digest")
    require(b["commands_sha256"] == p.sha(native / "commands.json"), "command digest")
    with tarfile.open(p.SOURCE) as archive:
        require(p.old.sha(archive.extractfile("Cargo.lock").read()) == a["lock_sha256"], "lock digest")
        for path, hashes in a["changes"].items():
            require(hashes["after"] == p.sha(native / "assembled" / path), "assembled drift")
            if "before" in hashes:
                require(hashes["before"] == p.sha(native / "originals" / path)
                        == p.old.sha(archive.extractfile(path).read()), "original drift")
    require(all(p.sha(p.HERE / n) == h for n,h in a["input_scripts"].items()), "installer drift")
    require(set(b["files"]) == {"raft-tests", "hydracache-server", "hc2-daemon-process"}, "binary roster")
    for name, digest in b["files"].items():
        executable = native / name
        with executable.open("rb") as stream:
            require(stream.read(4) == b"\x7fELF", "not a Linux executable")
        require(p.sha(executable) == digest, "binary drift")
    require(len(b["tests"]) == 8 and all(code == 0 for code in b["tests"].values()), "native tests")
    memory = (native / "off_preserves_bytes_and_reopening_reuses_capacity.log").read_text()
    row_size, = (int(line.split("=", 1)[1]) for line in memory.splitlines()
                 if "reserved_per_row=" in line)
    require(row_size > 0, "row size evidence")
    require(set(r["scenarios"]) == {"valid","timeout"} and p.sha(process / "file-gate") == r["binary_sha256"],
            "process control roster")
    require(all(a["changes"][p.old.RAFT + n]["after"] == h for n,h in r["sources"].items()), "process driver differs")
    valid, timeout = process / "valid", process / "timeout"
    lines = (valid / "od7-read-trace.tsv").read_text(encoding="utf-8").splitlines()
    require([line.split("\t")[1] for line in lines] ==
            ["send_started","index_done","hc2_reply_grpc_poll","send_finished","index_done"],
            "process success order")
    require((timeout / "od7-read-trace.tsv").stat().st_size == 0
            and (timeout / "od7-local-buffer-fault").read_text().strip() == "capture writers did not finish",
            "process timeout outcome")
    for folder in (valid, timeout):
        prior = (folder / "ack-before-capture-drain.txt").read_text()
        require(prior == (folder / "ack-2.txt").read_text() == "2\t1\t0\t0\t0",
                "ACK advanced while writers were held")
        require((folder / "bytes-before-capture-drain.txt").read_text().strip() == "0",
                "marker file grew before close")
    closed = (valid / "ack-3.txt").read_text().split("\t")
    require(closed[:4] == ["3", "0", "4", "0"] and int(closed[4]) > 0, "valid close receipt")
    require((timeout / "ack-3.txt").read_text() == "3\t0\t0\t1\t0"
            and (timeout / "ack-4.txt").read_text() == "4\t1\t0\t1\t0", "sticky timeout receipts")
    require(all(m["issued_gets"] == 0 for m in (a,b,r)) and not b["execution_authorized"], "scope")
    return {"build":native.name,"assembly":b["assembly_sha256"],"binaries":b["files"],
            "prepared_row_bytes":row_size,"rows_per_process":1000000,"error_budget_bytes_per_process":1<<20,
            "tests":len(b["tests"]),"process_controls":len(r["scenarios"]), "issued_gets":0,
            "observation_admitted":False}

if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--native", type=Path, required=True)
    cli.add_argument("--process", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    native, process, out = [path.resolve() for path in (args.native,args.process,args.out)]
    require(all(path.is_relative_to(BASE) for path in (native,process,out)), "use local §182 P evidence paths")
    data = verify(native, process)
    with out.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, sort_keys=True, indent=2)
        f.write("\n")
