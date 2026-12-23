"""Exercise the idle handshake and archive without starting a helper or server."""
import copy
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from idle199 import FIELDS, IdleObserver, digest, import_idle_pair, signature
from edges197 import evaluate
from model197 import sample
from observer198 import Observer, RejectedSweep, serve

MS = 1_000_000
AREA = Path("target/od7-pipeline-075/section-199/helper")


def context(index=1):
    roles = ("client", "member-0", "member-1", "member-2")
    roster = {}
    for pid, role in enumerate(roles, start=10):
        grid = [] if role == "client" else [dict(tid=pid + 10, start_ticks=20)]
        roster[role] = dict(pid=pid, start_ticks=10, main_cpu=list(range(8)), grid=grid)
    binding = dict(roster=roster, kind="diagnostic", position="aa", index=index,
                   leader=2, term=1, clock="CLOCK_MONOTONIC", time_namespace="time:[199]")
    for name in ("fixture", "plan", "boot", "map", "registration"):
        binding[name + "_sha256"] = signature(name)
    bridge = (100 + 50 * (index - 1)) * MS
    start = bridge + 20 * MS
    drain = start + 2 * MS
    return dict(scope="idle199", issued=0, binding=binding, connected_ns=bridge - 10 * MS,
                bridge_ns=bridge, start_ns=start, drain_ns=drain, gate_ns=drain + 10 * MS,
                after_ns=drain + 12 * MS, max_sweep_ns=10 * MS, max_extra_ns=40 * MS)


class IdleTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=AREA)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = context()
        self.edit = lambda raw, side: None
        self.calls = []
        self.clock_calls = 0
        self.observer = IdleObserver(self.root, sampler=self.sample, clock=self.now)
        self.frames = [self.init(), *self.block(1)]

    def now(self, index):
        self.clock_calls += 1
        return context(index)["after_ns"] + self.clock_calls

    def init(self):
        return dict(op="init", index=0, binding=self.ctx["binding"],
                    limits={k: self.ctx[k] for k in ("max_sweep_ns", "max_extra_ns")})

    def block(self, index):
        (self.root / f"{index:03}").mkdir()
        return [dict(op=op, index=index) for op in ("before", "after")] + [
            dict(op="flush", index=index, context=context(index)),
        ]

    def sample(self, binding, side):
        self.calls.append((binding["index"], side))
        ctx = context(binding["index"])
        if side == "init":
            ctx["bridge_ns"] -= 20 * MS
        raw = sample(ctx, "after" if side == "after" else "before")["snapshot"]
        proc = raw["processes"]["member-0"]
        extra = dict(proc["tasks"][-1])
        extra.update(tid=100, name="ordinary", allowed_cpus=[6],
                     started_ns=proc["finished_ns"] - 200_000, finished_ns=proc["finished_ns"] - 100_000)
        proc["tasks"].append(extra)
        for proc in raw["processes"].values():
            for row in proc["tasks"]:
                row.update(dict.fromkeys(FIELDS, 0))
        self.raw = raw
        self.edit(raw, side)
        return raw

    def exchange(self, frames=None, sink=None):
        frames = self.frames if frames is None else frames
        encoded = [json.dumps(req).encode() for req in frames]
        sink = io.BytesIO() if sink is None else sink
        with patch("observer198.sys.stderr", new=io.StringIO()):
            code = serve(io.BytesIO(b"\n".join(encoded) + b"\n"), sink, self.observer)
        replies = [json.loads(line) for line in sink.getvalue().splitlines()]
        for reply, original in zip(replies, encoded):
            self.assertEqual(reply["request_sha256"], digest(original))
        return code, replies

    def check_rejection(self, frames, message):
        code, replies = self.exchange(frames)
        self.assertEqual(code, 1)
        self.assertFalse(replies[-1]["ok"])
        self.assertIn(message, replies[-1]["error"])
        return replies[-1]

    def test_idle_counters_can_all_stay_at_zero_in_eight_short_pairs(self):
        frames = self.frames + [request for index in range(2, 9) for request in self.block(index)]
        code, replies = self.exchange(frames)
        self.assertEqual(code, 0)
        self.assertEqual(len(replies), 25)
        self.assertEqual(replies[0]["sha256"], digest((self.root / "preflight.json").read_bytes()))
        for index in range(1, 9):
            block = self.root / f"{index:03}"
            pair = block / "pair"
            acks = replies[index * 3 - 2:index * 3 + 1]
            self.assertTrue(all(ack["ok"] for ack in acks))
            for ack, name in zip(acks, ("before.json", "after.json", "manifest.json")):
                self.assertEqual(ack["sha256"], digest((pair / name).read_bytes()))
            ctx, before, after = import_idle_pair(pair, acks[-1]["sha256"], signature(context(index)))
            self.assertEqual(ctx["drain_ns"] - ctx["start_ns"], 2 * MS)
            self.assertEqual(ctx["issued"], 0)
            self.assertEqual(before["snapshot"]["processes"]["client"]["tasks"][0]["cpu_ns"], 0)
            self.assertEqual(after["snapshot"]["processes"]["client"]["tasks"][0]["cpu_ns"], 0)
            timing = json.loads((block / "pair-timing.json").read_bytes())
            self.assertEqual(timing["manifest_sha256"], acks[-1]["sha256"])
            self.assertLess(acks[-1]["started_ns"], timing["started_ns"])
            self.assertLess(timing["started_ns"], timing["finished_ns"])
            self.assertLess(timing["finished_ns"], acks[-1]["finished_ns"])
        self.assertEqual(self.calls, [(1, "init")] + [(i, s) for i in range(1, 9) for s in ("before", "after")])

    def test_old_helper_rejects_idle_preflight_and_old_evaluator_requires_issuance(self):
        self.observer = Observer(self.root, sampler=self.sample, clock=self.now)
        self.check_rejection(self.frames, "have not registered activity")
        with self.assertRaisesRegex(ValueError, "not positive: issued"):
            evaluate(self.ctx, {}, {})

    def test_missing_counter_saves_preflight_and_refuses_first_boundary(self):
        self.edit = lambda raw, _: raw["processes"]["client"]["tasks"][0].update(cpu_ns=None)
        self.check_rejection(self.frames, "missing counters: cpu_ns")
        self.assertEqual(self.calls, [(1, "init")])
        self.assertTrue((self.root / "preflight.json").is_file())
        self.assertTrue((self.root / "failure.json").is_file())

    def test_change_from_preflight_refuses_boundary(self):
        cases = (
            ("mask", lambda row: row.update(allowed_cpus=[7]), "identity or affinity changed"),
            ("identity", lambda row: row.update(start_ticks=99), "identity or affinity changed"),
            ("counter", lambda row: row.update(cpu_ns=1), "counter reset: cpu_ns"),
            ("clock", None, "clock or boot"),
            ("roster", None, "lost TIDs [100]"),
            ("grid", None, "grid task"),
            ("process", None, "process identity"),
            ("config", None, "scheduler configuration changed"),
        )
        for name, change, error in cases:
            with self.subTest(name=name):
                root = self.root / name
                root.mkdir()
                self.observer = IdleObserver(root, sampler=self.sample, clock=self.now)

                def edit(raw, side):
                    proc = raw["processes"]["member-0"]
                    if change and side == ("init" if name == "counter" else "before"):
                        change(proc["tasks"][-1])
                    if side == "before":
                        if name == "clock":
                            raw["time_namespace"] = "time:[200]"
                        if name == "roster":
                            proc["tasks"].pop()
                        if name == "grid":
                            proc["tasks"][1]["allowed_cpus"] = [7]
                        if name == "process":
                            proc["start_ticks"] = 99
                        if name == "config":
                            raw["sched_schedstats"] = 1

                self.edit = edit
                self.check_rejection(self.frames, error)
                self.assertTrue((root / "001/incomplete/before.json").is_file())
                self.assertFalse((root / "001/pair").exists())

    def test_rejects_invalid_scope_order_issuance_fences_and_limits(self):
        cases = (
            ("scope", "other", "invalid idle context"),
            ("issued", 1, "invalid idle context"),
            ("issued", False, "invalid idle context"),
            ("start_ns", self.ctx["start_ns"] - 1, "start lead"),
            ("drain_ns", self.ctx["start_ns"] - 1, "fence order"),
            ("bridge_ns", self.ctx["bridge_ns"] - 2 * MS, "start lead"),
            ("gate_ns", self.ctx["drain_ns"] + 2 * MS, "wrong side of fence"),
            ("max_extra_ns", 1, "foreign binding or limits"),
        )
        for index, (field, value, message) in enumerate(cases):
            with self.subTest(field=field, value=value):
                root = self.root / str(index)
                root.mkdir()
                self.observer = IdleObserver(root, sampler=self.sample, clock=self.now)
                frames = copy.deepcopy(self.frames)
                frames[-1]["context"][field] = value
                self.check_rejection(frames, message)
                self.assertTrue((root / "001/incomplete/context.json").is_file())
                self.assertFalse((root / "001/pair").exists())

    def test_before_extra_gap_and_sweep_limits_are_enforced(self):
        for name, max_extra, max_sweep, error in (
            ("gap", 25 * MS, 10 * MS, "excess boundary gap"),
            ("sweep", 40 * MS, 4 * MS, "sweep length"),
        ):
            with self.subTest(name=name):
                root = self.root / name
                root.mkdir()
                self.observer = IdleObserver(root, sampler=self.sample, clock=self.now)
                limits = dict(max_extra_ns=max_extra, max_sweep_ns=max_sweep)
                frames = copy.deepcopy(self.frames)
                frames[0]["limits"].update(limits)
                frames[-1]["context"].update(limits)
                self.check_rejection(frames, error)

    def test_archive_rechecks_both_pins_and_rejects_lost_bytes(self):
        code, replies = self.exchange()
        self.assertEqual(code, 0)
        pin = replies[-1]["sha256"]
        archived = self.root / "archive"
        shutil.copytree(self.root / "001/pair", archived)
        import_idle_pair(archived, pin, signature(self.ctx))
        with self.assertRaisesRegex(ValueError, "foreign idle context"):
            import_idle_pair(archived, pin, signature("foreign"))
        with self.assertRaisesRegex(ValueError, "manifest.json"):
            import_idle_pair(archived, signature("foreign"), signature(self.ctx))
        with (archived / "context.json").open("ab") as out:
            out.write(b"\n")
        with self.assertRaisesRegex(ValueError, "context.json"):
            import_idle_pair(archived, pin, signature(self.ctx))
        (archived / "after.json").unlink()
        with self.assertRaisesRegex(ValueError, "inventory"):
            import_idle_pair(archived, pin, signature(self.ctx))

    def test_lost_readback_leaves_receipts_and_refuses_acknowledgment(self):
        original = Path.read_bytes

        def read(path):
            raw = original(path)
            return raw[:-1] if path.name == "after.json" and path.parent.name == "pair" else raw

        with patch.object(Path, "read_bytes", read):
            self.check_rejection(self.frames, "idle pair readback: after.json")
        self.assertTrue((self.root / "001/incomplete/after.json").is_file())
        self.assertFalse((self.root / "001/pair-timing.json").exists())
        self.assertEqual(self.observer.index, 1)

    def test_lost_ack_retains_boundary_receipts(self):
        class ClosedOnFlush(io.BytesIO):
            def write(self, data):
                if self.getvalue().count(b"\n") == 3:
                    raise BrokenPipeError("lost flush ACK")
                return super().write(data)

        code, replies = self.exchange(sink=ClosedOnFlush())
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 3)
        failure = json.loads((self.root / "001/incomplete/failure.json").read_bytes())
        self.assertIn("lost flush ACK", failure["issue"])
        self.assertEqual(self.observer.index, 1)

    def test_rejected_sweep_preserves_returned_preflight(self):
        def edit(raw, _side):
            raise RejectedSweep("namespace changed during sweep", raw)

        self.edit = edit
        self.check_rejection(self.frames, "namespace changed during sweep")
        self.assertTrue((self.root / "preflight.json").is_file())

    def process_ticks(self, pid):
        return dict(start_ticks=10, user_ticks=0, system_ticks=0, sampled_ns=self.raw["finished_ns"] + pid)

    def test_process_ticks_are_included_in_sweep_and_pin(self):
        self.observer.process_sampler = self.process_ticks
        code, replies = self.exchange()
        self.assertEqual(code, 0)
        files = [self.root / "preflight.json", self.root / "001/pair/before.json",
                 self.root / "001/pair/after.json"]
        for path, ack in zip(files, replies):
            item = json.loads(path.read_bytes())
            raw = item.get("snapshot", item)
            ticks = raw["process_ticks"]
            self.assertEqual(set(ticks), set(self.ctx["binding"]["roster"]))
            self.assertEqual(ack["finished_ns"], max(row["sampled_ns"] for row in ticks.values()))
            self.assertEqual(ack["sha256"], digest(path.read_bytes()))

    def test_lost_process_entry_persists_partial_read(self):
        def process_ticks(pid):
            if pid == 11 and self.calls[-1][1] == "before":
                raise FileNotFoundError("stat disappeared")
            return self.process_ticks(pid)

        self.observer.process_sampler = process_ticks
        self.check_rejection(self.frames, "process ticks for member-0 PID 11: stat disappeared")
        partial = json.loads((self.root / "001/incomplete/before.json").read_bytes())
        self.assertEqual(set(partial["snapshot"]["process_ticks"]), {"client"})

    def test_process_tick_regression_stops_the_observation(self):
        def process_ticks(pid):
            return dict(self.process_ticks(pid), user_ticks=1 if self.calls[-1][1] == "init" else 0)

        self.observer.process_sampler = process_ticks
        self.check_rejection(self.frames, "process counter reset: user_ticks")


if __name__ == "__main__":
    unittest.main()
