"""Negative and inclusive-boundary controls on the local modeled P data."""
from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import p_reader as reader
from p_format import EVIDENCE, MIB, REGISTRATION, load, open_in, prior

ROWS = load(REGISTRATION)["positions"]
ROOT = EVIDENCE/"model-03"
SHORT = ROWS[0]
FULL = ROWS[5]
CASE = ROOT/SHORT["key"]


def require_model():
    if not (CASE/"evidence/run.json").is_file():
        raise ValueError("generate model-03 with p_model.py before reading")


class RawRejections(TestCase):
    @classmethod
    def setUpClass(cls):
        require_model()

    def changed(self, filename, mutate, reason):
        def read(path):
            result = load(path)
            if path.name==filename:
                mutate(result)
            return result
        with patch.object(reader,"load",read):
            with self.assertRaisesRegex((ValueError,TypeError,KeyError),reason):
                reader.read_position(CASE,SHORT)

    def test_short_no_p99_cpu_admission(self):
        result = reader.read_position(CASE,SHORT)
        self.assertEqual(result["joined"],2048)
        self.assertIsNone(result["decision"]["position_passed"])
        self.assertIsNone(result["decision"]["p99_passed"])
        self.assertIsNone(result["decision"]["cpu_passed"])
        self.assertTrue(result["decision"]["calibration_passed"])
        self.assertFalse(result["decision"]["execution_authorized"])

    def test_bad_model_map_and_profile_substitution(self):
        with self.assertRaisesRegex(ValueError,"primary map changed"):
            reader.read_position(EVIDENCE/"model-01"/SHORT["key"],SHORT)
        self.changed("run.json",lambda x:x.update(payload_bytes=4096),"profile")
        self.changed("run.json",lambda x:x.update(clk_tck=99),"profile")
        with self.assertRaisesRegex(ValueError,"unregistered"):
            reader.read_position(CASE,{**SHORT,"profile":"I"})

    def test_no_full_without_short(self):
        with self.assertRaisesRegex(ValueError,"all five successful"):
            reader.read_position(ROOT/FULL["key"],FULL)
        not_quite = [dict(cell=row["cell"],position=row["key"],stage=row["stage"],source_kind="model",
                          registration_sha256=reader.digest(REGISTRATION),joined=2048,coverage=dict(blocks=4),
                          decision=dict(calibration_passed=False),space=dict(peak=None)) for row in ROWS[:5]]
        with self.assertRaisesRegex(ValueError,"unsuccessful short"):
            reader.read_position(ROOT/FULL["key"],FULL,not_quite)
        with self.assertRaisesRegex(ValueError,"roster"):
            reader.read_position(ROOT/FULL["key"],FULL,list(reversed(not_quite)))

    def test_lost_and_duplicate_id(self):
        self.changed("block-001.json",lambda x:x["measurement"]["transport"]["rows"].pop(),"zip|GET")
        self.changed("block-001.json",lambda x:x["measurement"]["phase"]["attempts"][3].update(id=2),"route|ID")
        self.changed("block-000.json",lambda x:x["warmup"]["reaps"].pop(),"missing or extra reaps")

    def test_foreign_generation_and_terminal_sdk_clock(self):
        self.changed("block-001.json",lambda x:x["measurement"]["transport"]["rows"][0].update(generation=75001),"generation|route")
        self.changed("block-001.json",lambda x:x["measurement"]["transport"]["rows"][0].update(invoke_done_ns=None),
                     "incomplete|partial")

    def test_lost_background_bytes_and_changed_seal(self):
        def damaged(path):
            stream = open_in(path)
            if path.parent.name=="member-0":
                with stream:
                    data = stream.read()
                first = data.index(b"\n")
                self.assertIn(b"\tbegin\t",data[:first]) # a raw row excluded from the projection
                return BytesIO(data[first+1:])
            return stream
        with patch.object(reader,"open_in",damaged):
            with self.assertRaisesRegex(ValueError,"TSV"):
                reader.read_position(CASE,SHORT)

    def test_missing_gate_and_bad_epoch(self):
        self.changed("h4-gate-003.json",lambda g:g["receipts"].pop(),"partial close")
        self.changed("block-001.json",lambda b:b["server_marks"].update(epoch=31),"close gate")
        self.changed("h4-gate-003.json",lambda g:g.update(ack_observed_mono_ns=1),"gate timestamps")

    def test_late_fault_and_incomplete_final_boundary(self):
        self.changed("h4-native-seal.json",lambda s:s["errors"].append(dict(slot=0,issue="late fault")),"native seal or late fault")
        self.changed("h4-native-seal.json",lambda s:s["files"][0]["last_ack"].update(epoch=99),"last gate")

    def test_cpu_uses_all_four_and_drain_clocks(self):
        self.changed("block-000.json",lambda b:b["measurement"]["resources"]["after"].pop(),"zip")
        self.changed("block-000.json",lambda b:b["measurement"]["resources"]["after"][0]["usage"]["Ok"].update(user_ticks=0),
                     "CPU counter fell")
        self.changed("block-000.json",lambda b:b["measurement"]["resources"]["after"][0]["usage"]["Ok"].update(start_ticks=1111),
                     "incarnation|PID reused")
        self.changed("p-close-cpu-block-000.json",lambda b:b["after"][0].update(read_begin_mono_ns=1),"gate timestamps")

    def test_terminal_failure_or_mutation_or_foreign_slot(self):
        self.changed("block-000.json",lambda b:b["write_counters"]["after"].update(Ok=[1,0,0]),"mutation")
        self.changed("block-000.json",lambda b:b["warmup"]["phase"]["attempts"][0].update(owner_slot=0),"wrong owner")
        self.changed("block-000.json",lambda b:b["measurement"].update(stop_reason="external_disk_stop"),"stop|unapplied")

    def test_frames_and_counter_continuity(self):
        def changed(record):
            for side in ("before","after"):
                record["write_counters"][side]["Ok"][0]["ack_count"]+=1
        self.changed("block-001.json",changed,"between blocks")
        self.changed("block-000.json",lambda b:b["warmup"].update(passed=False),"partial issue")
        self.changed("block-001.json",lambda b:b.update(passed=False),"failed measurement")
        self.changed("block-001.json",lambda b:b["measurement"].update(passed=False),"failed measurement")
        def missing(record):
            for side in ("before","after"):
                record["write_counters"][side]["Ok"].pop()
        self.changed("block-000.json",missing,"missing mutation counter slots")

    def test_space_timing_and_original_volume(self):
        self.changed("p-space.json",lambda x:x.update(captured_before=1_000_000_001),"not fresh")
        self.changed("p-space.json",lambda x:x["fresh_free"].update(temp=64*MIB-1),"fresh space below")
        self.changed("h4-gate-002.json",lambda x:x.update(request_started_mono_ns=0),"markers on warmup")
        def inputs(path):
            result = load(path)
            if path.name=="p-space.json":
                result["per_block"][0]["native_available"]["root"] = 64*MIB-1
            if path.name=="block-000.json":
                result["free_root_bytes"] = 64*MIB-1
            return result
        with patch.object(reader,"load",inputs):
            with self.assertRaisesRegex(ValueError,"original space below"):
                reader.read_position(CASE,SHORT)

    def test_corrupted_short_peak_via_external_summary(self):
        receipts = [reader.read_position(ROOT/row["key"],row) for row in ROWS[:5]]
        receipts[0]["space"]["peak"]["raw"] += 1
        with self.assertRaisesRegex(ValueError,"supplied summary or peak"):
            reader.read_position(ROOT/FULL["key"],FULL,receipts)

    def test_sdk_receipt_and_resources_short(self):
        self.changed("quickack-block-000-warmup.json",lambda x:x["slots"].pop(),"SDK receipt binding")
        self.changed("quickack-block-000-measurement.json",lambda x:x["slots"][0]["after"]["value"].update(failures=1),
                     "QUICKACK failed")
        self.changed("p-space.json",lambda x:x["observed_peak"].update(raw=1),"peaks disagree")


