"""Read-only Linux observations for the inert RV7 P3 fixture."""

import ipaddress
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


class ProbeError(ValueError):
    """Required process, socket or resource evidence is missing or changed."""


@dataclass(frozen=True)
class ProcessSpec:
    pid: int
    cpus: tuple[int, ...]
    reactor_names: tuple[str, ...] = ()
    parent_pid: int | None = None
    extra_listeners: tuple[tuple[str, int], ...] = ()
    unix_socket_count: int = 0


@dataclass(frozen=True)
class ConnectionSpec:
    client_role: str
    server_role: str
    client_endpoint: tuple[str, int]
    server_endpoint: tuple[str, int]


@dataclass(frozen=True)
class Limits:
    max_rss_kib: int
    max_peak_rss_kib: int
    max_fds: int
    min_mem_available_kib: int


@dataclass(frozen=True)
class _TcpRow:
    local: tuple[str, int]
    remote: tuple[str, int]
    state: str
    inode: int


def _need(condition, reason):
    if not condition:
        raise ProbeError(reason)


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _cpus(value):
    cpus = []
    for token in value.split(","):
        _need(re.fullmatch(r"[0-9]+(?:-[0-9]+)?", token), "invalid CPU list")
        first, _, last = token.partition("-")
        start, end = int(first), int(last or first)
        _need(start <= end and (not cpus or start > cpus[-1]), "invalid CPU list")
        cpus.extend(range(start, end + 1))
    return cpus


def _fields(text):
    return dict((key, value.strip()) for key, _, value in
                (line.partition(":") for line in text.splitlines()))


def _kib(fields, key):
    value = fields.get(key, "")
    _need(re.fullmatch(r"[0-9]+\s+kB", value), f"missing or invalid {key}")
    return int(value.split()[0])


def _identity(text, expected_pid):
    prefix, end, tail = text.rpartition(")")
    _need(end and prefix.startswith(f"{expected_pid} ("), "process PID mismatch")
    fields = tail.split()
    _need(len(fields) >= 20 and fields[0] not in {"X", "x", "Z"},
          "process or task is not live")
    start_ticks = int(fields[19])
    _need(start_ticks > 0, "missing process start ticks")
    return int(fields[1]), start_ticks


def _endpoint(endpoint):
    host, port = endpoint
    address = ipaddress.ip_address(host)
    _need(address.is_loopback and type(host) is str and "%" not in host
          and _integer(port, 1) and port <= 65535, "invalid fixture TCP endpoint")
    return str(address), port


def _tcp_endpoint(value, width):
    host, port = value.split(":")
    _need(len(host) == width and re.fullmatch(r"[0-9A-Fa-f]+", host)
          and re.fullmatch(r"[0-9A-Fa-f]{4}", port), "invalid proc TCP endpoint")
    # Linux displays each address word in native byte order, including tcp6.
    address = b"".join(int(host[at:at + 8], 16).to_bytes(4, sys.byteorder)
                       for at in range(0, width, 8))
    return str(ipaddress.ip_address(address)), int(port, 16)


