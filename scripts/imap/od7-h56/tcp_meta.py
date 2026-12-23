"""Header timing for the six reserved sockets in the private OD-7 fixture.

Folded into the sealed controller. Only numeric transport metadata survives
parsing. There is no pcap, application content or observation of a host route.
"""
import bisect
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time


SUMMARY = re.compile(
    rb"^(\d+)\.(\d{9}) IP 127\.0\.0\.1\.(\d+) > 127\.0\.0\.1\.(\d+): "
    rb"Flags \[([.A-Z0-9]+)\], (.*?)(?:, )?length (\d+)(?:\s|$|:)"
)
TCP_COUNTER = re.compile(rb"(?:^|, )(seq|ack) (\d+)(?::\d+)?(?:,|$)")
CLOCK_STEP_LIMIT_NS = 10_000


def metadata(line, ports):
    m = SUMMARY.match(line)
    if not m:
        return None
    sec, ns, src, dst, flags, info, length = m.groups()
    src, dst = int(src), int(dst)
    if not ({src, dst} & ports):
        return None
    fields = dict(re.findall(rb"(?:^|, )(seq|ack) (\d+)", info))
    seq, ack = (int(fields.get(key, b"-1")) for key in (b"seq", b"ack"))
    if max(seq, ack) >= 2**32 or (int(length) and seq < 0) or (b"." in flags and ack < 0):
        return None
    return (int(sec)*10**9+int(ns), src, dst, seq, ack, int(length), flags.decode("ascii"))


def clock156():
    a = time.monotonic_ns()
    wall = time.time_ns()
    b = time.monotonic_ns()
    return wall, a, b


def tcp_interval(stamp, witnesses, times):
    """Bracket the realtime-to-monotonic offset on both sides. No extrapolation."""
    j = bisect.bisect_right(times, stamp)
    if not 0 < j < len(times):
        raise ValueError("packet outside clock observations")
    x, y = witnesses[j-1:j+1]
    lo = min(w[1]-w[0] for w in (x,y))
    hi = max(w[2]-w[0] for w in (x,y))
    if hi-lo > CLOCK_STEP_LIMIT_NS or y[0]-x[0] > 100_000_000:
        raise ValueError("discontinuous or imprecise clock observations")
    return stamp+lo, stamp+hi


