"""Linux-only FirstRead adapter. Preparation is offline; execution needs explicit admission."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

from clean.c4_177a import netns
from rv7_firstread import FirstReadStream, original_inventory, publish, receive, write_new
from rv7_supervisor import Supervisor, Q4
from rv7_v2_export import RESERVE
from read_grid import PORTS, NODES, canonical, grid_identity, need, read, read_grid
from rv7_preflight import single_idle
from i5_common import same_fields

TARGET = "od7_member_read_preflight"
BACKGROUND = {0, 5, 6, 7}
REACTORS = (1, 2, 3)
TIMER = 4


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


@dataclass(frozen=True)
class Command:
    argv: list
    env: dict
    log: Path


class Owner(Supervisor):
    @staticmethod
    def _spawn(command):
        with command.log.open("xb") as log:
            return subprocess.Popen(command.argv, env=command.env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def worker(binary, root, mode, **fields):
    need(mode in ("prepare", "measure"), "invalid V3 mode")
    env = {"OD7_RV7_V3_MODE": mode, "OD7_RV7_V3_ROOT": str(root)}
    env.update({"OD7_RV7_V3_" + k: str(v) for k, v in fields.items()})
    selection = (["--ignored", "--exact", "od7_v3_entry::v3_prepare_real_member_plan"]
                 if mode == "prepare" else ["--exact", TARGET])
    return Command([str(binary), *selection, "--nocapture", "--test-threads=1"],
                   env, root.parent / (mode + ".log"))


def commands(root, plan, test, daemon):
    private = root / "private"
    registration = read(private / "r9-registration.json")
    daemon_hash = digest(daemon)
    same_fields(plan, dict(schema_version=1, run_id=registration["id"],
                           registration_sha256=hashlib.sha256(canonical(registration)).hexdigest(),
                           member_binary_sha256=daemon_hash, measurement_binary=str(test),
                           measurement_binary_sha256=digest(test)), "V3 binary or registration")
    need(registration["build_sha256"] == list(bytes.fromhex(daemon_hash)), "R9 binary mismatch")
    need(len(plan["member_commands"]) == 3, "missing member command")
    need(plan["s2_id"] == registration["id"] and len(plan["s2_id"]) == 32
         and all(c in "0123456789abcdef" for c in plan["s2_id"]), "wrong S2 identifier")
    gate = private / "s2"
    need(not gate.is_symlink() and gate.stat().st_mode & 0o777 == 0o700
         and not any(gate.iterdir()), "S2 directory must be fresh and private")
    result = []
    for slot, cmd in enumerate(plan["member_commands"]):
        log = private / "cluster" / f"member-{slot}.log"
        same_fields(cmd, dict(argv=[str(daemon)], log=str(log), env_remove=[]), "launch specification")
        env = cmd["env"]
        same_fields(env, dict(OD7_R9_DIR=str(root), OD7_R9_SLOT=str(slot),
                              HC_OD7_S2_DIR=str(gate), HC_OD7_S2_ID=plan["s2_id"],
                              HC_OD7_S2_SLOT=str(slot),
                              HYDRACACHE_OD7_RTT_REGISTRATION=str(private / "r9-registration.json"),
                              HYDRACACHE_STORAGE_DIR=str(private / "cluster" / NODES[slot]),
                              HYDRACACHE_NODE_ID=NODES[slot], HYDRACACHE_CLUSTER_START="bootstrap",
                              HYDRACACHE_CLIENT_API_ENABLED="false", HYDRACACHE_HC2_ENABLED="true"),
                    "S2 member command")
        need("HC_OD7_S2_PARENT" not in env and not any(
            "TRACE" in key or "FAULT" in key or "P3" in key or key.startswith("OD7_LOCAL_")
            for key in env),
             "undeclared diagnostics")
        need(not Path(env["HYDRACACHE_STORAGE_DIR"]).exists(), "nonempty member scope")
        result.append(Command(cmd["argv"], dict(env, HC_OD7_S2_PARENT=str(os.getpid())), log))
    return result


def prepare(directory, test, daemon):
    """Call only the no-spawn branch. Fail even on a green zero-test selection."""
    need(directory.is_absolute() and directory.resolve() == directory and len(os.fsencode(
        directory / "run/private/v2.sock")) < 108, "need a fresh short absolute run path")
    directory.mkdir(mode=0o700)
    root = directory / "run"
    root.mkdir(mode=0o700)
    command = worker(test, root, "prepare", MEMBER_BINARY=daemon)
    with command.log.open("xb") as log:
        subprocess.run(command.argv, env=command.env, stdin=subprocess.DEVNULL,
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=60)
    path = root / "private/member-plan.json"
    need(path.stat().st_mode & 0o077 == 0, "private plan permissions")
    plan = read(path)
    launch = commands(root, plan, test, daemon)
    with (root / "build.txt").open("x", encoding="ascii") as output:
        for key, name in (("measurement_binary_sha256", "hc2_daemon_process"),
                          ("member_binary_sha256", "hydracache-server")):
            output.write(f"{plan[key]}  {name}\n")
    return root, plan, launch


def roster(root, run_id, pids):
    gate = root / "private/s2"
    members = []
    for slot, pid in enumerate(pids):
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        need(int(stat[1]) == os.getpid() and stat[0] not in ("X", "Z"), "foreign S2 child")
        members.append(dict(slot=slot, pid=pid, start=int(stat[19])))
    pending = gate / ".roster"
    write_new(pending, dict(id=run_id, parent=os.getpid(), members=members))
    os.link(pending, gate / "roster.json")
    pending.unlink()


def grid_threads(root, pids, *, pin):
    """Pin only the task attested by the S2 runtime, never a same-name helper."""
    groups = []
    for slot, (pid, cpu) in enumerate(zip(pids, REACTORS, strict=True)):
        mark = read(root / f"private/s2/grid-{slot}.json")
        same_fields(mark, dict(pid=pid, slot=slot), "S2 grid receipt")
        tid = mark["tid"]
        need(type(tid) is int and tid > 0, "missing grid thread")
        task = Path(f"/proc/{pid}/task/{tid}")
        need((task / "comm").read_text().strip() == "hydracache-grid", "wrong grid task")
        ticks = int((task / "stat").read_text().rsplit(")", 1)[1].split()[19])
        if pin:
            os.sched_setaffinity(tid, {cpu})
        need(os.sched_getaffinity(tid) == {cpu}, "reactor mask drift")
        groups.append((pid, cpu, tid, ticks))
    return groups


def owned_endpoints(grid, worker_pid):
    """Bind the status listener and both HC/2 endpoints to their live processes."""
    def sockets(pid):
        found = set()
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                found.add(os.readlink(fd))
            except FileNotFoundError:
                continue  # Transient admin FDs may close. Required inodes are checked below.
        return found

    peers = sockets(worker_pid)
    for member in grid["members"]:
        descriptors = sockets(member["pid"])
        need(member["hc2_connections"] == 1, "extra HC/2 channel")
        for row in member["sockets"]:
            if row["local"] == member["admin_addr"] and row["state"] == "0A":
                need(f"socket:[{row['inode']}]" in descriptors, "lost status listener")
        for key, owned in (("connection_socket", descriptors), ("connection_client_socket", peers)):
            need(f"socket:[{member[key]['inode']}]" in owned, "HC/2 socket changed")


def request_stop(root):
    # Never signal a process on a failed check. Both the R9 worker and FirstRead poll this file.
    for path in (root / "stop", root / "private/s2/stop"):
        try:
            path.touch(mode=0o600, exist_ok=False)
        except OSError:
            pass  # The independent socket also revokes admission on disconnect.


def allow_preload(root, registration):
    idle = read_grid(root)
    need(idle["registration_sha256"] == registration, "idle identity changed")
    for seq in range(3):
        same_fields(read(root / f"commands/{seq}.json"), {"registration_sha256": registration},
                    "unbound standalone command")
    return single_idle(idle)


def capacity(directory, destination):
    # Planning allowances above the retained floor, summed on a shared device.
    budgets = {}
    for path, mib in ((directory, 2048), (destination.parent, 512)):
        dev = path.stat().st_dev
        budgets[dev] = budgets.get(dev, RESERVE) + (mib << 20)
        info = os.statvfs(path)
        need(info.f_bavail * info.f_frsize >= budgets[dev], "insufficient run and copy allowance")


class Watch:
    """Interval samples continue through independent replay and export."""
    def __init__(self, directory, destination, setup, expires_ms):
        self.directory = directory
        self.roots = (directory, directory / "run/private/cluster", destination.parent)
        self.setup = setup
        self.expiry = expires_ms
        self.minimum = 2**64 - 1
        self.samples = []
        self.failure = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._monitor, daemon=True)

    def reserve(self):
        values = []
        for root in self.roots:
            info = os.statvfs(root)
            values.append(info.f_bavail * info.f_frsize)
        need(min(values) >= RESERVE, "reserve below 64 MiB")
        self.minimum = min(self.minimum, *values)
        return values

    def _monitor(self):
        try:
            with (self.directory / "watch.jsonl").open("x", encoding="utf-8") as file:
                while not self.stop.is_set():
                    self._enabled()
                    free = self.reserve()
                    sample = netns.sample()
                    netns._check_sample(sample, self.setup["private_inode"], PORTS[:3],
                                        netns._psched(self.setup["initial"]["psched"]))
                    need(not sample["drops"], "netem drops")
                    prior = self.samples[-1] if self.samples else self.setup["initial"]
                    need(prior["end_ns"] <= sample["begin_ns"] and
                         sample["end_ns"] - prior["end_ns"] < 3_000_000_000
                         and prior["effective_delay_ns"] == sample["effective_delay_ns"]
                         and all(sample[k] >= prior[k] for k in netns.COUNTERS), "netem gap or drift")
                    file.write(json.dumps(dict(free=free, network=sample)) + "\n")
                    file.flush()
                    self.samples.append(sample)
                    self.stop.wait(0.25)
        except Exception as error:
            self.failure = error
            request_stop(self.directory / "run")

    def _enabled(self):
        for marker in ("run/stop", "run/private/s2/stop"):
            try:
                (self.directory / marker).lstat()
            except FileNotFoundError:
                continue
            raise ValueError("stop requested")
        need(time.time_ns() // 1_000_000 < self.expiry, "expired R9 registration")

    def check(self):
        if self.failure:
            raise self.failure
        need(self.thread.is_alive() and self.samples and
             time.monotonic_ns() - self.samples[-1]["end_ns"] < 3_000_000_000, "monitor gap")
        self._enabled()

    def start(self):
        self.reserve()
        self.thread.start()
        deadline = time.monotonic() + 5
        while not self.samples and not self.failure and time.monotonic() < deadline:
            time.sleep(0.01)
        self.check()

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=5)


def capture(owner, process, server, root, watch):
    deadline = time.monotonic() + 90
    server.settimeout(0.25)
    while True:
        watch.check()
        try:
            channel, _ = server.accept()
            break
        except socket.timeout:
            need(process.poll() is None and time.monotonic() < deadline, "no FirstRead handshake")
    with channel:
        registration, _ = grid_identity(root)
        grid = read(root / "grid.json")
        need(registration == owner._registration, "foreign grid")
        stream = FirstReadStream(owner._run_id, registration, owner.member_pids, grid)
        from rv7_observer import Observer
        observer = Observer(root, grid)
        lanes = grid_threads(root, owner.member_pids, pin=True)

        def barrier(event):
            watch.check()
            owner._require_live_members()
            owned_endpoints(grid, process.pid)
            need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactor identity changed")
            if event["event"] == "status":
                write_new(root.parent / "idle.json", allow_preload(root, registration))
            observer.barrier(event)
            watch.check()

        try:
            with (root.parent / "events.jsonl").open("xb") as log:
                receive(channel, process.pid, stream, log, barrier, watch.check)
        except (Exception, KeyboardInterrupt):
            request_stop(root)
            try:
                channel.sendall(b"STOP\n")
            except OSError:
                pass
            raise
        finally:
            write_new(root.parent / "barriers.json", observer.records)
    return stream, observer, lanes


def extract(owner, root, destination, watch, stream, observer, lanes):
    owner_dir = root.parent
    try:
        observer.barrier({"event": "disconnected"})
    finally:
        write_new(owner_dir / "disconnected.json", observer.records[-1])
    need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactors changed on exit")
    write_new(owner_dir / "placement.json", lanes)
    source, manifest = publish(root, owner_dir, destination, stream, watch.check)
    witness = stream.observation(source, TIMER, watch.minimum, observer.foreign_issues, manifest)
    windows = [(read(source / "commands/2.json")["start_ns"],
                max(read(source / f"results/2-{i}.json")["finish_ns"] for i in range(3)))]
    for phase in stream.phases:
        m = read(source / f"i5-native/128-{phase.label}/phase.json")["measurement"]
        start = m["clock"]["start_mono_ns"]
        windows.append((start, start + m["ledger"]["elapsed_ns"]))
    samples = list(watch.samples)
    need(all(b["end_ns"] - a["end_ns"] < 3_000_000_000 for a, b in zip(samples, samples[1:])),
         "incomplete network observation")
    write_new(owner_dir / "network.json", netns.verify(watch.setup, samples, windows, PORTS[:3]))

    def last_check():
        need(original_inventory(root, [p.label for p in witness.phases]) == manifest,
             "raw output changed after export")
        need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactors changed before stop")
        allow_preload(root, owner._registration)

    def guard():
        record = {"event": "disconnected", "samples": []}
        try:
            observer.confirm_closed(record)
        finally:
            write_new(owner_dir / "final-counters.json", record)
        watch.reserve()
        watch.check()

    return owner.finish(source, destination, witness, before_signal=last_check, guard=guard)


def execute(root, plan, launch, destination, watch, owner):
    """The caller retains owner, even when a failure leaves a live group under Q4."""
    test = Path(plan["measurement_binary"])
    measured = []
    try:
        capacity(root, destination)
        watch.start()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(root / "private/v2.sock"))
            server.listen(1)
            if not owner.start_members(launch):
                return owner._report
            roster(root, plan["run_id"], owner.member_pids)
            job = worker(test, root, "measure", ADMISSION="disposable-first-read",
                         MEMBER_PIDS=",".join(map(str, owner.member_pids)),
                         REGISTRATION_SHA256=plan["registration_sha256"], TIMER_CPU=TIMER)

            def observe(process):
                measured.append(capture(owner, process, server, root, watch))

            if not owner.run_measurement(job, observe=observe):
                return owner._report
        return extract(owner, root, destination, watch, *measured[0])
    except (Exception, KeyboardInterrupt) as error:
        owner._q4(f"FirstRead refused: {error}")
        return owner._report
    finally:
        if owner._report is None or owner._report["outcome"] == Q4:
            request_stop(root)
        watch.close()


def admission(record, test, daemon, directory, destination, evidence):
    same_fields(record, {"scope": "disposable-first-read", "release_eligible": False,
                         "directory": str(directory), "export": str(destination),
                         "measurement_binary_sha256": digest(test),
                         "member_binary_sha256": digest(daemon),
                         "rust": "1.94.0", "profile": "release", "features": ["od7-r9", "od7-read-trace"],
                         "p3": False}, "V3 registration")
    for field, name in (("sources", "source.tar.gz"), ("cargo_lock", "Cargo.lock"), ("flags", "flags.json")):
        path = evidence / name
        need(path.is_file() and path.stat().st_size and digest(path) == record[field + "_sha256"],
             "missing or changed build evidence")
    need(not destination.exists() and not destination.is_symlink() and destination.is_absolute()
         and destination.resolve() == destination and not destination.is_relative_to(directory)
         and destination.parent.is_dir(), "export must be a fresh separate path")
    need(set(REACTORS) | BACKGROUND | {TIMER} <= os.sched_getaffinity(0), "insufficient CPU placement")
    capacity(directory.parent, destination)
    fs = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", directory.parent], text=True)
    need(fs.strip() == "ext4", "V3 journals require ext4")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["prepare", "execute"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("test_binary", type=Path)
    parser.add_argument("member_binary", type=Path)
    parser.add_argument("--admission", type=Path)
    parser.add_argument("--build-evidence", type=Path)
    parser.add_argument("--export", type=Path)
    parser.add_argument("--parent-netns", type=int)
    args = parser.parse_args()
    directory = args.directory
    test = args.test_binary.resolve(strict=True)
    daemon = args.member_binary.resolve(strict=True)
    os.umask(0o077)
    if args.mode == "prepare":
        need(not any((args.admission, args.export, args.parent_netns, args.build_evidence)),
             "prepare does not run a group")
        prepare(directory, test, daemon)
        print("Prepared private commands only. No members started.")
        return
    if not (args.admission and args.export and args.parent_netns and args.build_evidence):
        parser.error("execute needs separate admission, build evidence, export path and isolated namespace")
    from rv7_observer import Observer  # fail before setup if the verifier is unavailable
    record = read(args.admission)
    admission(record, test, daemon, directory, args.export, args.build_evidence)
    root, plan, launch = prepare(directory, test, daemon)
    need(all(plan[k] == record[k] for k in ("member_binary_sha256", "measurement_binary_sha256")),
         "binary changed during preparation")
    write_new(directory / "admission.json", record)
    os.sched_setaffinity(0, BACKGROUND)
    setup = netns.setup(args.parent_netns, PORTS[:3])
    write_new(directory / "network-setup.json", setup)
    watch = Watch(directory, args.export, setup,
                  read(root / "private/r9-registration.json")["expires_unix_ms"])
    owner = Owner(run_id=plan["run_id"], registration_sha256=plan["registration_sha256"],
                  disposable_synthetic=True, journal=directory / "owner.jsonl")
    result = execute(root, plan, launch, args.export, watch, owner)
    if result["outcome"] == Q4:
        # Keep the independent owner and pidfds available. No timeout or retry is a stop permit.
        print("Q4: retain the owner and evidence for the operator.", flush=True)
        while any(m.process.poll() is None for m in owner._members):
            time.sleep(1)
        raise SystemExit(1)
    print(result["outcome"])


if __name__ == "__main__":
    main()
