import copy
import unittest

from c4_177a import edges as e

ROOT = e.matrix.SECTION / "section-177/functional-01"


class EdgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.row = e.matrix.roster()[0]
        source = ROOT / cls.row.attempt_id
        block = source / "evidence/block-000"
        cls.local, cls.local_sha = e.read(block / "local.json")
        cls.source = source
        cls.raw, _ = e.read(block / "warmup.json")
        cls.plan, _ = e.read(block / "warmup-plan.json")
        cls.ack, _ = e.read(block / "quickack-block-000-warmup.json")
        cls.processes = [entry["process"] for entry in cls.raw["resources"]["before"]]
        cls.members = e.read(block / "s2-admission.json")[0]["Ok"]["roster"]["members"]

    def audit_cpu(self, raw):
        return e.cpu(raw, self.processes, self.members, self.local["clk_tck"], "edge", True)

    def test_local_edge_requires_all_successful_completions(self):
        result = e.verify(self.row, self.source)
        first, last = result["phases"][0], result["phases"][-1]
        self.assertEqual((first["phase"], last["phase"]), ("warmup", "measurement"))
        self.assertTrue(first["cpu"]["boundary_checked"] and last["cpu"]["boundary_checked"])
        self.assertEqual(result["measured_arms"]["A"]["completed_all"], 2 * self.row.operations_per_block)
        self.assertEqual(result["measured_arms"]["A"]["cpu_ns_per_all_gets_denominator"],
                         2 * self.row.operations_per_block * result["clk_tck"])
        self.assertGreater(result["measured_arms"]["A"]["completed_in_drain"], 0)

    def test_before_exact_boundary_and_one_ns_over(self):
        raw = copy.deepcopy(self.raw)
        stamp = raw["clock"]["bridge_before_ns"] + raw["clock"]["start_lead_ns"]
        target = raw["resources"]["before"][-1]
        target["read_end_mono_ns"] = stamp
        self.assertEqual(self.audit_cpu(raw)["boundary_margins_ns"]["before"], 0)
        target["read_end_mono_ns"] += 1
        with self.assertRaisesRegex(ValueError, "CPU boundary"):
            self.audit_cpu(raw)

    def test_window_end_first_reap_boundary_and_one_ns_over(self):
        raw = copy.deepcopy(self.raw)
        stamp = raw["clock"]["bridge_before_ns"] + raw["clock"]["start_lead_ns"] + raw["reaps"][-4]["reaped_ns"]
        target = raw["resources"]["window_end"][-1]
        target["read_end_mono_ns"] = stamp
        self.assertEqual(self.audit_cpu(raw)["boundary_margins_ns"]["window_stop"], 0)
        target["read_end_mono_ns"] += 1
        self.assertLessEqual(target["read_end_mono_ns"], stamp + raw["clock"]["bridge_after_ns"]
                             - raw["clock"]["bridge_before_ns"])
        with self.assertRaisesRegex(ValueError, "'window_stop': -1"):
            self.audit_cpu(raw)

    def test_window_end_reads_cannot_start_inside_uncertainty(self):
        raw = copy.deepcopy(self.raw)
        clock = raw["clock"]
        lo = clock["bridge_before_ns"] + clock["start_lead_ns"] + raw["window_end_ns"]
        hi = clock["bridge_after_ns"] + clock["start_lead_ns"] + raw["window_end_ns"]
        self.assertGreater(hi, lo)
        first = min(raw["resources"]["window_end"], key=lambda r: r["read_begin_mono_ns"])
        first["read_begin_mono_ns"] = hi
        self.assertEqual(self.audit_cpu(raw)["boundary_margins_ns"]["window_start"], 0)
        first["read_begin_mono_ns"] = hi - 1
        self.assertGreaterEqual(first["read_begin_mono_ns"], lo)
        with self.assertRaisesRegex(ValueError, "'window_start': -1"):
            self.audit_cpu(raw)

    def test_after_reads_cannot_start_inside_uncertainty(self):
        raw = copy.deepcopy(self.raw)
        clock = raw["clock"]
        elapsed = raw["phase"]["elapsed_ns"]
        lo = clock["bridge_before_ns"] + clock["start_lead_ns"] + elapsed
        hi = clock["bridge_after_ns"] + clock["start_lead_ns"] + elapsed
        self.assertGreater(hi, lo)
        first = min(raw["resources"]["after"], key=lambda r: r["read_begin_mono_ns"])
        first["read_begin_mono_ns"] = hi
        self.assertEqual(self.audit_cpu(raw)["boundary_margins_ns"]["after"], 0)
        first["read_begin_mono_ns"] = hi - 1
        self.assertGreaterEqual(first["read_begin_mono_ns"], lo)
        with self.assertRaisesRegex(ValueError, "'after': -1"):
            self.audit_cpu(raw)

    def test_duplicate_get_id(self):
        raw = copy.deepcopy(self.raw)
        raw["phase"]["attempts"][1]["id"] = 0
        with self.assertRaisesRegex(ValueError, "GET ID 1"):
            e.get_ids(self.row, raw, self.plan, self.row.warmup_operations, "edge")

    def test_ack_omits_one_value(self):
        ack = copy.deepcopy(self.ack)
        ack["slots"][0]["after"]["value"]["skipped"] -= 1
        counts = e.get_ids(self.row, self.raw, self.plan, self.row.warmup_operations, "edge")
        with self.assertRaisesRegex(ValueError, "incorrect QUICKACK count"):
            e.quickack(self.row, ack, counts, {}, self.local_sha, "block-000-warmup")
