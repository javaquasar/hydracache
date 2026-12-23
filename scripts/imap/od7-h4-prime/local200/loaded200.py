"""CPU boundary helper for the single local §200 C1 calibration."""
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local199"))
from idle199 import (
    FENCES, START_LEAD_NS, IdleObserver, check_available, check_process_ticks,
    check_continuity as check_idle_continuity, sample_process_ticks,
)
from observer198 import RejectedSweep, bad_constant, digest, receipt_bytes, require, serve, write
from edges197 import FILES, ROLES, check_snapshot, positive, process_map, require_key, signature, unique
from snapshot197 import task_stat

SCOPE = "loaded200"
LIMITS = dict(max_sweep_ns=16_000_000, max_extra_ns=40_000_000)
MAX_POST_NS = 16_000_000
REFERENCE_SHA256 = "6047b07dd52c756d395245bb2e9fcd43ef81f86cb3661890012700eabe56e05d"
MAIN_CPUS = list(range(8))
COUNTS = ("issued", "warm", "scored", "drained")
DIGESTS = tuple(field + "_sha256" for field in ("registration", "boot", "map", "plan", "fixture"))
CONTEXT_KEYS = {"binding", *COUNTS, *FENCES, *LIMITS}


def valid_mask(mask):
    return (isinstance(mask, list) and bool(mask)
            and all(type(cpu) is int and cpu >= 0 for cpu in mask)
            and mask == sorted(set(mask)))


def sample_helper():
    pid = os.getpid()
    stat = task_stat(Path("/proc") / str(pid) / "stat", pid)
    return dict(pid=pid, allowed_cpus=sorted(os.sched_getaffinity(0)), start_ticks=stat["start_ticks"])


def load_reference(path):
    raw = path.read_bytes()
    require(digest(raw) == REFERENCE_SHA256, "foreign §199 reference snapshot")
    return json.loads(raw, object_pairs_hook=unique, parse_constant=bad_constant)


def task_profiles(process):
    profiles = {"main": [], "grid": [], "other": []}
    for row in process["tasks"]:
        name, mask = row["name"], row["allowed_cpus"]
        require(isinstance(name, str) and valid_mask(mask), "invalid reference comparison task")
        kind = "main" if row["tid"] == process["pid"] else "grid" if name == "hydracache-grid" else "other"
        profiles[kind].append(dict(name=name, allowed_cpus=mask))
    for entries in profiles.values():
        entries.sort(key=lambda item: (item["name"], item["allowed_cpus"]))
    return profiles


def compare_reference(reference, current, phase):
    require(set(reference["processes"]) == set(current["processes"]) == ROLES,
            "incomplete process roster for §199 reference comparison")
    roles = {}
    for role in sorted(ROLES):
        baseline = task_profiles(reference["processes"][role])
        live = task_profiles(current["processes"][role])
        matches = {group: baseline[group] == live[group] for group in baseline}
        masks = [[entry["allowed_cpus"] for entry in source["main"]] for source in (baseline, live)]
        roles[role] = dict(reference=baseline, current=live, matches=matches,
                           required_match=matches["grid"] and masks == [[MAIN_CPUS], [MAIN_CPUS]])
    return dict(schema_version=1, scope=SCOPE, phase=phase, reference_sha256=REFERENCE_SHA256,
                required_match=all(report["required_match"] for report in roles.values()), roles=roles)


def check_binding(binding):
    require(set(binding) == {"kind", "position", "index", "leader", "term", "clock",
                             "time_namespace", "roster", *DIGESTS}
            and binding["kind"] == "diagnostic" and binding["position"] == "cpu200"
            and all(type(binding[k]) is int and binding[k] == v
                    for k, v in (("index", 1), ("leader", 2), ("term", 1))), "invalid §200 binding")
    require(binding["clock"] == "CLOCK_MONOTONIC"
            and re.fullmatch(r"time:\[[1-9][0-9]*\]", binding["time_namespace"]), "invalid clock")
    for field in DIGESTS:
        require_key(binding[field])
    pids = process_map(binding)
    require(set(pids) == ROLES and len(set(pids.values())) == 4 and all(map(positive, pids.values())),
            "invalid process roster")
    registered_tids = set(pids.values())
    for role, row in binding["roster"].items():
        require(set(row) == {"pid", "start_ticks", "main_cpu", "grid"}
                and positive(row["start_ticks"]) and valid_mask(row["main_cpu"]),
                f"invalid process binding: {role}")
        grid = row["grid"]
        require(isinstance(grid, list) and bool(grid) == (role != "client"), f"invalid grid set: {role}")
        for task in grid:
            require(set(task) == {"tid", "start_ticks"} and positive(task["tid"])
                    and task["tid"] not in registered_tids and positive(task["start_ticks"]),
                    f"invalid grid binding: {role}")
            registered_tids.add(task["tid"])


