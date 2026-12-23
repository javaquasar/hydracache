"""Local-only C4 controller. The transport runs an isolated S2 fixture process."""
import importlib.util
import os
from dataclasses import asdict
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
BASE = HERE.parent / "c4_177"
sys.path[:0] = [str(BASE), str(HERE.parent)]
from c4_177 import matrix
sys.modules["matrix"] = matrix
from matrix import need, digest, json_bytes, save
from loopback import sha, read, copy_evidence
import contracts

TEST = "imap_od7::h4_ax42::c4_local::c4_177a_adapted"
PLACING = HERE.parents[1] / "repeat/local/run.py"
PROTOCOL = matrix.ROOT / "docs/testing/imap/0.75/od7-local-177/PROTOCOL.md"
SHORT_RESERVE = (256 + 1536 + 512 + 64 + 64) << 20
ROWS = {r.attempt_id: r for r in matrix.roster()}


def same_config(left, right):
    def canonical(req):
        value = {k: v for k, v in req.items() if k not in
                 ("attempt_id", "row", "key", "native_sha256", "configuration")}
        value["row"] = {k: v for k, v in req["row"].items() if k not in ("attempt_id", "ordinal", "policy")}
        value["configuration"] = {k: v for k, v in req["configuration"].items()
                                  if k not in ("quickack_value", "quickack_eligible_window_update")}
        return json_bytes(value)
    need(canonical(left) == canonical(right), "B/E configurations differ")
    return digest(canonical(left))


def prepare(build, campaign, stop_at="never", controller=None, private=False):
    need(__debug__ and campaign and stop_at in ("never", "warmup", "measurement"), "invalid rehearsal")
    matrix.verify_s2()
    manifest = read(build / "c4-177a.json")
    need(manifest["adapter"] == "c4-177a" and manifest["policies"] == ["B", "E"]
         and manifest["local_only"] and not manifest["authorized_stand_positions"]
         and not manifest["qualification"] and manifest["map_sha256"] == matrix.MAP
         and manifest["adapter_sha256"] == sha(HERE / "adapter.rs"), "wrong adapter build")
    for name in ("adapter.rs", "install.py"):
        need(sha(HERE / name) == sha(build / "tools" / name), "different test input")
    refs = contracts.verify(build / "export")
    need(refs["passed"] and refs["phase_count"] == 160 and refs["position_count"] == 12
         and sha(build / "export.sha256") == "2f163d83dc3825b57330ffc311d3de1997574870fa10bf4a99c1461cb0eb7915"
         and sha(PROTOCOL) == "0b293a6f4c2a2f41c22e1e383b74adbe5689d2772ae9f5fdaddaa8a969d3ed6b",
         "prior contracts or protocol changed")
    hashes = {p: h for h, p in (line.split() for line in (build / "export.sha256").read_text().splitlines())}
    binaries = {Path(p).name: h for h, p in
                (line.split() for line in (build / "binaries.sha256").read_text().splitlines())}
    need(len(binaries) == 2 and binaries["hydracache-server"] ==
         (build.parent / "control.sha256").read_text().split()[0], "server control changed")
    inputs = dict(protocol=sha(PROTOCOL), binaries=binaries, controller=controller or sha(Path(__file__)),
                  native_controller=sha(Path(__file__)), placing=sha(PLACING), overlay=sha(build / "c4-177a.json"),
                  references=sha(build / "export.sha256"))
    requests = []
    for row in ROWS.values():
        native = build / "export" / (row.attempt_id + ".json")
        need(sha(native) == hashes[native.name], "altered native contract")
        configuration = matrix.expected_inputs(row)
        del configuration["row"]
        request = dict(attempt_id=row.attempt_id, row=asdict(row), configuration=configuration, inputs=inputs,
                       native_sha256=hashes[native.name], campaign=campaign, stop_at=stop_at,
                       profile="P", local_only=True, runtime="s2-loopback", stand_authorized=False,
                       network_evidence="private_lo_tc" if private else "local_lo_and_separate_model",
                       qualification=False)
        request["key"] = digest(json_bytes(request))
        requests.append(request)
    pairs = []
    for left, right in zip(requests[::2], requests[1::2]):
        pair = same_config(left, right)
        a, b = [read(build / "export" / (r["attempt_id"] + ".json")) for r in (left, right)]
        need({a.pop("policy"), b.pop("policy")} == {"B", "E"}, "policy contrast")
        del a["position"], b["position"]
        need(json_bytes(a) == json_bytes(b), "native configurations differ")
        pairs.append(dict(left=left["attempt_id"], right=right["attempt_id"],
                          configuration_sha256=pair, contract_sha256=digest(json_bytes(a))))
    return requests, pairs


