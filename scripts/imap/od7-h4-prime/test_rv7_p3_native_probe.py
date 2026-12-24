"""Synthetic proc fixtures for native V3 admission. No services are launched."""

import ipaddress
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import rv7_v3 as v3
from rv7_p3_native_probe import (Limits, ListenerSpec, NativeProbe, ProbeError, ProcessIdentity,
                                 ReactorIdentity, SdkConnection, TimerIdentity)


IPV4, IPV6 = "127.0.0.19", "::1"
OWNER, NAMESPACE = 50, 619
LIMITS = Limits(max_rss_kib=100, max_peak_rss_kib=120, max_fds=20, min_mem_available_kib=200)
TCP_HEADER = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
UNIX_HEADER = "Num RefCount Protocol Flags Type St Inode Path\n"
DEV = "Inter-| Receive | Transmit\n face | bytes | bytes\n lo: " + "0 " * 16 + "\n"


def stat(pid, parent, start, cpu, state="S"):
    fields = [state, str(parent)] + ["0"] * 35
    fields[19], fields[36] = str(start), str(cpu)
    return f"{pid} (task ) with spaces) " + " ".join(fields) + "\n"


def endpoint(address):
    host, port = address
    packed = ipaddress.ip_address(host).packed
    return "".join(f"{int.from_bytes(packed[i:i + 4], sys.byteorder):08X}"
                   for i in range(0, len(packed), 4)) + f":{port:04X}"