def check_limits(limits):
    require(limits == LIMITS and all(map(positive, limits.values())), "invalid §200 limits")


def check_context(ctx):
    require(set(ctx) == CONTEXT_KEYS, "invalid §200 context")
    check_binding(ctx["binding"])
    check_limits({field: ctx[field] for field in LIMITS})
    for field in (*COUNTS, *FENCES):
        require(positive(ctx[field]), f"not positive: {field}")
    issued, warm, scored, drained = (ctx[field] for field in COUNTS)
    require(issued == warm + scored + drained and drained == 1 and issued <= 100_000,
            "invalid issued counts")
    connected, bridge, start, drain, gate, after = (ctx[field] for field in FENCES)
    require(connected < bridge and bridge + START_LEAD_NS <= start
            and start + 32_000_000_000 <= drain < gate <= after, "invalid interval or start lead")


def check_complete(raw, tasks):
    check_available(tasks)
    require(all(isinstance(row["name"], str) and row["name"] for _, _, row in tasks.values()),
            "invalid task name")
    require(type(raw["schema_version"]) is int and
            (raw["sched_schedstats"] is None or type(raw["sched_schedstats"]) is int),
            "invalid snapshot schema or scheduler configuration")
    require(isinstance(raw.get("process_ticks"), dict), "missing process ticks")
    check_process_ticks(raw)
    helper = raw.get("helper")
    require(isinstance(helper, dict) and set(helper) == {"pid", "allowed_cpus", "start_ticks"}
            and positive(helper["pid"]) and helper["pid"] not in tasks
            and positive(helper["start_ticks"]) and valid_mask(helper["allowed_cpus"]),
            "invalid helper identity or affinity")


def check_continuity(older, newer, old_tasks, new_tasks):
    check_idle_continuity(older, newer, old_tasks, new_tasks)
    require(older["helper"] == newer["helper"], "helper identity or affinity changed")


def check_sweep(ctx, side, item):
    require(type(item["schema_version"]) is int, "invalid receipt")
    tasks = check_snapshot(ctx, side, item)
    check_complete(item["snapshot"], tasks)
    return tasks


def validate_sweep(binding, limits, item):
    """Validate a receipt without fences that are only available at flush."""
    raw = item["snapshot"]
    lo, hi = raw["started_ns"], raw["finished_ns"]
    side = item["side"]
    require(side in ("before", "after"), "invalid receipt side")
    envelope = dict(binding=binding, connected_ns=lo, bridge_ns=hi, start_ns=hi,
                    drain_ns=lo, gate_ns=hi, **limits)
    return check_sweep(envelope, side, item)


def check_pair(ctx, before, after):
    check_context(ctx)
    left = check_sweep(ctx, "before", before)
    right = check_sweep(ctx, "after", after)
    first, last = before["snapshot"], after["snapshot"]
    require(last["finished_ns"] - ctx["drain_ns"] <= MAX_POST_NS, "excess post-drain gap")
    check_continuity(first, last, left, right)
    return left, right


def import_loaded_pair(folder, manifest_pin, context_pin):
    """Read the pair using independent pins for the manifest and expected context."""
    require_key(manifest_pin)
    require_key(context_pin)
    entries = list(folder.iterdir())
    require(not folder.is_symlink() and {p.name for p in entries} == FILES | {"manifest.json"}
            and all(p.is_file() and not p.is_symlink() for p in entries), "§200 pair inventory")

    def read(name, pin):
        require_key(pin)
        raw = (folder / name).read_bytes()
        require(digest(raw) == pin, f"§200 pair hash: {name}")
        return json.loads(raw, object_pairs_hook=unique, parse_constant=bad_constant)

    manifest = read("manifest.json", manifest_pin)
    require(set(manifest) == FILES, "§200 pair manifest inventory")
    ctx = read("context.json", manifest["context.json"])
    require(signature(ctx) == context_pin, "foreign §200 context")
    before = read("before.json", manifest["before.json"])
    after = read("after.json", manifest["after.json"])
    check_pair(ctx, before, after)
    return ctx, before, after


def write_verified(path, raw):
    pin = write(path, raw)
    require(pin == digest(receipt_bytes(raw)), f"{path.name} readback failed")
    return pin


