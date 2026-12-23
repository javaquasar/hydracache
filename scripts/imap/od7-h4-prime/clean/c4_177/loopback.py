"""Execute loopback S2 fixture tests on the current Linux machine only.

This local coverage harness has no stand registration, credentials or network
controller. Its p99 results cannot admit or stop a deployment campaign.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import matrix

HERE = Path(__file__).resolve().parent
TEST = "imap_od7::h4_ax42::c4_local::c4_177_loopback"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, data):
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def read(path):
    return json.loads(path.read_bytes())


def record(path, **values):
    save(path, matrix.json_bytes(values))


def copy_evidence(work, target):
    files = [work / "output.log", work / "result.code"]
    for folder in ("evidence", "s2"):
        files.extend(sorted(p for p in (work / folder).rglob("*") if not p.is_dir()))
    manifests = {}
    for p in files:
        require(p.is_file() and p.resolve() == p and p.is_relative_to(work)
                and p.suffix in (".log", ".code", ".json"), "unexpected output path")
        data = p.read_bytes()
        require(not any(x in data for x in (b"PRIVATE KEY-----", b"BEGIN CERTIFICATE")),
                "private material in fixture output")
        dest = target / p.relative_to(work)
        dest.parent.mkdir(parents=True, exist_ok=True)
        save(dest, data)
        digest = hashlib.sha256(data).hexdigest()
        require(sha(dest) == digest, "export did not read back")
        manifests[p.relative_to(work).as_posix()] = digest
    save(target / "SHA256SUMS", "".join(h + "  " + p + "\n" for p, h in manifests.items()).encode())


def validate_export(folder, row):
    """Stop before continuing if any exported input has disappeared or changed."""
    index = folder / "SHA256SUMS"
    files = [p for p in folder.rglob("*") if not p.is_dir()]
    require(folder.resolve() == folder.absolute() and all(p.resolve() == p.absolute() for p in files),
            "redirected export")
    omit = {index, folder / "reserved.json", folder / "confirmed.json"}
    hashes = {p.relative_to(folder).as_posix(): sha(p) for p in files if p not in omit}
    lines = index.read_text(encoding="utf-8").splitlines()
    require(len(lines) == len(hashes) and set(lines) == {s+"  "+p for p,s in hashes.items()},
            "partial or changed local export")
    required = {"result.code", "output.log", "evidence/closed.json", "s2/roster.json",
                "evidence/s2-admission.json", "evidence/preload.json"}
    for i in range(len(row.order)):
        base = f"evidence/block-{i:03d}/"
        required.update(base + f for f in ("local.json", "result.json", "plan.json", "warmup-plan.json",
                                          "contracts-before.json", "contracts-after.json",
                                          "s2-admission.json", "s2-final.json"))
        for phase in ("warmup", "measurement"):
            required.update({base + phase + ".json", base + phase + "-issue.json",
                             base + f"quickack-block-{i:03d}-{phase}.json"})
    require(required <= hashes.keys(), "missing required local evidence")
    require((folder / "result.code").read_text().strip() == "0" and
            b"1 passed" in (folder / "output.log").read_bytes(), "invalid test result")


def validate_position(series, build, row):
    """Apply the full offline reader before a receipt can advance the journal."""
    from replay_local import position
    validate_export(series / row.attempt_id, row)
    uid, tables = position((series, build, row))
    require(len(tables["phases"]) == 2 * len(row.order) and
            len(tables["cpu_windows"]) == 8 * len(row.order), "incomplete resource evidence")
    return uid


def run(src, binary, build, protocol, scratch, out, through):
    require(sys.platform == "linux" and __debug__ and 1 <= through <= 12, "invalid local coverage selection")
    require(not any(k.startswith(("HC_C4_", "HC_OD7_", "OD7_", "HYDRACACHE_")) for k in os.environ),
            "inherited fixture configuration")
    manifest = read(build / "c4-177.json")
    require(manifest["local_only"] and not manifest["authorized_stand_positions"]
            and not manifest["qualification"] and manifest["map_sha256"] == matrix.MAP, "wrong local overlay")
    expected = {Path(p).name: h for h, p in
                (line.split() for line in (build / "binaries.sha256").read_text().splitlines())}
    server = binary.parent.parent / "hydracache-server"
    require(sha(binary) == expected[binary.name] and sha(server) == expected[server.name],
            "nonmatching local test binaries")
    for name in ("local.rs", "install.py", "observe.rs"):
        require(sha(HERE / name) == sha(build / "tools" / name), "different test input")
    import contracts
    require(contracts.verify(build / "export")["passed"], "wrong native references")
    references = {p: h for h, p in (line.split() for line in (build / "export.sha256").read_text().splitlines())}
    roster = matrix.roster()
    require(len(references) == len(roster) == 12, "incomplete plan")
    for row in roster:
        p = build / "export" / (row.attempt_id + ".json")
        ref = read(p)
        require(sha(p) == references[p.name] and ref["policy"] == row.policy
                and ref["payload_bytes"] == row.payload_bytes and ref["position"] == row.attempt_id
                and ref["map_sha256"] == matrix.MAP and ref["local_plan_only"] and not ref["stand_authorized"]
                and len(ref["contracts"]) == 2 * len(row.order), "different local registration")
    seal = dict(protocol=sha(protocol), references=sha(build / "export.sha256"), tools=sha(Path(__file__)),
                matrix=sha(HERE / "matrix.py"), build=expected, local_only=True,
                stand_authorized=False, qualification=False)
    if not out.exists():
        out.mkdir()
        scratch.mkdir()
        record(out / "inputs.json", **seal)
    require(read(out / "inputs.json") == seal and scratch.resolve() == scratch and scratch.is_dir(),
            "uncertain start or modified cycle")
    def execute(name, work, evidence, dest):
        print("begin", name, time.time_ns(), flush=True)
        env = dict(os.environ, HC_C4_POSITION=name, HC_C4_LOOPBACK=str(evidence),
                   HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", RUST_BACKTRACE="1")
        with (work / "output.log").open("xb") as log:
            code = subprocess.call(["timeout", "--signal=INT", "--kill-after=20s", "360s",
                                    str(binary), "--ignored", "--exact", TEST,
                                    "--test-threads=1", "--nocapture"],
                                   cwd=src, env=env, stdout=log, stderr=subprocess.STDOUT)
        save(work / "result.code", (str(code) + "\n").encode())
        copy_evidence(work, dest)
        print("exported", name, time.time_ns(), "exit", code, flush=True)
        require(code == 0 and b"1 passed" in (work / "output.log").read_bytes(), "local fixture stopped")

    advance(build, scratch, out, roster[:through], references, execute)


def advance(build, scratch, out, roster, references, execute):
    """No dependent key is reserved before the complete previous position passes."""
    prior = None
    seen = set()
    for row in roster:
        name = row.attempt_id
        work, dest = scratch / name, out / name
        reservation = dict(attempt=name, plan=references[name + ".json"], inputs=sha(out / "inputs.json"),
                           ordinal=row.ordinal, previous=prior)
        previous = dest.exists()
        if not previous:
            require(not work.exists() and not any((out / item.attempt_id).exists() for item in matrix.roster()[row.ordinal:]),
                    "ambiguous or out-of-order local attempt")
            # Leave an unconfirmed reservation on any error or interruption.
            dest.mkdir()
            record(dest / "reserved.json", **reservation)
            work.mkdir(mode=0o700)
            evidence = work / "evidence"
            evidence.mkdir(mode=0o700)
            for path in (work, dest):
                require(shutil.disk_usage(path).free >= (64 << 20) + len(row.order) *
                        (row.warmup_operations + row.operations_per_block) * 4096, "local disk reserve")
            execute(name, work, evidence, dest)
        require(read(dest / "reserved.json") == reservation, "wrong reservation")
        uid = validate_position(out, build, row)
        require(uid not in seen, "S2 roster reused")
        seen.add(uid)
        data = dest / "evidence"
        closed = read(data / "closed.json")
        require(closed["position"] == name and closed["passed"] and closed["network"] == "loopback"
                and closed["order"] == row.order and closed["blocks"] == len(row.order)
                and not closed["qualification"], "partial local position")
        for i in range(len(row.order)):
            reply = read(data / f"block-{i:03d}" / "result.json")
            require(reply["passed"] and reply["index"] == i and reply["position"] == name,
                    "incomplete local block")
        receipt = dict(reservation=sha(dest / "reserved.json"), evidence=sha(dest / "SHA256SUMS"),
                       closed=sha(data / "closed.json"), exit_code=0, attempt=name)
        if not previous:
            record(dest / "confirmed.json", **receipt)
        require(read(dest / "confirmed.json") == receipt, "missing or changed response")
        prior = sha(dest / "confirmed.json")
    print("loopback confirmed through", len(roster), prior)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for field in ("src", "binary", "build", "protocol", "scratch", "out"):
        cli.add_argument(field, type=Path)
    cli.add_argument("--through", required=True, type=int)
    run(**vars(cli.parse_args()))
