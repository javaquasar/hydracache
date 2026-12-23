"""Parse the §156 H6 daemon capture and retain clock and loss witnesses."""

from collections import defaultdict
from dataclasses import dataclass
import re


CONTEXT = re.compile(r"[0-9a-f]{32}")
WIDTHS = {
    "clock_origin": 2, "clock_begin": 2, "clock_end": 2, "block_end": 3,
    "health_baseline": 7, "health_publish": 7, "health_start": 1,
    "raft_read_begin": 4, "raft_read_step": 6, "heartbeat_ack_step": 4,
    "quorum_response_generated": 6, "quorum_read_state_generated": 5,
    "ready_message": 6, "ready_persisted_message": 6, "light_ready_message": 6,
    "ready_read_state": 3, "http_send_submit": 6, "http_send_return": 6,
    "http_envelope_received": 6, "proof_wait_start": 0, "proof_wait_resumed": 1,
    "proof_release": 4, "owner_wait_invocation": 2, "owner_wait_return": 1,
    "owner_proof_received": 3, "value_prefix_start": 1, "value_prefix_finish": (1, 4),
    "lookup_start": 1, "lookup_finish": 1, "owner_read_finish": 1,
}
GLOBAL = {"clock_origin", "clock_begin", "clock_end", "block_end",
          "health_baseline", "health_publish", "health_start"}


class InvalidCapture(ValueError):
    def __init__(self, message, **witnesses):
        super().__init__(message)
        self.witnesses = witnesses


def require(condition, message, **witnesses):
    if not condition:
        raise InvalidCapture(message, **witnesses)


@dataclass(frozen=True)
class Event:
    pid: int
    ns: int
    block: int
    kind: str
    context: str
    tid: int
    fields: tuple
    line: int

    def witness(self):
        return {"pid": self.pid, "line": self.line, "event": self.kind,
                "epoch": self.block, "ns": self.ns, "tid": self.tid,
                "context": self.context, "fields": self.fields}


@dataclass(frozen=True)
class Bounds:
    lo: int
    hi: int
    lower: dict
    upper: dict

    @classmethod
    def intersect(cls, candidates):
        lower = max(candidates, key=lambda row: row[0])
        upper = min(candidates, key=lambda row: row[1])
        require(lower[0] <= upper[1], "empty clock intersection",
                lower={"offset_ns": lower[0], **lower[2]},
                upper={"offset_ns": upper[1], **upper[2]})
        return cls(lower[0], upper[1], lower[2], upper[2])

    def difference(self, start, end, other):
        if start.pid == end.pid:
            lo = hi = end.ns - start.ns
        else:
            lo = end.ns + other.lo - start.ns - self.hi
            hi = end.ns + other.hi - start.ns - self.lo
        require(hi >= 0, "impossible causal order", first=start.witness(), second=end.witness())
        return {"lo_ns": max(0, lo), "hi_ns": hi,
                "order_independently_proved": lo >= 0}


@dataclass
class Process:
    pid: int
    node: int
    clock_identity: dict
    events: dict
    bounds: dict
    receipts: dict


def read_trace(path):
    events = defaultdict(list)
    with path.open(encoding="utf-8", newline="") as stream:
        version, pid, node, boot, namespace = stream.readline().rstrip("\r\n").split("\t")
        pid, node = int(pid), int(node)
        require(version == "od7-h6-v1" and path.name == f"h6-{pid}.tsv"
                and pid > 0 and node > 0 and bool(re.fullmatch(r"[a-f0-9-]{36}", boot))
                and bool(re.fullmatch(r"time:\[\d+\]", namespace)), "invalid H6 header", file=path.name)
        identity = {"clock": "CLOCK_MONOTONIC", "boot_id": boot, "time_namespace": namespace}
        for line, raw in enumerate(stream, 2):
            require(raw.endswith("\n"), "truncated H6 row", file=path.name, line=line)
            ns, epoch, kind, context, tid, *fields = raw.rstrip("\r\n").split("\t")
            require(kind != "late_event", "H6 event arrived after its block receipt",
                    file=path.name, line=line, epoch=epoch, ns=ns, context=context, tid=tid, fields=fields)
            if fields == [""]:
                fields = []
            require(kind in WIDTHS, "unexpected H6 event", file=path.name, line=line, kind=kind)
            width = WIDTHS[kind]
            require(len(fields) in (width if isinstance(width, tuple) else (width,))
                    and (context == "-" if kind in GLOBAL else CONTEXT.fullmatch(context))
                    and int(tid) > 0 and (ns == "-") == (kind == "block_end"),
                    "invalid H6 event", file=path.name, line=line, kind=kind)
            timestamp = 0 if ns == "-" else int(ns)
            events[int(epoch)].append(Event(pid, timestamp, int(epoch), kind, context, int(tid), tuple(fields), line))
    origin_rows = events.pop(0, [])
    require(len(origin_rows) == 1 and origin_rows[0].kind == "clock_origin"
            and origin_rows[0].ns == 0 and origin_rows[0].line == 2, "missing startup bridge", pid=pid)
    bounds, receipts = {}, {}
    for epoch, rows in events.items():
        require(epoch > 0 and len(rows) >= 3 and rows[0].kind == "clock_begin"
                and rows[-2].kind == "clock_end" and rows[-1].kind == "block_end",
                "missing H6 block boundaries", pid=pid, epoch=epoch)
        end_epoch, count, dropped = map(int, rows[-1].fields)
        require(end_epoch == epoch + 1 and count == len(rows) - 3 and dropped == 0,
                "incomplete H6 block", receipt=rows[-1].witness(), actual_rows=len(rows) - 3)
        opening, closing = rows[0].ns, rows[-2].ns
        require(0 <= opening <= closing, "reordered H6 block", pid=pid, epoch=epoch)
        for row in rows[1:-2]:
            require(row.kind not in {"clock_origin", "clock_begin", "clock_end", "block_end"}
                    and (row.kind in {"health_baseline", "health_publish"} or opening <= row.ns <= closing),
                    "H6 event outside the window", event=row.witness())
        bridges = []
        for mark in (origin_rows[0], rows[0], rows[-2]):
            before, after = map(int, mark.fields)
            require(0 <= before <= after, "reversed clock bracket", event=mark.witness())
            bridges.append((before - mark.ns, after - mark.ns, mark.witness()))
        bounds[epoch] = Bounds.intersect(bridges)
        receipts[epoch] = {"end_epoch": end_epoch, "rows": count, "dropped": dropped}
    return Process(pid, node, identity, dict(events), bounds, receipts)