class ProcFixture(NativeProbe):
    def __init__(self, path):
        super().__init__(path)
        self.links = {}
        self.rows = {}
        self.udp_rows = {}
        self.fds = {}
        self.members = [ProcessIdentity(100 + slot, 600 + slot) for slot in range(3)]
        self.reactors = [ReactorIdentity(200 + slot, 700 + slot) for slot in range(3)]
        self.sdk = ProcessIdentity(400, 900)
        self.timer = TimerIdentity(401, 903)
        self.listeners, self.connections = [], []
        self.process(ProcessIdentity(OWNER, 500), 1)
        for slot, member in enumerate(self.members):
            self.process(member, OWNER, workers=2)
            reactor = self.reactors[slot]
            self.task(member, reactor.tid, reactor.start_ticks, "hydracache-grid",
                      [v3.REACTORS[slot]], last_cpu=5)
            self.task(member, member.pid + 1000, member.start_ticks + 10, "raft-worker",
                      sorted(v3.BACKGROUND))
            for ordinal, kind in enumerate(("admin", "cluster", "hc2")):
                host = IPV6 if kind == "cluster" and slot == 1 else IPV4
                address = host, 25000 + slot * 10 + ordinal
                inode = 10000 + slot * 10 + ordinal
                self.listeners.append(ListenerSpec(slot, kind, address, inode))
                self.rows[inode] = address, ("::" if host == IPV6 else "0.0.0.0", 0), "0A"
                self.fd(member.pid, inode)
                if kind == "cluster":
                    udp_inode = 60000 + slot
                    self.udp_rows[udp_inode] = address, self.rows[inode][1], "07"
                    self.fd(member.pid, udp_inode)
        self.process(self.sdk, OWNER, workers=2)
        self.task(self.sdk, self.timer.tid, self.timer.start_ticks, "od7-absolute-pa", [v3.TIMER])
        self.task(self.sdk, 402, 904, "tokio-runtime-w", sorted(v3.BACKGROUND))
        for slot, member in enumerate(self.members):
            dest = self.listener(slot, "hc2").endpoint
            source = IPV4, 45000 + slot
            client_inode, server_inode = 20000 + slot, 21000 + slot
            self.connections.append(SdkConnection(slot, source, dest, client_inode, server_inode))
            self.pair(source, dest, client_inode, server_inode, self.sdk.pid, member.pid)
        # A local cluster exchange, an admin keepalive from the SDK and an owner health call.
        self.pair((IPV6, 45556), self.listener(1, "cluster").endpoint, 22401, 22402, 100, 101)
        self.pair((IPV4, 45557), self.listener(0, "admin").endpoint, 22403, 22404, 400, 100)
        self.pair((IPV4, 45558), self.listener(2, "admin").endpoint, 22405, 22406, OWNER, 102)
        for process, inode in ((100, 70004), (400, 70006)):
            self.fd(process, inode)
        self.write(f"{OWNER}/net/unix", UNIX_HEADER +
                   "00000000: 00000002 00000000 00000000 0001 03 70004\n"
                   "00000001: 00000002 00000000 00000000 0001 03 70006 /private/runtime.sock\n")
        self.write(f"{OWNER}/net/dev", DEV)
        self.write("meminfo", "MemTotal: 500 kB\nMemAvailable: 250 kB\n")

    def write(self, name, data):
        path = self.proc_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="ascii")

    def _link(self, path):
        return self.links[path]

    def process(self, process, parent, *, workers=0):
        base = str(process.pid)
        self.write(f"{base}/stat", stat(process.pid, parent, process.start_ticks, 5))
        self.status(process.pid, 1 + workers)
        self.task(process, process.pid, process.start_ticks, "runtime", sorted(v3.BACKGROUND))
        self.links[self.proc_root / base / "ns/net"] = f"net:[{NAMESPACE}]"
        self.write(f"{base}/exe", "fixture")
        self.write(f"{base}/fd/0", "")
        self.links[self.proc_root / base / "fd/0"] = "pipe:[808]"

    def status(self, pid, threads, rss=65, peak=80):
        self.write(f"{pid}/status", f"Cpus_allowed_list: 0,5-7\nThreads: {threads}\n"
                   f"VmRSS: {rss} kB\nVmHWM: {peak} kB\n")

    def task(self, process, tid, ticks, name, cpus, last_cpu=None):
        base = f"{process.pid}/task/{tid}"
        mask = ",".join(map(str, cpus))
        self.write(f"{base}/stat", stat(tid, OWNER, ticks, cpus[0] if last_cpu is None else last_cpu))
        self.write(f"{base}/status", f"Tgid: {process.pid}\nCpus_allowed_list: {mask}\n")
        self.write(f"{base}/comm", name + "\n")
        self.links[self.proc_root / base / "ns/net"] = f"net:[{NAMESPACE}]"

    def fd(self, pid, inode):
        name = f"{pid}/fd/{inode}"
        self.write(name, "")
        path = self.proc_root / name
        self.links[path] = f"socket:[{inode}]"
        self.fds[(pid, inode)] = path

    def pair(self, source, dest, client_inode, server_inode, client_pid, server_pid):
        self.rows[client_inode] = source, dest, "01"
        self.rows[server_inode] = dest, source, "01"
        self.fd(client_pid, client_inode)
        self.fd(server_pid, server_inode)

    def listener(self, slot, kind):
        return next(spec for spec in self.listeners if (spec.slot, spec.kind) == (slot, kind))

    def tables(self):
        for protocol, rows in (("tcp", self.rows), ("udp", self.udp_rows)):
            v4, v6 = [TCP_HEADER], [TCP_HEADER]
            for inode, (local, remote, state) in rows.items():
                table = v6 if ":" in local[0] else v4
                table.append(f"1: {endpoint(local)} {endpoint(remote)} {state} 0:0 00:0 0 1000 0 {inode}\n")
            self.write(f"{OWNER}/net/{protocol}", "".join(v4))
            self.write(f"{OWNER}/net/{protocol}6", "".join(v6))

    def observe(self, **overrides):
        self.tables()
        args = dict(owner_pid=OWNER, network_namespace=NAMESPACE, limits=LIMITS, sdk=self.sdk,
                    connections=self.connections)
        return self.capture(self.members, self.reactors, self.listeners, **(args | overrides))

    def remove_sdk(self):
        (self.proc_root / str(self.sdk.pid) / "stat").unlink()
        for slot, conn in enumerate(self.connections):
            del self.rows[conn.client_inode], self.rows[conn.server_inode]
            self.fds[(self.members[slot].pid, conn.server_inode)].unlink()
        del self.rows[22403], self.rows[22404]
        self.fds[(100, 22404)].unlink()
        self.rows[0] = self.connections[0].client_endpoint, self.connections[0].server_endpoint, "06"

    def closed(self, baseline):
        self.tables()
        return self.verify_closed(baseline, self.members, self.reactors, self.listeners,
                                  owner_pid=OWNER, network_namespace=NAMESPACE, limits=LIMITS,
                                  sdk=self.sdk, connections=self.connections)


class NativeProbeTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.proc = ProcFixture(Path(root))

    def test_native_multithreaded_runtime_and_private_report(self):
        proof = self.proc.observe(timer=self.proc.timer)
        self.assertEqual(len(proof["listeners"]), 9)
        self.assertEqual(len(proof["connections"]), 3)
        self.assertEqual(proof["chitchat_sockets"], [dict(slot=slot, inode=60000 + slot) for slot in range(3)])
        self.assertEqual(proof["internal_tcp_count"], 6)
        self.assertEqual(proof["processes"]["member0"]["unix_socket_count"], 1)
        for slot in range(3):
            tasks = proof["processes"][f"member{slot}"]["threads"]
            self.assertEqual([task["kind"] for task in tasks], ["background", "reactor", "background"])
            self.assertEqual(tasks[1]["cpus"], [v3.REACTORS[slot]])
            self.assertEqual(tasks[1]["last_cpu"], 5)
        sdk_tasks = proof["processes"]["sdk"]["threads"]
        self.assertEqual([task["kind"] for task in sdk_tasks], ["background", "timer", "background"])
        artifact = json.dumps(proof)
        for secret in (IPV4, IPV6, "runtime.sock", "endpoint", "45557"):
            self.assertNotIn(secret, artifact)

    def test_wrong_parent_and_reused_pid(self):
        self.proc.write("100/stat", stat(100, 51, 600, 5))
        with self.assertRaisesRegex(ProbeError, "parent or start ticks"):
            self.proc.observe()
        self.proc.write("100/stat", stat(100, OWNER, 601, 5))
        with self.assertRaisesRegex(ProbeError, "parent or start ticks"):
            self.proc.observe()

    def test_task_namespace_and_background_mask(self):
        path = self.proc.proc_root / "100/task/1100/ns/net"
        self.proc.links[path] = "net:[999]"
        with self.assertRaisesRegex(ProbeError, "network namespace differs"):
            self.proc.observe()
        self.proc.links[path] = f"net:[{NAMESPACE}]"
        self.proc.write("100/task/1100/status", "Tgid: 100\nCpus_allowed_list: 1\n")
        with self.assertRaisesRegex(ProbeError, "task CPU affinity"):
            self.proc.observe()

    def test_s2_must_name_and_pin_the_attested_thread(self):
        self.proc.write("100/task/1100/comm", "hydracache-grid\n")
        self.proc.reactors[0] = ReactorIdentity(1100, 610)
        with self.assertRaisesRegex(ProbeError, "task CPU affinity"):
            self.proc.observe()
        self.proc.reactors[0] = ReactorIdentity(200, 701)
        with self.assertRaisesRegex(ProbeError, "reactor name or start ticks"):
            self.proc.observe()

    def test_timer_is_optional_but_pinned_when_present(self):
        with self.assertRaisesRegex(ProbeError, "timer name or identity"):
            self.proc.observe(timer=TimerIdentity(401, 999))
        self.proc.task(self.proc.sdk, 401, 903, "tokio-runtime-w", sorted(v3.BACKGROUND))
        self.assertFalse(any(row["kind"] == "timer"
                             for row in self.proc.observe()["processes"]["sdk"]["threads"]))

    def test_non_loopback_interface_is_refused(self):
        self.proc.write(f"{OWNER}/net/dev", DEV + " eth0: " + "0 " * 16 + "\n")
        with self.assertRaisesRegex(ProbeError, "loopback-only"):
            self.proc.observe()

    def test_only_exact_grid_listener_address_and_owner_pass(self):
        listener = self.proc.listener(0, "cluster")
        _, remote, state = self.proc.rows[listener.inode]
        self.proc.rows[listener.inode] = ("0.0.0.0", listener.endpoint[1]), remote, state
        with self.assertRaisesRegex(ProbeError, "listener address"):
            self.proc.observe()
        self.proc.rows[listener.inode] = listener.endpoint, remote, state
        self.proc.fd(102, listener.inode)
        with self.assertRaisesRegex(ProbeError, "listener.*PID ownership"):
            self.proc.observe()

    def test_both_sdk_endpoints_must_be_owned_by_the_right_pid(self):
        connection = self.proc.connections[0]
        self.proc.fd(102, connection.server_inode)
        with self.assertRaisesRegex(ProbeError, "SDK socket.*PID ownership"):
            self.proc.observe()
        self.proc.fds[(102, connection.server_inode)].unlink()
        self.proc.fds[(400, connection.client_inode)].unlink()
        self.proc.fd(100, connection.client_inode)
        with self.assertRaisesRegex(ProbeError, "SDK socket.*PID ownership"):
            self.proc.observe()

    def test_extra_hc2_and_wrong_internal_ownership_are_refused(self):
        self.proc.pair((IPV4, 45599), self.proc.listener(0, "hc2").endpoint, 22409, 22410, 400, 100)
        with self.assertRaisesRegex(ProbeError, "unexpected HC/2"):
            self.proc.observe()
        del self.proc.rows[22409], self.proc.rows[22410]
        self.proc.fds[(400, 22409)].unlink()
        self.proc.fds[(100, 22410)].unlink()
        self.proc.fds[(100, 22401)].unlink()
        self.proc.fd(OWNER, 22401)
        with self.assertRaisesRegex(ProbeError, "internal TCP PID ownership"):
            self.proc.observe()

    def test_foreign_admin_client_and_unclassified_fd_are_refused(self):
        self.proc.fds[(400, 22403)].unlink()
        with self.assertRaisesRegex(ProbeError, "internal TCP socket lacks PID ownership"):
            self.proc.observe()
        self.proc.fd(400, 22403)
        self.proc.fd(101, 49999)
        with self.assertRaisesRegex(ProbeError, "unexpected native socket protocol or inode"):
            self.proc.observe()

    def test_proc_churn_retries_only_within_the_observation_budget(self):
        original = self.proc._link
        calls = 0

        def link(path):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FileNotFoundError()
            return original(path)

        with patch.object(self.proc, "_link", side_effect=link):
            self.assertEqual(len(self.proc.observe()["connections"]), 3)
        with patch.object(self.proc, "_link", side_effect=FileNotFoundError()) as missing:
            with self.assertRaisesRegex(ProbeError, "proc entry vanished"):
                self.proc.observe()
            self.assertEqual(missing.call_count, 4)

    def test_owner_links_are_read_with_its_directory_fd_open(self):
        owner_dir = self.proc.proc_root / str(OWNER) / "fd"
        original_link, original_scan = self.proc._link, os.scandir
        scanning_owner = False

        @contextmanager
        def scan(path):
            nonlocal scanning_owner
            scanning_owner = path == owner_dir
            try:
                with original_scan(path) as entries:
                    yield entries
            finally:
                scanning_owner = False

        def link(path):
            if path.parent == owner_dir and not scanning_owner:
                raise FileNotFoundError()
            return original_link(path)

        with patch.object(self.proc, "_link", side_effect=link), patch("os.scandir", scan):
            self.assertEqual(self.proc.observe()["owner"]["pid"], OWNER)

    def test_resources_are_checked_by_kind(self):
        cases = ((replace(LIMITS, max_rss_kib=64), "RSS"),
                 (replace(LIMITS, max_peak_rss_kib=79), "RSS"),
                 (replace(LIMITS, max_fds=1), "descriptor count"),
                 (replace(LIMITS, min_mem_available_kib=251), "available memory"))
        for limits, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ProbeError, error):
                self.proc.observe(limits=limits)

    def test_close_reaps_sdk_keeps_listeners_and_allows_time_wait(self):
        opening = self.proc.observe()
        with self.assertRaisesRegex(ProbeError, "SDK PID still exists"):
            self.proc.closed(opening)
        self.proc.remove_sdk()
        closing = self.proc.closed(opening)
        self.assertEqual(closing["listeners"], opening["listeners"])
        self.assertEqual(closing["chitchat_sockets"], opening["chitchat_sockets"])
        self.assertEqual(set(closing["processes"]), {"member0", "member1", "member2"})
        self.assertFalse(closing["connections"])

    def test_close_refuses_old_inode_even_without_an_hc2_row(self):
        opening = self.proc.observe()
        self.proc.remove_sdk()
        self.proc.fd(102, self.proc.connections[0].server_inode)
        with self.assertRaisesRegex(ProbeError, "original SDK socket remains"):
            self.proc.closed(opening)

    def test_close_refuses_new_hc2_pairs(self):
        opening = self.proc.observe()
        self.proc.remove_sdk()
        self.proc.pair((IPV4, 45599), self.proc.listener(0, "hc2").endpoint, 22409, 22410, 102, 100)
        with self.assertRaisesRegex(ProbeError, "unexpected HC/2"):
            self.proc.closed(opening)

    def test_chitchat_udp_requires_exact_cluster_address_and_unconnected_state(self):
        local, remote, state = self.proc.udp_rows[60000]
        bad_rows = ((("0.0.0.0", local[1]), remote, state),
                    ((IPV4, local[1] + 1), remote, state),
                    (local, (IPV4, 45015), state),
                    (local, (IPV4, 0), state),
                    (local, ("0.0.0.0", 1234), state),
                    (local, remote, "01"))
        for bad in bad_rows:
            with self.subTest(row=bad), self.assertRaisesRegex(ProbeError, "Chitchat UDP address"):
                self.proc.udp_rows[60000] = bad
                self.proc.observe()

    def test_chitchat_udp_requires_one_socket_per_slot_and_its_owner(self):
        self.proc.fd(102, 60000)
        with self.assertRaisesRegex(ProbeError, "Chitchat UDP PID ownership"):
            self.proc.observe()
        self.proc.fds[(102, 60000)].unlink()
        self.proc.udp_rows[61000] = self.proc.udp_rows[60000]
        self.proc.fd(100, 61000)
        with self.assertRaisesRegex(ProbeError, "Chitchat UDP address"):
            self.proc.observe()
        del self.proc.udp_rows[61000], self.proc.udp_rows[60000]
        for inode in (61000, 60000):
            self.proc.fds[(100, inode)].unlink()
        with self.assertRaisesRegex(ProbeError, "missing registered Chitchat UDP"):
            self.proc.observe()

    def test_udp_outside_the_r9_cluster_plan_is_refused(self):
        self.proc.udp_rows[61000] = (IPV4, 54990), ("0.0.0.0", 0), "07"
        self.proc.fd(OWNER, 61000)
        with self.assertRaisesRegex(ProbeError, "Chitchat UDP address"):
            self.proc.observe()

    def test_close_refuses_a_rebound_chitchat_socket(self):
        opening = self.proc.observe()
        self.proc.remove_sdk()
        self.proc.udp_rows[61000] = self.proc.udp_rows.pop(60000)
        self.proc.fds[(100, 60000)].unlink()
        self.proc.fd(100, 61000)
        with self.assertRaisesRegex(ProbeError, "Chitchat UDP socket identity changed on close"):
            self.proc.closed(opening)


if __name__ == "__main__":
    unittest.main()
