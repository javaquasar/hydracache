"""Model the §200 exchange and archive without starting a process or issuing GETs."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loaded200 import LIMITS, SCOPE, LoadedObserver, import_loaded_pair, load_reference, main, sample_helper
from edges197 import FIELDS, signature
from model197 import sample
from observer198 import digest, serve

MS = 1_000_000
AREA = Path("target/od7-pipeline-075/section-200/helper")


def context():
    roster = {}
    for pid, role in enumerate(("client", "member-0", "member-1", "member-2"), start=10):
        roster[role] = dict(pid=pid, start_ticks=10, main_cpu=list(range(8)),
                            grid=[] if role == "client" else [dict(tid=pid + 10, start_ticks=20)])
    binding = dict(roster=roster, kind="diagnostic", position="cpu200", index=1, leader=2, term=1,
                   clock="CLOCK_MONOTONIC", time_namespace="time:[200]")
    for field in ("fixture", "plan", "boot", "map", "registration"):
        binding[field + "_sha256"] = signature(field)
    bridge = 100 * MS
    start = bridge + 20 * MS + 1_000
    drain = start + 32_000 * MS
    return dict(binding=binding, issued=501, warm=40, scored=460, drained=1,
                connected_ns=bridge - 25 * MS, bridge_ns=bridge, start_ns=start, drain_ns=drain,
                gate_ns=drain + 18 * MS, after_ns=drain + 19 * MS, **LIMITS)


class LoadedTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(parents=True, exist_ok=True)
        self.reset_model()

    def reset_model(self):
        temp = tempfile.TemporaryDirectory(dir=AREA)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = context()
        self.edit = lambda raw, side: None
        self.start_shift = {}
        self.calls = []
        self.clock_calls = 0
        self.sample_finished = None
        self.observer = LoadedObserver(self.root, sampler=self.sample, clock=self.now,
                                      process_sampler=self.process_ticks, helper_sampler=self.helper)
        self.frames = [
            dict(op="init", index=0, binding=self.ctx["binding"], limits=dict(LIMITS)),
            *(dict(op=op, index=1) for op in ("prepared", "before", "after")),
            dict(op="flush", index=1, context=self.ctx),
        ]

    def now(self, _index):
        self.clock_calls += 1
        if self.sample_finished is not None:
            finished, self.sample_finished = self.sample_finished, None
            return finished
        return self.ctx["after_ns"] + self.clock_calls

    def sample(self, _binding, side):
        self.calls.append(side)
        ctx = dict(self.ctx)
        shift = {"init": -65 * MS, "prepared": -40 * MS}.get(side, 0)
        key = "drain_ns" if side == "after" else "bridge_ns"
        ctx[key] += shift + self.start_shift.get(side, 0)
        raw = sample(ctx, "after" if side == "after" else "before")["snapshot"]
        proc = raw["processes"]["member-0"]
        proc["tasks"].append(dict(proc["tasks"][-1], tid=100, name="ordinary", allowed_cpus=[5],
                                  started_ns=proc["finished_ns"] - 200_000,
                                  finished_ns=proc["finished_ns"] - 100_000))
        for proc in raw["processes"].values():
            for row in proc["tasks"]:
                row.update(dict.fromkeys(FIELDS, 0))
        self.edit(raw, side)
        self.sample_finished = raw["finished_ns"] + 500_000
        self.raw = raw
        return raw

    def process_ticks(self, pid):
        return dict(start_ticks=10, user_ticks=0, system_ticks=0, sampled_ns=self.raw["finished_ns"] + pid)

    def helper(self):
        return dict(pid=200, allowed_cpus=[6, 7], start_ticks=5)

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

    def assert_rejection(self, message, frames=None):
        code, replies = self.exchange(frames)
        self.assertEqual(code, 1)
        self.assertTrue(all(ack["ok"] for ack in replies[:-1]))
        self.assertFalse(replies[-1]["ok"])
        self.assertIn(message, replies[-1]["error"])
        return replies

    def test_exact_archive_accepts_all_zero_counters_and_records_helper(self):
        code, acks = self.exchange()
        self.assertEqual(code, 0)
        self.assertEqual(len(acks), 5)
        self.assertEqual(self.calls, ["init", "prepared", "before", "after"])
        block = self.root / "001"
        pair = block / "pair"
        paths = [self.root / name for name in ("preflight.json", "prepared.json")]
        paths += [pair / name for name in ("before.json", "after.json", "manifest.json")]
        for path, ack in zip(paths, acks, strict=True):
            source = path.read_bytes()
            self.assertTrue(ack["ok"])
            self.assertEqual(ack["sha256"], digest(source))
            if path.name != "manifest.json":
                item = json.loads(source)
                raw = item.get("snapshot", item)
                self.assertEqual(raw["helper"], self.helper())
                self.assertEqual(set(raw["process_ticks"]), set(self.ctx["binding"]["roster"]))
                self.assertEqual(ack["started_ns"], raw["started_ns"])
                self.assertEqual(ack["finished_ns"], raw["finished_ns"])
                self.assertLess(max(v["sampled_ns"] for v in raw["process_ticks"].values()),
                                raw["finished_ns"])
                self.assertEqual(raw["processes"]["client"]["tasks"][0]["runqueue_wait_ns"], 0)
        ctx, _, _ = import_loaded_pair(pair, acks[-1]["sha256"], signature(self.ctx))
        self.assertEqual(ctx, self.ctx)
        timing = json.loads((block / "pair-timing.json").read_bytes())
        self.assertEqual(timing["scope"], SCOPE)
        self.assertEqual(timing["manifest_sha256"], acks[-1]["sha256"])
        self.assertLess(acks[-1]["started_ns"], timing["started_ns"])
        self.assertLess(timing["started_ns"], timing["finished_ns"])
        self.assertLess(timing["finished_ns"], acks[-1]["finished_ns"])

    def test_malformed_init_is_rejected_without_sampling(self):
        for field, value, message in (
            ("position", "aa", "invalid §200 binding"),
            ("index", True, "invalid §200 binding"),
            ("plan_sha256", "incorrect", "invalid digest"),
            ("limits", dict(LIMITS, max_extra_ns=41 * MS), "invalid §200 limits"),
            ("limits", dict(LIMITS, max_post_ns=16 * MS), "invalid §200 limits"),
        ):
            with self.subTest(field=field, value=value):
                self.reset_model()
                init = self.frames[0]
                (init if field == "limits" else init["binding"])[field] = value
                self.assert_rejection(message)
                self.assertEqual(self.calls, [])
                self.assertTrue((self.root / "failure.json").is_file())

    def test_order_and_prepared_are_mandatory(self):
        for indices, message, calls in (
            ([1], "observer not initialized", []),
            ([0, 2], "missing prepared sweep", ["init"]),
            ([0, 1, 1], "wrong prepared order", ["init", "prepared"]),
            ([0, 1, 3], "wrong side order", ["init", "prepared"]),
        ):
            with self.subTest(indices=indices):
                self.reset_model()
                self.assert_rejection(message, [self.frames[i] for i in indices])
                self.assertEqual(self.calls, calls)

    def test_rejects_second_block_and_keeps_first_archive(self):
        acks = self.assert_rejection("wrong block order", [*self.frames, dict(op="before", index=2)])
        self.assertEqual(len(acks), 6)
        pair = self.root / "001/pair"
        import_loaded_pair(pair, acks[-2]["sha256"], signature(self.ctx))
        self.assertFalse((self.root / "002").exists())

    def test_prepared_rejects_task_change_and_persists_failed_sweep(self):
        def remove_task(raw, side):
            if side == "prepared":
                raw["processes"]["member-0"]["tasks"].pop()

        self.edit = remove_task
        self.assert_rejection("lost TIDs [100]")
        self.assertEqual(self.calls, ["init", "prepared"])
        self.assertTrue((self.root / "preflight.json").is_file())
        prepared = json.loads((self.root / "prepared.json").read_bytes())
        self.assertNotIn(100, [task["tid"] for task in prepared["processes"]["member-0"]["tasks"]])
        self.assertTrue((self.root / "failure.json").is_file())

    def test_reference_hash_and_bootstrap_failure(self):
        cpu = self.root / "cpu-198"
        cpu.mkdir()
        path = self.root / "reference199.json"
        raw = json.dumps(sample(self.ctx, "before")["snapshot"]).encode()
        path.write_bytes(raw)
        with patch("loaded200.sys.stderr", new=io.StringIO()):
            self.assertEqual(main(cpu), 1)
        issue = json.loads((cpu / "failure.json").read_bytes())["issue"]
        self.assertIn("foreign §199 reference snapshot", issue)
        with patch("loaded200.REFERENCE_SHA256", digest(raw)):
            self.assertEqual(load_reference(path), json.loads(raw))
            path.write_bytes(raw + b"\n")
            with self.assertRaisesRegex(ValueError, "foreign §199 reference snapshot"):
                load_reference(path)

    def test_reference_reports_other_and_main_name_changes_without_refusal(self):
        reference = sample(self.ctx, "before")["snapshot"]
        reference["processes"]["member-0"]["tasks"][0]["name"] = "previous-main"
        self.observer.reference = reference
        code, replies = self.exchange()
        self.assertEqual(code, 0)
        self.assertEqual(len(replies), 5)
        for phase in ("init", "prepared"):
            report = json.loads((self.root / f"reference-{phase}.json").read_bytes())
            self.assertEqual(report["phase"], phase)
            self.assertTrue(report["required_match"])
            member = report["roles"]["member-0"]
            self.assertEqual(member["matches"], {"main": False, "grid": True, "other": False})
            self.assertEqual(member["reference"]["other"], [])
            self.assertEqual(member["current"]["other"], [dict(name="ordinary", allowed_cpus=[5])])

    def test_reference_refuses_grid_and_main_mask_differences(self):
        for side, kind, row in (("init", "main", 0), ("prepared", "grid", 1)):
            with self.subTest(side=side, kind=kind):
                self.reset_model()
                self.observer.reference = sample(self.ctx, "before")["snapshot"]

                def change(raw, phase):
                    if phase == side:
                        raw["processes"]["member-0"]["tasks"][row]["allowed_cpus"] = [7]

                self.edit = change
                self.assert_rejection("mandatory main affinity or grid profile differs from §199")
                report = json.loads((self.root / f"reference-{side}.json").read_bytes())
                self.assertFalse(report["required_match"])
                self.assertFalse(report["roles"]["member-0"]["matches"][kind])
                self.assertFalse((self.root / "001/pair").exists())

    def test_bad_preflight_counters_or_bound_masks_refuse_before_preparation(self):
        for field, value, message in (
            ("cpu_ns", None, "missing counters: cpu_ns"),
            ("allowed_cpus", [7], "main task"),
            ("start_ticks", 999, "main task"),
        ):
            with self.subTest(field=field):
                self.reset_model()
                self.edit = lambda raw, _: raw["processes"]["client"]["tasks"][0].update({field: value})
                self.assert_rejection(message)
                self.assertEqual(self.calls, ["init"])
                raw = json.loads((self.root / "preflight.json").read_bytes())
                self.assertEqual(raw["processes"]["client"]["tasks"][0][field], value)

    def test_helper_mask_change_and_process_tick_failure_preserve_before(self):
        def changed_helper():
            return dict(self.helper(), allowed_cpus=[6] if self.calls[-1] == "before" else [6, 7])

        self.observer.helper_sampler = changed_helper
        self.assert_rejection("helper identity or affinity changed")
        incomplete = self.root / "001/incomplete"
        item = json.loads((incomplete / "before.json").read_bytes())
        self.assertEqual(item["snapshot"]["helper"]["allowed_cpus"], [6])

        self.reset_model()

        def missing_stat(pid):
            if self.calls[-1] == "before" and pid == 11:
                raise FileNotFoundError("missing process stat")
            return self.process_ticks(pid)

        self.observer.process_sampler = missing_stat
        self.assert_rejection("process ticks for member-0 PID 11: missing process stat")
        item = json.loads((self.root / "001/incomplete/before.json").read_bytes())
        self.assertEqual(set(item["snapshot"]["process_ticks"]), {"client"})

    def test_fixed_limits_apply_to_helper_time_and_each_gap(self):
        self.start_shift["after"] = 9_500_000
        code, _ = self.exchange()
        self.assertEqual(code, 0)

        self.reset_model()
        self.start_shift["after"] = 9_500_001
        self.assert_rejection("excess post-drain gap")
        self.assertTrue((self.root / "001/incomplete/after.json").is_file())

        self.reset_model()
        self.start_shift["before"] = -14 * MS
        self.assert_rejection("excess boundary gap")

        self.reset_model()

        def slow_helper():
            if self.calls[-1] == "prepared":
                self.sample_finished = self.raw["started_ns"] + LIMITS["max_sweep_ns"] + 1
            return self.helper()

        self.observer.helper_sampler = slow_helper
        self.assert_rejection("sweep length")
        self.assertTrue((self.root / "prepared.json").is_file())

    def test_invalid_flush_context_preserves_receipts_and_context(self):
        for field, value, message in (
            ("scope", SCOPE, "invalid §200 context"),
            ("scored", 3, "invalid issued counts"),
            ("drained", 2, "invalid issued counts"),
            ("issued", False, "not positive: issued"),
            ("start_ns", 120 * MS - 1, "invalid interval or start lead"),
            ("gate_ns", context()["drain_ns"] + MS, "wrong side of fence"),
            ("max_extra_ns", 105 * MS, "invalid §200 limits"),
            ("binding", dict(context()["binding"], fixture_sha256=signature("foreign")), "foreign binding"),
        ):
            with self.subTest(field=field):
                self.reset_model()
                frames = copy.deepcopy(self.frames)
                frames[-1]["context"][field] = value
                self.assert_rejection(message, frames)
                incomplete = self.root / "001/incomplete"
                for name in ("before", "after", "context", "failure"):
                    self.assertTrue((incomplete / f"{name}.json").is_file())
                self.assertFalse((self.root / "001/pair").exists())

    def test_missing_after_and_lost_flush_ack_keep_original_data(self):
        self.assert_rejection("missing boundary snapshot", [*self.frames[:3], self.frames[-1]])
        self.assertTrue((self.root / "001/incomplete/before.json").is_file())
        self.assertTrue((self.root / "001/incomplete/context.json").is_file())

        self.reset_model()

        class ClosedOnFlush(io.BytesIO):
            def write(self, data):
                if self.getvalue().count(b"\n") == 4:
                    raise BrokenPipeError("lost flush ACK")
                return super().write(data)

        code, replies = self.exchange(sink=ClosedOnFlush())
        self.assertEqual((code, len(replies)), (1, 4))
        failure = json.loads((self.root / "001/incomplete/failure.json").read_bytes())
        self.assertIn("lost flush ACK", failure["issue"])
        self.assertTrue((self.root / "001/pair/manifest.json").is_file())
        self.assertTrue((self.root / "001/incomplete/after.json").is_file())

    def test_import_needs_both_pins_and_checks_every_receipt(self):
        code, replies = self.exchange()
        self.assertEqual(code, 0)
        pin = replies[-1]["sha256"]
        pair = self.root / "001/pair"
        with self.assertRaisesRegex(ValueError, "foreign §200 context"):
            import_loaded_pair(pair, pin, signature("other"))
        with self.assertRaisesRegex(ValueError, "hash: manifest.json"):
            import_loaded_pair(pair, signature("other"), signature(self.ctx))
        with (pair / "after.json").open("ab") as out:
            out.write(b"\n")
        with self.assertRaisesRegex(ValueError, "hash: after.json"):
            import_loaded_pair(pair, pin, signature(self.ctx))
        (pair / "context.json").unlink()
        with self.assertRaisesRegex(ValueError, "inventory"):
            import_loaded_pair(pair, pin, signature(self.ctx))

    def test_real_helper_uses_its_own_pid_stat_and_affinity(self):
        with (patch("loaded200.os.getpid", return_value=200),
              patch("loaded200.os.sched_getaffinity", create=True, return_value={7, 6}) as affinity,
              patch("loaded200.task_stat", return_value={"start_ticks": 5}) as stat):
            self.assertEqual(sample_helper(), self.helper())
        affinity.assert_called_once_with(0)
        stat.assert_called_once_with(Path("/proc/200/stat"), 200)


if __name__ == "__main__":
    unittest.main()
