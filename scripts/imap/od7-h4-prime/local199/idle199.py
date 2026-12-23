"""Idle-only CPU snapshots using the §198 controller handshake."""
import json
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local198"))
from observer198 import (
    LIMIT_KEYS, Observer, RejectedSweep, bad_constant, digest, receipt_bytes, require,
    serve, write,
)
from edges197 import (
    FILES, FIELDS, ROLES, check_snapshot, positive, process_map, require_key, signature, unique,
)
from snapshot197 import task_stat

SCOPE = "idle199"
START_LEAD_NS = 20_000_000
FENCES = ("connected_ns", "bridge_ns", "start_ns", "drain_ns", "gate_ns", "after_ns")
CONTEXT_KEYS = {"scope", "issued", "binding", *FENCES, *LIMIT_KEYS}
IDENTITY_FIELDS = ("start_ticks", "name", "allowed_cpus")
TICK_FIELDS = ("user_ticks", "system_ticks")


def sample_process_ticks(pid):
    row = task_stat(Path("/proc") / str(pid) / "stat", pid)
    return {name: row[name] for name in ("start_ticks", *TICK_FIELDS)} | {
        "sampled_ns": time.monotonic_ns(),
    }


def check_binding(binding):
    require(binding["kind"] == "diagnostic" and binding["position"] == "aa"
            and positive(binding["index"]) and binding["index"] <= 8
            and type(binding["leader"]) is int and binding["leader"] == 2
            and type(binding["term"]) is int and binding["term"] == 1,
            "invalid idle binding")
    require(binding["clock"] == "CLOCK_MONOTONIC"
            and re.fullmatch(r"time:\[[1-9][0-9]*\]", binding["time_namespace"]), "invalid clock")
    for field in ("registration", "boot", "map", "plan", "fixture"):
        require_key(binding[field + "_sha256"])
    pids = process_map(binding)
    require(set(pids) == ROLES and len(set(pids.values())) == 4
            and all(map(positive, pids.values())), "invalid process roster")


def check_context(ctx):
    require(set(ctx) == CONTEXT_KEYS and ctx["scope"] == SCOPE
            and type(ctx["issued"]) is int and ctx["issued"] == 0, "invalid idle context or issued")
    check_binding(ctx["binding"])
    require(all(positive(ctx[key]) for key in (*FENCES, *LIMIT_KEYS)), "invalid idle fences or limits")
    connected, bridge, start, drain, gate, after = (ctx[key] for key in FENCES)
    require(connected < bridge and start == bridge + START_LEAD_NS
            and start <= drain < gate <= after, "invalid idle fence order or start lead")


def check_available(tasks):
    for tid, (_, _, row) in tasks.items():
        missing = [field for field in FIELDS if row[field] is None]
        require(not missing, f"TID {tid} missing counters: {', '.join(missing)}")


def check_process_ticks(raw):
    ticks = raw.get("process_ticks")
    if ticks is None:
        return
    require(set(ticks) == ROLES, "missing process ticks")
    for role, row in ticks.items():
        process = raw["processes"][role]
        require(set(row) == {"start_ticks", "sampled_ns", *TICK_FIELDS}
                and positive(row["start_ticks"]) and row["start_ticks"] == process["start_ticks"],
                f"{role} process tick identity changed")
        require(positive(row["sampled_ns"])
                and process["finished_ns"] <= row["sampled_ns"] <= raw["finished_ns"],
                f"{role} process ticks outside sweep")
        require(all(type(row[k]) is int and row[k] >= 0 for k in TICK_FIELDS),
                f"{role} invalid process ticks")


def check_continuity(older, newer, old_tasks, new_tasks):
    require(older["finished_ns"] <= newer["started_ns"], "snapshot time regressed")
    require(all(older[k] == newer[k] for k in ("ticks_per_second", "sched_schedstats")),
            "scheduler configuration changed")
    if old_tasks.keys() != new_tasks.keys():
        lost = sorted(old_tasks.keys() - new_tasks.keys())
        added = sorted(new_tasks.keys() - old_tasks.keys())
        raise ValueError(f"task roster changed (lost TIDs {lost}, added TIDs {added})")
    for tid, (role, group, old) in old_tasks.items():
        current_role, current_group, new = new_tasks[tid]
        require((role, group) == (current_role, current_group)
                and all(old[key] == new[key] for key in IDENTITY_FIELDS),
                f"TID {tid} identity or affinity changed")
        for field in FIELDS:
            require(new[field] >= old[field], f"TID {tid} counter reset: {field}")
    require(("process_ticks" in older) == ("process_ticks" in newer), "process tick coverage changed")
    if "process_ticks" in older:
        for role, old in older["process_ticks"].items():
            new = newer["process_ticks"][role]
            for field in TICK_FIELDS:
                require(new[field] >= old[field], f"{role} process counter reset: {field}")


def check_pair(ctx, before, after):
    check_context(ctx)
    left = check_snapshot(ctx, "before", before)
    right = check_snapshot(ctx, "after", after)
    check_available(left)
    check_available(right)
    check_process_ticks(before["snapshot"])
    check_process_ticks(after["snapshot"])
    check_continuity(before["snapshot"], after["snapshot"], left, right)


