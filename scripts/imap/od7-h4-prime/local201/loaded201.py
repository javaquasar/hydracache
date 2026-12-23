"""CPU boundary helper for one registration of eight local C1 OFF blocks."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local200"))
from loaded200 import (
    LIMITS, MAIN_CPUS, MAX_POST_NS, LoadedObserver as CalibrationObserver,
    check_context as check_calibration_context, check_continuity,
    check_binding as check_calibration_binding, check_limits, check_sweep,
    compare_reference as compare_calibration_reference, load_reference, write_verified,
)
from edges197 import FILES, positive, require_key, signature, unique
from observer198 import (
    METRIC_GROUPS, RejectedSweep, bad_constant, digest, receipt_bytes, require,
    serve as serve_requests,
)

SCOPE = "cpu201"
BLOCKS = 8
MAX_FLUSH_NS = 10_000_000
ACTIVITY = ("cpu_ns", "runqueue_wait_ns", "timeslices")


def calibration_binding(binding):
    require(binding["position"] == SCOPE and positive(binding["index"])
            and binding["index"] <= BLOCKS, "invalid §201 binding")
    return dict(binding, position="cpu200", index=1)


def check_context(ctx):
    check_calibration_context(dict(ctx, binding=calibration_binding(ctx["binding"])))


def check_helper(raw):
    require(raw["helper"]["allowed_cpus"] == MAIN_CPUS, "helper affinity must be CPUs 0–7")


def check_pair(ctx, before, after):
    check_context(ctx)
    left = check_sweep(ctx, "before", before)
    right = check_sweep(ctx, "after", after)
    first, last = before["snapshot"], after["snapshot"]
    check_helper(first)
    check_helper(last)
    require(last["finished_ns"] - ctx["drain_ns"] <= MAX_POST_NS, "excess post-drain gap")
    check_continuity(first, last, left, right)

    totals = {group: dict.fromkeys(ACTIVITY, 0) for group in METRIC_GROUPS}
    for tid, (_, group, old) in left.items():
        if group in totals:
            new = right[tid][2]
            for field in ACTIVITY:
                totals[group][field] += new[field] - old[field]
    for group in sorted(totals):
        for field in ACTIVITY:
            require(totals[group][field] > 0, f"{group} counter did not advance: {field}")


def import_loaded_pair(folder, manifest_pin, context_pin):
    """Verify an archived pair against independent manifest and block context pins."""
    require_key(manifest_pin)
    require_key(context_pin)
    entries = list(folder.iterdir())
    require(not folder.is_symlink() and {path.name for path in entries} == FILES | {"manifest.json"}
            and all(path.is_file() and not path.is_symlink() for path in entries), "§201 pair inventory")

    def read(name, pin):
        require_key(pin)
        raw = (folder / name).read_bytes()
        require(digest(raw) == pin, f"§201 pair hash: {name}")
        return json.loads(raw, object_pairs_hook=unique, parse_constant=bad_constant)

    manifest = read("manifest.json", manifest_pin)
    require(set(manifest) == FILES, "§201 pair manifest inventory")
    ctx = read("context.json", manifest["context.json"])
    require(signature(ctx) == context_pin, "foreign §201 context")
    before = read("before.json", manifest["before.json"])
    after = read("after.json", manifest["after.json"])
    check_pair(ctx, before, after)
    return ctx, before, after


def compare_reference(reference, raw, side):
    report = compare_calibration_reference(reference, raw, side)
    for role in report["roles"].values():
        role["required_match"] = role["required_match"] and all(role["matches"].values())
    report["scope"] = SCOPE
    report["required_match"] = all(role["required_match"] for role in report["roles"].values())
    return report


class LoadedObserver(CalibrationObserver):
    def verify_sweep(self, binding, item):
        tasks = super().verify_sweep(binding, item)
        check_helper(item["snapshot"])
        return tasks

    def save_sweep(self, binding, side, path):
        try:
            item = self.take(binding, side)
        except RejectedSweep as exc:
            self.receipts.pop(side, None)
            write_verified(path, exc.snapshot_data)
            raise
        raw = item["snapshot"]
        pin = write_verified(path, raw)
        report = compare_reference(self.reference, raw, side)
        write_verified(path.with_name(f"reference-{side}.json"), report)
        self.verify_sweep(binding, item)
        require(report["required_match"], "task profiles differ from §199")
        return pin, raw["started_ns"], raw["finished_ns"]

    def init(self, request):
        require(self.binding is None, "observer already initialized")
        binding, limits = request["binding"], request["limits"]
        check_calibration_binding(calibration_binding(binding))
        require(binding["index"] == 1, "invalid initial binding index")
        check_limits(limits)
        require(self.reference is not None, "missing §199 reference snapshot")
        self.limits = limits
        result = self.save_sweep(binding, "init", self.root / "preflight.json")
        self.binding = binding
        return result

    def handle(self, request):
        op, index = request["op"], request["index"]
        keys = {"op", "index"}
        require(type(index) is int, "invalid index")
        if op == "init":
            require(index == 0 and set(request) == keys | {"binding", "limits"}, "invalid init")
            return self.init(request)

        require(self.binding is not None, "observer not initialized")
        require(index == self.index and 1 <= index <= BLOCKS, "wrong block order")
        binding = dict(self.binding, index=index)
        if op == "prepared":
            require(set(request) == keys and not self.prepared, "wrong prepared order")
            block = self.root / f"{index:03}"
            block.mkdir()
            result = self.save_sweep(binding, "prepared", block / "prepared.json")
            self.prepared = True
            return result

        require(self.prepared, "missing prepared sweep")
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
        ctx = self.pending_context = request["context"]
        require(self.receipts.keys() == {"before", "after"}, "missing boundary snapshot")
        started = self.clock(index)
        require(signature(ctx["binding"]) == signature(binding), "foreign binding")
        before, after = self.receipts["before"], self.receipts["after"]
        check_pair(ctx, before, after)
        require(ctx["after_ns"] <= started, "after fence exceeds flush start")
        pin = self.export(index, ctx, before, after)
        finished = self.clock(index)
        require(0 < finished - started <= MAX_FLUSH_NS, "flush outside registered time limit")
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
            require((folder / name).read_bytes() == raw, f"§201 pair readback: {name}")
        write_verified(block / "pair-timing.json", dict(schema_version=1, scope=SCOPE,
                       manifest_sha256=pin, started_ns=started, finished_ns=finished))
        return pin

    def acknowledged_flush(self):
        super().acknowledged_flush()
        self.prepared = False

    def preserve_incomplete(self, issue):
        block = self.root / f"{self.index:03}"
        failure = dict(schema_version=1, scope=SCOPE, issue=issue, release_eligible=False)
        folder = self.root
        files = {}
        if self.receipts or self.pending_context is not None or block.is_dir():
            folder = block / "incomplete"
            try:
                folder.mkdir(parents=True)
            except OSError as exc:
                return f"{issue}; saving §201 failure failed: {exc}"
            files.update({f"{side}.json": item for side, item in self.receipts.items()})
            if self.pending_context is not None:
                files["context.json"] = self.pending_context
        files["failure.json"] = failure
        errors = []
        for name, data in files.items():
            try:
                write_verified(folder / name, data)
            except (OSError, ValueError) as exc:
                errors.append(f"{name}: {exc}")
        if errors:
            return f"{issue}; saving §201 failure failed: {', '.join(errors)}"
        return issue


def serve(source, sink, observer):
    result = serve_requests(source, sink, observer)
    if result == 0 and observer.index != BLOCKS + 1:
        issue = observer.preserve_incomplete(f"EOF before all §201 blocks (next block {observer.index})")
        print(issue, file=sys.stderr)
        return 1
    return result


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
