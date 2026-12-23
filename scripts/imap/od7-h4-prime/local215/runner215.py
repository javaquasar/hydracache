"""Local empty S2 and clean E connection witness. No request or R9 command path."""
import argparse
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/"local214"))
import group214
import primary214
from sdk_adapter214 import SDKFileCallback
import uap211 as ctl
from evidence211 import canonical, digest, exact, file_hash, need, read, RESERVE

TEST = "od7_connect214::clean::local214_sdk_connect_receipt"
ARGS = ["--exact", TEST, "--ignored", "--nocapture", "--test-threads=1"]
STOP = dict(issued_gets=0, r9_commands=0, measurement_allowed=False, publishable=False, release_eligible=False)
now = time.monotonic_ns
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError)


def inventory(root):
    paths = sorted(root.rglob("*"))
    need(not root.is_symlink() and all(not p.is_symlink() for p in paths), "evidence_link")
    return {p.relative_to(root).as_posix():file_hash(p) for p in paths
            if p.is_file() and p != root/"manifest.json"}


def code_pins():
    paths = [HERE/"runner215.py", HERE/"independent215.py"]
    for folder, files in [("local211", ["uap211", "evidence211"]),
                          ("local214", ["group214", "primary214", "sdk214", "sdk_adapter214"]),
                          ("local213", ["environment213"]), ("local189", ["read_grid"])]:
        paths.extend(HERE.parent/folder/(name+".py") for name in files)
    return {p.relative_to(HERE.parent).as_posix(): file_hash(p) for p in paths if p.is_file()}


def build_checks(folder):
    pins = {}
    tree = (folder/"tree.log").read_text()
    need("hydracache-client-hc2" in tree and "od7-r9" in tree
         and not any(f in tree for f in ("od7-read-trace","od7-stream-trace")), "wrong_cargo_features")
    listing = (folder/"ignored.txt").read_text().splitlines()
    need([s for s in listing if s.endswith(": test")] == [TEST+": test"], "wrong_ignored_test")
    for role, name, target in [("server","build","hydracache-server"), ("sdk","test","hc2_daemon_process")]:
        rows = [json.loads(line) for line in (folder/(name+".jsonl")).read_text().splitlines()]
        images = [r for r in rows if r.get("executable") and r["target"]["name"] == target]
        need(len(images)==1 and rows[-1].get("success") is True, "missing_compilation_receipt")
        features = images[0]["features"]
        need("od7-r9" in features and "od7-read-trace" not in features and
             not any("od7-stream-trace" in r.get("features", []) for r in rows), "unclean_build")
        pin = (folder/(role+".sha256")).read_text().strip()
        need(re.fullmatch("[0-9a-f]{64}", pin), "invalid_pin")
        pins[role] = dict(sha256=pin, features=features, target=target,
                          compressed_sha256=file_hash(folder/(role+".gz")))
    need(pins["server"]["sha256"] != pins["sdk"]["sha256"], "reused_image")
    return dict(images=pins, inputs=inventory(folder), rust=(folder/"rust.txt").read_text().strip())


def unpack(folder, build, work):
    for role, image in build["images"].items():
        path = work/role
        with gzip.open(folder/(role+".gz"),"rb") as src, path.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        need(file_hash(path)==image["sha256"], "wrong_image")
        path.chmod(0o500)


