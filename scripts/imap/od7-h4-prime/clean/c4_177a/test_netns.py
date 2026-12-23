"""Exercise netns guards and replay evidence without changing any network."""

from copy import deepcopy
import json
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from c4_177a import netns


PORTS = [18525, 26211, 24747]
LACKING_QDISC = '[{"kind":"noqueue","root":true}]'
PSCHED = "000003e8 00000040 000f4240 3b9aca00\n"
INODE = 11
PARENT = 10
RAW_OPTIONS = (
    "1a060000e803000000000000000000000000000000000000"
    "0c000a008086010000000000"  # precise latency, 99 968 ns
    "0c000b000000000000000000"  # precise jitter, 0 ns
    "10000100000000000000000000000000"
    "0c0003000000000000000000"
    "0c0004000000000000000000"
    "1400060000000000000000000000000000000000"
    "0c000e00d426df3f75a27452"
)


def _links(up):
    flags = ["LOOPBACK", "UP"] if up else ["LOOPBACK"]
    return json.dumps([dict(ifindex=1, ifname="lo", link_type="loopback", flags=flags,
                            qdisc="prio" if up else "noop", operstate="UNKNOWN" if up else "DOWN")])


def _raw_qdisc(packets, octets):
    root = dict(handle="1:", kind="prio", root=True, options=dict(
        bands=4, priomap=list(netns.PRIOMAP), multiqueue=False), packets=packets, bytes=octets, drops=0)
    delayed = dict(handle="40:", kind="netem", parent="1:4", options=dict(
        limit=1000, delay=dict(delay=0.000099968, jitter=0, correlation=0), ecn=False, gap=0),
        packets=packets, bytes=octets, drops=0)
    return json.dumps([root, delayed])


def _raw_filters(ports):
    header = dict(kind="u32", chain=0, pref=1, protocol="ip")
    filters = [header, dict(header, options=dict(fh="800:", ht_divisor=1))]
    for port in ports:
        for port_bits, mask in ((port, 0xffff), (port << 16, 0xffff0000)):
            index = len(filters) - 2
            match = dict(value=f"{port_bits:x}", mask=f"{mask:x}", off=20, offmask="")
            filters.append(dict(header, options=dict(
                fh=f"800::{0x800 + index:x}", order=0x800 + index, flowid="1:4",
                key_ht="800", bkt="0", not_in_hw=True, match=match)))
    return json.dumps(filters)


def _reading(begin, end, packets, octets=None):
    octets = packets * 69 if octets is None else octets
    return dict(begin_ns=begin, end_ns=end, private_inode=INODE, link_json=_links(True),
                psched=PSCHED, qdisc_json=_raw_qdisc(packets, octets), filter_json=_raw_filters(PORTS),
                packets=packets, bytes=octets, drops=0, netem_options_hex=RAW_OPTIONS, effective_delay_ns=99968)


def _setup_record():
    return dict(schema=1, parent_inode=PARENT, private_inode=INODE, ports=PORTS[:], links_before=_links(False),
                qdisc_before="[]", qdisc_up=LACKING_QDISC, default_routes=["[]", "[]"], initial=_reading(70, 80, 0))


def _mutate_json(record, field, update):
    decoded = json.loads(record[field])
    update(decoded)
    record[field] = json.dumps(decoded)