class IntegerBoundaries(TestCase):
    def test_p99_nearest_rank_and_exact_margin(self):
        n,rank,got,tail = reader.nearest([(i,0,i,0) for i in range(1,102)])
        self.assertEqual((n,rank,got,tail), (101,100,100,[(101,0,101,0)]))
        self.assertTrue(reader.latency_gate(1000,1050))
        self.assertTrue(reader.latency_gate(1000,950))
        self.assertFalse(reader.latency_gate(1000,1051))
        self.assertFalse(reader.latency_gate(1000,949))

    def test_cpu_boundary_one_tick_and_insufficient_observability(self):
        self.assertTrue(reader.tick_gate(1002,1132))
        self.assertFalse(reader.tick_gate(1002,1133))
        self.assertFalse(reader.tick_gate(32,0))
        self.assertFalse(reader.tick_gate(True,0))

    def test_space_boundary_one_byte_each_volume(self):
        peak=dict(raw=3*MIB,temp=20*MIB,persistent=MIB)
        for profile in ("Linux","C1"):
            with self.subTest(profile=profile):
                shape = prior.budget(profile,peak,dict(local=4*1024*MIB,temp=4*1024*MIB,persistent=4*1024*MIB))
                free = {"local":shape["required_local_bytes"],"temp":shape["required_temporary_bytes"],
                        "persistent":shape["required_persistent_bytes"]}
                self.assertTrue(prior.budget(profile,peak,free)["passed"])
                for volume in free:
                    self.assertFalse(prior.budget(profile,peak,{**free,volume:free[volume]-1})["passed"])
