"""Inert Linux peers for the fixed V2 pipeline integration test."""

import argparse
from contextlib import ExitStack
import ctypes
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import select
import signal
import socket
import sys
import time

import rv7_v3 as v3
import rv7_observer as counters
from read_grid import addr, canonical, need, read
from test_rv7_p3_pipeline import admin_body, bind_export, simulate_worker


START_TIMEOUT = 10
ACK_TIMEOUT_NS = 2_000_000_000
LOOPBACK = "127.0.0.1"
PR_SET_PDEATHSIG = 1


def peer_root():
    need(sys.platform == "linux", "inert peers require Linux")
    env = os.environ
    owner = int(env["RV7_OWNER_PID"])
    need(owner > 1 and os.getppid() == owner, "unexpected peer parent")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    need(os.getppid() == owner, "peer parent exited during setup")
    original = int(env["RV7_PARENT_NETNS"])
    current = Path("/proc/self/ns/net").stat().st_ino
    need(original > 0 and current != original and current == Path(f"/proc/{owner}/ns/net").stat().st_ino,
         "peer requires the owner's isolated network namespace")
    interfaces = Path("/proc/self/net/dev").read_text(encoding="ascii").splitlines()[2:]
    need([line.partition(":")[0].strip() for line in interfaces] == ["lo"],
         "peer requires a loopback-only network namespace")
    root = Path(env["OD7_RV7_V3_ROOT"])
    need(root.is_absolute() and root.resolve(strict=True) == root and (root / "private/s2").is_dir(),
         "need an existing absolute run directory")
    return root


def set_placement(name, cpu):
    Path("/proc/self/comm").write_text(name, encoding="ascii")
    os.sched_setaffinity(0, {cpu})
    need(os.sched_getaffinity(0) == {cpu}, "peer affinity differs from the requested CPU")


def publish_receipt(path, value):
    pending = path.with_name("." + path.name)
    with pending.open("xb") as output:
        output.write(canonical(value) + b"\n")
    try:
        os.link(pending, path)
    finally:
        pending.unlink()


def socket_row(descriptor, *, listening=False):
    def endpoint(pair):
        return f"{pair[0]}:{pair[1]}"

    return dict(inode=os.fstat(descriptor.fileno()).st_ino, local=endpoint(descriptor.getsockname()),
                remote="0.0.0.0:0" if listening else endpoint(descriptor.getpeername()),
                state="0A" if listening else "01")


def listen(stack, port):
    descriptor = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
    descriptor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    descriptor.bind((LOOPBACK, port))
    descriptor.listen(1)
    return descriptor


class AdminHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        if self.path == counters.CLIENT_PATH:
            if any(self.headers.get_all(key) != [value] for key, value in counters.READ_HEADERS.items()):
                self.send_error(403)
                return
            data = admin_body(None, server.mode, server.slot, clients=server.clients).encode("ascii")
            content_type = "application/json"
        elif self.path == "/metrics":
            try:
                state = read(server.state_path)
            except ValueError:
                self.send_error(503)
                return
            data = admin_body(state, server.mode, server.slot).encode("ascii")
            content_type = "text/plain; version=0.0.4"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


class AdminServer(HTTPServer):
    timeout = 0

    def __init__(self, port, root, mode, slot):
        self.state_path = root / "private/admin.json"
        self.mode = mode
        self.slot = slot
        self.clients = dict.fromkeys(counters.CLIENT_FIELDS, 0)
        super().__init__((LOOPBACK, port), AdminHandler)

    def get_request(self):
        channel, address = super().get_request()
        channel.settimeout(0.25)
        return channel, address


def member(root, slot):
    env = os.environ
    mode = env.get("OD7_RV7_V3_COMPARISON", env.get("HC_OD7_P3_MODE"))
    need(mode in ("p3", "sequential") and read(root / "comparison.json")["mode"] == mode,
         "peer mode differs from comparison")
    set_placement("hydracache-grid", v3.REACTORS[slot])
    identity = dict(pid=os.getpid(), tid=os.getpid(), slot=slot)
    private = root / "private"
    with ExitStack() as stack:
        cluster = listen(stack, v3.PORTS[slot])
        admin = stack.enter_context(AdminServer(v3.PORTS[slot + 6], root, mode, slot))
        hc2 = listen(stack, v3.PORTS[slot + 9])
        listeners = (cluster, admin.socket, hc2)
        publish_receipt(private / f"s2/grid-{slot}.json", identity)
        publish_receipt(private / f"ready-{slot}.json", dict(
            identity, listeners=[socket_row(fd, listening=True) for fd in listeners]))
        connection = None
        accepted = False
        while True:
            readable, _, _ = select.select((*listeners, connection) if connection else listeners, [], [])
            if connection is not None and connection in readable:
                need(connection.recv(1) == b"", "inert HC/2 peer sent data")
                connection.close()
                connection = None
                admin.clients = counters.CLOSED
            if cluster in readable:
                cluster.accept()[0].close()
            if hc2 in readable:
                channel, _ = hc2.accept()
                if accepted:
                    channel.close()
                else:
                    connection = stack.enter_context(channel)
                    accepted = True
                    admin.clients = counters.OPEN
                    publish_receipt(private / f"accepted-{slot}.json", dict(
                        identity, connection_socket=socket_row(connection)))
            if admin.socket in readable:
                admin.handle_request()