class HeaderClock:
    def __init__(self, stage, host, uid, gid):
        self.base = stage
        self.diag = stage / "diag"
        self.host, self.owner = host, (uid, gid)
        self.stop = threading.Event()
        self.process = None
        self.clocks = []
        self.failure = None
        self.reader = None
        self.unparsed = self.rows = 0

    def start(self):
        if self.process is not None or not (self.diag / "ports.json").is_file():
            return
        inode = namespace_guard(self.host)
        roster = self.diag / "ports.json"
        need(roster.resolve() == roster and roster.stat().st_uid == self.owner[0] and
             roster.stat().st_size <= 1024, "invalid private port roster")
        pairs = load(roster.read_bytes())
        need(set(pairs) == {"member","public"} and all(len(r) == 3 for r in pairs.values()), "invalid member roster")
        ports = set(pairs["public"] + pairs["member"])
        need(len(ports) == 6 and all(type(p) is int and 1024 <= p <= 65535 for p in ports), "unexpected fixture port")
        filt = "ip and tcp and src host 127.0.0.1 and dst host 127.0.0.1 and (" + " or ".join(
            f"port {p}" for p in sorted(ports)) + ")"
        argv = ["/usr/bin/tcpdump", "-nn", "-p", "-K", "-tt", "--time-stamp-precision=nano",
                "-i", "lo", "-B", "32768", "-s", "96", "-S", filt]
        create_file(self.base / "tcp-command.json", json_bytes({"argv":argv, "private_inode":inode,
                    "host_inode":self.host,"ports":pairs,"observer_start":clock156()}))
        portfile = self.diag / "io-ports.txt"
        create_file(portfile, (" ".join(map(str,pairs["member"]))+"\n").encode())
        os.chown(portfile, *self.owner)
        self.clocks.append(clock156())
        self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, env={"PATH": HARNESS_PATH,"LC_ALL":"C"})
        self.reader = threading.Thread(target=self.consume, args=(ports,), daemon=True)
        self.reader.start()
        self.bridge = threading.Thread(target=self.observe, daemon=True)
        self.bridge.start()
        import select
        first = b""
        limit = time.monotonic() + 3
        while time.monotonic() < limit and b"listening on lo," not in first:
            if not select.select([self.process.stderr], [], [], max(0,limit-time.monotonic()))[0]:
                break
            chunk = os.read(self.process.stderr.fileno(),4096)
            if not chunk:
                break
            first += chunk
        self.first = first
        need(b"listening on lo," in first and self.process.poll() is None, "metadata listener did not become ready")
        atomic_json(self.diag / "ports-ready", {"private_inode":inode}, self.owner)

    def observe(self):
        while not self.stop.wait(.01):
            self.clocks.append(clock156())

    def consume(self, ports):
        try:
            with (self.base / "tcp-raw.tsv").open("x", encoding="ascii", buffering=262144) as dst:
                dst.write("realtime_ns\tsport\tdport\tseq\tack\tlength\tflags\n")
                for line in self.process.stdout:
                    if not line.strip():
                        continue
                    row = metadata(line, ports)
                    if row is None:
                        self.unparsed += 1
                        continue
                    dst.write("%d\t%d\t%d\t%d\t%d\t%d\t%s\n" % row)
                    self.rows += 1
        except Exception as exc:
            self.failure = str(exc)

    def finish(self):
        if self.process is None:
            return
        proc = self.process
        time.sleep(1.2)  # let the final kernel batch reach the consumer
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.failure = "observer drain timeout"
        self.reader.join(10)
        self.stop.set()
        self.bridge.join(2)
        self.clocks.append(clock156())
        stderr = getattr(self, "first", b"") + proc.stderr.read()
        create_file(self.base / "tcp-output.log", stderr)
        create_file(self.base / "tcp-clock.tsv", b"realtime_ns\tmono_lo_ns\tmono_hi_ns\n"+
                    b"".join(b"%d\t%d\t%d\n" % item for item in self.clocks))
        def count(s):
            m = re.search(rb"(\d+) packets? "+s, stderr)
            return int(m[1]) if m else -1
        dropped, observed, received = count(b"dropped by kernel"), count(b"captured"), count(b"received by filter")
        rejected = 0
        times = [r[0] for r in self.clocks]
        ordered = all(i < j for i,j in zip(times,times[1:]))
        width = 0
        with (self.base / "tcp-raw.tsv").open() as raw, (self.base / "tcp.tsv").open("x",encoding="ascii") as out:
            next(raw)
            out.write("mono_lo_ns\tmono_hi_ns\tsport\tdport\tseq\tack\tlength\tflags\n")
            for row in raw:
                stamp, rest = row.split("\t",1)
                try:
                    lo,hi = tcp_interval(int(stamp), self.clocks, times)
                    width = max(width,hi-lo)
                    out.write(f"{lo}\t{hi}\t{rest}")
                except ValueError:
                    rejected += 1
        valid = (ordered and not rejected and not self.failure and not self.reader.is_alive()
                 and proc.returncode == 0 and dropped == 0 and observed == self.rows > 0
                 and not self.unparsed and received == observed*2)
        create_file(self.base / "tcp.json", json_bytes({"valid":valid, "exit_code":proc.returncode,
                    "failure":self.failure,"received_by_filter":received,"captured":observed,"dropped":dropped,
                    "unparsed":self.unparsed,"rows":self.rows,"clock_rejected":rejected,"clock_ordered":ordered,
                    "maximum_bridge_width_ns":width, "method":"loopback software timestamp, directional packet metadata",
                    "clock_identity":{"clock":"CLOCK_MONOTONIC","boot_id":Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                                      "time_namespace":os.readlink("/proc/self/ns/time")}}))
