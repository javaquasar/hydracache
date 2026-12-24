"""V4.4. One empty local P3 attachment. There is deliberately no workload entry point."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import select
import shutil
import socket
import struct
import sys
import time
import traceback

import rv7_v3 as v3
import rv7_p3 as fixed
from read_grid import grid_identity, need, read, unique
from rv7_observer import (Observer, CLOSED, OPEN, IMAP_FIELDS, P3_FIELDS, P3_REASON_FIELD,
                          P3_REASONS)
from rv7_p3_adapter import check_isolation, check_registration, namespace, _endpoint, DEADLINE
from rv7_p3_native_probe import (Limits, NativeProbe, ProcessIdentity, ReactorIdentity,
                                 ListenerSpec, SdkConnection)
from rv7_p3_series import _check_markers
from rv7_p3_space import estimate, require_space
from local215.independent215 import verify_r11, verify_transcript

sys.path.insert(0, str(Path(__file__).resolve().parent / "local211"))
import evidence211 as evidence
import uap211 as admin

# Local empty-group ceilings, independent of the full-series size estimate.
LIMITS = Limits(max_rss_kib=512 * 1024, max_peak_rss_kib=512 * 1024,
                max_fds=512, min_mem_available_kib=512 * 1024)
TEST = "od7_p3_connect_only"
ZERO = [dict.fromkeys(("submitted", "completed", "failed", "cancelled", "late", "pending"), 0)
        for _ in range(3)]


def exact(value, expected, message):
    need(fixed._canonical(value) == fixed._canonical(expected), message)


def sources():
    here = Path(__file__).resolve().parent
    repo = here.parents[2]
    tests = repo / "crates/hydracache-server/tests"
    files = [repo / "Cargo.lock", tests / "hc2_daemon_process.rs"]
    files.extend(tests / "support" / name for name in (
        "imap_od7_i5.rs", "imap_od7_rv7_receipts.rs", "od7_connect214.rs",
        "od7_grid189.rs", "od7_v3_entry.rs", "od7_v3_connect_only.rs"))
    files.extend(here / name for name in (
        "rv7_p3_native.py", "rv7_p3_native_probe.py", "rv7_p3_probe.py", "rv7_p3_adapter.py",
        "rv7_p3.py", "rv7_v3.py", "rv7_supervisor.py", "rv7_observer.py", "rv7_p3_series.py",
        "rv7_p3_space.py", "rv7_firstread.py", "local189/read_grid.py", "local211/uap211.py",
        "local211/evidence211.py", "local215/independent215.py"))
    return {f.relative_to(repo).as_posix(): v3.digest(f) for f in files}


def resources(work, dest):
    # This WSL disk grows on the Windows evidence volume. Conservative shared backing bound.
    require_space(work, dest, 1)
    shared = require_space(dest, dest, 1)
    _, stats = Path("/proc/self/net/dev").read_text().splitlines()[-1].split(":")
    values = list(map(int, stats.split()))
    need(len(values) == 16, "incomplete loopback counters")
    return dict(at_ns=time.monotonic_ns(), namespace=namespace(), loopback=values,
                work_device=work.stat().st_dev, export_device=dest.stat().st_dev,
                shared_volume=shared, full_series=estimate(dest, dest, 20))


def helper(binary, root, profile, pids):
    need(profile["mode"] == "p3" and len(set(pids)) == len(pids) == 3, "P3 scope")
    env = dict(MODE="connect-only", ADMISSION="disposable-connect-only", COMPARISON="p3",
               ROOT=str(root), MEMBER_PIDS=",".join(map(str, pids)),
               REGISTRATION_SHA256=profile["registration_sha256"])
    return v3.Command([str(binary), "--ignored", "--exact", TEST, "--nocapture", "--test-threads=1"],
                      {"OD7_RV7_V3_" + k: v for k, v in env.items()}, root.parent / "connect.log")


def hold_q4(owner, root):
    """Remain the parent with the original pidfds, with no automated Q4 timeout or signals."""
    v3.request_stop(root)
    children = [m.process for m in owner._members]
    if owner._measurement is not None:
        children.append(owner._measurement)
    while True:
        try:
            statuses = [p.poll() for p in children]
            if None not in statuses:
                return 4
            time.sleep(.2)
        except KeyboardInterrupt:
            continue


def check_event(event, label, profile, pids, received):
    at = event["at_ns"]
    need(type(at) is int and 0 < at <= received < at + DEADLINE, "event clock")
    expected = dict(event=label, at_ns=at, sdk=ZERO)
    if label == "identity":
        expected.update(run_id=profile["run_id"], registration_sha256=profile["registration_sha256"],
                        member_pids=list(pids))
    else:
        need(label == "complete", "unknown barrier")
    exact(event, expected, "nonempty or foreign barrier")


def specs(grid):
    listeners, streams = [], []
    for i, member in enumerate(grid["members"]):
        for kind in ("cluster", "admin", "hc2"):
            address = member[kind + "_addr"]
            row, = [s for s in member["sockets"] if s["local"] == address and s["state"] == "0A"]
            listeners.append(ListenerSpec(i, kind, _endpoint(address), row["inode"]))
        client, server = (member[k] for k in ("connection_client_socket", "connection_socket"))
        need(client["local"] == server["remote"] and server["local"] == client["remote"]
             == member["hc2_addr"] and client["state"] == server["state"] == "01", "socket pair")
        streams.append(SdkConnection(i, _endpoint(client["local"]), _endpoint(server["local"]),
                                     client["inode"], server["inode"]))
    return listeners, streams


def quiet(root):
    for name in ("commands", "i5-native"):
        path = root / name
        need(not path.is_symlink() and path.is_dir() and not any(path.iterdir()),
             "unexpected command or I5 output")
    for folder in ("results", "listeners"):
        directory = root / folder
        need(not directory.is_symlink() and {p.name for p in directory.iterdir()} ==
             {f"ready-{i}.json" for i in range(3)}, "unexpected R9 activity")


def primary(root):
    quiet(root)
    paths = [root / name for name in ("comparison.json", "grid.json", "connection-close.json",
             "connect-attempts.jsonl", "build.txt", "private/r9-registration.json",
             "private/connect-release.json")]
    for name in ("listeners", "results", "private/s2"):
        paths.extend(sorted((root / name).glob("*.json")))
    result = {}
    for path in paths:
        need(path.is_file() and not path.is_symlink(), "invalid raw receipt")
        result[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def check_samples(samples, closing):
    need(len(samples) > 0, "missing lifecycle")
    p3 = dict.fromkeys(P3_FIELDS, 0)
    p3.update(enabled=1)
    p3[P3_REASON_FIELD] = dict.fromkeys(P3_REASONS, 0)
    for sample in samples:
        rows = sample["slots"]
        exact([s["slot"] for s in rows], [0, 1, 2], "missing slot")
        for row in rows:
            exact(row["imap"], dict.fromkeys(IMAP_FIELDS, 0), "unexpected IMap activity")
            exact(row["p3"], p3, "unexpected P3 activity")
            for kind in ("hc2", "total"):
                allowed = [CLOSED] if closing else [OPEN]
                if closing and sample is not samples[-1]:
                    allowed.append(OPEN)
                need(row["clients"][kind] in allowed, "wrong client lifecycle")


def verify_bundle(data, profile):
    """Independent §215 transcript and page recount on the exported copy."""
    raw, roster = data["raw"], data["roster"]
    members = roster["members"]
    exact(data["profile"], profile, "admission drift")
    need(data["series_positions"] == 0 and data["release_eligible"] is False, "series scope")
    pids = [r["pid"] for r in members]
    grid = decode(raw["grid.json"])
    reg = profile["registration_sha256"]
    exact(decode(raw["comparison.json"]), profile, "profile copy")
    need(grid["scope"] == "connect-only" and grid["registration_sha256"] == reg
         and [m["pid"] for m in grid["members"]] == pids, "foreign grid")
    s2 = {Path(k).stem: decode(v) for k, v in raw.items() if k.startswith("private/s2/")}
    evidence.check_s2(s2, roster, reg)
    for i, member in enumerate(members):
        for name in ("listeners", "results"):
            exact(decode(raw[f"{name}/ready-{i}.json"]),
                  dict(slot=i, pid=member["pid"], registration_sha256=reg), "wrong ready")
    first, last = data["events"]
    for row, name in ((first, "identity"), (last, "complete")):
        check_event(row["event"], name, profile, pids, row["received"])
        need(row["received"] <= row["sent"] < row["event"]["at_ns"] + DEADLINE, "late ACK")
    listeners, streams = specs(grid)
    opened = data["opening"]["proc"]
    expected_listeners = sorted([dict(slot=s.slot, kind=s.kind, inode=s.inode) for s in listeners],
                                key=lambda s: (s["slot"], s["kind"]))
    expected_pairs = [dict(slot=s.slot, client_inode=s.client_inode, server_inode=s.server_inode)
                      for s in streams]
    udp = opened["chitchat_sockets"]
    need([s["slot"] for s in udp] == [0, 1, 2] and len({s["inode"] for s in udp}) == 3,
         "incomplete UDP")
    for phase in ("opening", "closed"):
        check_samples(data[phase]["samples"], phase == "closed")
        proc = data[phase]["proc"]
        exact(proc["listeners"], expected_listeners, "wrong listener identity")
        exact(proc["connections"], expected_pairs if phase == "opening" else [], "wrong socket pairs")
        exact(proc["chitchat_sockets"], udp, "UDP changed")
        snap = data[phase]["r11"]
        need(verify_r11(snap, members, profile["member_binary_sha256"]) == grid["epoch"],
             "R11 epoch drift")
    attempts = [decode(s) for s in raw["connect-attempts.jsonl"].splitlines()]
    generations = [m["connection_generation"] for m in grid["members"]]
    exact(generations, [75001, 75002, 75003], "connection generations")
    verify_transcript(attempts, members, reg, generations, data["start"], first["event"]["at_ns"])
    close = decode(raw["connection-close.json"])
    exact(decode(raw["private/connect-release.json"]),
          dict(run_id=profile["run_id"], registration_sha256=reg), "wrong release")
    expected = dict(schema_version=1, mode="p3", opened_mono_ns=grid["opened_mono_ns"],
                    run_id=profile["run_id"], registration_sha256=reg, member_pids=pids,
                    sdk=ZERO, closed_slots=[0, 1, 2], release_eligible=False, issued_gets=0,
                    issued_r9=0, client_inodes=[s.client_inode for s in streams],
                    server_inodes=[s.server_inode for s in streams])
    exact({k: close[k] for k in expected}, expected, "close proof")
    need(data["start"] < close["opened_mono_ns"] <= first["event"]["at_ns"] <=
         first["sent"] <= data["opening"]["r11"]["start_ns"] <
         data["opening"]["r11"]["end_ns"] <= close["released_mono_ns"] <=
         close["closed_mono_ns"] <= last["event"]["at_ns"] <= last["sent"] <
         data["closed"]["r11"]["start_ns"], "close order")
    need(data["exit"] == 0 and data["closed"]["proc"]["connections"] == [] and
         len(data["opening"]["proc"]["connections"]) == 3, "incomplete close")


def saved_copy(source, destination):
    need(source.is_file() and not source.is_symlink(), "not a regular source")
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())
    need(not source.samefile(destination) and v3.digest(source) == v3.digest(destination),
         "copy mismatch")
    return v3.digest(destination)


def verify_copies(source, dest, pin):
    for path in (source, dest):
        need(not path.is_symlink() and path.is_file() and v3.digest(path) == pin, "bundle drift")
    need(not source.samefile(dest), "copy alias")


class NativeOwner(v3.Owner):
    """The V2 loaded-group release predicate remains inaccessible in this adapter."""

    def guard(self):
        check_isolation(self.parent_ns)
        self.check_profile(self.root)
        _check_markers(self.root.parent)
        check_registration(self.root, self.comparison, time.time_ns() // 1_000_000)
        require_space(self.root, self.dest, 1)
        require_space(self.dest, self.dest, 1)
        if self._journal is not None:
            self._require_journal()

    def check(self):
        self.guard()
        self._require_live_members()

    def _spawn(self, command):
        self.guard()
        index = len(self._members)
        expected = (self.launch[index] if index < 3 else
                    helper(self.binary, self.root, self.comparison, self.member_pids))
        pin = self.comparison[fixed.BINARIES[int(index == 3)]]
        need(command == expected and v3.digest(Path(command.argv[0])) == pin, "wrong executable or scope")
        return super()._spawn(command)

    def capture(self, process, server):
        deadline = time.monotonic() + 45
        with os.fdopen(os.pidfd_open(process.pid), "rb") as descriptor:
            while True:
                ready = select.select([descriptor, server], [], [], .2)[0]
                self.check()
                need(descriptor not in ready and time.monotonic() < deadline, "helper lost before join")
                if server in ready:
                    break
        channel, _ = server.accept()
        with channel, channel.makefile("rb") as stream:
            channel.settimeout(25)
            peer = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            need(peer[:2] == (process.pid, os.getuid()), "foreign V2 client")
            for name in ("identity", "complete"):
                line = stream.readline(65537)
                received = time.monotonic_ns()
                need(len(line) <= 65536 and line.endswith(b"\n"), "barrier framing")
                event = decode(line)
                check_event(event, name, self.comparison, self.member_pids, received)
                self.check()
                need(time.monotonic_ns() < event["at_ns"] + DEADLINE, "expired before ACK")
                channel.sendall(b"OK\n")
                sent = time.monotonic_ns()
                self.data["events"].append(dict(event=event, received=received, sent=sent))
                need(sent < event["at_ns"] + DEADLINE, "late ACK")
                if name == "identity":
                    self.observe_open(process)
            need(stream.read(1) == b"", "unexpected third event")
        v3.await_exit(process, self)

    def observe_open(self, process):
        root, profile = self.root, self.comparison
        self.lanes = v3.grid_threads(root, self.member_pids, pin=True)
        self.children = {i: m.process for i, m in enumerate(self._members)}
        roster = dict(id=profile["run_id"], parent=os.getpid(), members=admin.members(self.children))
        self.data["roster"] = roster
        self.s2 = {p.stem: read(p) for p in (root / "private/s2").glob("*.json")}
        evidence.check_s2(self.s2, roster, self._registration)
        quiet(root)
        need(grid_identity(root)[0] == self._registration, "foreign grid")
        grid = read(root / "grid.json")
        need(grid["scope"] == "connect-only" and [r["pid"] for r in grid["members"]] ==
             list(self.member_pids), "wrong attachment")
        v3.owned_endpoints(grid, process.pid)
        need(v3.digest(Path(f"/proc/{process.pid}/exe")) == profile["measurement_binary_sha256"],
             "worker binary changed")
        self.metrics = Observer(root, grid, mode="p3")
        listeners, streams = specs(grid)
        ticks = int(Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        self.probe_args = dict(members=[ProcessIdentity(m["pid"], m["start"]) for m in roster["members"]],
                               reactors=[ReactorIdentity(tid, birth) for _, _, tid, birth in self.lanes],
                               listeners=listeners, owner_pid=os.getpid(), network_namespace=namespace(),
                               limits=LIMITS, sdk=ProcessIdentity(process.pid, ticks), connections=streams)
        self.snapshot("opening")
        self.check()
        temp = root / "private/.release"
        v3.write_new(temp, dict(run_id=self._run_id, registration_sha256=self._registration))
        os.link(temp, root / "private/connect-release.json")

    def snapshot(self, phase):
        self.check()
        quiet(self.root)
        need(v3.grid_threads(self.root, self.member_pids, pin=False) == self.lanes, "grid drift")
        row = self.data[phase] = dict(samples=[], resources=resources(self.root, self.dest),
                                      disk_free=[shutil.disk_usage(p).free for p in (self.root, self.dest)])
        row["r11"] = admin.snapshot(self.children, self.s2, self.root, self.comparison["member_binary_sha256"])
        closing = phase == "closed"
        self.metrics._observe(row, closing)
        probe = NativeProbe()
        row["proc"] = (probe.verify_closed(self.data["opening"]["proc"], **self.probe_args)
                       if closing else probe.capture(**self.probe_args))
        self.check()

    def finish_empty(self):
        need(self._state == "measurement_complete" and self._disposable is True
             and self._measurement.returncode == 0, "missing empty worker exit")
        self.snapshot("closed")
        log = (self.root.parent / "connect.log").read_text()
        need("test result: ok. 1 passed" in log and TEST in log, "missing exact test")
        self.data.update(raw=primary(self.root), exit=self._measurement.returncode, log=log)
        verify_bundle(self.data, self.comparison)
        source, copy = self.root.parent / "proof.json", self.dest / "proof.json"
        v3.write_new(source, self.data)
        pin = saved_copy(source, copy)
        copied = read(copy)
        exact(copied, self.data, "independent copy differs")
        verify_bundle(copied, self.comparison)
        self._record("empty_copy_verified", sha256=pin)

        def recheck():
            self.guard()
            need(v3.digest(self.dest / "admission.json") == self.admission_hash, "admission drift")
            verify_copies(source, copy, pin)
            exact(primary(self.root), self.data["raw"], "raw drift")
            for i in range(len(self._termination), 3):
                member = self._members[i]
                need(not member.pidfd.closed and admin.member(i, member.process) ==
                     self.data["roster"]["members"][i], "lost retained child")
                pid, cpu, tid, birth = self.lanes[i]
                stat = Path(f"/proc/{pid}/task/{tid}/stat").read_text().rsplit(")", 1)[1].split()
                need(int(stat[19]) == birth and os.sched_getaffinity(tid) == {cpu}, "reactor drift")
            self.guard()

        self.check()
        terminal = dict(samples=[])
        self.metrics._observe(terminal, closing=True)
        check_samples(terminal["samples"], True)
        v3.write_new(self.dest / "final-counters.json", terminal)
        recheck()
        self._end_members(between_signals=recheck,
                          check_revocation=lambda: _check_markers(self.root.parent))
        for member in self._members:
            member.pidfd.close()
        self._record("empty_disposable_stopped", termination=self._termination)
        self._close_journal()
        self._state = "finished"
        return dict(outcome="empty_disposable_stopped", termination=self._termination, proof_sha256=pin,
                    issued_gets=0, issued_r9=0, positions=0, release_eligible=False,
                    shutdown_unproven=True, loaded_stop_proven=False)


def run_empty(directory, dest, binary, daemon, *, parent_namespace, binary_sha256, daemon_sha256,
              source_pins):
    """Call in an isolated Linux child with the owner's explicit local process admission."""
    check_isolation(parent_namespace)
    need(os.umask(0o077) == 0o077, "require a private umask")
    need(v3.digest(binary) == binary_sha256 and v3.digest(daemon) == daemon_sha256, "build pin")
    exact(sources(), source_pins, "adapter or helper sources changed")
    dest.mkdir(mode=0o700)
    require_space(directory.parent, dest, 1)
    need(directory.parent.stat().st_dev != dest.stat().st_dev, "separate evidence filesystem required")
    initial = resources(directory.parent, dest)
    root, profile, launch, _ = fixed.prepare(directory, binary, daemon, 3)
    plan, owner = fixed.bind_position(root, profile, launch, disposable_synthetic=True,
                                      owner_class=NativeOwner)
    owner.parent_ns, owner.root, owner.dest, owner.binary = parent_namespace, root, dest, binary
    owner.launch = [v3.Command(list(c.argv), dict(c.env), c.log) for c in launch]
    owner.data = dict(start=time.monotonic_ns(), events=[], limits=asdict(LIMITS), profile=profile,
                      initial=initial, source_pins=source_pins, scope="local-p3-connect-only",
                      parent_namespace=parent_namespace, series_positions=0, release_eligible=False)
    owner.guard()
    v3.write_new(dest / "admission.json", owner.data)
    owner.admission_hash = v3.digest(dest / "admission.json")
    exact(read(dest / "admission.json"), owner.data, "admission readback")
    try:
        v3.check_launch(root, plan, launch, owner)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(root / "private/v2.sock"))
            server.listen(1)
            need(owner.start_members(launch), "S2 refused")
            v3.roster(root, plan["run_id"], owner.member_pids)
            deadline = time.monotonic() + 20
            for slot, pid in enumerate(owner.member_pids):
                path = root / f"results/ready-{slot}.json"
                while not path.exists():
                    owner.check()
                    need(time.monotonic() < deadline, "missing native readiness")
                    time.sleep(.025)
                exact(read(path), dict(slot=slot, pid=pid, registration_sha256=plan["registration_sha256"]),
                      "wrong native readiness")
            command = helper(binary, root, profile, owner.member_pids)
            need(owner.run_measurement(command, observe=lambda proc: owner.capture(proc, server)),
                 "connection refused")
        result = owner.finish_empty()
    except BaseException as error:
        try:
            if owner._state != "finished":
                owner._q4(str(error))
            v3.request_stop(root)
            v3.write_new(dest / "failed.json", dict(report=owner._report, partial=owner.data,
                                                     trace=traceback.format_exc()))
            if owner._journal_path.is_file():
                saved_copy(owner._journal_path, dest / "owner.jsonl")
            print("Q4 retained", flush=True)
        except BaseException:
            # Even a failed evidence device or broken console must leave the parent in place.
            pass
        return hold_q4(owner, root)
    result["journal_sha256"] = saved_copy(owner._journal_path, dest / "owner.jsonl")
    v3.write_new(dest / "result.json", result)
    return 0
