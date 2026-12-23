"""Model all eight CPU boundary exchanges without starting a server or issuing GETs."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loaded201 import LIMITS, SCOPE, LoadedObserver, import_loaded_pair, main, serve
from edges197 import FIELDS, signature
from model197 import sample
from observer198 import digest

MS = 1_000_000
AREA = Path("target/od7-pipeline-075/section-201/helper")
HELPER = dict(pid=200, allowed_cpus=list(range(8)), start_ticks=5)


def context(index):
    roster = {}
    for pid, role in enumerate(("client", "member-0", "member-1", "member-2"), start=10):
        roster[role] = dict(pid=pid, start_ticks=10, main_cpu=list(range(8)),
                            grid=[] if role == "client" else [dict(tid=pid + 10, start_ticks=20)])
    binding = dict(roster=roster, kind="diagnostic", position=SCOPE, index=index,
                   leader=2, term=1, clock="CLOCK_MONOTONIC", time_namespace="time:[201]")
    for field in ("fixture", "plan", "boot", "map", "registration"):
        binding[field + "_sha256"] = signature(field)
    bridge = (100 + (index - 1) * 40_000) * MS
    start = bridge + 20 * MS
    drain = start + 32_000 * MS
    return dict(binding=binding, issued=501, warm=40, scored=460, drained=1,
                connected_ns=bridge - 25 * MS, bridge_ns=bridge, start_ns=start, drain_ns=drain,
                gate_ns=drain + 18 * MS, after_ns=drain + 19 * MS, **LIMITS)


def snapshot(ctx, side):
    raw = sample(ctx, side)["snapshot"]
    process = raw["processes"]["member-0"]
    process["tasks"].append(dict(process["tasks"][-1], tid=100, name="ordinary", allowed_cpus=[5],
                                 started_ns=process["finished_ns"] - 200_000,
                                 finished_ns=process["finished_ns"] - 100_000))
    return raw


class LoadedTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(parents=True, exist_ok=True)
        self.reset_model()

    def reset_model(self):
        temp = tempfile.TemporaryDirectory(dir=AREA)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.blocks = {index: context(index) for index in range(1, 9)}
        self.reference = snapshot(self.blocks[1], "before")
        self.calls = []
        self.flush_clocks = {}
        self.sample_finished = None
        self.flush_extra = 0
        self.shifts = {}
        self.edit = lambda raw, index, side: None
        self.observer = LoadedObserver(self.root, sampler=self.sample, clock=self.now,
                                      process_sampler=self.process_ticks, helper_sampler=self.helper,
                                      reference=self.reference)
        self.frames = [dict(op="init", index=0, binding=self.blocks[1]["binding"], limits=dict(LIMITS))]
        for index, ctx in self.blocks.items():
            self.frames.extend(dict(op=op, index=index) for op in ("prepared", "before", "after"))
            self.frames.append(dict(op="flush", index=index, context=ctx))

    def sample(self, binding, side):
        index = binding["index"]
        self.calls.append((index, side))
        ctx = dict(self.blocks[index])
        shift = {"init": -65 * MS, "prepared": -40 * MS}.get(side, 0)
        ctx["drain_ns" if side == "after" else "bridge_ns"] += shift + self.shifts.get((index, side), 0)
        raw = snapshot(ctx, "after" if side == "after" else "before")
        for process in raw["processes"].values():
            for row in process["tasks"]:
                row.update(dict.fromkeys(FIELDS, len(self.calls) * 10))
        self.edit(raw, index, side)
        self.sample_finished = raw["finished_ns"] + 500_000
        self.raw = raw
        return raw

    def now(self, index):
        if self.sample_finished is not None:
            finished, self.sample_finished = self.sample_finished, None
            return finished
        count = self.flush_clocks.get(index, 0) + 1
        self.flush_clocks[index] = count
        return self.blocks[index]["after_ns"] + count + (self.flush_extra if count == 4 else 0)

    def process_ticks(self, pid):
        return dict(start_ticks=10, user_ticks=len(self.calls), system_ticks=len(self.calls),
                    sampled_ns=self.raw["finished_ns"] + pid)

    def helper(self):
        return copy.deepcopy(HELPER)

    def exchange(self, frames=None, sink=None):
        frames = self.frames if frames is None else frames
        encoded = [json.dumps(req).encode() for req in frames]
        sink = io.BytesIO() if sink is None else sink
        with patch("loaded201.sys.stderr", new=io.StringIO()):
            code = serve(io.BytesIO(b"\n".join(encoded) + b"\n"), sink, self.observer)
        replies = [json.loads(line) for line in sink.getvalue().splitlines()]
        for reply, original in zip(replies, encoded):
            self.assertEqual(reply["request_sha256"], digest(original))
        return code, replies

    def assert_rejection(self, message, frames=None):
        code, replies = self.exchange(frames)
        self.assertEqual(code, 1)
        self.assertTrue(all(ack["ok"] for ack in replies[:-1]))
        self.assertFalse(replies[-1]["ok"])
        self.assertIn(message, replies[-1]["error"])
        return replies

    def read(self, rel):
        return json.loads((self.root / rel).read_bytes())

    def test_eight_ordered_blocks_bind_each_archive_and_keep_timings(self):
        code, replies = self.exchange()
        self.assertEqual((code, len(replies)), (0, 33))
        self.assertEqual(self.calls, [(1, "init"), *((i, op) for i in self.blocks
                                                    for op in ("prepared", "before", "after"))])
        self.assertEqual(replies[0]["sha256"], digest((self.root / "preflight.json").read_bytes()))
        self.assertTrue(self.read("reference-init.json")["required_match"])
        for index, ctx in self.blocks.items():
            block = self.root / f"{index:03}"
            pair = block / "pair"
            for name, ack in zip(("prepared.json", "pair/before.json", "pair/after.json", "pair/manifest.json"),
                                 replies[index * 4 - 3:index * 4 + 1], strict=True):
                raw = (block / name).read_bytes()
                self.assertEqual(ack["sha256"], digest(raw))
                self.assertTrue(ack["ok"])
                if name != "pair/manifest.json":
                    receipt = json.loads(raw)
                    sweep = receipt.get("snapshot", receipt)
                    self.assertEqual((ack["started_ns"], ack["finished_ns"]),
                                     (sweep["started_ns"], sweep["finished_ns"]))
                    self.assertEqual(sweep["helper"], HELPER)
                    self.assertEqual(set(sweep["process_ticks"]), set(ctx["binding"]["roster"]))
            report = self.read(f"{index:03}/reference-prepared.json")
            self.assertTrue(report["required_match"])
            self.assertEqual(report["phase"], "prepared")
            flush = replies[index * 4]
            restored, before, after = import_loaded_pair(pair, flush["sha256"], signature(ctx))
            self.assertEqual(restored, ctx)
            for receipt in (before, after):
                self.assertEqual(receipt["binding_sha256"], signature(ctx["binding"]))
            timing = self.read(f"{index:03}/pair-timing.json")
            self.assertEqual(timing["scope"], SCOPE)
            self.assertEqual(timing["manifest_sha256"], flush["sha256"])
            self.assertLess(flush["started_ns"], timing["started_ns"])
            self.assertLess(timing["started_ns"], timing["finished_ns"])
            self.assertLess(timing["finished_ns"], flush["finished_ns"])

    def test_wrong_init_wire_index_and_binding_index(self):
        for wire, binding in ((1, 1), (False, 1), (0, 2), (0, True)):
            with self.subTest(wire=wire, binding=binding):
                self.reset_model()
                init = dict(self.frames[0], index=wire, binding=dict(self.frames[0]["binding"], index=binding))
                self.assert_rejection("invalid", [init])
                self.assertEqual(self.calls, [])
                self.assertTrue((self.root / "failure.json").is_file())

    def test_skipped_duplicate_and_ninth_frames_are_rejected(self):
        for indices, message in (
            ([0, 1, 1], "wrong prepared order"),
            ([0, 1, 3], "wrong side order"),
            ([0, 1, 2, 2], "wrong side order"),
            ([0, 1, 2, 4], "missing boundary snapshot"),
            ([0, 2], "missing prepared sweep"),
            ([0, 5], "wrong block order"),
            ([0, 1, 2, 3, 4, 4], "wrong block order"),
        ):
            with self.subTest(indices=indices):
                self.reset_model()
                self.assert_rejection(message, [self.frames[i] for i in indices])
        self.reset_model()
        self.assert_rejection("wrong block order", [*self.frames, dict(op="prepared", index=9)])

    def test_neighbor_binding_and_replayed_receipt_are_rejected(self):
        altered = [*self.frames[:8], dict(self.frames[8], context=self.blocks[1])]
        replies = self.assert_rejection("foreign binding", altered)
        import_loaded_pair(self.root / "001/pair", replies[4]["sha256"], signature(self.blocks[1]))
        self.assertEqual(self.read("002/incomplete/context.json"), self.blocks[1])

        self.reset_model()
        capture = self.observer.take

        def replay(binding, side):
            if binding["index"] == 2 and side == "before":
                return self.read("001/pair/before.json")
            return capture(binding, side)

        self.observer.take = replay
        self.assert_rejection("foreign block or side")
        self.assertEqual(self.read("002/incomplete/before.json"), self.read("001/pair/before.json"))

    def test_full_reference_profile_and_helper_mask_are_required(self):
        for role, task, field, value in (
            ("client", 0, "name", "different-main"),
            ("member-0", 1, "allowed_cpus", [7]),
            ("member-0", 2, "allowed_cpus", [6]),
        ):
            with self.subTest(role=role, task=task, field=field):
                self.reset_model()
                self.reference["processes"][role]["tasks"][task][field] = value
                self.assert_rejection("task profiles differ from §199")
                report = self.read("reference-init.json")
                self.assertFalse(report["required_match"])
                self.assertFalse(report["roles"][role]["required_match"])
                self.assertEqual(self.calls, [(1, "init")])

        self.reset_model()
        self.observer.helper_sampler = lambda: dict(HELPER, allowed_cpus=[6, 7])
        self.assert_rejection("helper affinity must be CPUs 0–7")
        self.assertEqual(self.read("preflight.json")["helper"]["allowed_cpus"], [6, 7])

    def test_cross_block_continuity_rejects_replaced_thread_reset_and_clock_overlap(self):
        for field, value, message in (
            ("tid", 101, "task roster changed"),
            ("start_ticks", 999, "identity or affinity changed"),
            ("cpu_ns", 1, "counter reset: cpu_ns"),
        ):
            with self.subTest(field=field):
                self.reset_model()

                def change(raw, index, side):
                    if (index, side) == (2, "prepared"):
                        raw["processes"]["member-0"]["tasks"][-1][field] = value

                self.edit = change
                replies = self.assert_rejection(message)
                import_loaded_pair(self.root / "001/pair", replies[4]["sha256"], signature(self.blocks[1]))
                self.assertTrue((self.root / "002/prepared.json").is_file())
                self.assertTrue((self.root / "002/incomplete/failure.json").is_file())
                self.assertFalse((self.root / "002/pair").exists())

        self.reset_model()
        self.shifts[2, "prepared"] = -8_000 * MS
        self.assert_rejection("snapshot time regressed")

    def test_missing_fields_never_get_a_positive_ack(self):
        def remove_wait(raw, index, side):
            if (index, side) == (3, "before"):
                del raw["processes"]["member-0"]["tasks"][1]["runqueue_wait_ns"]

        self.edit = remove_wait
        self.assert_rejection("runqueue_wait_ns")
        self.assertTrue((self.root / "003/incomplete/before.json").is_file())
        self.assertFalse((self.root / "003/pair").exists())

    def test_each_mandatory_group_must_advance_every_activity_counter(self):
        for role, task, label in (
            ("client", 0, "client"),
            ("member-0", 1, "member-0/grid"),
            ("member-1", 1, "member-1/grid"),
            ("member-2", 1, "member-2/grid"),
        ):
            for field in ("cpu_ns", "runqueue_wait_ns", "timeslices"):
                with self.subTest(group=label, field=field):
                    self.reset_model()

                    def stop_counter(raw, index, side):
                        if (index, side) == (1, "after"):
                            raw["processes"][role]["tasks"][task][field] -= 10

                    self.edit = stop_counter
                    self.assert_rejection(f"{label} counter did not advance: {field}")
                    self.assertTrue((self.root / "001/incomplete/after.json").is_file())
                    self.assertFalse((self.root / "001/pair").exists())

    def test_exact_limits_and_late_flush(self):
        self.shifts[1, "after"] = 9_500_000
        self.flush_extra = 10 * MS - 3
        self.assertEqual(self.exchange()[0], 0)

        self.reset_model()
        self.shifts[1, "after"] = 9_500_001
        self.assert_rejection("excess post-drain gap")

        self.reset_model()
        self.shifts[1, "before"] = -14 * MS - 1
        self.assert_rejection("excess boundary gap")

        self.reset_model()
        self.flush_extra = 10 * MS - 2
        self.assert_rejection("flush outside registered time limit")
        self.assertTrue((self.root / "001/incomplete/failure.json").is_file())
        self.assertEqual(self.observer.index, 1)

    def test_sweep_limit_includes_helper_affinity_sampling(self):
        def delayed_helper(overrun):
            def read_helper():
                if self.calls[-1] == (2, "prepared"):
                    self.sample_finished = self.raw["started_ns"] + LIMITS["max_sweep_ns"] + overrun
                return self.helper()

            return read_helper

        self.observer.helper_sampler = delayed_helper(0)
        self.assertEqual(self.exchange()[0], 0)

        self.reset_model()
        self.observer.helper_sampler = delayed_helper(1)
        self.assert_rejection("sweep length")
        self.assertTrue((self.root / "002/prepared.json").is_file())
        self.assertFalse((self.root / "002/pair").exists())

    def test_cancellation_preserves_completed_prefix_and_current_receipts(self):
        for count, message, receipt in (
            (6, "EOF before all §201 blocks", "prepared.json"),
            (7, "EOF with unacknowledged block", "incomplete/before.json"),
        ):
            with self.subTest(count=count):
                self.reset_model()
                code, replies = self.exchange(self.frames[:count])
                self.assertEqual((code, len(replies)), (1, count))
                import_loaded_pair(self.root / "001/pair", replies[4]["sha256"], signature(self.blocks[1]))
                self.assertTrue((self.root / "002" / receipt).is_file())
                self.assertIn(message, self.read("002/incomplete/failure.json")["issue"])

    def test_partial_export_and_lost_flush_ack_preserve_receipts(self):
        real_open = Path.open

        def fail_pair_write(path, mode="r", *args, **kwargs):
            if mode == "xb" and path == self.root / "002/pair/after.json":
                raise OSError("injected partial export")
            return real_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", fail_pair_write):
            replies = self.assert_rejection("injected partial export")
        import_loaded_pair(self.root / "001/pair", replies[4]["sha256"], signature(self.blocks[1]))
        self.assertTrue((self.root / "002/pair/before.json").is_file())
        self.assertFalse((self.root / "002/pair/manifest.json").exists())
        self.assertTrue((self.root / "002/incomplete/after.json").is_file())
        self.assertEqual(self.read("002/incomplete/context.json"), self.blocks[2])

        self.reset_model()

        class ClosedOnFlush(io.BytesIO):
            def write(self, data):
                if self.getvalue().count(b"\n") == 8:
                    raise BrokenPipeError("lost second flush ACK")
                return super().write(data)

        code, replies = self.exchange(sink=ClosedOnFlush())
        self.assertEqual((code, len(replies)), (1, 8))
        self.assertEqual(self.observer.index, 2)
        self.assertIn("lost second flush ACK", self.read("002/incomplete/failure.json")["issue"])
        self.assertTrue((self.root / "002/pair/manifest.json").is_file())
        self.assertTrue((self.root / "002/incomplete/after.json").is_file())

    def test_archive_import_rejects_wrong_pins_and_missing_receipts(self):
        code, replies = self.exchange()
        self.assertEqual(code, 0)
        pair = self.root / "002/pair"
        pin = replies[8]["sha256"]
        ctx = signature(self.blocks[2])
        with self.assertRaisesRegex(ValueError, "foreign §201 context"):
            import_loaded_pair(pair, pin, signature(self.blocks[1]))
        with self.assertRaisesRegex(ValueError, "hash: manifest.json"):
            import_loaded_pair(pair, replies[4]["sha256"], ctx)
        with (pair / "after.json").open("ab") as out:
            out.write(b"\n")
        with self.assertRaisesRegex(ValueError, "hash: after.json"):
            import_loaded_pair(pair, pin, ctx)
        (pair / "context.json").unlink()
        with self.assertRaisesRegex(ValueError, "inventory"):
            import_loaded_pair(pair, pin, ctx)

    def test_reference_hash_mismatch_fails_before_handshake(self):
        cpu = self.root / "cpu-198"
        cpu.mkdir()
        (self.root / "reference199.json").write_text(json.dumps(self.reference), encoding="utf-8")
        with patch("loaded201.sys.stderr", new=io.StringIO()):
            self.assertEqual(main(cpu), 1)
        self.assertIn("foreign §199 reference snapshot", self.read("cpu-198/failure.json")["issue"])
        self.assertFalse((cpu / "preflight.json").exists())


if __name__ == "__main__":
    unittest.main()