def sample(work, dest, required):
    begin = time.monotonic_ns()
    # A network namespace need not bring a new sysfs mount with it.
    # This proc record belongs to the calling thread's actual network namespace.
    device = Path("/proc/thread-self/net/dev").read_text(encoding="ascii").splitlines()
    rows = [line.split(":", 1)[1].split() for line in device if line.strip().startswith("lo:")]
    need(len(rows) == 1 and len(rows[0]) == 16, "missing local loopback statistics")
    octets, packets = map(int, rows[0][8:10])
    free = shutil.disk_usage(work).free
    free_export = shutil.disk_usage(dest).free
    return [begin, time.monotonic_ns(), packets, octets, free, free_export]


def execute(build, binary, src, work, dest, req, required=SHORT_RESERVE, network=None):
    """Run after reservation, retaining partial payloads even when native validation stops."""
    need(__debug__ and sys.platform == "linux" and req["runtime"] == "s2-loopback"
         and req["local_only"] is True and req["stand_authorized"] is False
         and req["qualification"] is False and required >= SHORT_RESERVE, "no external runtime")
    need(req["key"] == digest(json_bytes({k:v for k,v in req.items() if k != "key"})), "request hash")
    name = req["attempt_id"]
    need(asdict(ROWS[name]) == req["row"], "incorrect position")
    server = binary.parent.parent / "hydracache-server"
    need({p.name:sha(p) for p in (server, binary)} == req["inputs"]["binaries"]
         and sha(PLACING) == req["inputs"]["placing"], "different executables")
    helper = importlib.util.spec_from_file_location("place_c4", PLACING)
    placement = importlib.util.module_from_spec(helper)
    helper.loader.exec_module(placement)
    work.mkdir(mode=0o700)
    dest.mkdir()
    out = work / "evidence"
    out.mkdir()
    save(work / "issue.json", req)
    shutil.copyfile(build / "export" / (name + ".json"), work / "native.json")
    save(dest / "reserved.json", req)
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work), TMPDIR=str(work),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HC_C4_POSITION=name, HC_C4_LOOPBACK=str(out),
               HC_C4_ISSUE_SHA256=sha(work / "issue.json"))
    args = ["taskset", "--cpu-list", "0,5-7", str(binary), "--ignored", "--exact", TEST,
            "--test-threads=1", "--nocapture"]
    need((network is not None) == (req["network_evidence"] == "private_lo_tc"), "incorrect network selection")
    isolated = network is not None
    if isolated:
        from c4_177a import netns
        net_samples = [netns.sample()]
        process_namespaces = {}
    observed = [sample(work, dest, required)]
    need(min(observed[0][-2:]) >= required, "free space before native dispatch")
    count, previous = 0, None
    with (work / "output.log").open("xb") as log:
        proc = subprocess.Popen(args, cwd=src, env=env, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            while proc.poll() is None:
                if count < 2:
                    side = ("before", "after")[count]
                    request, ready = out / f"request-{side}.json", out / f"place-{side}.json"
                    if request.is_file():
                        if isolated:
                            pids = [proc.pid] + [m["pid"] for m in read(request)["members"]]
                            process_namespaces[side] = [[pid, Path(f"/proc/{pid}/ns/net").stat().st_ino]
                                                        for pid in pids]
                            need(all(value == network["private_inode"] for _, value in process_namespaces[side]),
                                 "participant left isolated network")
                        previous = placement.place(request, ready, proc.pid, binary, server, previous, None)
                        count += 1
                if isolated and time.monotonic_ns() - net_samples[-1]["end_ns"] >= 20_000_000:
                    net_samples.append(netns.sample())
                observed.append(sample(work, dest, required))
                need(min(observed[-1][-2:]) >= required, "insufficient space during issue/drain")
                need(observed[-1][1] - observed[0][0] < 360_000_000_000, "local timeout")
                time.sleep(0.012)
        finally:
            if proc.poll() is None:
                save(work / "stop", dict(reason="local coordinator stopped"))
                try:
                    proc.wait(40)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            observed.append(sample(work, dest, required))
            if isolated:
                save(out / "netns.json", dict(**network, samples=net_samples, processes=process_namespaces,
                     scope="external_local_controller", local_only=True, stand_authorized=False))
            save(out / "resources.json", dict(samples=observed, pid=proc.pid, handshakes=count,
                 counter_source="thread-self/net/dev", counter_inode=Path("/proc/thread-self/ns/net").stat().st_ino,
                 required=required, network="loopback", isolated=isolated, measured_r9=False,
                 fields=["begin_ns", "end_ns", "tx_packets", "tx_bytes", "scratch_free", "export_free"]))
            (work / "result.code").write_bytes(f"{proc.returncode}\n".encode())
            copy_evidence(work, dest)
    need(proc.returncode == 0 and count == 2 and min(observed[-1][-2:]) >= required,
         f"native stop: {name} exit={proc.returncode} handshakes={count}")
    return dest