def sockets(pid):
    inodes = set()
    for fd in (Path("/proc")/str(pid)/"fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target.startswith("socket:"):
            match = re.fullmatch(r"socket:\[([0-9]+)\]", target)
            need(match is not None, "malformed_socket")
            inodes.add(int(match[1]))
    return sorted(inodes)


def birth(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    need(int(fields[1]) == os.getpid(), "foreign_child")
    return int(fields[19])


def reserve(output, work):
    free = dict(workspace=shutil.disk_usage(output).free, scratch=shutil.disk_usage(work).free,
                guest=shutil.disk_usage("/tmp").free)
    need(min(free.values()) >= RESERVE, "reserve")
    return free


def no_submissions(terminal):
    exact(terminal["submitted_by_slot"], [0,0,0], "unexpected_sdk_submission")
    exact(terminal["issued_gets"], 0, "unexpected_get")


def release_process(child, sdk, facts, seconds=12):
    """Stop only this helper. The parent still owns all three live members."""
    try:
        if child.poll() is None and sdk.is_dir():
            facts["release_ns"] = now()
            (sdk/"release").touch(exist_ok=False)
        child.wait(timeout=seconds)
    finally:
        if child.poll() is None:
            facts["forced_helper_stop"] = True
            child.kill()
            child.wait()
        facts.update(helper_exit=child.returncode, helper_exit_ns=now())


class Helper:
    def __init__(self, path, executable, pins):
        self.path, self.exe, self.pins = path, executable, pins
        self.sdk = path/"sdk"
        self.child = self.reader = None
        self.facts = dict(argv=ARGS, status="stopped", **pins, **STOP)

    def start(self, state, root):
        facts = self.facts
        need(state["connection_only"] and not state["r9_worker_enabled"] and
             state["issued_gets"] == state["issued_r9"] == 0, "not_connection_only")
        facts["registration_sha256"] = digest(canonical(state["registration"]))
        env = dict(OD7_214_CONNECT_ROOT=str(root), OD7_214_CONNECT_OUTPUT=str(self.sdk),
                   OD7_214_CONNECT_REGISTRATION_SHA256=facts["registration_sha256"],
                   OD7_214_CONNECT_SDK_SHA256=facts["e_sha256"], TOKIO_WORKER_THREADS="2")
        need(file_hash(self.exe)==facts["e_sha256"], "changed_helper")
        with (self.path/"helper.log").open("xb") as log:
            facts["start_ns"] = now()
            self.child = subprocess.Popen([str(self.exe), *ARGS], env=env, stdin=subprocess.DEVNULL,
                                          stdout=log, stderr=subprocess.STDOUT)
        pid = self.child.pid
        facts["helper_pid"] = pid
        facts["helper_start_ticks"] = birth(pid)
        need(file_hash(Path(f"/proc/{pid}/exe"))==facts["e_sha256"], "foreign_sdk")
        while not (self.sdk/"connect-grid.json").is_file():
            need(self.child.poll() is None, "early_helper_exit")
            need(now()-facts["start_ns"] < 25_000_000_000, "helper_timeout")
            need(time.time_ns()//1_000_000 < state["registration"]["expires_unix_ms"], "expired")
            time.sleep(.01)
        facts.update(grid_sha256=file_hash(self.sdk/"connect-grid.json"),
                     connections_sha256=file_hash(self.sdk/"connect-194.jsonl"))
        self.reader = SDKFileCallback(self.sdk, pins={k:facts[k] for k in (
            "server_sha256","e_sha256","grid_sha256","connections_sha256")},
            machine_id_sha256=file_hash(Path("/etc/machine-id")),
            boot_id_sha256=file_hash(Path("/proc/sys/kernel/random/boot_id")))
        observed = self.reader(state, root)
        facts.update(opened_ns=now(), opening=observed)
        ctl.publish(self.path/"opening.json", facts)
        return observed

    def close(self, state, root):
        facts = self.facts
        try:
            need(self.child is not None, "missing_helper")
            release_process(self.child, self.sdk, facts)
            need(facts["helper_exit"] == 0 and self.reader is not None, "helper_failed")
            terminal = read(self.sdk/"connect-terminal.json")
            no_submissions(terminal)
            facts.update(terminal_sha256=file_hash(self.sdk/"connect-terminal.json"),
                         closed_sha256=file_hash(self.sdk/"connect-closed.json"))
            final = self.reader.closed(state, root, terminal_sha256=facts["terminal_sha256"],
                                       closed_sha256=facts["closed_sha256"], helper_exit=self.child.returncode)
            facts["closing"] = final
            need(final["status"]=="closed" and facts["opening"]["status"]=="observed", "unproved_close")
            need(facts["opened_ns"] <= facts["release_ns"] <= terminal["snapshot_mono_ns"]
                 <= final["closed_mono_ns"] <= facts["helper_exit_ns"], "wrong_close_order")
            members = state["roster"]["members"]
            fds, starts = [], []
            for slot, member in enumerate(members):
                pid = member["pid"]
                seen = sockets(pid)
                starts.append(birth(pid))
                need(starts[-1] == member["start"] and
                     final["connections"][slot]["server_inode"] not in seen, "member_or_fd_changed")
                fds.append(seen)
            facts.update(server_check_ns=now(), server_fds=fds, server_starts=starts)
            log = (self.path/"helper.log").read_text()
            need("test "+TEST+" ... ok" in log and "1 passed; 0 failed" in log, "test_not_executed")
            need(not any((root/"probe").iterdir()), "unexpected_probe")
            facts["status"] = "closed"
            return final
        finally:
            ctl.publish(self.path/"lifecycle.json", facts)


def run(output, build, work, pin):
    claims = build_checks(build)
    need(digest(canonical(claims)) == pin, "unregistered_build")
    start = reserve(output, work)
    need(start["workspace"] >= RESERVE + 16*1024**2 and start["scratch"] >= 512*1024**2,
         "insufficient_empty_check_space")
    unpack(build, claims, work)
    initial = os.sched_getaffinity(0)
    need(ctl.BASE_CPUS | {1,2,3} <= initial, "unavailable_cpus")
    os.sched_setaffinity(0, ctl.BASE_CPUS)
    sources = code_pins()
    pins = dict(server_sha256=claims["images"]["server"]["sha256"],
                e_sha256=claims["images"]["sdk"]["sha256"], fixture_sha256=digest(canonical(sources)))
    ctl.publish(output/"plan.json", dict(profile="local_connection_only", mode="P", registration=pin,
                build=claims, sources=sources, available_cpus=sorted(initial), before=start,
                server_order=ctl.ORDER, argv=ARGS, **pins, **STOP))
    helper = Helper(output, work/"sdk", pins)
    gate = group214.CommandGate(pins=pins, destinations={k:work for k in group214.env.OUTPUTS},
                                connect_receipt=helper.start, connection_only=True)
    cb = primary214.FixtureCallbacks(gate, close_receipt=helper.close)
    try:
        result = ctl.run_mode("P", output/"P", work/"server", pins["server_sha256"],
                              prepare_command=cb.prepare, finish=cb.finish,
                              connection_only=True, close_connection=cb.close_connection)
    finally:
        if helper.child and helper.child.poll() is None:
            release_process(helper.child, helper.sdk, helper.facts)
        os.sched_setaffinity(0, initial)
    need(code_pins()==sources and build_checks(build)==claims, "inputs_changed")
    path = output/"P/receipts-214"
    passport = group214.verify_group(path/"passport.json", file_hash(path/"passport.json"))
    need(passport["scope"]=="local_connection_only" and passport["status"]=="stopped"
         and not passport["active_load"], "wrong_passport")
    index = file_hash(path/"primary/index.json")
    rows = primary214.replay(path,index)
    need(len(rows)==1 and rows[0]["kind"]=="terminal" and rows[0]["status"]=="stopped", "wrong_terminal")
    ctl.publish(output/"result.json", dict(scope="empty_connections_only", after=reserve(output, work),
                passport_sha256=file_hash(path/"passport.json"), index_sha256=index,
                lifecycle_sha256=file_hash(output/"lifecycle.json"), summary=result, **STOP))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--run-pinned")
    a = parser.parse_args()
    if not a.run_pinned:
        print(digest(canonical(build_checks(a.build))))
        return 0
    need(sys.platform == "linux" and a.out is not None, "linux_local_only")
    output = a.out.resolve()
    output.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="od7-215-") as directory:
            tempfile.tempdir = directory
            run(output, a.build.resolve(), Path(directory), a.run_pinned)
        rc = 0
    except Exception as exc:
        ctl.publish(output/"failure.json", dict(error=type(exc).__name__, **STOP))
        (output/"error.log").write_text(traceback.format_exc())
        rc = 1
    ctl.publish(output/"manifest.json", inventory(output))
    print(file_hash(output/"manifest.json"))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