class LoadedObserver(IdleObserver):
    def __init__(self, root, *, sampler=None, clock=None, process_sampler=sample_process_ticks,
                 helper_sampler=sample_helper, reference=None):
        super().__init__(root, sampler=sampler, clock=clock, process_sampler=process_sampler)
        self.helper_sampler = helper_sampler
        self.reference = reference
        self.prepared = False

    def take(self, binding, side):
        item = super().take(binding, side)
        raw = item["snapshot"]
        try:
            raw["helper"] = self.helper_sampler()
            finished = self.clock(self.index)
            require(finished >= raw["finished_ns"], "helper sample time regressed")
            raw["finished_ns"] = finished
        except (ValueError, KeyError, TypeError, OSError) as exc:
            if side in ("before", "after"):
                self.receipts[side] = item
            raise RejectedSweep(f"helper identity or affinity: {exc}", raw) from exc
        return item

    def verify_sweep(self, binding, item):
        tasks = validate_sweep(binding, self.limits, item)
        raw = item["snapshot"]
        if self.previous is not None:
            old_raw, old_tasks = self.previous
            check_continuity(old_raw, raw, old_tasks, tasks)
        self.previous = raw, tasks
        return tasks

    def save_sweep(self, binding, side, name):
        path = self.root / name
        try:
            item = self.take(binding, side)
        except RejectedSweep as exc:
            write_verified(path, exc.snapshot_data)
            self.receipts.pop(side, None)
            raise
        raw = item["snapshot"]
        pin = write_verified(path, raw)
        if self.reference is not None:
            report = compare_reference(self.reference, raw, side)
            write_verified(self.root / f"reference-{side}.json", report)
            require(report["required_match"], "mandatory main affinity or grid profile differs from §199")
        self.verify_sweep(binding, item)
        return pin, raw["started_ns"], raw["finished_ns"]

    def init(self, request):
        require(self.binding is None, "observer already initialized")
        binding, limits = request["binding"], request["limits"]
        check_binding(binding)
        check_limits(limits)
        self.limits = limits
        result = self.save_sweep(binding, "init", "preflight.json")
        self.binding = binding
        return result

    def handle(self, request):
        op, index = request["op"], request["index"]
        if op == "init":
            return super().handle(request)
        require(self.binding is not None, "observer not initialized")
        require(type(index) is int and index == self.index == 1, "wrong block order")
        if op == "prepared":
            require(set(request) == {"op", "index"} and not self.prepared, "wrong prepared order")
            result = self.save_sweep(self.binding, "prepared", "prepared.json")
            self.prepared = True
            return result
        require(self.prepared, "missing prepared sweep")
        if op != "flush":
            return super().handle(request)

        require(set(request) == {"op", "index", "context"}, "invalid flush")
        self.pending_context = request["context"]
        require(self.receipts.keys() == {"before", "after"}, "missing boundary snapshot")
        started = self.clock(index)
        ctx = self.pending_context
        check_context(ctx)
        require(signature(ctx["binding"]) == signature(self.binding), "foreign binding")
        require(ctx["after_ns"] <= started, "after fence exceeds flush start")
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
        folder.mkdir(parents=True)
        started = self.clock(index)
        for name, raw in files.items():
            with (folder / name).open("xb") as output:
                require(output.write(raw) == len(raw), f"short write: {name}")
        finished = self.clock(index)
        require(finished > started, "pair write time did not advance")
        for name, raw in files.items():
            require((folder / name).read_bytes() == raw, f"§200 pair readback: {name}")
        write_verified(block / "pair-timing.json", dict(schema_version=1, scope=SCOPE,
                       manifest_sha256=pin, started_ns=started, finished_ns=finished))
        return pin

    def preserve_incomplete(self, issue):
        if self.receipts:
            return super().preserve_incomplete(issue)
        try:
            failure = dict(schema_version=1, scope=SCOPE, issue=issue, release_eligible=False)
            if self.pending_context is not None:
                path = self.root / f"{self.index:03}" / "incomplete"
                path.mkdir(parents=True)
                write_verified(path / "context.json", self.pending_context)
                write_verified(path / "failure.json", failure)
            else:
                write_verified(self.root / "failure.json", failure)
        except (OSError, ValueError) as exc:
            return f"{issue}; saving §200 failure failed: {exc}"
        return issue


def main(root):
    try:
        reference = load_reference(root.parent / "reference199.json")
    except (ValueError, OSError) as exc:
        issue = LoadedObserver(root).preserve_incomplete(f"§199 reference: {exc}")
        print(issue, file=sys.stderr)
        return 1
    return serve(sys.stdin.buffer, sys.stdout.buffer, LoadedObserver(root, reference=reference))


if __name__ == "__main__":
    sys.exit(main(Path.cwd()))
