"""Helper and framing checks with synthetic CPU counters."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from observer198 import Observer, diagnostic_sample, digest, serve
from edges197 import import_pair, signature
from model197 import sample
from synthetic198 import WINDOW, synthetic_sample


def context(index=1):
    roster = {}
    for slot, role in enumerate(("client", "member-0", "member-1", "member-2")):
        pid = 10 + slot
        grid = [] if role == "client" else [dict(tid=pid + 10, start_ticks=20)]
        roster[role] = dict(pid=pid, start_ticks=10, main_cpu=list(range(8)), grid=grid)
    binding = dict(roster=roster, kind="synthetic", position="aa", index=index,
                   leader=2, term=1, clock="CLOCK_MONOTONIC", time_namespace="time:[198]")
    for field in ("fixture", "plan", "boot", "map", "registration"):
        binding[field + "_sha256"] = signature(field)
    bridge = 100_000_000 + (index - 1) * (WINDOW + 50_000_000)
    start = bridge + 20_000_000
    drain = start + WINDOW + 1
    return dict(binding=binding, connected_ns=bridge - 10_000_000,
                bridge_ns=bridge, start_ns=start, drain_ns=drain,
                gate_ns=drain + 10_000_000, after_ns=drain + 20_000_000,
                max_extra_ns=40_000_000, max_sweep_ns=10_000_000,
                warm=5, scored=100, drained=1, issued=106)


def init(ctx):
    return dict(op="init", index=0, binding=ctx["binding"],
                limits={k: ctx[k] for k in ("max_extra_ns", "max_sweep_ns")})


def encode(request):
    # Keep spacing to ensure ACK pins exactly the bytes received.
    return json.dumps(request).encode("utf-8") + b"\n"


class HelperTests(unittest.TestCase):
    def setUp(self):
        area = Path("target/od7-pipeline-075/section-198/observer")
        area.mkdir(exist_ok=True, parents=True)
        tmp = tempfile.TemporaryDirectory(dir=area)
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.ctx = context()
        self.ops = [init(self.ctx), dict(op="before", index=1), dict(op="after", index=1),
                    dict(op="flush", index=1, context=self.ctx)]
        self.calls = []
        self.edit = lambda raw, side: None
        self.observer = Observer(self.path, kind="synthetic", sampler=self.sample,
                                 clock=lambda index: context(index)["after_ns"] + 1)

    def sample(self, binding, side):
        self.calls.append((binding["index"], side))
        raw = sample(context(binding["index"]), "after" if side == "after" else "before")["snapshot"]
        self.edit(raw, side)
        return raw

    def exchange(self, ops, sink=None):
        frames = [req if isinstance(req, bytes) else encode(req) for req in ops]
        if sink is None:
            sink = io.BytesIO()
        with patch("observer198.sys.stderr", new=io.StringIO()):
            code = serve(io.BytesIO(b"".join(frames)), sink, self.observer)
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        for reply, original in zip(responses, frames):
            self.assertEqual(reply["request_sha256"], digest(original.removesuffix(b"\n")))
        return code, responses

    def incomplete(self, *sides):
        folder = self.path / "001/incomplete"
        self.assertEqual({p.name for p in folder.iterdir()},
                         {"failure.json", *(f"{side}.json" for side in sides)})
        failure = json.loads((folder / "failure.json").read_bytes())
        self.assertFalse(failure["release_eligible"])
        for side in sides:
            item = json.loads((folder / f"{side}.json").read_bytes())
            self.assertEqual(item["side"], side)
            self.assertIn("snapshot", item)
        return folder

    def test_ack_and_export_all_eight_pairs(self):
        ops = [init(self.ctx)]
        for index in range(1, 9):
            (self.path / f"{index:03}").mkdir()
            ops.extend(dict(op=op, index=index) for op in ("before", "after"))
            ops.append(dict(op="flush", index=index, context=context(index)))
        code, replies = self.exchange(ops)
        self.assertEqual(code, 0)
        self.assertEqual(len(replies), 25)
        self.assertEqual(replies[0]["sha256"], digest((self.path / "preflight.json").read_bytes()))
        for index in range(1, 9):
            folder = self.path / f"{index:03}" / "pair"
            for offset, name in enumerate(("before.json", "after.json", "manifest.json")):
                ack = replies[(index - 1) * 3 + 1 + offset]
                self.assertEqual(ack["sha256"], digest((folder / name).read_bytes()))
            report = import_pair(folder, replies[index * 3]["sha256"], signature(context(index)))
            self.assertEqual(report["issued"], 106)
            self.assertEqual(report["kind"], "synthetic")
        self.assertEqual(self.calls, [(1, "init")] + [
            (i, side) for i in range(1, 9) for side in ("before", "after")
        ])

    def test_no_pair_before_flush(self):
        (self.path / "001").mkdir()
        code, replies = self.exchange(self.ops[:3])
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 3)
        self.assertFalse((self.path / "001/pair").exists())
        self.incomplete("before", "after")

    def test_eof_after_first_snapshot_saves_only_available_receipt(self):
        code, replies = self.exchange(self.ops[:2])
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 2)
        self.incomplete("before")

    def test_wrong_boundary_closes_channel(self):
        code, replies = self.exchange([self.ops[0], self.ops[2], *self.ops[1:]])
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 2)
        self.assertIn("side order", replies[-1]["error"])
        self.assertEqual(self.calls, [(1, "init")])

    def test_invalid_fence_preserves_preflight_and_refuses_export(self):
        altered = copy.deepcopy(self.ctx)
        altered["gate_ns"] = altered["drain_ns"] + 100
        (self.path / "001").mkdir()
        code, replies = self.exchange([*self.ops[:3], dict(op="flush", index=1, context=altered)])
        self.assertEqual(code, 1)
        self.assertIn("fence", replies[-1]["error"])
        self.assertTrue((self.path / "preflight.json").is_file())
        self.assertFalse((self.path / "001/pair").exists())
        self.incomplete("before", "after")

    def test_export_failure_stops_sequence(self):
        # The controller owns creation of each block directory.
        code, replies = self.exchange([*self.ops, dict(op="before", index=2)])
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 4)
        self.assertFalse(replies[-1]["ok"])
        self.assertEqual(self.calls, [(1, "init"), (1, "before"), (1, "after")])
        self.incomplete("before", "after")

    def test_incomplete_preflight_refuses_before(self):
        def drop_counter(raw, _side):
            raw["processes"]["member-1"]["tasks"][1]["runqueue_wait_ns"] = None
        self.edit = drop_counter
        code, replies = self.exchange(self.ops)
        self.assertEqual(code, 1)
        self.assertIn("missing counters", replies[0]["error"])
        self.assertEqual(len(replies), 1)
        self.assertTrue((self.path / "preflight.json").is_file())

    def test_missing_after_data_leaves_pair_unpublished(self):
        def drop_counter(raw, side):
            if side == "after":
                raw["processes"]["client"]["tasks"][0]["cpu_ns"] = None
        self.edit = drop_counter
        code, replies = self.exchange(self.ops)
        self.assertEqual(code, 1)
        self.assertIn("missing counters", replies[-1]["error"])
        self.assertEqual(len(replies), 3)
        self.assertFalse((self.path / "001/pair").exists())
        folder = self.incomplete("before", "after")
        raw = json.loads((folder / "after.json").read_bytes())["snapshot"]
        self.assertIsNone(raw["processes"]["client"]["tasks"][0]["cpu_ns"])

    def test_broken_pipe_saves_both_pending_receipts(self):
        class ClosedOnAfter(io.BytesIO):
            def flush(self):
                if self.getvalue().count(b"\n") == 3:
                    raise BrokenPipeError("simulated lost after ACK")
                return super().flush()

        code, _ = self.exchange(self.ops, ClosedOnAfter())
        self.assertEqual(code, 1)
        self.incomplete("before", "after")
        self.assertFalse((self.path / "001/pair").exists())

    def test_broken_pipe_on_flush_retains_receipts_without_index(self):
        class ClosedOnFlush(io.BytesIO):
            def write(self, data):
                if self.getvalue().count(b"\n") == 3:
                    raise BrokenPipeError("simulated lost flush ACK")
                return super().write(data)

        (self.path / "001").mkdir()
        code, replies = self.exchange(self.ops, ClosedOnFlush())
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 3)
        self.incomplete("before", "after")
        self.assertFalse((self.path / "index.json").exists())

    def test_zero_counter_delta_rejects_flush(self):
        def flat_wait(raw, _side):
            raw["processes"]["client"]["tasks"][0]["runqueue_wait_ns"] = 0
        self.edit = flat_wait
        code, replies = self.exchange(self.ops)
        self.assertEqual(code, 1)
        self.assertEqual(len(replies), 4)
        self.assertIn("did not move", replies[-1]["error"])

    def test_non_grid_idle_group_is_allowed(self):
        def flat_other(raw, _side):
            row = raw["processes"]["member-0"]["tasks"][0]
            row["runqueue_wait_ns"] = row["cpu_ns"] = row["timeslices"] = 0
        self.edit = flat_other
        (self.path / "001").mkdir()
        code, replies = self.exchange(self.ops)
        self.assertEqual(code, 0)
        self.assertTrue(all(r["ok"] for r in replies))

    def test_diagnostic_entry_rejects_synthetic_binding(self):
        self.observer = Observer(self.path, sampler=self.sample)
        code, replies = self.exchange(self.ops)
        self.assertEqual(code, 1)
        self.assertIn("binding", replies[0]["error"])
        self.assertEqual(self.calls, [])

    def test_namespace_rechecked_for_every_target(self):
        bound = self.ctx["binding"]
        namespace = bound["time_namespace"]
        raw = sample(self.ctx, "before")["snapshot"]
        with patch("observer198.snapshot", return_value=raw) as collect, patch(
                "observer198.os.readlink", side_effect=[namespace] * 7 + ["time:[199]"]) as ns:
            with self.assertRaisesRegex(ValueError, "foreign time namespace for PID 13"):
                diagnostic_sample(bound, "before")
        self.assertEqual(ns.call_count, 8)
        collect.assert_called_once_with({key: value["pid"] for key, value in bound["roster"].items()})

    def test_reject_duplicate_keys_and_missing_newline(self):
        for line in (b'{"op":"init","op":"before","index":1}\n', b'{"op":"init"}', b'{"index":NaN}\n'):
            code, replies = self.exchange([line])
            self.assertEqual(code, 1)
            self.assertFalse(replies[0]["ok"])
        self.assertEqual(self.calls, [])

    def test_synthetic_timestamps_include_virtual_window(self):
        b = context(3)["binding"]
        before, after = [synthetic_sample(b, side) for side in ("before", "after")]
        self.assertGreaterEqual(after["started_ns"] - before["finished_ns"], WINDOW)
        for raw in (before, after):
            for process in raw["processes"].values():
                self.assertLessEqual(raw["started_ns"], process["started_ns"])
                self.assertLess(process["started_ns"], process["finished_ns"])
                self.assertLessEqual(process["finished_ns"], raw["finished_ns"])


if __name__ == "__main__":
    unittest.main()