class Verification(unittest.TestCase):
    def setUp(self):
        self.net = _setup_record()
        self.windows = [(100, 150), (200, 250)]
        self.samples = [_reading(90, 95, 10), _reading(105, 110, 30), _reading(130, 140, 50),
                        _reading(170, 175, 70), _reading(210, 220, 100), _reading(230, 240, 150),
                        _reading(260, 265, 150)]

    def verify(self):
        return netns.verify(self.net, self.samples, self.windows, PORTS)

    def test_exact_delay_and_in_window_counter_growth(self):
        result = self.verify()
        self.assertIs(result["passed"], True)
        self.assertIs(result["r9_measurement"], False)
        self.assertEqual(result["nominal_rtt_ns"], 200000)
        self.assertEqual(result["effective_rtt_ns"], 199936)
        self.assertEqual(result["rate_bps"], 0)
        self.assertEqual([w["packets"] for w in result["windows"]], [20, 50])
        self.assertEqual([w["bytes"] for w in result["windows"]], [20 * 69, 50 * 69])
        self.assertEqual(result["directions"], [
            dict(port=port, field=field, delay_ns=99968) for port in PORTS for field in ("dport", "sport")
        ])

    def test_traffic_straddling_an_edge_does_not_count(self):
        for index, field, modified in ((1, "begin_ns", 99), (2, "end_ns", 151)):
            with self.subTest(field=field):
                samples = deepcopy(self.samples)
                self.samples[index][field] = modified
                with self.assertRaisesRegex(ValueError, "lacks two samples fully inside"):
                    self.verify()
                self.samples = samples

    def test_no_growth_or_regression_is_rejected(self):
        self.samples[2] = _reading(130, 140, 50, 30 * 69)
        with self.assertRaisesRegex(ValueError, "no delayed packet and byte growth"):
            self.verify()
        self.samples[2] = _reading(130, 140, 29)
        with self.assertRaisesRegex(ValueError, "counters reset or regressed"):
            self.verify()

    def test_drop_counter_must_match_raw_and_remain_zero(self):
        self.samples[-1]["drops"] = 1
        with self.assertRaisesRegex(ValueError, "disagree with raw tc readback"):
            self.verify()
        self.samples[-1]["drops"] = 0
        _mutate_json(self.samples[2], "qdisc_json", lambda raw: raw[0].update(drops=1))
        with self.assertRaisesRegex(ValueError, "dropped packets"):
            self.verify()

    def test_counters_cannot_be_substituted(self):
        self.samples[1]["packets"] += 1
        with self.assertRaisesRegex(ValueError, "disagree with raw tc readback"):
            self.verify()

    def test_qdisc_exact_delay_rate_and_clock(self):
        for label, field, replacement, reason in (
            ("rounded", "delay", dict(delay=0.0001, jitter=0, correlation=0), "effective delay"),
            ("jitter", "delay", dict(delay=0.000099968, jitter=0.000001, correlation=0), "jitter"),
            ("rate", "rate", dict(rate=1_000_000), "rate shaping"),
            ("loss", "loss", dict(random=1), "loss"),
        ):
            with self.subTest(case=label):
                samples = deepcopy(self.samples)
                _mutate_json(self.samples[2], "qdisc_json", lambda raw: raw[1]["options"].update({field: replacement}))
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify()
                self.samples = samples
        self.samples[-1]["psched"] = "000003e8 00000041 000f4240 3b9aca00"
        with self.assertRaisesRegex(ValueError, "clock differs"):
            self.verify()

    def test_wsl_rounded_tc_delay_requires_precise_kernel_readback(self):
        _mutate_json(self.samples[2], "qdisc_json", lambda raw: raw[1]["options"]["delay"].update(delay=0.000099))
        self.assertEqual(self.verify()["effective_rtt_ns"], 199936)
        self.samples[2]["netem_options_hex"] = RAW_OPTIONS.replace("8086010000000000", "b882010000000000")
        with self.assertRaisesRegex(ValueError, "exact kernel netem delay or jitter differs"):
            self.verify()
        self.samples[2]["netem_options_hex"] = RAW_OPTIONS
        self.samples[2]["effective_delay_ns"] = 99000
        with self.assertRaisesRegex(ValueError, "reported delay disagrees"):
            self.verify()

    def test_empty_qdisc_readback_requires_down_noop_then_noqueue(self):
        self.net["links_before"] = _links(True)
        with self.assertRaisesRegex(ValueError, "down loopback with the noop qdisc"):
            self.verify()
        self.net["links_before"] = _links(False)
        self.net["qdisc_up"] = "[]"
        with self.assertRaisesRegex(ValueError, "down loopback with the noop qdisc"):
            self.verify()

    def test_filter_changes_between_windows_and_foreign_port(self):
        for label, change, reason in (
            ("missing", lambda entries: entries.pop(4), "expected six"),
            ("wrong-class", lambda entries: entries[-1]["options"].update(flowid="1:3"), "different class"),
            ("foreign-port", lambda entries: entries[-1]["options"]["match"].update(value="ffff0000"),
             "directions or member ports differ"),
            ("extra", lambda entries: entries.append(entries[0]), "expected six"),
        ):
            with self.subTest(case=label):
                samples = deepcopy(self.samples)
                _mutate_json(self.samples[3], "filter_json", change)
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify()
                self.samples = samples

    def test_namespace_and_registered_ports_must_match(self):
        self.samples[-1]["private_inode"] = PARENT
        with self.assertRaisesRegex(ValueError, "different network namespace"):
            self.verify()
        self.samples[-1]["private_inode"] = INODE
        self.net["ports"] = [24747, 26211, 18525]
        with self.assertRaisesRegex(ValueError, "setup member ports differ"):
            self.verify()

    def test_missing_badly_ordered_or_overlapping_evidence(self):
        self.windows[1] = (149, 250)
        with self.assertRaisesRegex(ValueError, "invalid chronology"):
            self.verify()
        self.windows[1] = (200, 250)
        self.samples[1], self.samples[2] = self.samples[2], self.samples[1]
        with self.assertRaisesRegex(ValueError, "timestamps overlap or are out of order"):
            self.verify()