def await_receipts(private, kind, pids, deadline):
    receipts = []
    for slot, pid in enumerate(pids):
        path = private / f"{kind}-{slot}.json"
        while not path.exists():
            need(time.monotonic() < deadline, f"timeout waiting for {path.name}")
            time.sleep(0.01)
        row = read(path)
        need((row["pid"], row["tid"], row["slot"]) == (pid, pid, slot), f"wrong peer in {path.name}")
        receipts.append(row)
    return receipts


def bind_registered_export(root, archive, run_id, registration_sha, pids, ready, accepted, connections):
    registration = read(root / "private/r9-registration.json")
    need(registration["id"] == run_id and hashlib.sha256(canonical(registration)).hexdigest() == registration_sha,
         "inert worker received a different native registration")
    need((root / "build.txt").is_file(), "missing native build receipt")

    def rebind(grid):
        grid.update(not_before_unix_ms=registration["not_before_unix_ms"],
                    expires_unix_ms=registration["expires_unix_ms"],
                    build_sha256=bytes(registration["build_sha256"]).hex())
        for slot, (entry, native, listening, established, connection) in enumerate(zip(
                grid["members"], registration["members"], ready, accepted, connections, strict=True)):
            server = established["connection_socket"]
            client = socket_row(connection)
            need(server["local"] == client["remote"] == addr(v3.PORTS[slot + 9])
                 and server["remote"] == client["local"] and server["state"] == "01",
                 "inert HC/2 socket receipts do not form a connection")
            entry.update(node_id=native["node_id"], generation=native["generation"], cluster_addr=native["address"],
                         tls_name=native["tls_name"], tls_leaf_sha256=bytes(native["leaf_sha256"]).hex(),
                         sockets=[*listening["listeners"], server], hc2_connections=1,
                         connection_socket=server, connection_client_socket=client)

    return bind_export(root, archive, run_id, registration_sha, pids, rebind=rebind)


def receive_ack(channel, event, sent_ns, journal):
    deadline = sent_ns + ACK_TIMEOUT_NS
    previous_timeout = channel.gettimeout()
    reply = b""
    ack_ns = None
    try:
        while len(reply) < len(b"OK\n"):
            remaining = deadline - time.monotonic_ns()
            if remaining <= 0:
                raise TimeoutError
            channel.settimeout(remaining / 1_000_000_000)
            block = channel.recv(len(b"OK\n") - len(reply))
            if not block:
                break
            reply += block
        if reply == b"OK\n":
            received = time.monotonic_ns()
            if received >= deadline:
                raise TimeoutError
            ack_ns = received
    except TimeoutError:
        print(f"timed out waiting for {event['event']} ACK", file=sys.stderr, flush=True)
    finally:
        channel.settimeout(previous_timeout)
        journal.write(canonical(dict(event=event["event"], sent_ns=sent_ns, ack_ns=ack_ns,
                                     ok=ack_ns is not None)) + b"\n")
        journal.flush()
    return ack_ns is not None


def worker(root):
    env = os.environ
    need(env["RV7_TEST_FAULT"] in ("", "ack"), "unsupported inert worker fault")
    need(env["OD7_RV7_V3_TIMER_CPU"] == str(v3.TIMER), "wrong inert timer CPU")
    set_placement("p3-timer", v3.TIMER)
    pids = tuple(map(int, env["OD7_RV7_V3_MEMBER_PIDS"].split(",")))
    need(len(pids) == len(set(pids)) == 3 and all(pid > 1 for pid in pids), "invalid peer PIDs")
    private = root / "private"

    with ExitStack() as stack:
        ready = await_receipts(private, "ready", pids, time.monotonic() + START_TIMEOUT)
        connections = []
        for slot in range(3):
            descriptor = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            descriptor.settimeout(START_TIMEOUT)
            descriptor.connect((LOOPBACK, v3.PORTS[slot + 9]))
            connections.append(descriptor)
        accepted = await_receipts(private, "accepted", pids, time.monotonic() + START_TIMEOUT)
        journal = stack.enter_context((private / "acks.jsonl").open("xb"))

        def bind(directory, archive, run_id, registration_sha, member_pids):
            return bind_registered_export(directory, archive, run_id, registration_sha, member_pids,
                                          ready, accepted, connections)

        def acknowledge(channel, event, sent_ns):
            return receive_ack(channel, event, sent_ns, journal)

        simulate_worker(bind=bind, acknowledge=acknowledge)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="role", required=True)
    commands.add_parser("member").add_argument("slot", type=int, choices=range(3))
    commands.add_parser("worker")
    args = parser.parse_args()
    os.umask(0o077)
    root = peer_root()
    if args.role == "member":
        member(root, args.slot)
    else:
        worker(root)


if __name__ == "__main__":
    main()
