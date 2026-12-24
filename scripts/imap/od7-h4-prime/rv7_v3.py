"""Linux-only FirstRead adapter. Preparation is offline; execution needs explicit admission."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import select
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
EXIT_TIMEOUT = 5


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


@dataclass(frozen=True)
class Command:
    argv: list
    env: dict
    log: Path


class Owner(Supervisor):
    def __init__(self, *, comparison=None, **options):
        super().__init__(**options)
        self._profile = None
        self._evidence = {}
        self._fixed_witness = None
        if comparison is not None:
            import rv7_p3 as fixed
            expected = fixed.registration(dict(comparison, run_id=self._run_id,
                                                registration_sha256=self._registration),
                                          comparison["position"], scout=fixed.is_scout(comparison))
            need(fixed._canonical(comparison) == fixed._canonical(expected),
                 "comparison does not match the independent owner")
            # Keep the original in memory, separate from both the worker and its files.
            self._profile = fixed._canonical(expected)

    @property
    def comparison(self):
        return None if self._profile is None else json.loads(self._profile)

    def check_profile(self, root):
        path = root / "comparison.json"
        if self._profile is None:
            need(not path.exists() and not path.is_symlink(), "V3 cannot admit a comparison")
            return
        import rv7_p3 as fixed
        need(fixed._canonical(read(path)) == self._profile, "comparison changed")

    def _verified_export(self, source, exported, witness):
        if self._profile is not None:
            need(self._fixed_witness is witness and witness is not None, "missing fixed supervision")
        return super()._verified_export(source, exported, witness, comparison=self.comparison)

    def preserve(self, path, value):
        write_new(path, value)
        self.pin_record(path, value)

    def pin_record(self, path, value):
        if self._profile is not None:
            data = (json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n").encode()
            need(not path.is_symlink() and path.read_bytes() == data, "owner record changed on write")
            self._evidence[path] = hashlib.sha256(data).hexdigest()

    def recheck_evidence(self):
        for path, expected in self._evidence.items():
            need(not path.is_symlink() and digest(path) == expected, "owner evidence changed")

    def network_proof(self, watch, samples, windows):
        return netns.verify(watch.setup, samples, windows, PORTS[:3])

    def check_endpoints(self, event, grid, pid):
        owned_endpoints(grid, pid)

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


def check_launch(root, plan, launch, owner):
    """Reconstruct the only permitted commands before starting a fixed position."""
    comparison = owner.comparison
    if comparison is None:
        need(all("HC_OD7_P3_MODE" not in cmd.env for cmd in launch), "unexpected P3 member")
        return
    import rv7_p3 as fixed
    need(fixed._canonical(read(root / "private/member-plan.json")) == fixed._canonical(plan)
         and fixed._canonical(fixed.registration(plan, comparison["position"], scout=fixed.is_scout(comparison))) ==
         fixed._canonical(comparison), "comparison launch identity")
    test = Path(plan["measurement_binary"])
    daemon = Path(plan["member_commands"][0]["argv"][0])
    expected = commands(root, plan, test, daemon)
    need(list(launch) == [replace(c, env=dict(c.env, HC_OD7_P3_MODE=comparison["mode"]))
                          for c in expected], "comparison member launch drift")
    need((root / "build.txt").read_text(encoding="ascii").splitlines() ==
         [comparison["measurement_binary_sha256"] + "  hc2_daemon_process",
          comparison["member_binary_sha256"] + "  hydracache-server"], "comparison build changed")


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
        self._log_lock = threading.Lock()
        self._log = None
        self._log_hash = hashlib.sha256()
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

    def _sample(self):
        sample = netns.sample()
        netns._check_sample(sample, self.setup["private_inode"], PORTS[:3],
                            netns._psched(self.setup["initial"]["psched"]))
        return sample

    @contextmanager
    def _watch_journal(self):
        file = (self.directory / "watch.jsonl").open("xb")
        self._log = file
        try:
            yield file
        except Exception as error:
            # Publish the original refusal before a concurrent verifier can see
            # the closed descriptor. Close and readback use the same lock.
            self.failure = error
            raise
        finally:
            with self._log_lock:
                file.close()

    def _monitor(self):
        try:
            with self._watch_journal() as file:
                while not self.stop.is_set():
                    self._enabled()
                    free = self.reserve()
                    sample = self._sample()
                    need(not sample["drops"], "netem drops")
                    prior = self.samples[-1] if self.samples else self.setup["initial"]
                    need(prior["end_ns"] <= sample["begin_ns"] and
                         sample["end_ns"] - prior["end_ns"] < 3_000_000_000
                         and prior["effective_delay_ns"] == sample["effective_delay_ns"]
                         and all(sample[k] >= prior[k] for k in netns.COUNTERS), "netem gap or drift")
                    line = (json.dumps(dict(free=free, network=sample), allow_nan=False) + "\n").encode()
                    with self._log_lock:
                        need(file.write(line) == len(line), "short watch journal write")
                        file.flush()
                        self._log_hash.update(line)
                        self.samples.append(sample)
                    self.stop.wait(0.25)
        except Exception as error:
            if self.failure is None:
                self.failure = error
            request_stop(self.directory / "run")

    def verify_log(self):
        """Check the complete raw prefix while excluding concurrent sample appends."""
        path = self.directory / "watch.jsonl"
        with self._log_lock:
            if self.failure is not None:
                raise self.failure
            need(self.samples and self._log is not None and not self._log.closed,
                 "missing active watch journal")
            fd = self._log.fileno()
            os.fsync(fd)
            with path.open("rb") as src:
                need(os.path.samestat(os.fstat(fd), os.fstat(src.fileno()))
                     and hashlib.file_digest(src, "sha256").digest() == self._log_hash.digest()
                     and os.path.samestat(os.fstat(fd), path.lstat()), "watch journal changed")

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


def idle_window(root):
    return (read(root / "commands/2.json")["start_ns"],
            max(read(root / f"results/2-{i}.json")["finish_ns"] for i in range(3)))


class _EventLog:
    """Hash the exact bytes received from the authenticated peer, including partial rows."""
    def __init__(self, raw):
        self.raw = raw
        self.hash = hashlib.sha256()

    def write(self, data):
        self.hash.update(data)
        return self.raw.write(data)

    def flush(self):
        self.raw.flush()

    def fileno(self):
        return self.raw.fileno()


def await_exit(process, watch):
    # Keep supervision until the child exits. Only run_measurement may reap it.
    deadline = time.monotonic() + EXIT_TIMEOUT
    descriptor = os.pidfd_open(process.pid)
    try:
        while True:
            watch.check()
            remaining = deadline - time.monotonic()
            need(remaining > 0, "measurement did not exit after EOF")
            if select.select([descriptor], [], [], min(0.1, remaining))[0]:
                need(time.monotonic() < deadline, "measurement did not exit after EOF")
                watch.check()
                return
    finally:
        os.close(descriptor)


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
        comparison = owner.comparison
        stream_type = FirstReadStream
        mode = None
        if comparison is not None:
            import rv7_p3 as fixed
            owner.check_profile(root)
            need(grid["build_sha256"] == comparison["member_binary_sha256"], "wrong P3 member build")
            stream_type, mode = fixed.FixedStream, comparison["mode"]
        stream = stream_type(owner._run_id, registration, owner.member_pids, grid, comparison=comparison)
        from rv7_observer import Observer
        observer = Observer(root, grid, mode=mode, comparison=comparison)
        lanes = grid_threads(root, owner.member_pids, pin=True)
        owner.preserve(root.parent / "placement-before.json", lanes)
        complete_deadline = None

        def check():
            watch.check()
            if complete_deadline is not None:
                need(time.monotonic() < complete_deadline, "missing EOF after complete")

        def barrier(event):
            nonlocal complete_deadline
            watch.check()
            owner._require_live_members()
            if comparison is not None:
                owner.check_profile(root)
                if event["event"] == "preload_end":
                    label = event["phase"]
                    path = root / f"i5-native/128-{label}/plan.json"
                    plans = fixed.SCOUT_PLANS if fixed.is_scout(comparison) else fixed.PLANS
                    need(digest(path) == plans[label], "changed fixed plan before GET")
            owner.check_endpoints(event, grid, process.pid)
            need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactor identity changed")
            if event["event"] == "status":
                owner.preserve(root.parent / "idle.json", allow_preload(root, registration))
                # The last status acknowledgement releases the first preload.
                proof = owner.network_proof(watch, list(watch.samples), [idle_window(root)])
                owner.preserve(root.parent / "idle-network.json", proof)
            observer.barrier(event)
            watch.check()
            if comparison is not None and event["event"] == "complete":
                complete_deadline = time.monotonic() + EXIT_TIMEOUT

        try:
            with (root.parent / "events.jsonl").open("xb") as log:
                sink = _EventLog(log) if comparison is not None else log
                receive(channel, process.pid, stream, sink, barrier, check)
                if comparison is not None:
                    owner._evidence[Path(log.name)] = sink.hash.hexdigest()
        except (Exception, KeyboardInterrupt):
            request_stop(root)
            try:
                channel.sendall(b"STOP\n")
            except OSError:
                pass
            raise
        finally:
            owner.preserve(root.parent / "barriers.json", observer.records)
    if comparison is not None:
        await_exit(process, watch)
    return stream, observer, lanes


def extract(owner, root, destination, watch, stream, observer, lanes):
    owner_dir = root.parent
    comparison = owner.comparison
    owner.check_profile(root)
    try:
        observer.barrier({"event": "disconnected"})
    finally:
        owner.preserve(owner_dir / "disconnected.json", observer.records[-1])
    need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactors changed on exit")
    owner.preserve(owner_dir / "placement.json", lanes)
    source, manifest = publish(root, owner_dir, destination, stream, watch.check,
                               comparison=comparison)
    owner.pin_record(owner_dir / "public-manifest.json", manifest)
    witness = stream.observation(source, TIMER, watch.minimum, observer.foreign_issues, manifest)
    windows = [idle_window(source)]
    for phase in stream.phases:
        m = read(source / f"i5-native/128-{phase.label}/phase.json")["measurement"]
        start = m["clock"]["start_mono_ns"]
        windows.append((start, start + m["ledger"]["elapsed_ns"]))
    samples = list(watch.samples)
    need(all(b["end_ns"] - a["end_ns"] < 3_000_000_000 for a, b in zip(samples, samples[1:])),
         "incomplete network observation")
    owner.preserve(owner_dir / "network.json", owner.network_proof(watch, samples, windows))

    def last_check():
        need(original_inventory(root, [p.label for p in witness.phases], comparison=comparison) == manifest,
             "raw output changed after export")
        need(grid_threads(root, owner.member_pids, pin=False) == lanes, "reactors changed before stop")
        allow_preload(root, owner._registration)

    def check_retained():
        if comparison is not None:
            # A stop marker revokes permission immediately. Do not mask it as an extra file.
            watch.check()
            owner.check_profile(root)
            need(original_inventory(root, [p.label for p in witness.phases], comparison=comparison) ==
                 manifest, "raw evidence changed before termination")
            owner.recheck_evidence()
            watch.verify_log()
        watch.reserve()
        watch.check()

    def guard():
        record = {"event": "disconnected", "samples": []}
        try:
            observer.confirm_closed(record)
        finally:
            owner.preserve(owner_dir / "final-counters.json", record)
        check_retained()

    if comparison is not None:
        owner.recheck_evidence()
        owner._fixed_witness = witness
    return owner.finish(source, destination, witness, before_signal=last_check, guard=guard,
                        between_signals=check_retained if comparison is not None else None,
                        check_revocation=watch.check)


def execute(root, plan, launch, destination, watch, owner):
    """The caller retains owner, even when a failure leaves a live group under Q4."""
    measured = []
    try:
        test = Path(plan["measurement_binary"])
        owner.check_profile(root)
        check_launch(root, plan, launch, owner)
        comparison = owner.comparison
        if comparison is not None:
            owner.preserve(root.parent / "owner-comparison.json", comparison)
        if comparison is None:
            capacity(root, destination)
        else:
            from rv7_p3_space import require_space
            remaining = 3 - comparison["position"] if comparison["schema_version"] == 2 else 1
            require_space(root, destination.parent, remaining)
        watch.start()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(root / "private/v2.sock"))
            server.listen(1)
            if not owner.start_members(launch):
                return owner._report
            roster(root, plan["run_id"], owner.member_pids)
            fields = {} if comparison is None else {"COMPARISON": comparison["mode"]}
            job = worker(test, root, "measure", ADMISSION="disposable-first-read",
                         MEMBER_PIDS=",".join(map(str, owner.member_pids)),
                         REGISTRATION_SHA256=plan["registration_sha256"], TIMER_CPU=TIMER, **fields)
            if comparison is not None:
                owner.check_profile(root)
                need(job.env.get("OD7_RV7_V3_COMPARISON") == comparison["mode"],
                     "wrong comparison worker mode")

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


def scout_admission(record, directory, destination):
    """Bind the two diagnostic invocations to one fresh working/export root pair."""
    import rv7_p3 as fixed
    from rv7_p3_space import require_space
    from rv7_p3_receipt import verify_position
    position = record["scout_position"]
    need(type(position) is int and position in (1, 2), "invalid scout ordinal")
    tag = "S" if position == 1 else "P"
    need(directory.name == tag and destination.name == tag + "-export", "wrong scout paths")
    same_fields(record, dict(mode=fixed.SCOUT_ORDER[position-1], seed=fixed.SEED, plans=fixed.SCOUT_PLANS,
                             samples={label: fixed.count_for(label, {"schema_version": 2})
                                      for label in fixed.LOADS},
                             source_manifest_sha256=fixed.SOURCE), "wrong scout plan")
    require_space(directory.parent, destination.parent, 3 - position)
    if position == 1:
        for path in (directory.with_name("P"), destination.with_name("P-export")):
            need(not path.exists() and not path.is_symlink(), "existing second scout slot")
        return
    first = directory.with_name("S")
    prior = read(first / "admission.json")
    same_fields(prior, {key: record[key] for key in ("scope", *fixed.BINARIES, "features",
                "sources_sha256", "cargo_lock_sha256", "flags_sha256", "plans", "samples",
                "source_manifest_sha256", "seed")}, "scout inputs changed")
    first_export = destination.with_name("S-export")
    same_fields(prior, dict(scout_position=1, mode="sequential", directory=str(first),
                            export=str(first_export)), "missing first scout admission")
    need(digest(first / "owner.jsonl") == record["s_journal_sha256"], "S journal changed")
    profile = read(first / "owner-comparison.json")
    need(profile == fixed.registration(profile, 1, scout=True) and
         all(profile[key] == record[key] for key in fixed.BINARIES), "wrong S build or profile")
    need(verify_position(first, first_export, profile)["simulated"] is False, "S must be live")


def admission(record, test, daemon, directory, destination, evidence):
    scout = record.get("scope") == "disposable-p3-scout"
    features = ["od7-r9", "od7-read-trace"]
    if scout:
        features.insert(0, "od7-p3")
    same_fields(record, {"scope": "disposable-p3-scout" if scout else "disposable-first-read",
                         "release_eligible": False,
                         "directory": str(directory), "export": str(destination),
                         "measurement_binary_sha256": digest(test),
                         "member_binary_sha256": digest(daemon),
                         "rust": "1.94.0", "profile": "release", "features": features,
                         "p3": scout}, "V3 registration")
    for field, name in (("sources", "source.tar.gz"), ("cargo_lock", "Cargo.lock"), ("flags", "flags.json")):
        path = evidence / name
        need(path.is_file() and path.stat().st_size and digest(path) == record[field + "_sha256"],
             "missing or changed build evidence")
    need(not destination.exists() and not destination.is_symlink() and destination.is_absolute()
         and destination.resolve() == destination and not destination.is_relative_to(directory)
         and destination.parent.is_dir(), "export must be a fresh separate path")
    need(set(REACTORS) | BACKGROUND | {TIMER} <= os.sched_getaffinity(0), "insufficient CPU placement")
    if scout:
        scout_admission(record, directory, destination)
    else:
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
    if record["scope"] == "disposable-p3-scout":
        import rv7_p3 as fixed
        root, profile, launch, _ = fixed.prepare(directory, test, daemon,
                                                  record["scout_position"], scout=True)
        plan, owner = fixed.bind_position(root, profile, launch, disposable_synthetic=True)
    else:
        root, plan, launch = prepare(directory, test, daemon)
        owner = Owner(run_id=plan["run_id"], registration_sha256=plan["registration_sha256"],
                      disposable_synthetic=True, journal=directory / "owner.jsonl")
    need(all(plan[k] == record[k] for k in ("member_binary_sha256", "measurement_binary_sha256")),
         "binary changed during preparation")
    write_new(directory / "admission.json", record)
    owner.pin_record(directory / "admission.json", record)
    os.sched_setaffinity(0, BACKGROUND)
    link = netns._links(netns._command(netns.IP, "-j", "link", "show"), active=False)
    need("UP" not in link["flags"] and link["operstate"] == "DOWN", "loopback already active")
    setup = netns.setup(args.parent_netns, PORTS[:3])
    write_new(directory / "network-setup.json", setup)
    owner.pin_record(directory / "network-setup.json", setup)
    watch = Watch(directory, args.export, setup,
                  read(root / "private/r9-registration.json")["expires_unix_ms"])
    result = execute(root, plan, launch, args.export, watch, owner)
    if result["outcome"] == Q4:
        # Keep the independent owner and pidfds available. No timeout or retry is a stop permit.
        try:
            print("Q4: retain the owner and evidence for the operator.", flush=True)
        except OSError:
            pass
        while True:
            try:
                children = [m.process for m in owner._members]
                if owner._measurement is not None:
                    children.append(owner._measurement)
                if None not in [child.poll() for child in children]:
                    break
                time.sleep(1)
            except KeyboardInterrupt:
                continue
        raise SystemExit(1)
    print(result["outcome"])


if __name__ == "__main__":
    # rv7_p3 imports the named module to construct Command objects. Use
    # that same class for both strict launch checks when run as a script.
    import rv7_v3
    rv7_v3.main()