class Setup(unittest.TestCase):
    def setUp(self):
        self.mock_linux = patch.object(netns, "_linux").start()
        self.inode = patch.object(netns, "_inode", return_value=INODE).start()
        self.stat = patch.object(Path, "stat", return_value=SimpleNamespace(st_ino=PARENT)).start()
        self.psched = patch.object(Path, "read_text", return_value=PSCHED).start()
        self.clock = patch.object(netns.time, "monotonic_ns", side_effect=[70, 80]).start()
        self.options = patch.object(netns, "_netem_options", return_value=bytes.fromhex(RAW_OPTIONS)).start()
        self.command = patch.object(netns, "_command", side_effect=self.fake_command).start()
        self.addCleanup(patch.stopall)
        self.link_state = False
        self.class_installed = False

    def fake_command(self, cmd, *args):
        if args == ("-j", "link", "show"):
            return _links(self.link_state)
        if args in (("-j", "-4", "route", "show", "default"), ("-j", "-6", "route", "show", "default")):
            return "[]"
        if args == ("-s", "-j", "qdisc", "show", "dev", "lo"):
            if self.class_installed:
                return _raw_qdisc(0, 0)
            return LACKING_QDISC if self.link_state else "[]"
        if args == ("-j", "filter", "show", "dev", "lo", "parent", "1:"):
            return _raw_filters(PORTS)
        if args == ("link", "set", "dev", "lo", "up"):
            self.link_state = True
        if args == ("qdisc", "add", "dev", "lo", "parent", "1:4", "handle", "40:", "netem", "delay", "100us"):
            self.class_installed = True
        return ""

    def test_uses_only_registered_qdisc_and_port_filters(self):
        configured = netns.setup(PARENT, PORTS)
        self.assertEqual(configured, _setup_record())
        calls = [call.args for call in self.command.call_args_list]
        filters = [argv for argv in calls if argv[1:3] == ("filter", "add")]
        self.assertEqual(len(filters), 6)
        self.assertEqual([argv[-5:-3] for argv in filters],
                         [(kind, str(port)) for port in PORTS for kind in ("dport", "sport")])
        self.assertIn((netns.TC, "qdisc", "add", "dev", "lo", "parent", "1:4", "handle",
                       "40:", "netem", "delay", "100us"), calls)
        self.assertTrue(all(argv[0] in {netns.IP, netns.TC} for argv in calls))

    def test_parent_and_initial_inode_fail_before_any_command(self):
        with self.assertRaisesRegex(ValueError, "parent network namespace"):
            netns.setup(INODE, PORTS)
        self.command.assert_not_called()
        self.stat.return_value.st_ino = INODE
        with self.assertRaisesRegex(ValueError, "initial network namespace"):
            netns.setup(PARENT, PORTS)
        self.command.assert_not_called()

    def test_foreign_interface_and_existing_qdisc_fail_before_any_change(self):
        down = json.loads(_links(False))
        foreign = json.dumps([*down, dict(ifname="eth0", link_type="ether", flags=[])])
        for label, result, message in (
            ("interface", [foreign], "only the loopback interface"),
            ("qdisc", [_links(False), "[]", "[]", _raw_qdisc(0, 0)], "existing qdisc"),
            ("default-route", [_links(False), "[]", '[{"dst":"default","dev":"lo"}]'], "default route"),
        ):
            with self.subTest(case=label):
                self.command.side_effect = result
                with self.assertRaisesRegex(ValueError, message):
                    netns.setup(PARENT, PORTS)
                self.assertEqual(self.command.call_count, len(result))
                self.command.reset_mock()
        self.assertFalse(self.link_state)

    def test_sample_reports_timestamps_and_qdisc_counters(self):
        self.link_state = True
        self.class_installed = True
        self.assertEqual(netns.sample(), _reading(70, 80, 0))
        self.options.assert_called_once_with(1)


class KernelReadback(unittest.TestCase):
    def test_read_only_request_uses_kernel_qdisc_namespace(self):
        def nla(kind, data):
            length = 4 + len(data)
            return struct.pack("<HH", length, kind) + data + bytes((-length) % 4)

        payload = netns.TC_MESSAGE.pack(0, 0, 0, 1, 0x00400000, 0x00010004, 0)
        payload += nla(netns.TCA_KIND, b"netem\x00") + nla(netns.TCA_OPTIONS, bytes.fromhex(RAW_OPTIONS))
        reply = netns.NL_HEADER.pack(16 + len(payload), netns.RTM_NEWQDISC, 2, 1, 0) + payload
        done = netns.NL_HEADER.pack(20, netns.NLMSG_DONE, 2, 1, 0) + struct.pack("<i", 0)
        with patch.object(netns.socket, "socket") as socket_factory:
            sock = socket_factory.return_value.__enter__.return_value
            sock.recvmsg.return_value = (reply + done, [], 0, (0, 0))
            for name in ("AF_NETLINK", "NETLINK_ROUTE"):
                if not hasattr(netns.socket, name):
                    self.addCleanup(delattr, netns.socket, name)
                    setattr(netns.socket, name, 0)
            self.assertEqual(netns._netem_options(1).hex(), RAW_OPTIONS)
            request, destination = sock.sendto.call_args.args
            self.assertEqual(netns.NL_HEADER.unpack_from(request), (36, netns.RTM_GETQDISC, 0x301, 1, 0))
            self.assertEqual(destination, (0, 0))


if __name__ == "__main__":
    unittest.main()
