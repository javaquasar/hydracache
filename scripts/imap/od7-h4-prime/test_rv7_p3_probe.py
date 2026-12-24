import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from rv7_p3_probe import ConnectionSpec, Limits, Probe, ProbeError, ProcessSpec


IPV4 = "127.0.0.1"
LOOPBACK = int.from_bytes(bytes((127, 0, 0, 1)), sys.byteorder)
TCP_HEADER = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
UNIX_HEADER = "Num RefCount Protocol Flags Type St Inode Path\n"
LIMITS = Limits(max_rss_kib=100, max_peak_rss_kib=120, max_fds=9, min_mem_available_kib=200)


def proc_stat(pid, parent, ticks, state="S"):
    return f"{pid} (a process ) name) {state} {parent}" + " 0" * 17 + f" {ticks}\n"


def tcp_row(local, remote, state, inode, *, host=LOOPBACK, width=8):
    dest = LOOPBACK if remote else 0
    return (f"1: {host:0{width}X}:{local:04X} {dest:0{width}X}:{remote:04X} "
            f"{state} 0:0 00:0 0 1000 0 {inode}\n")


class ProcModel(Probe):
    """Regular files for proc records and a separate map for kernel readlink values."""

    def __init__(self, path):
        super().__init__(path)
        self.symlinks = {}
        self.processes = {"client": ProcessSpec(11, (7,), ("p3-timer",), 5, unix_socket_count=1)}
        self.connections = []
        self.tcp = []
        self.pid_dirs = {}
        for index in range(3):
            server = f"member-{index}"
            listen = 50_010 + index
            client = 51_010 + index
            self.processes[server] = ProcessSpec(12 + index, (index + 2,), ("hydracache-grid",), 5)
            self.connections.append(ConnectionSpec("client", server, (IPV4, client), (IPV4, listen)))
            self.tcp.extend((tcp_row(listen, 0, "0A", 101 + index),
                             tcp_row(listen, client, "01", 201 + index),
                             tcp_row(client, listen, "01", 301 + index)))
        self.processes["member-0"] = replace(self.processes["member-0"],
                                             extra_listeners=((IPV4, 50_020), (IPV4, 50_021)))
        self.tcp.extend((tcp_row(50_020, 0, "0A", 151), tcp_row(50_021, 0, "0A", 152)))

        for role, spec in self.processes.items():
            proc = path / str(spec.pid)
            task = proc / "task" / str(spec.pid)
            self.pid_dirs[role] = proc
            task.mkdir(parents=True)
            (proc / "fd").mkdir()
            self.symlinks[proc / "ns" / "net"] = "net:[425]"
            (proc / "exe").touch()
            (proc / "stat").write_text(proc_stat(spec.pid, 5, 800 + spec.pid))
            (task / "stat").write_text(proc_stat(spec.pid, 5, 800 + spec.pid))
            (task / "comm").write_text(spec.reactor_names[0] + "\n")
            (task / "status").write_text(f"Tgid:\t{spec.pid}\nCpus_allowed_list:\t{spec.cpus[0]}\n")
            self.status(role)
            for index in range(3):
                self.fd(role, index, "pipe:[999]")
        for index in range(3):
            role = f"member-{index}"
            self.fd(role, 3, 101 + index)
            self.fd(role, 4, 201 + index)
            self.fd("client", 3 + index, 301 + index)
        self.fd("member-0", 5, 151)
        self.fd("member-0", 6, 152)
        self.fd("client", 6, 401)

        self.net = self.pid_dirs["client"] / "net"
        self.net.mkdir()
        self.save_tcp()
        (self.net / "tcp6").write_text(TCP_HEADER.replace("rem_address", "remote_address"))
        self.unix = UNIX_HEADER + "0000: 00000003 00000000 00000000 0001 03 401\n"
        (self.net / "unix").write_text(self.unix)
        self.memory(200)

    def _link(self, path):
        return self.symlinks[path]

    def fd(self, role, number, value):
        fd = self.pid_dirs[role] / "fd" / str(number)
        fd.touch()
        self.symlinks[fd] = f"socket:[{value}]" if isinstance(value, int) else value

    def memory(self, available):
        (self.proc_root / "meminfo").write_text(f"MemTotal: 500 kB\nMemAvailable: {available} kB\n")

    def status(self, role, *, cpus=None, rss=100, peak=120):
        if cpus is None:
            cpus = self.processes[role].cpus[0]
        (self.pid_dirs[role] / "status").write_text(
            f"Cpus_allowed_list: {cpus}\nThreads: 1\nVmRSS: {rss} kB\nVmHWM: {peak} kB\n")

    def save_tcp(self):
        (self.net / "tcp").write_text(TCP_HEADER + "".join(self.tcp))

    def sample(self, limits=LIMITS):
        return self.capture(self.processes, self.connections, limits=limits)


