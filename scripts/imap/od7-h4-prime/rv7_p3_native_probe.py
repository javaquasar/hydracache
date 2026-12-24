"""Read-only Linux /proc admission observations for real V3 processes."""

import ipaddress
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import rv7_v3 as v3
from rv7_p3_probe import (Limits as Limits, Probe, ProbeError, _cpus, _endpoint, _fields,
                          _identity, _integer, _kib, _need)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_ticks: int


@dataclass(frozen=True)
class ReactorIdentity:
    tid: int
    start_ticks: int


@dataclass(frozen=True)
class TimerIdentity:
    tid: int
    start_ticks: int


@dataclass(frozen=True)
class ListenerSpec:
    slot: int
    kind: str
    endpoint: tuple[str, int]
    inode: int


@dataclass(frozen=True)
class SdkConnection:
    slot: int
    client_endpoint: tuple[str, int]
    server_endpoint: tuple[str, int]
    client_inode: int
    server_inode: int


class _RetryObservation(ProbeError):
    """The process or socket roster may have changed between proc reads."""


_SLOTS = range(3)
_KINDS = ("admin", "cluster", "hc2")
_REACTOR_COMM = "hydracache-grid"
# Linux comm exposes at most 15 bytes of the V3 pacer thread name.
_TIMER_COMM = "od7-absolute-pacer"[:15]
_SHUTDOWN = {"04", "05", "06", "09", "0B"}
_INTERNAL_STATES = _SHUTDOWN | {"01", "02", "03", "08", "0C"}
_ORPHAN_STATES = _SHUTDOWN | {"03", "0C"}
_ATTEMPTS = 4


def _process_spec(spec):
    return (isinstance(spec, ProcessIdentity) and _integer(spec.pid, 1)
            and _integer(spec.start_ticks, 1))


def _task_spec(spec, kind):
    return isinstance(spec, kind) and _integer(spec.tid, 1) and _integer(spec.start_ticks, 1)


def _member_role(slot):
    return f"member{slot}"


def _connection_record(spec):
    return dict(slot=spec.slot, client_inode=spec.client_inode, server_inode=spec.server_inode)


def _plans(members, reactors, listeners, owner_pid, namespace, limits, sdk, connections, timer):
    _need(len(members) == len(reactors) == 3 and all(map(_process_spec, members))
          and all(_task_spec(reactor, ReactorIdentity) for reactor in reactors)
          and len({reactor.tid for reactor in reactors}) == 3, "invalid S2 process or reactor roster")
    _need(_integer(owner_pid, 1) and _integer(namespace, 1)
          and all(_integer(bound, 1) for bound in (limits.max_rss_kib, limits.max_peak_rss_kib,
                                                    limits.max_fds, limits.min_mem_available_kib)),
          "invalid native owner, namespace or resource limits")
    if sdk is None:
        _need(not connections and timer is None, "SDK process identity is required")
    else:
        _need(_process_spec(sdk) and len(connections) == 3
              and (timer is None or _task_spec(timer, TimerIdentity)), "invalid SDK or timer roster")
    pids = [owner_pid, *(member.pid for member in members)] + ([sdk.pid] if sdk else [])
    _need(len(set(pids)) == len(pids), "reused owner or participant PID")

    listen = {}
    listener_slots = {(slot, kind) for slot in _SLOTS for kind in _KINDS}
    for spec in listeners:
        _need(isinstance(spec, ListenerSpec) and _integer(spec.slot) and spec.slot in _SLOTS
              and spec.kind in _KINDS and _integer(spec.inode, 1), "invalid pinned listener")
        address = _endpoint(spec.endpoint)
        _need((spec.slot, spec.kind) in listener_slots and address not in listen,
              "duplicate pinned listener")
        listener_slots.remove((spec.slot, spec.kind))
        listen[address] = spec
    _need(not listener_slots, "incomplete pinned listener roster")

    streams = {}
    sources = set()
    slots = set()
    inodes = [spec.inode for spec in listen.values()]
    for spec in connections:
        _need(isinstance(spec, SdkConnection) and _integer(spec.slot) and spec.slot in _SLOTS
              and spec.slot not in slots and _integer(spec.client_inode, 1)
              and _integer(spec.server_inode, 1), "invalid pinned SDK socket pair")
        source, dest = _endpoint(spec.client_endpoint), _endpoint(spec.server_endpoint)
        target = listen.get(dest)
        _need(source not in listen and source not in sources and target is not None
              and target.kind == "hc2" and target.slot == spec.slot,
              "SDK pair does not match the pinned HC/2 listener")
        slots.add(spec.slot)
        sources.add(source)
        inodes.extend((spec.client_inode, spec.server_inode))
        streams[(source, dest)] = ("sdk", spec.client_inode)
        streams[(dest, source)] = (_member_role(spec.slot), spec.server_inode)
    _need(len(set(inodes)) == len(inodes), "repeated pinned socket inode")
    return listen, streams, sources


