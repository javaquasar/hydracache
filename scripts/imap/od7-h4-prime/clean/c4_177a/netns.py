"""Local OD-7 loopback netem setup and portable evidence verification."""

from decimal import Decimal
import json
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time


NOMINAL_RTT_NS = 200_000
TICK_NS = 64
DELAY_NS = (NOMINAL_RTT_NS // 2 // TICK_NS) * TICK_NS
PRIOMAP = (1, 2, 2, 2, 1, 2, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1)
COUNTERS = ("packets", "bytes", "drops")
IP = "/usr/sbin/ip"
TC = "/usr/sbin/tc"

# Linux rtnetlink and netem attributes used by the local WSL kernel.
NL_HEADER = struct.Struct("<IHHII")
TC_MESSAGE = struct.Struct("<BBHiIII")
RTM_GETQDISC, RTM_NEWQDISC = 38, 36
NLMSG_ERROR, NLMSG_DONE = 2, 3
TCA_KIND, TCA_OPTIONS = 1, 2
TCA_NETEM_LATENCY64, TCA_NETEM_JITTER64 = 10, 11


def _require(condition, detail):
    if not condition:
        raise ValueError(f"netns: {detail}")


def _natural(value, minimum=0):
    return type(value) is int and value >= minimum


def _ports(ports):
    _require(type(ports) is list and len(ports) == 3 and all(_natural(p, 1) and p <= 65535 for p in ports)
             and len(set(ports)) == 3, "expected exactly three distinct member ports")


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs), "duplicate JSON key in command readback")
    return value


def _decode(raw):
    _require(type(raw) is str, "missing raw JSON command readback")
    return json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)