def import_idle_pair(folder, manifest_pin, context_pin):
    """Verify an archived idle pair against two independent pins."""
    require_key(manifest_pin)
    require_key(context_pin)
    entries = list(folder.iterdir())
    require({p.name for p in entries} == FILES | {"manifest.json"}
            and all(p.is_file() and not p.is_symlink() for p in entries), "idle pair inventory")

    def read(name, pin):
        raw = (folder / name).read_bytes()
        require(digest(raw) == pin, f"idle pair hash: {name}")
        return json.loads(raw, object_pairs_hook=unique, parse_constant=bad_constant)

    manifest = read("manifest.json", manifest_pin)
    require(set(manifest) == FILES, "idle pair manifest inventory")
    ctx = read("context.json", manifest["context.json"])
    require(signature(ctx) == context_pin, "foreign idle context")
    before = read("before.json", manifest["before.json"])
    after = read("after.json", manifest["after.json"])
    check_pair(ctx, before, after)
    return ctx, before, after


class IdleObserver(Observer):
    def __init__(self, root, *, sampler=None, clock=None, process_sampler=None):
        super().__init__(root, sampler=sampler, clock=clock)
        self.process_sampler = sample_process_ticks if sampler is None else process_sampler
        self.previous = None
        self.pending_context = None

    def take(self, binding, side):
        item = super().take(binding, side)
        if self.process_sampler is None:
            return item
        raw = item["snapshot"]
        ticks = raw["process_ticks"] = {}
        try:
            for role, pid in process_map(binding).items():
                row = ticks[role] = self.process_sampler(pid)
                require(row["sampled_ns"] >= raw["finished_ns"], f"{role} process tick time regressed")
                raw["finished_ns"] = row["sampled_ns"]
        except (ValueError, KeyError, TypeError, OSError) as exc:
            if side != "init":
                self.receipts[side] = item
            raise RejectedSweep(f"process ticks for {role} PID {pid}: {exc}", raw) from exc
        return item

    def init(self, request):
        require(self.binding is None, "observer already initialized")
        binding, limits = request["binding"], request["limits"]
        check_binding(binding)
        require(binding["index"] == 1, "invalid initial binding index")
        require(set(limits) == LIMIT_KEYS and all(map(positive, limits.values())), "invalid limits")
        self.limits = limits
        path = self.root / "preflight.json"
        try:
            item = self.take(binding, "init")
        except RejectedSweep as exc:
            write(path, exc.snapshot_data)
            raise
        raw = item["snapshot"]
        pin = write(path, raw)
        require(pin == digest(receipt_bytes(raw)), "preflight readback failed")
        self.verify_sweep(binding, item)
        self.binding = binding
        return pin, raw["started_ns"], raw["finished_ns"]

    def verify_sweep(self, binding, item):
        tasks = super().verify_sweep(binding, item)
        raw = item["snapshot"]
        check_process_ticks(raw)
        if self.previous is not None:
            old_raw, old_tasks = self.previous
            check_continuity(old_raw, raw, old_tasks, tasks)
        self.previous = raw, tasks
        return tasks

    def handle(self, request):
        if request["op"] != "flush":
            return super().handle(request)

        index = request["index"]
        require(self.binding is not None, "observer not initialized")
        require(type(index) is int and index == self.index and 1 <= index <= 8, "wrong block order")
        require(set(request) == {"op", "index", "context"}, "invalid flush")
        require(self.receipts.keys() == {"before", "after"}, "missing boundary snapshot")
        ctx = self.pending_context = request["context"]
        started = self.clock(index)
        check_context(ctx)
        require(signature(ctx["binding"]) == signature(dict(self.binding, index=index))
                and all(ctx[k] == v for k, v in self.limits.items()), "foreign binding or limits")
        require(ctx["after_ns"] <= started, "idle fence after flush began")
        before, after = self.receipts["before"], self.receipts["after"]
        check_pair(ctx, before, after)
        pin = self.export(index, ctx, before, after)
        finished = self.clock(index)
        require(finished > started, "flush time did not advance")
        return pin, started, finished

    def export(self, index, ctx, before, after):
        block = self.root / f"{index:03}"
        folder = block / "pair"
        files = {f"{name}.json": receipt_bytes(data) for name, data in
                 (("context", ctx), ("before", before), ("after", after))}
        manifest = receipt_bytes({name: digest(raw) for name, raw in files.items()})
        pin = digest(manifest)
        files["manifest.json"] = manifest
        folder.mkdir()
        started = self.clock(index)
        for name, raw in files.items():
            with (folder / name).open("xb") as output:
                require(output.write(raw) == len(raw), f"short write: {name}")
        finished = self.clock(index)
        require(finished > started, "pair write time did not advance")
        for name, raw in files.items():
            require((folder / name).read_bytes() == raw, f"idle pair readback: {name}")
        timing = dict(schema_version=1, scope=SCOPE, manifest_sha256=pin,
                      started_ns=started, finished_ns=finished)
        timing_pin = write(block / "pair-timing.json", timing)
        require(timing_pin == digest(receipt_bytes(timing)), "pair timing readback failed")
        return pin

    def acknowledged_flush(self):
        super().acknowledged_flush()
        self.pending_context = None

    def preserve_incomplete(self, issue):
        if self.receipts:
            result = super().preserve_incomplete(issue)
            if self.pending_context is not None:
                path = self.root / f"{self.index:03}" / "incomplete" / "context.json"
                try:
                    write(path, self.pending_context)
                except OSError as exc:
                    return f"{result}; saving idle context failed: {exc}"
            return result
        try:
            write(self.root / "failure.json",
                  dict(schema_version=1, scope=SCOPE, issue=issue, release_eligible=False))
        except OSError as exc:
            return f"{issue}; saving idle failure failed: {exc}"
        return issue


if __name__ == "__main__":
    sys.exit(serve(sys.stdin.buffer, sys.stdout.buffer, IdleObserver(Path.cwd())))
