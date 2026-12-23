"""One-shot-per-boundary CPU observer for the local C1 fixture."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local197"))
from anchors197 import digest, require, write
from edges197 import (
    FIELDS, ROLES, check_snapshot, evaluate, export_pair, positive,
    process_map, receipt, require_key, signature, unique,
)
from snapshot197 import snapshot

LIMIT_KEYS = {"max_sweep_ns", "max_extra_ns"}
METRIC_GROUPS = {"client", *(role + "/grid" for role in ROLES - {"client"})}
MAX_REQUEST = 1024 * 1024


class RejectedSweep(ValueError):
    """Keep the completed read when a later validation rejects it."""
    def __init__(self, issue, snapshot_data):
        super().__init__(str(issue))
        self.snapshot_data = snapshot_data


def receipt_bytes(item):
    # Same UTF-8 bytes as anchors197.write uses when exporting a receipt.
    return (json.dumps(item, sort_keys=True, indent=2) + "\n").encode("utf-8")


def diagnostic_sample(binding, _side):
    pids = process_map(binding)
    expected_time_ns = binding["time_namespace"]

    def check_namespaces():
        for pid in pids.values():
            path = Path("/proc") / str(pid) / "ns/time"
            require(os.readlink(path) == expected_time_ns, f"foreign time namespace for PID {pid}")

    check_namespaces()
    raw = snapshot(pids)
    try:
        check_namespaces()
    except (ValueError, OSError) as exc:
        raise RejectedSweep(exc, raw) from exc
    return raw


def bad_constant(value):
    raise ValueError(f"invalid JSON number {value}")


class Observer:
    def __init__(self, root, *, kind="diagnostic", sampler=None, clock=None):
        self.root = root
        self.kind = kind
        self.clock = clock or (lambda _index: time.monotonic_ns())
        self.sampler = sampler or diagnostic_sample
        self.binding = None
        self.index = 1
        self.receipts = {}

    def take(self, binding, side):
        try:
            raw = self.sampler(binding, side)
        except RejectedSweep as exc:
            if side != "init":
                self.receipts[side] = receipt(binding, side, exc.snapshot_data)
            raise
        return receipt(binding, "after" if side == "after" else "before", raw)

    def verify_sweep(self, binding, item):
        raw = item["snapshot"]
        lo, hi = raw["started_ns"], raw["finished_ns"]
        # The controller checks the actual fences around this ACK. Reuse the
        # shared snapshot validator for structure and the local sweep limit.
        envelope = dict(binding=binding, connected_ns=lo, bridge_ns=hi,
                        start_ns=hi, drain_ns=lo, gate_ns=hi, **self.limits)
        tasks = check_snapshot(envelope, item["side"], item)
        for tid, (_, _, row) in tasks.items():
            missing = [field for field in FIELDS if row[field] is None]
            require(not missing, f"TID {tid} missing counters: {', '.join(missing)}")
        return tasks

    def init(self, request):
        require(self.binding is None, "observer already initialized")
        b, limits = request["binding"], request["limits"]
        require(set(limits) == LIMIT_KEYS and all(map(positive, limits.values())), "invalid limits")
        require(b["kind"] == self.kind and b["position"] == "aa"
                and b["index"] == 1 and b["leader"] == 2 and b["term"] == 1
                and all(type(b[k]) is int for k in ("index", "leader", "term"))
                and b["clock"] == "CLOCK_MONOTONIC", "invalid binding")
        for key in ("registration_sha256", "boot_sha256", "map_sha256", "plan_sha256", "fixture_sha256"):
            require_key(b[key])
        pids = process_map(b)
        require(set(pids) == ROLES and len(set(pids.values())) == 4
                and all(map(positive, pids.values())), "invalid process roster")
        self.limits = limits
        item = self.take(b, "init")
        raw = item["snapshot"]
        pin = write(self.root / "preflight.json", raw)
        tasks = self.verify_sweep(b, item)
        for group in sorted(METRIC_GROUPS):
            rows = [row for _, label, row in tasks.values() if label == group]
            require(sum(r["cpu_ns"] for r in rows) > 0 and sum(r["timeslices"] for r in rows) > 0,
                    f"CPU counters have not registered activity for {group}")
        self.binding = b
        return pin, raw["started_ns"], raw["finished_ns"]

    def handle(self, request):
        op, index = request["op"], request["index"]
        require(type(index) is int, "invalid index")
        keys = {"op", "index"}
        if op == "init":
            require(index == 0 and set(request) == keys | {"binding", "limits"}, "invalid init")
            return self.init(request)
        require(self.binding is not None, "observer not initialized")
        require(index == self.index and 1 <= index <= 8, "wrong block order")
        binding = dict(self.binding, index=index)
        if op in ("before", "after"):
            expected = "after" if "before" in self.receipts else "before"
            require(set(request) == keys and op == expected and op not in self.receipts,
                    "wrong side order")
            item = self.take(binding, op)
            self.receipts[op] = item
            self.verify_sweep(binding, item)
            raw = item["snapshot"]
            return digest(receipt_bytes(item)), raw["started_ns"], raw["finished_ns"]

        require(op == "flush" and set(request) == keys | {"context"}, "invalid operation")
        require(self.receipts.keys() == {"before", "after"}, "missing boundary snapshot")
        ctx = request["context"]
        require(signature(ctx["binding"]) == signature(binding)
                and all(type(ctx[k]) is int and ctx[k] == v for k, v in self.limits.items()),
                "foreign binding or limits")
        started = self.clock(index)
        before, after = self.receipts["before"], self.receipts["after"]
        report = evaluate(ctx, before, after)
        require(all(report["groups"][group]["complete_and_moving"] for group in METRIC_GROUPS),
                "required CPU or runnable wait counters did not move")
        pin, _ = export_pair(self.root / f"{index:03}" / "pair", ctx, before, after)
        return pin, started, self.clock(index)

    def acknowledged_flush(self):
        self.receipts.clear()
        self.index += 1

    def preserve_incomplete(self, issue):
        if not self.receipts:
            return issue
        folder = self.root / f"{self.index:03}" / "incomplete"
        try:
            folder.mkdir(parents=True)
        except OSError as exc:
            return f"{issue}; saving incomplete receipts failed: {exc}"
        files = {f"{side}.json": value for side, value in self.receipts.items()}
        files["failure.json"] = dict(schema_version=1, issue=issue, release_eligible=False)
        failures = []
        for name, value in files.items():
            try:
                write(folder / name, value)
            except OSError as exc:
                failures.append(f"{name}: {exc}")
        if failures:
            return f"{issue}; saving incomplete receipts failed: {', '.join(failures)}"
        return issue


def serve(source, sink, observer):
    """Emit one acknowledgment per complete request. Failures close the channel."""
    while True:
        try:
            raw = source.readline(MAX_REQUEST + 1)
        except OSError as exc:
            print(observer.preserve_incomplete(f"request read failed: {exc}"), file=sys.stderr)
            return 1
        if not raw:
            if not observer.receipts:
                return 0
            print(observer.preserve_incomplete("EOF with unacknowledged block"), file=sys.stderr)
            return 1
        line = raw.removesuffix(b"\n")
        response = dict(request_sha256=digest(line))
        try:
            require(raw.endswith(b"\n") and len(raw) <= MAX_REQUEST, "invalid request frame")
            request = json.loads(line.decode("utf-8"), object_pairs_hook=unique,
                                 parse_constant=bad_constant)
            require(isinstance(request, dict), "expected JSON object")
            pin, start, end = observer.handle(request)
            response.update(ok=True, sha256=pin, started_ns=start, finished_ns=end)
        except (ValueError, KeyError, TypeError, IndexError, OSError, RecursionError) as exc:
            response.update(ok=False, error=observer.preserve_incomplete(str(exc)))
        try:
            sink.write((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))
            sink.flush()
        except OSError as exc:
            issue = f"ACK write failed: {exc}"
            if response["ok"]:
                issue = observer.preserve_incomplete(issue)
            print(issue, file=sys.stderr)
            return 1
        if not response["ok"]:
            return 1
        if request["op"] == "flush":
            observer.acknowledged_flush()


if __name__ == "__main__":
    sys.exit(serve(sys.stdin.buffer, sys.stdout.buffer, Observer(Path.cwd())))