class Probe:
    def __init__(self, proc_root=Path("/proc")):
        self.proc_root = Path(proc_root)

    def capture(self, processes, connections, *, limits):
        """Check observations against specs and return JSON-safe evidence."""
        try:
            return self._capture(processes, tuple(connections), limits)
        except ProbeError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ProbeError(f"incomplete proc observation ({type(error).__name__})") from None

    def verify(self, baseline, processes, connections, *, limits):
        """Repeat observation and require the same process, task and socket identities."""
        current = self.capture(processes, connections, limits=limits)
        _need(current["processes"].keys() == baseline["processes"].keys(),
              "process roster changed")
        for role, record in current["processes"].items():
            previous = baseline["processes"][role]
            _need(self._stable_process(record) == self._stable_process(previous),
                  "process or task identity changed")
            _need(record["peak_rss_kib"] >= previous["peak_rss_kib"],
                  "process peak RSS decreased")
        _need(current["connections"] == baseline["connections"]
              and current["listeners"] == baseline["listeners"], "TCP socket identity changed")
        return current

    @staticmethod
    def _stable_process(record):
        return {key: value for key, value in record.items()
                if key not in {"rss_kib", "peak_rss_kib", "fd_count"}}

    def _capture(self, processes, connections, limits):
        bounds = (limits.max_rss_kib, limits.max_peak_rss_kib, limits.max_fds,
                  limits.min_mem_available_kib)
        _need(processes and all(_integer(bound, 1) for bound in bounds),
              "invalid probe limits or roster")
        pids = set()
        for role, spec in processes.items():
            _need(isinstance(role, str) and re.fullmatch(r"[A-Za-z0-9_-]+", role)
                  and _integer(spec.pid, 1) and spec.pid not in pids
                  and spec.cpus and all(_integer(cpu) for cpu in spec.cpus)
                  and len(set(spec.cpus)) == len(spec.cpus)
                  and _integer(spec.unix_socket_count)
                  and (spec.parent_pid is None or _integer(spec.parent_pid, 1)),
                  "invalid or repeated process specification")
            pids.add(spec.pid)

        before = {role: self._process(spec, limits) for role, spec in processes.items()}
        namespaces = {record["network_namespace"] for record, _ in before.values()}
        _need(len(namespaces) == 1, "process network namespaces differ")
        net = self.proc_root / str(next(iter(processes.values())).pid) / "net"
        tcp = self._tcp(net / "tcp", 8) + self._tcp(net / "tcp6", 32)
        unix = self._unix(net / "unix") if any(spec.unix_socket_count for spec in processes.values()) else set()
        links, listeners = self._network(processes, connections, before, tcp, unix)
        after = {}
        for role, spec in processes.items():
            record, sockets = self._process(spec, limits)
            earlier, earlier_sockets = before[role]
            _need(self._stable_process(record) == self._stable_process(earlier)
                  and sockets == earlier_sockets and record["peak_rss_kib"] >= earlier["peak_rss_kib"],
                  "process, task or socket changed during observation")
            after[role] = record

        memory = _fields(self._text(self.proc_root / "meminfo"))
        available, total = _kib(memory, "MemAvailable"), _kib(memory, "MemTotal")
        _need(available <= total and available >= limits.min_mem_available_kib,
              "available memory below limit or inconsistent")
        return dict(processes=after, connections=links, listeners=listeners,
                    mem_available_kib=available, mem_total_kib=total)

    @staticmethod
    def _text(path):
        return path.read_text(encoding="utf-8", errors="surrogateescape")

    @staticmethod
    def _link(path):
        return os.readlink(path)

    def _process(self, spec, limits):
        proc = self.proc_root / str(spec.pid)
        parent, ticks = _identity(self._text(proc / "stat"), spec.pid)
        expected_parent = os.getpid() if spec.parent_pid is None else spec.parent_pid
        _need(parent == expected_parent, "process parent differs")
        ns = re.fullmatch(r"net:\[([1-9][0-9]*)\]", self._link(proc / "ns" / "net"))
        _need(ns, "missing network namespace identity")
        exe = (proc / "exe").stat()
        cpus = sorted(spec.cpus)
        status = _fields(self._text(proc / "status"))
        _need(_cpus(status.get("Cpus_allowed_list", "")) == cpus, "process CPU affinity differs")
        rss, peak = _kib(status, "VmRSS"), _kib(status, "VmHWM")
        _need(0 < rss <= peak, "invalid RSS or peak RSS")
        _need(rss <= limits.max_rss_kib, "process RSS above limit")
        _need(peak <= limits.max_peak_rss_kib, "process peak RSS above limit")

        threads = []
        for task in sorted((proc / "task").iterdir(), key=lambda path: int(path.name)):
            tid = int(task.name)
            _, start = _identity(self._text(task / "stat"), tid)
            name = self._text(task / "comm").removesuffix("\n")
            task_status = _fields(self._text(task / "status"))
            _need(task_status.get("Tgid") == str(spec.pid)
                  and _cpus(task_status.get("Cpus_allowed_list", "")) == cpus,
                  "task group or CPU affinity differs")
            threads.append(dict(tid=tid, start_ticks=start, name=name, cpus=cpus))
        _need(any(thread["tid"] == spec.pid and thread["start_ticks"] == ticks for thread in threads)
              and len(threads) == int(status.get("Threads", "0")), "missing or changed task roster")
        _need(not spec.reactor_names
              or Counter(thread["name"] for thread in threads) == Counter(spec.reactor_names),
              "reactor name or task roster differs")

        descriptors = list((proc / "fd").iterdir())
        _need(len(descriptors) <= limits.max_fds, "process descriptor count above limit")
        sockets = Counter()
        for fd in descriptors:
            target = self._link(fd)
            if target.startswith("socket:"):
                socket = re.fullmatch(r"socket:\[([1-9][0-9]*)\]", target)
                _need(socket, "invalid socket descriptor")
                sockets[int(socket[1])] += 1
        record = dict(pid=spec.pid, parent_pid=parent, start_ticks=ticks, cpus=cpus,
                      network_namespace=int(ns[1]), executable=[exe.st_dev, exe.st_ino],
                      threads=threads, rss_kib=rss, peak_rss_kib=peak, fd_count=len(descriptors),
                      unix_socket_count=spec.unix_socket_count)
        return record, sockets

    def _tcp(self, path, width):
        header, *lines = self._text(path).splitlines()
        keys = header.split()
        _need(len(keys) >= 4 and keys[:2] == ["sl", "local_address"]
              and keys[2] in {"rem_address", "remote_address"} and keys[3] == "st",
              "invalid proc TCP table header")
        rows = []
        for line in lines:
            fields = line.split()
            _need(len(fields) >= 10 and re.fullmatch(r"[0-9A-F]{2}", fields[3])
                  and fields[9].isdecimal(), "invalid proc TCP row")
            rows.append(_TcpRow(_tcp_endpoint(fields[1], width), _tcp_endpoint(fields[2], width),
                                fields[3], int(fields[9])))
        return rows

    def _unix(self, path):
        header, *lines = self._text(path).splitlines()
        _need("Inode" in header.split(), "invalid proc UNIX table header")
        inodes = set()
        for line in lines:
            fields = line.split(maxsplit=7)
            _need(len(fields) >= 7 and fields[6].isdecimal(), "invalid proc UNIX row")
            inodes.add(int(fields[6]))
        return inodes

    @staticmethod
    def _network(processes, connections, observations, tcp, unix):
        owned = {role: Counter() for role in processes}
        listen_plan = {}
        for role, spec in processes.items():
            for raw in spec.extra_listeners:
                address = _endpoint(raw)
                _need(address not in listen_plan, "duplicate listener specification")
                listen_plan[address] = role

        protected = set(listen_plan)
        planned = {}
        for conn in connections:
            client, server = conn.client_role, conn.server_role
            _need(client in owned and server in owned and client != server, "invalid TCP roles")
            source, dest = _endpoint(conn.client_endpoint), _endpoint(conn.server_endpoint)
            _need(source != dest and source not in protected and dest not in protected,
                  "duplicate TCP specification")
            protected.update((source, dest))
            listen_plan[dest] = server
            planned[(source, dest, "01")] = client
            planned[(dest, source, "01")] = server
        for address, role in listen_plan.items():
            any_address = "::" if ":" in address[0] else "0.0.0.0"
            planned[(address, (any_address, 0), "0A")] = role

        found = {}
        listen_ports = {address[1] for address in listen_plan}
        for row in tcp:
            # TIME_WAIT rows have no live socket or owning descriptor.
            if row.state == "06" and row.inode == 0:
                continue
            wildcard = row.local[0] in {"0.0.0.0", "::"} and row.local[1] in listen_ports
            if row.local not in protected and row.remote not in protected and not wildcard:
                continue
            key = row.local, row.remote, row.state
            _need(key in planned and key not in found and row.inode > 0,
                  "foreign, extra or non-established TCP socket")
            role = planned[key]
            found[key] = row.inode
            owned[role][row.inode] += 1
        _need(found.keys() == planned.keys(), "missing established TCP peer or listener")
        _need(len(set(found.values())) == len(found), "TCP inode reused across endpoints")

        for role, (_, sockets) in observations.items():
            unix_sockets = Counter({inode: count for inode, count in sockets.items() if inode in unix})
            _need(sum(unix_sockets.values()) == processes[role].unix_socket_count,
                  "unexpected UNIX socket count")
            _need(owned[role] + unix_sockets == sockets, "wrong TCP PID ownership or extra socket")

        links, listeners = [], []
        ordinal = Counter()
        for (local, remote, state), role in planned.items():
            if state == "0A":
                listeners.append(dict(role=role, ordinal=ordinal[role], inode=found[(local, remote, state)]))
                ordinal[role] += 1
        for conn in connections:
            source, dest = _endpoint(conn.client_endpoint), _endpoint(conn.server_endpoint)
            links.append(dict(client_role=conn.client_role, server_role=conn.server_role,
                              client_inode=found[(source, dest, "01")],
                              server_inode=found[(dest, source, "01")]))
        return (sorted(links, key=lambda row: (row["client_role"], row["server_role"], row["client_inode"])),
                sorted(listeners, key=lambda row: (row["role"], row["ordinal"])))
