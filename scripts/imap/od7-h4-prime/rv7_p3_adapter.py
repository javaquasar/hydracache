"""One isolated P3 rehearsal, using the native no-spawn planner and inert peers only."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import sys
import time

import rv7_p3 as fixed
import rv7_v3 as v3
from read_grid import read, need, canonical, digest
from rv7_p3_probe import ConnectionSpec, Limits, Probe, ProcessSpec
from rv7_p3_series import _check_markers

# Diagnostic controls for Python children only. No sizing claim for the Rust service.
LIMITS = Limits(max_rss_kib=256 * 1024, max_peak_rss_kib=256 * 1024,
                max_fds=64, min_mem_available_kib=512 * 1024)
BARRIERS = ("identity", "status") + ("preload_end", "drained") * 3 + ("complete",)
DEADLINE = 2_000_000_000
PEERS = Path(__file__).with_name("rv7_p3_peers.py").resolve()


def namespace():
    return Path("/proc/self/ns/net").stat().st_ino


def check_isolation(parent):
    need(type(parent) is int and parent > 0 and namespace() != parent and
         [name for _, name in socket.if_nameindex()] == ["lo"], "private loopback required")
    need(os.sched_getaffinity(0) == v3.BACKGROUND, "owner CPU affinity changed")


def check_registration(root, profile, now_ms):
    registration = read(root / "private/r9-registration.json")
    need(digest(canonical(registration)) == profile["registration_sha256"]
         and registration["id"] == profile["run_id"], "R9 changed")
    lower, upper = registration["not_before_unix_ms"], registration["expires_unix_ms"]
    need(type(lower) is type(upper) is int and lower <= now_ms < upper
         and upper - lower <= 900_000, "R9 outside validity interval")
    return upper


def _sample():
    return dict(begin_ns=time.monotonic_ns(), private_inode=namespace(),
                effective_delay_ns=0, drops=0, bytes=0, packets=0, end_ns=time.monotonic_ns())


class _Watch(v3.Watch):
    def __init__(self, adapter, destination):
        self.adapter = adapter
        super().__init__(adapter.root.parent, destination, {"initial": _sample()}, adapter.guard())

    def _sample(self):
        return _sample()

    def _enabled(self):
        super()._enabled()
        self.adapter.guard()


def _endpoint(address):
    ip, port = address.rsplit(":", 1)
    return ip, int(port)


def _specs(grid, worker):
    roles = {"timer": ProcessSpec(worker, (v3.TIMER,), ("p3-timer",), unix_socket_count=1)}
    links = []
    for i, member in enumerate(grid["members"]):
        role = f"member{i}"
        roles[role] = ProcessSpec(member["pid"], (v3.REACTORS[i],), ("hydracache-grid",),
                                  extra_listeners=tuple(_endpoint(member[k])
                                                        for k in ("admin_addr", "cluster_addr")))
        links.append(ConnectionSpec("timer", role, _endpoint(member["connection_client_socket"]["local"]),
                                    _endpoint(member["hc2_addr"])))
    return roles, links


def verify_observations(data, profile, grid, worker, lanes):
    """Same binding is required before V2 termination and on archive readback."""
    need(data["profile"] == profile and data["limits"] == asdict(LIMITS) and
         data["simulated"] is True and data["namespace"] != data["parent_namespace"]
         and data["owner_cpus"] == sorted(v3.BACKGROUND), "isolated receipt identity")
    roles, _ = _specs(grid, worker)
    expected_links, expected_listeners = [], []
    for i, member in enumerate(grid["members"]):
        expected_links.append(dict(client_role="timer", server_role=f"member{i}",
                                   client_inode=member["connection_client_socket"]["inode"],
                                   server_inode=member["connection_socket"]["inode"]))
        sockets = [row for row in member["sockets"] if row["state"] == "0A"]
        need(len(sockets) == 3, "unexpected listener count")
        for ordinal, key in enumerate(("admin_addr", "cluster_addr", "hc2_addr")):
            matches = [row["inode"] for row in sockets if row["local"] == member[key]]
            need(len(matches) == 1, "listener identity")
            expected_listeners.append(dict(role=f"member{i}", ordinal=ordinal, inode=matches[0]))
    need(len(expected_listeners) == 9 and len(data["observations"]) == len(data["acks"])
         == len(BARRIERS), "incomplete isolated observations")
    previous = 0
    stable = {}
    for kind, row, ack in zip(BARRIERS, data["observations"], data["acks"], strict=True):
        need(kind == row["event"] == ack["event"] and ack["ok"] is True
             and previous < ack["sent_ns"] <= row["end_ns"] <= ack["ack_ns"]
             and previous < row["begin_ns"] <= row["end_ns"]
             and ack["ack_ns"] - ack["sent_ns"] < DEADLINE, "missing or late isolated ACK")
        previous = ack["ack_ns"]
        sample = row["sample"]
        need(sample["connections"] == expected_links and sample["listeners"] == expected_listeners
             and sample["processes"].keys() == roles.keys(), "isolated socket evidence")
        need(LIMITS.min_mem_available_kib <= sample["mem_available_kib"] <= sample["mem_total_kib"],
             "isolated memory reserve")
        for role, spec in roles.items():
            proc = sample["processes"][role]
            need(proc["pid"] == spec.pid and proc["parent_pid"] == data["owner_pid"]
                 and proc["network_namespace"] == data["namespace"] and proc["cpus"] == list(spec.cpus)
                 and proc["unix_socket_count"] == spec.unix_socket_count
                 and proc["threads"] == [dict(tid=spec.pid, name=spec.reactor_names[0],
                                              start_ticks=proc["start_ticks"], cpus=list(spec.cpus))],
                 "isolated process or CPU mismatch")
            identity = (proc["start_ticks"], proc["executable"])
            need(stable.setdefault(role, identity) == identity, "isolated task changed")
            need(0 < proc["rss_kib"] <= proc["peak_rss_kib"] <= LIMITS.max_peak_rss_kib
                 and proc["rss_kib"] <= LIMITS.max_rss_kib and 0 < proc["fd_count"] <= LIMITS.max_fds,
                 "isolated resource limit")
            if role != "timer":
                need(list(lanes[int(role[-1])]) == [spec.pid, spec.cpus[0], spec.pid, proc["start_ticks"]],
                     "isolated reactor drift")


class _InertOwner(v3.Owner):
    """Never pass a daemon command or a native measurement argument to Popen."""

    def _spawn(self, command):
        adapter = self.adapter
        adapter.guard()
        index = len(self._members)
        worker = index == 3
        if worker:
            expected = v3.worker(adapter.test, adapter.root, "measure",
                                 ADMISSION="disposable-first-read", MEMBER_PIDS=",".join(map(str, self.member_pids)),
                                 REGISTRATION_SHA256=self._registration, TIMER_CPU=v3.TIMER,
                                 COMPARISON=self.comparison["mode"])
        else:
            expected = adapter.members[index]
        need(command == expected, "different launch command")
        args = ["worker"] if worker else ["member", str(index)]
        env = dict(command.env) if worker else {}
        env.update(OD7_RV7_V3_ROOT=str(adapter.root), RV7_PARENT_NETNS=str(adapter.parent),
                   OD7_RV7_V3_COMPARISON=self.comparison["mode"], RV7_OWNER_PID=str(os.getpid()),
                   OD7_P3_READBACK=str(adapter.archive), RV7_TEST_FAULT=adapter.fault)
        inert = v3.Command([sys.executable, "-B", str(PEERS), *args], env,
                           adapter.root.parent / f"inert-{index}.log")
        adapter.watch.check()
        adapter.guard()
        return super()._spawn(inert)

    def network_proof(self, watch, samples, windows):
        need(samples and len(windows) in (1, 4), "missing isolated watch")
        return dict(simulated=True, isolated=True, windows=len(windows))

    def check_endpoints(self, event, grid, pid):
        super().check_endpoints(event, grid, pid)
        a = self.adapter
        a.guard()
        start = time.monotonic_ns()
        roles, connections = _specs(grid, pid)
        sample = (a.probe.verify(a.observations[-1]["sample"], roles, connections, limits=LIMITS)
                  if a.observations else a.probe.capture(roles, connections, limits=LIMITS))
        need(all(p["network_namespace"] == namespace() for p in sample["processes"].values()),
             "peer namespace changed")
        a.observations.append(dict(event=event["event"], begin_ns=start,
                                   end_ns=time.monotonic_ns(), sample=sample))
        if a.fault == "ack" and len(a.observations) == 1:
            time.sleep(2.15)

    def _verified_export(self, source, exported, witness):
        a = self.adapter
        a.guard()
        raw = (a.root / "private/acks.jsonl").read_bytes()
        need(raw.endswith(b"\n"), "partial ACK evidence")
        data = dict(profile=self.comparison, simulated=True, parent_namespace=a.parent,
                    namespace=namespace(), owner_pid=os.getpid(), owner_cpus=sorted(os.sched_getaffinity(0)),
                    observations=a.observations, acks=[json.loads(line) for line in raw.splitlines()],
                    limits=asdict(LIMITS))
        verify_observations(data, self.comparison, read(source / "grid.json"),
                            self._measurement.pid, read(a.root.parent / "placement.json"))
        self.preserve(a.root.parent / "isolation.json", data)
        return super()._verified_export(source, exported, witness)

    def recheck_evidence(self):
        self.adapter.guard()
        super().recheck_evidence()


class IsolatedPosition:
    """Single-use Series simulator. The caller must retain owner and pidfds on Q4."""

    def __init__(self, record, parent_namespace, archive, *, fault=""):
        need(record["simulated"] is True and record["release_eligible"] is False, "simulation only")
        need(fault in ("", "ack"), "unsupported inert control")
        self.parent, self.fault = parent_namespace, fault
        self.work, self.export = (Path(record[k][0]) for k in ("work", "export"))
        self.test, self.daemon = (Path(record[k]) for k in ("test", "daemon"))
        self.builds = dict(record["builds"])
        self.archive = Path(archive).resolve(strict=True)
        self.observations = []
        self.probe = Probe()
        self.owner = self.root = None
        self.used = False
        self.pid = os.getpid()
        self.net = namespace()

    def guard(self):
        check_isolation(self.parent)
        need(self.pid == os.getpid() and self.net == namespace(), "changed owner or namespace")
        _check_markers(self.root.parent)
        self.owner.check_profile(self.root)
        return check_registration(self.root, self.owner.comparison, time.time_ns() // 1_000_000)

    def prepare(self, directory, position):
        check_isolation(self.parent)
        need(self.root is None and directory == self.work / f"p{position:02}", "wrong adapter position")
        need(self.builds == dict(zip(fixed.BINARIES, (v3.digest(self.daemon), v3.digest(self.test)))),
             "changed executable before planning")
        fixed.archive_inputs(self.archive / "export")
        self.root, profile, self.members, _ = fixed.prepare(directory, self.test, self.daemon, position)
        self.plan, self.owner = fixed.bind_position(self.root, profile, self.members,
                                                    disposable_synthetic=True, owner_class=_InertOwner)
        self.owner.adapter = self
        self.guard()
        return profile

    def execute(self, directory, destination, profile):
        need(self.root is not None and not self.used, "unprepared or spent adapter")
        self.used = True
        need(directory == self.root.parent and destination == self.export / directory.name
             and not destination.exists() and not destination.is_symlink()
             and fixed._canonical(profile) == fixed._canonical(self.owner.comparison), "changed dispatch identity")
        self.guard()
        self.watch = _Watch(self, destination)
        return v3.execute(self.root, self.plan, self.members, destination, self.watch, self.owner)