class NativeProbe:
    def __init__(self, proc_root=Path("/proc")):
        self.proc_root = Path(proc_root)
        self._tables = Probe(self.proc_root)

    def capture(self, members, reactors, listeners, *, owner_pid, network_namespace, limits,
                sdk=None, connections=(), timer=None):
        """Observe three ordered S2 members, with an optional live SDK worker."""
        return self._observe(members, reactors, listeners, owner_pid, network_namespace, limits,
                             sdk, connections, timer)

    def verify_closed(self, baseline, members, reactors, listeners, *, owner_pid, network_namespace,
                      limits, sdk, connections):
        """After the SDK is reaped, verify the opening and closing observations agree."""
        try:
            connections = tuple(connections)
            current = self._observe(members, reactors, listeners, owner_pid, network_namespace,
                                    limits, sdk, connections, None, closed=True)
            opening = baseline["processes"]
            _need(baseline["owner"] == current["owner"]
                  and opening.keys() == current["processes"].keys() | {"sdk"}
                  and opening["sdk"]["pid"] == sdk.pid
                  and opening["sdk"]["start_ticks"] == sdk.start_ticks
                  and opening["sdk"]["parent_pid"] == owner_pid
                  and opening["sdk"]["network_namespace"] == network_namespace,
                  "owner, SDK or member identity changed on close")
            _need(baseline["listeners"] == current["listeners"]
                  and baseline["connections"] == sorted(map(_connection_record, connections),
                                                        key=lambda row: row["slot"]),
                  "opening socket evidence differs")
            _need(baseline["chitchat_sockets"] == current["chitchat_sockets"],
                  "Chitchat UDP socket identity changed on close")
            for role, record in current["processes"].items():
                previous = opening[role]
                _need(self._stable(record, background=False) == self._stable(previous, background=False)
                      and record["peak_rss_kib"] >= previous["peak_rss_kib"],
                      "member or reactor changed on close")
            return current
        except ProbeError:
            raise
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise ProbeError("invalid opening evidence") from None

    def _observe(self, members, reactors, listeners, owner_pid, namespace, limits,
                 sdk, connections, timer, *, closed=False):
        try:
            members, reactors, connections = tuple(members), tuple(reactors), tuple(connections)
            _need(not closed or sdk is not None, "closing check requires the original SDK process")
            listen, streams, sources = _plans(members, reactors, listeners, owner_pid, namespace,
                                             limits, sdk, connections, timer)
            for attempt in range(_ATTEMPTS):
                try:
                    return self._snapshot(members, reactors, owner_pid, namespace, limits, sdk, timer,
                                          listen, streams, sources, closed)
                except (FileNotFoundError, _RetryObservation) as error:
                    if attempt + 1 == _ATTEMPTS:
                        reason = str(error) if isinstance(error, _RetryObservation) else "proc entry vanished"
                        raise ProbeError(reason) from None
        except ProbeError:
            raise
        except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, OverflowError) as error:
            raise ProbeError(f"incomplete native proc observation ({type(error).__name__})") from None

    @staticmethod
    def _stable(record, *, background=True):
        return dict(pid=record["pid"], parent_pid=record["parent_pid"], start_ticks=record["start_ticks"],
                    network_namespace=record["network_namespace"], executable=record["executable"],
                    cpus=record["cpus"],
                    threads=[{key: value for key, value in item.items() if key != "last_cpu"}
                             for item in record["threads"] if background or item["kind"] != "background"])

    def _snapshot(self, members, reactors, owner_pid, namespace, limits, sdk, timer,
                  listen, streams, sources, closed):
        begin = time.monotonic_ns()
        if closed:
            self._require_reaped(sdk)
        owner_dir = self.proc_root / str(owner_pid)
        owner, owner_sockets = self._owner(owner_dir, owner_pid, namespace)
        specs = {_member_role(slot): (member, reactor, cpu, None) for slot, member, reactor, cpu in
                 zip(_SLOTS, members, reactors, v3.REACTORS, strict=True)}
        if sdk is not None and not closed:
            specs["sdk"] = (sdk, None, None, timer)

        before = {role: self._process(owner_pid, namespace, limits, *args, sdk=(role == "sdk"))
                  for role, args in specs.items()}
        net = owner_dir / "net"
        self._loopback_only(net / "dev")
        tcp = self._tables._tcp(net / "tcp", 8) + self._tables._tcp(net / "tcp6", 32)
        # Linux uses the same address, state and inode columns for TCP and UDP.
        try:
            udp = self._tables._tcp(net / "udp", 8) + self._tables._tcp(net / "udp6", 32)
        except ProbeError:
            raise ProbeError("invalid proc UDP table") from None
        unix = self._tables._unix(net / "unix")
        resources = _fields(self._text(self.proc_root / "meminfo"))
        available, total = _kib(resources, "MemAvailable"), _kib(resources, "MemTotal")
        _need(limits.min_mem_available_kib <= available <= total, "invalid or insufficient available memory")

        processes, ownership = {}, defaultdict(set)
        for role, args in specs.items():
            current, sockets = self._process(owner_pid, namespace, limits, *args, sdk=(role == "sdk"))
            earlier, earlier_sockets = before[role]
            if self._stable(current) != self._stable(earlier) or sockets != earlier_sockets:
                raise _RetryObservation("task or socket roster changed during observation")
            _need(current["peak_rss_kib"] >= earlier["peak_rss_kib"], "process peak RSS decreased")
            current["unix_socket_count"] = len(sockets & unix)
            for inode in sockets:
                ownership[inode].add(role)
            processes[role] = current
        final_owner, final_owner_sockets = self._owner(owner_dir, owner_pid, namespace)
        _need(final_owner == owner, "owner changed during observation")
        tcp_inodes = {row.inode for row in tcp if row.inode}
        if (owner_sockets ^ final_owner_sockets) & tcp_inodes:
            raise _RetryObservation("owner TCP roster changed during observation")
        for inode in final_owner_sockets:
            ownership[inode].add("owner")

        chitchat = self._chitchat(udp, ownership, listen)
        listeners, connections, internal_count = self._network(
            tcp, unix, {row["inode"] for row in chitchat}, ownership, listen, streams, sources, closed)
        if closed:
            self._require_reaped(sdk)
        return dict(owner=owner, processes=processes, listeners=listeners, connections=connections,
                    chitchat_sockets=chitchat, internal_tcp_count=internal_count,
                    mem_available_kib=available, mem_total_kib=total, begin_ns=begin,
                    end_ns=time.monotonic_ns())

    _text = staticmethod(Probe._text)
    _link = staticmethod(Probe._link)

    def _namespace(self, directory, expected):
        identity = re.fullmatch(r"net:\[([1-9][0-9]*)\]", self._link(directory / "ns" / "net"))
        _need(identity and int(identity[1]) == expected, "network namespace differs")
        return int(identity[1])

    def _loopback_only(self, path):
        rows = self._text(path).splitlines()
        _need(len(rows) == 3 and rows[0].split("|", 1)[0].strip() == "Inter-"
              and rows[1].split("|", 1)[0].strip() == "face",
              "expected a loopback-only network namespace")
        interface, _, counters = rows[2].partition(":")
        counters = counters.split()
        _need(interface.strip() == "lo" and len(counters) == 16 and all(map(str.isdecimal, counters)),
              "expected a loopback-only network namespace")

    def _require_reaped(self, sdk):
        try:
            self._text(self.proc_root / str(sdk.pid) / "stat")
        except FileNotFoundError:
            return
        raise ProbeError("SDK PID still exists after close")

    def _sockets(self, directory):
        count = 0
        sockets = set()
        # Keep the scan FD open while reading owner links, even when the owner is this process.
        with os.scandir(directory / "fd") as descriptors:
            for descriptor in descriptors:
                count += 1
                target = self._link(Path(descriptor.path))
                if target.startswith("socket:"):
                    inode = re.fullmatch(r"socket:\[([1-9][0-9]*)\]", target)
                    _need(inode, "invalid proc socket descriptor")
                    sockets.add(int(inode[1]))
        return count, sockets

    def _owner(self, directory, pid, namespace):
        _, ticks = _identity(self._text(directory / "stat"), pid)
        self._namespace(directory, namespace)
        status = _fields(self._text(directory / "status"))
        cpus = _cpus(status.get("Cpus_allowed_list", ""))
        _need(cpus == sorted(v3.BACKGROUND), "owner CPU affinity differs")
        exe = (directory / "exe").stat()
        _, sockets = self._sockets(directory)
        return dict(pid=pid, start_ticks=ticks, cpus=cpus, network_namespace=namespace,
                    executable=[exe.st_dev, exe.st_ino]), sockets

    def _process(self, owner, namespace, limits, spec, reactor, cpu, timer, *, sdk):
        proc = self.proc_root / str(spec.pid)
        parent, ticks = _identity(self._text(proc / "stat"), spec.pid)
        _need(parent == owner and ticks == spec.start_ticks, "process parent or start ticks differ")
        self._namespace(proc, namespace)
        exe = (proc / "exe").stat()
        status = _fields(self._text(proc / "status"))
        cpus = _cpus(status.get("Cpus_allowed_list", ""))
        rss, peak = _kib(status, "VmRSS"), _kib(status, "VmHWM")
        _need(0 < rss <= peak and rss <= limits.max_rss_kib and peak <= limits.max_peak_rss_kib,
              "invalid or excessive process RSS")
        fd_count, sockets = self._sockets(proc)
        _need(0 < fd_count <= limits.max_fds, "invalid or excessive process descriptor count")

        tasks = [self._task(task, spec.pid, namespace, reactor, cpu, timer, sdk)
                 for task in sorted((proc / "task").iterdir(), key=lambda path: int(path.name))]
        if len(tasks) != int(status.get("Threads", "0")):
            raise _RetryObservation("process task count differs from proc status")
        _need(any(item["tid"] == spec.pid and item["start_ticks"] == ticks and item["cpus"] == cpus
                  for item in tasks), "missing or changed process leader task")
        _need(sum(item["kind"] == "reactor" for item in tasks) == int(reactor is not None),
              "missing attested S2 reactor")
        timers = sum(item["kind"] == "timer" for item in tasks)
        _need(timers <= 1 and (timer is None or timers == 1), "missing or duplicate SDK timer")

        return dict(pid=spec.pid, parent_pid=parent, start_ticks=ticks, cpus=cpus,
                    network_namespace=namespace, executable=[exe.st_dev, exe.st_ino],
                    threads=tasks, rss_kib=rss, peak_rss_kib=peak, fd_count=fd_count), sockets

    def _task(self, directory, pid, namespace, reactor, cpu, timer, sdk):
        tid = int(directory.name)
        stat = self._text(directory / "stat")
        _, ticks = _identity(stat, tid)
        last_cpu = int(stat.rsplit(")", 1)[1].split()[36])  # proc stat field 39
        _need(_integer(last_cpu), "invalid task CPU observation")
        self._namespace(directory, namespace)
        status = _fields(self._text(directory / "status"))
        _need(status.get("Tgid") == str(pid), "task belongs to a different process")
        name = self._text(directory / "comm").removesuffix("\n")
        kind, expected = "background", sorted(v3.BACKGROUND)
        if reactor is not None and tid == reactor.tid:
            _need(name == _REACTOR_COMM and ticks == reactor.start_ticks,
                  "attested S2 reactor name or start ticks differ")
            kind, expected = "reactor", [cpu]
        elif sdk and (name == _TIMER_COMM or (timer is not None and tid == timer.tid)):
            _need(name == _TIMER_COMM and (timer is None or (tid, ticks) == (timer.tid, timer.start_ticks)),
                  "SDK timer name or identity differs")
            kind, expected = "timer", [v3.TIMER]
        cpus = _cpus(status.get("Cpus_allowed_list", ""))
        _need(cpus == expected, "native task CPU affinity differs")
        return dict(tid=tid, start_ticks=ticks, kind=kind, cpus=cpus, last_cpu=last_cpu)

    @staticmethod
    def _chitchat(udp, ownership, listen):
        cluster = {endpoint: spec.slot for endpoint, spec in listen.items() if spec.kind == "cluster"}
        found, inodes = {}, set()
        for row in udp:
            slot = cluster.get(row.local)
            any_address = "::" if ":" in row.local[0] else "0.0.0.0"
            _need(slot is not None and slot not in found and row.remote == (any_address, 0)
                  and row.state == "07" and row.inode > 0 and row.inode not in inodes,
                  "unexpected Chitchat UDP address, state or inode")
            _need(ownership.get(row.inode) == {_member_role(slot)}, "Chitchat UDP PID ownership differs")
            found[slot] = row.inode
            inodes.add(row.inode)
        _need(found.keys() == set(_SLOTS), "missing registered Chitchat UDP socket")
        return [dict(slot=slot, inode=found[slot]) for slot in _SLOTS]

    @staticmethod
    def _network(tcp, unix, chitchat_inodes, ownership, listen, streams, sources, closed):
        tcp_inodes = {row.inode for row in tcp if row.inode}
        _need(len(tcp_inodes) == sum(row.inode > 0 for row in tcp)
              and unix.isdisjoint(tcp_inodes | chitchat_inodes) and tcp_inodes.isdisjoint(chitchat_inodes),
              "socket inode reused across proc rows")
        known_sockets = tcp_inodes | unix | chitchat_inodes
        stale = {inode for _, inode in streams.values()} if closed else set()
        _need(stale.isdisjoint(ownership) and stale.isdisjoint(known_sockets),
              "original SDK socket remains after close")
        _need(all(inode in known_sockets or roles == {"owner"} for inode, roles in ownership.items()),
              "unexpected native socket protocol or inode")

        members = {_member_role(slot) for slot in _SLOTS}
        protected = set(listen) | sources
        listen_ports = {address[1] for address in listen}
        hc2_ports = {address[1] for address, spec in listen.items() if spec.kind == "hc2"}
        found_listeners, found_streams, internal = set(), set(), {}
        for row in tcp:
            if row.state == "06" and row.inode == 0:
                continue  # The kernel has no live endpoint to attribute to a PID.
            roles = ownership.get(row.inode, set())
            if (not roles.intersection(members | {"sdk"}) and row.local not in protected
                    and row.remote not in protected and row.local[1] not in listen_ports
                    and row.remote[1] not in listen_ports):
                continue
            key = row.local, row.remote
            spec = listen.get(row.local)
            if row.state == "0A":
                any_address = "::" if ":" in row.local[0] else "0.0.0.0"
                _need(spec is not None and row.remote == (any_address, 0) and row.inode == spec.inode
                      and roles == {_member_role(spec.slot)} and row.local not in found_listeners,
                      "listener address, state, inode or PID ownership differs")
                found_listeners.add(row.local)
            elif key in streams and not closed:
                role, inode = streams[key]
                _need(row.state == "01" and row.inode == inode and roles == {role}
                      and key not in found_streams, "SDK socket state, inode or PID ownership differs")
                found_streams.add(key)
            elif row.local[1] in hc2_ports or row.remote[1] in hc2_ports:
                # FIN processing can outlive close without retaining either file descriptor.
                _need(closed and row.inode == 0 and row.state in _SHUTDOWN,
                      "unexpected HC/2 socket")
            else:
                NativeProbe._internal(row, roles, listen, members, internal)

        _need(found_listeners == listen.keys(), "missing pinned native listener")
        _need(closed or found_streams == streams.keys(), "missing pinned SDK socket endpoint")
        for (local, remote), row in internal.items():
            if row.state == "01":
                peer = internal.get((remote, local))
                if peer is None or peer.state != "01":
                    raise _RetryObservation("missing reciprocal established internal TCP endpoint")
        listeners = [dict(slot=spec.slot, kind=spec.kind, inode=spec.inode) for spec in listen.values()]
        connections = [dict(slot=listen[dest].slot, client_inode=inode, server_inode=streams[(dest, source)][1])
                       for (source, dest), (role, inode) in streams.items() if role == "sdk" and not closed]
        return (sorted(listeners, key=lambda row: (row["slot"], row["kind"])),
                sorted(connections, key=lambda row: row["slot"]),
                sum(row.inode > 0 for row in internal.values()))

    @staticmethod
    def _internal(row, roles, listen, members, internal):
        local, remote = listen.get(row.local), listen.get(row.remote)
        _need((local is None) != (remote is None), "unexpected TCP endpoints outside the listener plan")
        target = local or remote
        client = row.remote if local else row.local
        _need(target.kind in {"admin", "cluster"} and client[1] > 0
              and ipaddress.ip_address(client[0]).is_loopback and row.state in _INTERNAL_STATES,
              "unexpected internal TCP endpoint or state")
        if row.inode:
            allowed = {_member_role(local.slot)} if local else members
            if local is None and target.kind == "admin":
                allowed = allowed | {"owner", "sdk"}
            if not roles:
                raise _RetryObservation("internal TCP socket lacks PID ownership")
            _need(len(roles) == 1 and roles <= allowed, "internal TCP PID ownership differs")
        elif row.state == "01":
            raise _RetryObservation("established internal TCP socket lacks a live descriptor")
        else:
            _need(row.state in _ORPHAN_STATES, "unexpected orphaned internal TCP state")
        key = row.local, row.remote
        _need(key not in internal, "duplicate internal TCP endpoint")
        internal[key] = row