class ProbeTests(unittest.TestCase):
    def make_model(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return ProcModel(Path(directory.name))

    def test_records_both_owners_and_all_listeners_without_addresses(self):
        model = self.make_model()
        model.tcp.extend((tcp_row(52_010, 52_011, "01", 901),
                          tcp_row(50_010, 53_011, "06", 0)))
        model.save_tcp()
        snapshot = model.sample()
        self.assertEqual(len(snapshot["connections"]), 3)
        self.assertEqual(len(snapshot["listeners"]), 5)
        self.assertIn(dict(client_role="client", server_role="member-0",
                           client_inode=301, server_inode=201), snapshot["connections"])
        self.assertEqual(snapshot["processes"]["member-0"]["threads"],
                         [dict(tid=12, start_ticks=812, name="hydracache-grid", cpus=[2])])
        self.assertEqual(snapshot["processes"]["client"]["unix_socket_count"], 1)
        self.assertEqual(snapshot["mem_available_kib"], LIMITS.min_mem_available_kib)
        self.assertEqual(snapshot["processes"]["client"]["rss_kib"], LIMITS.max_rss_kib)
        self.assertEqual(snapshot["processes"]["client"]["peak_rss_kib"], LIMITS.max_peak_rss_kib)
        rendered = json.dumps(snapshot)
        self.assertNotIn(IPV4, rendered)
        self.assertNotIn("50010", rendered)
        self.assertEqual(snapshot, model.verify(json.loads(rendered), model.processes,
                                                model.connections, limits=LIMITS))

    def test_transport_refuses_missing_peer_foreign_state_and_extra_listen(self):
        changes = (
            ("missing client", 2, "", "missing established TCP peer or listener"),
            ("missing extra listener", 9, "", "missing established TCP peer or listener"),
            ("half-closed accepted", 1, tcp_row(50_010, 51_010, "08", 201),
             "foreign, extra or non-established TCP socket"),
            ("accepted from other client", 1, tcp_row(50_010, 51_099, "01", 201),
             "foreign, extra or non-established TCP socket"),
            ("unaccepted client", 99, tcp_row(50_010, 51_099, "03", 0),
             "foreign, extra or non-established TCP socket"),
            ("duplicate same tuple", 99, tcp_row(50_010, 51_010, "01", 600),
             "foreign, extra or non-established TCP socket"),
            ("unregistered extra listener socket", 99, tcp_row(50_019, 0, "0A", 600),
             "wrong TCP PID ownership or extra socket"),
        )
        for name, index, row, issue in changes:
            with self.subTest(name=name):
                model = self.make_model()
                if index == 99:
                    model.tcp.append(row)
                else:
                    model.tcp[index] = row
                if name == "unregistered extra listener socket":
                    model.fd("member-0", 7, 600)
                model.save_tcp()
                with self.assertRaisesRegex(ProbeError, issue):
                    model.sample()

    def test_transport_detects_wildcard_from_other_address_family(self):
        model = self.make_model()
        (model.net / "tcp6").write_text(TCP_HEADER + tcp_row(50_010, 0, "0A", 600, host=0, width=32))
        with self.assertRaisesRegex(ProbeError, "foreign, extra or non-established"):
            model.sample()

    def test_transport_refuses_both_peer_fds_in_one_process(self):
        model = self.make_model()
        model.fd("member-0", 4, "pipe:[990]")
        model.fd("client", 7, 201)
        with self.assertRaisesRegex(ProbeError, "wrong TCP PID ownership"):
            model.sample()

    def test_transport_refuses_an_aliased_fd_and_a_foreign_unix_socket(self):
        model = self.make_model()
        model.fd("member-0", 7, 101)
        with self.assertRaisesRegex(ProbeError, "wrong TCP PID ownership"):
            model.sample()
        model.fd("member-0", 7, 401)
        with self.assertRaisesRegex(ProbeError, "unexpected UNIX socket count"):
            model.sample()
        model.fd("member-0", 7, "pipe:[990]")
        (model.net / "unix").write_text(UNIX_HEADER)
        with self.assertRaisesRegex(ProbeError, "unexpected UNIX socket count"):
            model.sample()

    def test_reconnect_cannot_replace_the_original_sockets(self):
        model = self.make_model()
        baseline = model.sample()
        model.tcp[1] = tcp_row(50_010, 51_010, "01", 901)
        model.fd("member-0", 4, 901)
        model.save_tcp()
        model.sample()
        with self.assertRaisesRegex(ProbeError, "TCP socket identity changed"):
            model.verify(baseline, model.processes, model.connections, limits=LIMITS)

    def test_refuses_pid_reuse_wrong_parent_and_dead_process(self):
        model = self.make_model()
        baseline = model.sample()
        proc = model.pid_dirs["member-0"]
        (proc / "stat").write_text(proc_stat(12, 5, 912))
        (proc / "task" / "12" / "stat").write_text(proc_stat(12, 5, 912))
        with self.assertRaisesRegex(ProbeError, "process or task identity changed"):
            model.verify(baseline, model.processes, model.connections, limits=LIMITS)
        (proc / "stat").write_text(proc_stat(12, 6, 912))
        with self.assertRaisesRegex(ProbeError, "process parent differs"):
            model.sample()
        (proc / "stat").write_text(proc_stat(12, 5, 912, "Z"))
        with self.assertRaisesRegex(ProbeError, "process or task is not live"):
            model.sample()

    def test_refuses_netns_replacement_and_reactor_changes(self):
        model = self.make_model()
        proc = model.pid_dirs["member-0"]
        ns = proc / "ns" / "net"
        model.symlinks[ns] = "net:[999]"
        with self.assertRaisesRegex(ProbeError, "network namespaces differ"):
            model.sample()
        model.symlinks[ns] = "net:[425]"
        task = proc / "task" / "12"
        model.status("member-0", cpus="2-3")
        with self.assertRaisesRegex(ProbeError, "process CPU affinity differs"):
            model.sample()
        model.status("member-0")
        (task / "status").write_text("Tgid: 12\nCpus_allowed_list: 3\n")
        with self.assertRaisesRegex(ProbeError, "task group or CPU affinity differs"):
            model.sample()
        (task / "status").write_text("Tgid: 12\nCpus_allowed_list: 2\n")
        (task / "comm").write_text("replaced-grid\n")
        with self.assertRaisesRegex(ProbeError, "reactor name or task roster differs"):
            model.sample()

    def test_resource_limits_refuse_one_unit_outside_and_missing_fields(self):
        model = self.make_model()
        model.sample(replace(LIMITS, max_fds=7))
        cases = (
            (replace(LIMITS, max_rss_kib=99), "process RSS above limit"),
            (replace(LIMITS, max_peak_rss_kib=119), "process peak RSS above limit"),
            (replace(LIMITS, max_fds=6), "process descriptor count above limit"),
            (replace(LIMITS, min_mem_available_kib=201), "available memory below limit"),
        )
        for limits, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ProbeError, message):
                    model.sample(limits)
        (model.proc_root / "meminfo").write_text("MemTotal: 500 kB\n")
        with self.assertRaisesRegex(ProbeError, "missing or invalid MemAvailable"):
            model.sample()

    def test_rejects_hostnames_and_does_not_include_them_in_errors(self):
        model = self.make_model()
        invalid = "host.invalid"
        model.connections[0] = replace(model.connections[0], client_endpoint=(invalid, 50_010))
        with self.assertRaises(ProbeError) as error:
            model.sample()
        self.assertNotIn(invalid, str(error.exception))


if __name__ == "__main__":
    unittest.main()