def _command(program, *args):
    result = subprocess.run([program, *args], capture_output=True, text=True, timeout=10, check=False)
    _require(result.returncode == 0, f"{Path(program).name} {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _linux():
    _require(sys.platform == "linux", "setup and sampling require Linux")


def _inode():
    return Path("/proc/thread-self/ns/net").stat().st_ino


def _links(raw, *, active):
    rows = _decode(raw)
    _require(type(rows) is list and len(rows) == 1 and rows[0].get("ifname") == "lo"
             and rows[0].get("link_type") == "loopback", "expected only the loopback interface")
    flags = rows[0].get("flags", [])
    _require("LOOPBACK" in flags and (not active or "UP" in flags), "loopback is not active")
    return rows[0]


def _psched(raw):
    _require(type(raw) is str and re.fullmatch(r"[a-fA-F0-9]{8}(?:\s+[a-fA-F0-9]{8}){3}\s*", raw),
             "invalid packet scheduler clock")
    values = tuple(int(word, 16) for word in raw.split())
    _require(values[:3] == (1000, 64, 1_000_000), "packet scheduler clock differs from OD-7")
    return values


def _empty(raw, before_link=None):
    rows = _decode(raw)
    if rows == []:
        _require(before_link is not None and before_link.get("qdisc") == "noop"
                 and before_link.get("operstate") == "DOWN" and "UP" not in before_link["flags"],
                 "empty qdisc readback requires a down loopback with the noop qdisc")
        return
    _require(type(rows) is list and len(rows) == 1 and rows[0].get("kind") == "noqueue"
             and rows[0].get("root") is True, "refusing to alter an existing qdisc")


def _attributes(raw):
    attributes = {}
    while raw:
        _require(len(raw) >= 4, "truncated netlink attribute")
        length, kind = struct.unpack_from("<HH", raw)
        padded = (length + 3) & ~3
        _require(4 <= length <= padded <= len(raw) and kind not in attributes,
                 "invalid or repeated netlink attribute")
        attributes[kind] = raw[4:length]
        raw = raw[padded:]
    return attributes


def _netem_options(ifindex):
    """Read TCA_OPTIONS for the configured qdisc from the kernel."""
    sequence = 1
    header = NL_HEADER.pack(NL_HEADER.size + TC_MESSAGE.size, RTM_GETQDISC, 0x301, sequence, 0)
    request = header + TC_MESSAGE.pack(0, 0, 0, ifindex, 0, 0, 0)
    options = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as sock:
        sock.settimeout(2)
        sock.bind((0, 0))
        sock.sendto(request, (0, 0))
        while True:
            data, _, flags, address = sock.recvmsg(65536)
            _require(not (flags & socket.MSG_TRUNC) and address[0] == 0, "truncated or foreign qdisc netlink reply")
            while data:
                _require(len(data) >= NL_HEADER.size, "truncated netlink response header")
                length, kind, message_flags, seq, _ = NL_HEADER.unpack_from(data)
                padded = (length + 3) & ~3
                _require(NL_HEADER.size <= length <= padded <= len(data) and seq == sequence
                         and not (message_flags & 0x10), "invalid or interrupted netlink qdisc dump")
                body = data[NL_HEADER.size:length]
                data = data[padded:]
                if kind == NLMSG_DONE:
                    _require((not body or (len(body) >= 4 and struct.unpack_from("<i", body)[0] == 0))
                             and len(options) == 1, "qdisc dump did not return exactly one netem class")
                    return options[0]
                _require(kind != NLMSG_ERROR, "kernel rejected the read-only qdisc query")
                if kind == RTM_NEWQDISC:
                    _require(len(body) >= TC_MESSAGE.size, "truncated qdisc message")
                    _, _, _, index, handle, parent, _ = TC_MESSAGE.unpack_from(body)
                    if (index, handle, parent) == (ifindex, 0x00400000, 0x00010004):
                        attrs = _attributes(body[TC_MESSAGE.size:])
                        _require(attrs.get(TCA_KIND) == b"netem\x00" and TCA_OPTIONS in attrs,
                                 "kernel reports a different qdisc kind or missing options")
                        options.append(attrs[TCA_OPTIONS])


def _exact_delay(options_hex):
    _require(type(options_hex) is str and re.fullmatch(r"[a-f0-9]+", options_hex) and len(options_hex) % 2 == 0,
             "missing raw netem qdisc options")
    raw = bytes.fromhex(options_hex)
    _require(len(raw) >= 24, "truncated netem options")
    ticks, limit, loss, gap, duplicate, jitter = struct.unpack_from("<6I", raw)
    _require((ticks, limit, loss, gap, duplicate, jitter) == (DELAY_NS // TICK_NS, 1000, 0, 0, 0, 0),
             "legacy kernel netem delay, loss or options differ from OD-7")
    attrs = _attributes(raw[24:])
    latency = attrs.pop(TCA_NETEM_LATENCY64, None)
    jitter = attrs.pop(TCA_NETEM_JITTER64, None)
    _require(latency == struct.pack("<q", DELAY_NS) and jitter == bytes(8),
             "exact kernel netem delay or jitter differs from OD-7")
    # Kernel dump may include disabled correlation/reorder/corruption/rate and its PRNG seed.
    seed = attrs.pop(14, bytes(8))
    empty_options = {1: bytes(12), 3: bytes(8), 4: bytes(8), 6: bytes(16), 9: b""}
    _require(len(seed) == 8 and all(kind in empty_options and value == empty_options[kind]
                                    for kind, value in attrs.items()),
             "unexpected netlink netem rate shaping, loss or extra options")
    return struct.unpack("<q", latency)[0]


def _qdisc(raw, effective_ns):
    rows = _decode(raw)
    _require(type(rows) is list and len(rows) == 2, "unexpected qdisc layout")
    by_handle = {row["handle"]: row for row in rows}
    _require(by_handle.keys() == {"1:", "40:"}, "unexpected qdisc handles")
    root, netem = by_handle["1:"], by_handle["40:"]
    root_options = root["options"]
    _require(root["kind"] == "prio" and root["root"] is True and root_options["bands"] == 4
             and tuple(root_options["priomap"]) == PRIOMAP and root_options.get("multiqueue", False) is False,
             "prio classifier layout differs")
    _require(netem["kind"] == "netem" and netem["parent"] == "1:4", "delay class is missing")
    options = netem["options"]
    delay = options["delay"]
    displayed_ns = {effective_ns, effective_ns // 1000 * 1000}
    _require(type(delay) is dict and delay.keys() == {"delay", "jitter", "correlation"}
             and delay["delay"] in {Decimal(ns).scaleb(-9) for ns in displayed_ns}
             and delay["jitter"] == delay["correlation"] == 0,
             "effective delay, jitter or correlation differs from OD-7")
    _require(options.keys() <= {"limit", "delay", "ecn", "gap"} and options["limit"] == 1000
             and options.get("ecn", False) is False and options.get("gap", 0) == 0,
             "unexpected netem rate shaping, loss or extra options")
    _require(all(_natural(row.get(field)) for row in (root, netem) for field in COUNTERS),
             "missing or invalid tc packet, byte or drop counters")
    _require(root["drops"] == netem["drops"] == 0, "tc reports dropped packets")
    return {field: netem[field] for field in COUNTERS}


def _filters(raw, ports):
    rows = _decode(raw)
    _require(type(rows) is list and len(rows) == 8, "expected six member-port filters and their u32 headers")
    rules = []
    headers = set()
    for row in rows:
        _require(row.get("kind") == "u32" and row.get("protocol") == "ip" and row.get("pref") == 1
                 and row.get("chain") == 0, "unexpected classifier protocol, preference or chain")
        options = row.get("options", {})
        if "match" not in options:
            if not options:
                marker = "protocol"
            else:
                _require(options == {"fh": "800:", "ht_divisor": 1}, "unexpected u32 hash table")
                marker = "table"
            _require(marker not in headers, "duplicate classifier header")
            headers.add(marker)
            continue
        match = options["match"]
        _require(options.keys() <= {"fh", "order", "key_ht", "bkt", "flowid", "not_in_hw", "match"}
                 and options["flowid"] == "1:4" and options.get("key_ht") == "800"
                 and options.get("bkt") == "0",
                 "member-port filter targets a different class or contains additional actions")
        _require(match.keys() <= {"value", "mask", "off", "offmask"} and match["off"] == 20
                 and match.get("offmask", "") == "", "member-port filter has an unexpected offset")
        rules.append(tuple(int(match[field], 16) for field in ("value", "mask")))
    expected = {(port, 0xffff) for port in ports} | {(port << 16, 0xffff0000) for port in ports}
    _require(headers == {"table", "protocol"} and len(rules) == 6 and set(rules) == expected,
             "filter directions or member ports differ")


def sample() -> dict:
    """Capture packet and byte counters with all active classifier evidence."""
    _linux()
    begin = time.monotonic_ns()
    inode = _inode()
    link_json = _command(IP, "-j", "link", "show")
    link = _links(link_json, active=True)
    ifindex = link["ifindex"]
    _require(_natural(ifindex, 1), "invalid loopback interface index")
    psched = Path("/proc/net/psched").read_text(encoding="ascii")
    _psched(psched)
    options = _netem_options(ifindex).hex()
    effective_ns = _exact_delay(options)
    qdisc_json = _command(TC, "-s", "-j", "qdisc", "show", "dev", "lo")
    counts = _qdisc(qdisc_json, effective_ns)
    filter_json = _command(TC, "-j", "filter", "show", "dev", "lo", "parent", "1:")
    _require(_inode() == inode, "network namespace changed during sampling")
    return dict(begin_ns=begin, end_ns=time.monotonic_ns(), private_inode=inode,
                link_json=link_json, psched=psched, qdisc_json=qdisc_json, filter_json=filter_json,
                netem_options_hex=options, effective_delay_ns=effective_ns, **counts)


def setup(parent_inode: int, ports: list[int]) -> dict:
    """Apply the OD-7 hook layout inside a fresh, caller-created Linux netns."""
    _linux()
    _ports(ports)
    inode = _inode()
    _require(_natural(parent_inode, 1) and parent_inode != inode, "refusing to modify the parent network namespace")
    try:
        init_inode = Path("/proc/1/ns/net").stat().st_ino
    except PermissionError:
        init_inode = None
    _require(inode != init_inode, "refusing to modify the initial network namespace")
    links_before = _command(IP, "-j", "link", "show")
    before_link = _links(links_before, active=False)
    default_routes = [_command(IP, "-j", family, "route", "show", "default") for family in ("-4", "-6")]
    _require(all(_decode(raw) == [] for raw in default_routes), "loopback namespace has a default route")
    qdisc_before = _command(TC, "-s", "-j", "qdisc", "show", "dev", "lo")
    _empty(qdisc_before, before_link)
    _psched(Path("/proc/net/psched").read_text(encoding="ascii"))
    _require(_inode() == inode, "network namespace changed before setup")
    _command(IP, "link", "set", "dev", "lo", "up")
    qdisc_up = _command(TC, "-s", "-j", "qdisc", "show", "dev", "lo")
    _empty(qdisc_up)
    _command(TC, "qdisc", "add", "dev", "lo", "root", "handle", "1:", "prio", "bands", "4",
             "priomap", *(str(value) for value in PRIOMAP))
    _command(TC, "qdisc", "add", "dev", "lo", "parent", "1:4", "handle", "40:", "netem", "delay", "100us")
    for port in ports:
        for field in ("dport", "sport"):
            _command(TC, "filter", "add", "dev", "lo", "parent", "1:", "protocol", "ip", "prio", "1",
                     "u32", "match", "ip", field, str(port), "0xffff", "flowid", "1:4")
    first = sample()
    _require(first["private_inode"] == inode, "network namespace changed during setup")
    _filters(first["filter_json"], ports)
    return dict(schema=1, parent_inode=parent_inode, private_inode=inode, ports=ports[:], links_before=links_before,
                qdisc_before=qdisc_before, qdisc_up=qdisc_up, default_routes=default_routes, initial=first)


def _check_sample(record, inode, ports, clock):
    _require(type(record) is dict and type(record.get("private_inode")) is int and record["private_inode"] == inode,
             "sample belongs to a different network namespace")
    start, end = record["begin_ns"], record["end_ns"]
    _require(_natural(start, 1) and _natural(end, 1) and start < end, "invalid sample timestamps")
    _links(record["link_json"], active=True)
    _require(_psched(record["psched"]) == clock, "packet scheduler clock changed")
    _filters(record["filter_json"], ports)
    effective_ns = _exact_delay(record["netem_options_hex"])
    _require(record["effective_delay_ns"] == effective_ns, "reported delay disagrees with raw netlink readback")
    counters = _qdisc(record["qdisc_json"], effective_ns)
    _require(all(_natural(record.get(field)) and record[field] == counters[field] for field in COUNTERS),
             "sample counters disagree with raw tc readback")
    return effective_ns


def verify(setup: dict, samples: list[dict], windows: list[tuple[int, int]], ports: list[int]) -> dict:
    """Prove counter growth between samples wholly within each measurement."""
    _ports(ports)
    try:
        parent, inode = setup["parent_inode"], setup["private_inode"]
        _require(setup["schema"] == 1 and _natural(parent, 1) and _natural(inode, 1) and parent != inode,
                 "setup is not bound to a private network namespace")
        _ports(setup["ports"])
        _require(setup["ports"] == ports, "setup member ports differ from registration")
        before_link = _links(setup["links_before"], active=False)
        _empty(setup["qdisc_before"], before_link)
        _empty(setup["qdisc_up"])
        routes = setup["default_routes"]
        _require(type(routes) is list and len(routes) == 2 and all(_decode(raw) == [] for raw in routes),
                 "setup lacks IPv4 and IPv6 isolation evidence")
        initial = setup["initial"]
        clock = _psched(initial["psched"])
        effective_ns = _check_sample(initial, inode, ports, clock)
        _require(type(samples) is list and bool(samples) and type(windows) is list and bool(windows),
                 "missing active samples or measurement windows")
        previous = initial
        for reading in samples:
            _require(_check_sample(reading, inode, ports, clock) == effective_ns, "effective delay changed")
            _require(previous["end_ns"] <= reading["begin_ns"], "sample timestamps overlap or are out of order")
            _require(all(previous[field] <= reading[field] for field in COUNTERS),
                     "tc counters reset or regressed")
            previous = reading
        previous_end = initial["end_ns"]
        results = []
        for index, (start, end) in enumerate(windows):
            _require(_natural(start, 1) and _natural(end, 1) and previous_end <= start < end,
                     f"invalid chronology for measurement {index}")
            inside = [reading for reading in samples if start <= reading["begin_ns"] and reading["end_ns"] <= end]
            _require(len(inside) >= 2, f"measurement {index} lacks two samples fully inside the window")
            first, last = inside[0], inside[-1]
            packets = last["packets"] - first["packets"]
            octets = last["bytes"] - first["bytes"]
            _require(packets > 0 and octets > 0, f"no delayed packet and byte growth inside measurement {index}")
            results.append(dict(measurement=index, start_ns=start, end_ns=end,
                                first_sample_begin_ns=first["begin_ns"], last_sample_end_ns=last["end_ns"],
                                packets=packets, bytes=octets, drops=0))
            previous_end = end
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError(f"netns: incomplete or invalid evidence: {error}") from error
    return dict(passed=True, parent_inode=parent, private_inode=inode, interfaces=["lo"],
                nominal_rtt_ns=NOMINAL_RTT_NS, effective_rtt_ns=2 * effective_ns, rate_bps=0, drops=0,
                directions=[dict(port=port, field=field, delay_ns=effective_ns)
                            for port in ports for field in ("dport", "sport")],
                samples=len(samples), windows=results, r9_measurement=False)
