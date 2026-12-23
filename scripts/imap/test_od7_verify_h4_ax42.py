"""AX42 H4 gate tests and resealed mutations of the §153 exports."""

import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
import unittest

from od7_verify_fixture import digest, read_json
from od7_verify_h4 import paced_offset
from od7_verify_h4_ax42 import (ReadSample, compare_read_arms, cpu_phase, equivalence, fixed_quickack, fixed_successors, grid_attestations, nearest_rank,
                               netem_readback, psched_tick_ns, registered_order, registered_roster, tcp_info_rows, threshold_counts, verify_block_ledger,
                               verify_build, verify_exported_pair, verify_gate_progress, verify_pair, verify_section153,
                               verify_server_marks, verify_shared_get_plan)


def block_noop(generator, count=3):
    lead = 0 if generator == "c1" else 5_000_000
    before, after = 100, 110
    origin = (before + after) // 2 + lead
    attempts, releases, reaps = [], [], []
    done = 0
    for i in range(count):
        scheduled = done if generator == "c1" else paced_offset(i)
        release = scheduled + 10
        done = release + 10
        trace = {"id": i, "sequence": 2 * i, "decision_ns": scheduled + 1,
                 "wake_kind": "closed" if generator == "c1" else "already_due", "wake_ns": None}
        if generator == "linux":
            trace.update({"deadline_mono_ns": origin + scheduled, "decision_mono_ns": origin + scheduled + 1,
                          "wake_mono_ns": None, "producer_release_mono_ns": origin + scheduled + 2,
                          "producer_release_ns": scheduled + 2, "ticket_receive_ns": scheduled + 7})
        releases.append(trace)
        attempts.append({"id": i, "scheduled_ns": scheduled, "released_ns": release, "permit_ns": release + 1,
                         "worker_start_ns": release + 2, "done_ns": done, "key_ready_ns": None, "issue": None,
                         "primary": {"start_ns": None, "reply_ns": None, "issue": None}, "restore": None})
        reaps.append({"id": i, "sequence": 2 * i + 1, "reaped_ns": done + 1})
    return {"clock": {"start_mono_ns": origin, "bridge_before_ns": before, "bridge_after_ns": after,
                      "start_lead_ns": lead}, "phase": {"planned": count, "attempts": attempts, "peak_active": 1,
                      "first_failure_id": None, "elapsed_ns": done + 2}, "releases": releases, "reaps": reaps,
            "timer": {"ticket_capacity": 8, "producer_terminal": "completed"} if generator == "linux" else None,
            "window_end_ns": attempts[-1]["permit_ns"] + 1, "active_at_window_end": 1}


class MetricTests(unittest.TestCase):
    def test_exact_p99_rank_and_equivalence_boundaries(self):
        self.assertEqual(nearest_rank(list(range(101)), 99), 99)
        self.assertEqual(equivalence(1_000_000, 1_050_000)["outcome"], "within_5_percent")
        self.assertEqual(equivalence(1_000_000, 1_050_001)["outcome"], "outside_5_percent")
        self.assertEqual(equivalence(1_000_000, 949_999)["outcome"], "outside_5_percent")
        self.assertEqual(equivalence(0, 0)["outcome"], "zero_reference")
        self.assertEqual(equivalence(10, None)["outcome"], "missing_samples")

    def test_one_follower_prevents_gate_even_when_all_pass(self):
        f1, f2 = "follower_slot_1", "follower_slot_2"
        leader = ReadSample(500, 300, 510, 310)
        sample = ReadSample(200, 150, 210, 160)
        slower = ReadSample(211, 150, 221, 160)
        a = {"all": [leader, sample, sample], f1: [sample], f2: [sample]}
        b = {"all": [leader, slower, sample], f1: [slower], f2: [sample]}
        result = compare_read_arms(a, b, [877_000, 888_000])
        self.assertEqual(result["status"], "not_admitted")
        self.assertEqual(result["findings"], [(f1, "reply_from_schedule", "outside_5_percent")])
        self.assertEqual(compare_read_arms(a, b, [], gate=False)["status"], "verified")
        a[f1] = b[f1] = []
        self.assertEqual(compare_read_arms(a, b, [888_000])["status"], "incomparable")
        with self.assertRaisesRegex(ValueError, "incomparable physical GET groups"):
            compare_read_arms(a, {"all": b["all"], f1: [], "follower_slot_0": b[f2]}, [])

    def test_thresholds_use_strict_miss_and_distinct_reply_done(self):
        samples = [ReadSample(99, 99, 101, 101)] * 98 + [ReadSample(101, 100, 102, 101),
                                                            ReadSample(100, 90, 100, 90)]
        reply = threshold_counts(samples, 100, "reply")
        self.assertEqual((reply["misses_from_schedule"], reply["misses_within_limit_from_sdk"],
                          reply["remaining_excesses"], reply["p99_allowed_excesses"]), (1, 1, 0, 1))
        done = threshold_counts(samples, 100, "done")
        self.assertEqual((done["misses_from_schedule"], done["misses_within_limit_from_sdk"],
                          done["remaining_excesses"], done["p99_allowed_excesses"]), (99, 0, 99, 1))
        self.assertTrue(done["remaining_exceeds_allowance"])

    def test_whole_block_order(self):
        self.assertEqual([registered_order("owner_get", i) for i in range(1, 5)],
                         ["ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"])
        self.assertEqual([registered_order("noop", i) for i in range(1, 5)], ["ABBA", "BAAB", "BAAB", "ABBA"])


class BlockTests(unittest.TestCase):
    def test_full_ledger_for_all_generators(self):
        for generator in ("c1", "tokio", "linux"):
            with self.subTest(generator=generator):
                result = verify_block_ledger(block_noop(generator), generator, 3, generator)
                self.assertEqual(result["status"], "verified")
                self.assertEqual(result["reaped"], 3)
                self.assertEqual(result["completed_in_window"], 2)
                self.assertEqual(result["completed_in_drain"], 1)
                self.assertEqual(result["successive_release_intervals"]["count"], 2)

    def test_linux_deadline_bridge_and_fifo(self):
        evidence = block_noop("linux")
        first = evidence["releases"][0]
        anchor = evidence["clock"]["start_mono_ns"]
        first.update(wake_kind="slept", decision_ns=0, decision_mono_ns=anchor - 2,
                     wake_ns=1, wake_mono_ns=anchor + 1)
        self.assertEqual(verify_block_ledger(evidence, "linux", 3, "Linux")["slept_wake_lag"]["p99_ns"], 1)
        wrong = copy.deepcopy(evidence)
        wrong["releases"][2]["deadline_mono_ns"] += 1
        with self.assertRaisesRegex(ValueError, "wrong Linux absolute deadline"):
            verify_block_ledger(wrong, "linux", 3, "forged deadline")
        first["producer_release_mono_ns"] += 11
        first["producer_release_ns"] += 11
        with self.assertRaisesRegex(ValueError, "received before it could be produced"):
            verify_block_ledger(evidence, "linux", 3, "early ticket receipt")

    def test_missing_and_failed_id_have_different_outcomes(self):
        evidence = block_noop("c1", 2)
        evidence["phase"]["planned"] = 3
        with self.assertRaisesRegex(ValueError, "missing IDs or first failure"):
            verify_block_ledger(evidence, "c1", 3, "incomplete record")
        evidence["phase"]["attempts"][1].update(worker_start_ns=None, done_ns=None,
                                               issue={"kind": "worker_lost", "cancelled": True})
        evidence["phase"]["first_failure_id"] = 1
        result = verify_block_ledger(evidence, "c1", 3, "honest stop")
        self.assertEqual(result["status"], "not_admitted")
        self.assertEqual(result["unissued"], 1)
        self.assertEqual(result["reaped"], 2)
        self.assertEqual(result["issues_by_code"], {"worker_lost": 1})

    def test_fake_noop_sdk_and_rounded_pace(self):
        evidence = block_noop("c1")
        evidence["phase"]["attempts"][0]["primary"]["start_ns"] = 12
        with self.assertRaisesRegex(ValueError, "no-op contains SDK"):
            verify_block_ledger(evidence, "c1", 3, "fake SDK")
        paced = block_noop("tokio", 8)
        paced["phase"]["attempts"][7]["scheduled_ns"] = 7 * paced_offset(1)
        with self.assertRaisesRegex(ValueError, "wrong exact paced offset"):
            verify_block_ledger(paced, "tokio", 8, "rounded pace")


class GateTests(unittest.TestCase):
    def setUp(self):
        self.rows = registered_roster()
        self.results = [{"attempt_id": row["attempt_id"], "status": "verified"} for row in self.rows]

    def result(self, name):
        return next(row for row in self.results if row["attempt_id"] == name)

    def test_retains_four_controls_but_blocks_dependent_comparison(self):
        self.result("noop-tokio-aa-1")["status"] = "not_admitted"
        for i in range(1, 5):
            self.result(f"noop-paced-ab-{i}")["status"] = "unissued"
        gate = verify_gate_progress(self.rows, self.results)
        self.assertEqual(gate["status"], "not_admitted")
        self.assertEqual(gate["gates"]["noop-tokio-aa"]["attempts"], ["not_admitted", "verified", "verified", "verified"])
        self.assertTrue(gate["gates"]["get-tokio-aa"]["admitted"])
        self.result("noop-paced-ab-1")["status"] = "verified"
        with self.assertRaisesRegex(ValueError, "A/B issued without both four-cluster gates"):
            verify_gate_progress(self.rows, self.results)

    def test_missing_and_replacement_are_rejected(self):
        self.result("get-linux-aa-3")["status"] = "unissued"
        with self.assertRaisesRegex(ValueError, "missing registered attempt without a prior stop"):
            verify_gate_progress(self.rows, self.results)
        with self.assertRaisesRegex(ValueError, "full registered denominator"):
            verify_gate_progress(self.rows, self.results[:-1])
        self.results[-1]["attempt_id"] = "get-paced-ab-replacement"
        self.result("get-linux-aa-3")["status"] = "verified"
        with self.assertRaisesRegex(ValueError, "accounting differs from registration"):
            verify_gate_progress(self.rows, self.results)

    def test_technical_stop_and_prefix(self):
        for outcome in self.results[3:]:
            outcome["status"] = "pending"
        self.assertEqual(verify_gate_progress(self.rows, self.results)["status"], "in_progress")
        self.results[2]["status"] = "evidence_invalid"
        for outcome in self.results[3:]:
            outcome["status"] = "unissued"
        self.assertEqual(verify_gate_progress(self.rows, self.results)["status"], "evidence_invalid")


class ResourceTests(unittest.TestCase):
    def test_short_drain_marks_granularity_and_absent_thread_samples(self):
        process = {"role": "generator", "pid": 55, "slot": None}

        def snapshot(when, user, thread_count):
            return {"process": process, "usage": {"Ok": {"start_ticks": 2, "user_ticks": user, "system_ticks": 3}},
                    "read_begin_mono_ns": when, "read_end_mono_ns": when + 100,
                    "threads": None if thread_count is None else {"Ok": [
                        {"tid": 55, "counters": {"Ok": {"start_ticks": 2, "user_ticks": user, "system_ticks": 3}},
                         "read_begin_mono_ns": when + 101, "read_end_mono_ns": when + 102,
                         "voluntary": {"Ok": thread_count}, "involuntary": {"Ok": 0}},
                    ]}}

        start = snapshot(1_000, 10, 4)
        end = snapshot(5_000_000, 11, 6)
        drain = cpu_phase(start, end, 100, 5_000_000, 4, "drain")
        self.assertTrue(drain["cpu_censored"])
        self.assertIsNone(drain["cpu_ns_per_completion"])
        self.assertEqual(drain["user_ticks"], 1)
        self.assertEqual(drain["context_switches"]["voluntary"], 2)
        end["threads"] = None
        self.assertIsNone(cpu_phase(start, end, 100, 5_000_000, 4, "drain")["context_switches"])


class ObservationTests(unittest.TestCase):
    def test_exact_netem_quantization_and_deterministic_knobs(self):
        profile = "000003e8 00000040 000f4240 3b9aca00"
        self.assertEqual(psched_tick_ns(profile, "AX42"), 64)
        with self.assertRaisesRegex(ValueError, "unregistered psched profile"):
            psched_tick_ns(profile.replace("00000040", "00000041"), "wrong tick")
        receipt = {"qdisc": [
            {"kind": "prio", "handle": "1:", "root": True, "options": {"bands": 4}},
            {"kind": "netem", "handle": "40:", "parent": "1:4",
             "options": {"delay": {"delay": 0.000099968, "jitter": 0, "correlation": 0}}},
        ], "qdisc_text": "qdisc netem 40: parent 1:4 limit 1000 delay 99us\n"}
        receipt["qdisc_json_text"] = encoded(receipt["qdisc"]).decode()
        self.assertEqual(netem_readback(receipt, "quantized delay", 64)["reported_ns"], 99_968)
        for delay in (99_000, 99_967, 99_969):
            with self.subTest(delay_ns=delay):
                forged = copy.deepcopy(receipt)
                forged["qdisc"][1]["options"]["delay"]["delay"] = delay / 10**9
                forged["qdisc_json_text"] = encoded(forged["qdisc"]).decode()
                with self.assertRaisesRegex(ValueError, "numeric netem readback"):
                    netem_readback(forged, "wrong numeric delay", 64)
        for field in ("jitter", "correlation"):
            with self.subTest(field=field):
                forged = copy.deepcopy(receipt)
                forged["qdisc"][1]["options"]["delay"][field] = 1
                forged["qdisc_json_text"] = encoded(forged["qdisc"]).decode()
                with self.assertRaisesRegex(ValueError, "unexpected netem jitter or correlation"):
                    netem_readback(forged, "different delay behavior", 64)

    def test_selects_executed_grid_tid_with_two_same_named_tasks(self):
        rows = []
        for i in range(3):
            pid, real, companion = 11 + i, 100 + i, 120 + i
            attestation = {"schema_version": 1, "event": "grid_drive_completed", "pid": pid, "tid": real,
                           "start_ticks": 101, "comm": "hydracache-grid", "observed_monotonic_ns": 31}
            selected = {"slot": i, "pid": pid, "grid_tid": real, "grid_start_ticks": 101, "grid_attested_mono_ns": 31}
            tasks = [{"tid": tid, "comm": {"Ok": "hydracache-grid"}, "start_ticks": {"Ok": start}, "wchan": {"Ok": "0"}}
                     for tid, start in ((real, 101), (companion, 102))]
            rows.append({"slot": i, "pid": pid, "sampled_mono_ns": 50 + i, "witness": {"Ok": attestation},
                         "tasks": {"Ok": tasks}, "selected": {"Ok": selected}})
        raw = {"schema_version": 1, "method": "executed_async_grid_drive", "accepted": True, "harness_pid": 10, "members": rows}
        self.assertEqual([row["grid_tid"] for row in grid_attestations(raw, "executed grid")["members"]], [100, 101, 102])
        wrong = copy.deepcopy(raw)
        wrong["members"][0]["selected"]["Ok"].update(grid_tid=120, grid_start_ticks=102)
        with self.assertRaisesRegex(ValueError, "selected grid thread differs from the execution witness"):
            grid_attestations(wrong, "same-named blocking companion")
        rows[0]["tasks"]["Ok"][0]["start_ticks"]["Ok"] += 1
        with self.assertRaisesRegex(ValueError, "does not match the live incarnation"):
            grid_attestations(raw, "reused TID")

    def test_tcp_info_requires_a_reciprocal_tuple_between_member_processes(self):
        row = {"source_slot": 0, "target_slot": 1, "source_pid": 10, "target_pid": 20,
               "source_port": 22_001, "target_port": 22_010, "srtt_us": 237.0, "rttvar_us": 19.0,
               "reciprocal": {"pid": 20, "local_port": 22_010, "peer_port": 22_001}}
        raw = {"read_begin_mono_ns": 1, "read_end_mono_ns": 2, "rows": [row]}
        _, readings = tcp_info_rows(raw, [22_020, 22_010, 22_030], [10, 20, 30], "TCP_INFO")
        self.assertEqual(list(readings.values()), [237.0])
        row["reciprocal"]["peer_port"] += 1
        with self.assertRaisesRegex(ValueError, "reciprocal tuple disagrees"):
            tcp_info_rows(raw, [22_020, 22_010, 22_030], [10, 20, 30], "altered reciprocal tuple")

    def test_same_id_server_chain_is_ordered_on_one_process(self):
        placeholder, token = "0" * 32, "a" * 32

        def mark(event, stamp, context, *fields):
            return {"slot": 0, "event": event, "server_mono_ns": stamp, "context": context, "fields": list(fields)}

        raw = {"scope": "process_relative_monotonic_ns", "epoch": 2, "errors": [], "rows": [
            mark("hc2_dispatch", 1, placeholder, "75001", "7", ""),
            mark("index_done", 2, token),
            mark("h2_get_read_index_context", 3, placeholder, "75001", "7", token),
            mark("owner_read", 4, token, "true", "8", "2", "1", "1", "1", "1"),
        ]}
        measurement = {"transport": {"rows": [{"id": 0, "generation": 75001, "correlation": 7}]},
                       "phase": {"attempts": [{"id": 0}]}}
        self.assertTrue(verify_server_marks(raw, measurement, True, set(), "join")["complete"])
        raw["rows"][1]["server_mono_ns"] = 6
        with self.assertRaisesRegex(ValueError, "joined server clock: inconsistent monotonic clock"):
            verify_server_marks(raw, measurement, True, set(), "reordered proof")
        raw["rows"][1]["server_mono_ns"] = 2
        raw["rows"].append(raw["rows"][1])
        with self.assertRaisesRegex(ValueError, "duplicate server marker index_done"):
            verify_server_marks(raw, measurement, True, set(), "duplicated proof")


def scratch_dir():
    scratch = Path(os.environ.get("OD7_AX42_TEST_SCRATCH", Path(__file__).resolve().parents[2] /
                                   "target/od7-pipeline-075/h4-ax42/checker-01"))
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


class PairTests(unittest.TestCase):
    def test_synthetic_local_pair_and_resealed_false_noop_marker(self):
        spec = registered_roster(True)[0]
        process = {"role": "generator", "pid": 55, "slot": None}
        members, seam = {"before": None, "after": None}, {"before": None, "at_window": None, "after": None}
        documents = {
            "run.json": {"schema_version": 1, "kind": "noop", "stage": "calibration", "seed": 75_007,
                         "payload_bytes": 128, "partitions": 271, "rate": 1745.185762579507, "paced_in_flight_limit": 1024,
                         "processes": [process], "members": None, "replication_factor": None, "tcp_wire": None,
                         "network_kind": "local_loopback", "clk_tck": 100,
                         **{key: spec[key] for key in ("arm_a", "arm_b", "order", "warmup_operations", "operations_per_block")}},
            "verdict.json": {"schema_version": 1, "kind": "noop", "stage": "calibration", "planned_blocks": 4,
                             "attempted_blocks": 4, "passed": True, "error": None},
        }
        for i, label in enumerate(spec["order"]):
            mode = spec[f"arm_{label.lower()}"]["generator"]
            block = {"schema_version": 1, "index": i, "arm": label, "generator": mode, "marked": False,
                     "plan_sha256": None, "warmup_count": 271, "passed": True, "issue": None,
                     "placement": members, "readiness": seam, "write_counters": members,
                     "server_marks": None, "placement_stable": True, "write_counters_unchanged": True,
                     "free_root_bytes": 128 * 1024**2, "free_evidence_bytes": 128 * 1024**2}
            for step, (name, count) in enumerate((("warmup", 271), ("measurement", 1024))):
                shift = (2 * i + step + 1) * 1_000_000_000
                phase = block_noop(mode, count)
                for key in ("start_mono_ns", "bridge_before_ns", "bridge_after_ns"):
                    phase["clock"][key] += shift
                timer = phase["timer"]
                if timer is not None:
                    for row in phase["releases"]:
                        for key in ("deadline_mono_ns", "decision_mono_ns", "producer_release_mono_ns"):
                            row[key] += shift
                    timer.update(error=None, thread={"tid": 400 + i, "affinity": [0], "entered_mono_ns": shift + 1_000,
                                                       "stopped_mono_ns": phase["releases"][-1]["producer_release_mono_ns"] + 100,
                                                       "status_before": [1, 0], "status_after": [count, 0]})
                phase.update(passed=True, transport=None, stop_reason=None)
                phase["resources"] = {}
                open_ = phase["clock"]["start_mono_ns"]
                for index, (period, when) in enumerate((("before", shift - 100),
                    ("window_end", open_ + phase["window_end_ns"] + 100),
                    ("after", open_ + phase["phase"]["elapsed_ns"] + 500)), 1):
                    phase["resources"][period] = [{"process": process, "usage": {"Ok": {
                        "start_ticks": 2, "user_ticks": index, "system_ticks": index,
                    }}, "threads": None, "read_begin_mono_ns": when, "read_end_mono_ns": when + 2}]
                block[name] = phase
            documents[f"block-{i:03}.json"] = block
        with TemporaryDirectory(prefix="synthetic-pair-", dir=scratch_dir()) as temporary:
            directory = Path(temporary)

            def seal():
                files = {}
                for path, obj in documents.items():
                    raw = encoded(obj)
                    (directory / path).write_bytes(raw)
                    files[path] = digest(raw)
                raw = encoded({"files": files, "schema_version": 1})
                (directory / "manifest.json").write_bytes(raw)
                return digest(raw)

            result = verify_pair(directory, spec, seal(), allow_local_calibration=True)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["comparison"]["arms"]["A"]["count"], 2_048)
            documents["block-001.json"]["server_marks"] = {"rows": []}
            with self.assertRaisesRegex(ValueError, "server marks on an unmarked block"):
                verify_pair(directory, spec, seal(), allow_local_calibration=True)

    def test_real_marked_calibration_after_resealing(self):
        source = os.environ.get("OD7_AX42_LOCAL_GET")
        if not source:
            self.skipTest("set OD7_AX42_LOCAL_GET to the live local AX42-schema calibration export")
        source = Path(source)
        spec = registered_roster()[0]
        raw_manifest = (source / "manifest.json").read_bytes()
        manifest = read_json(raw_manifest)
        result = verify_pair(source, spec, digest(raw_manifest), allow_local_calibration=True)
        self.assertEqual(result["status"], "verified")
        self.assertEqual([row["server_marks"]["joined"] for row in result["blocks"]], [1_024] * 4)

        def drop_proof(block):
            rows = block["server_marks"]["rows"]
            bind = next(row for row in rows if row["event"] == "h2_get_read_index_context")
            rows.remove(next(row for row in rows if row["event"] == "index_done" and row["slot"] == bind["slot"] and
                             row["context"] == bind["fields"][2]))

        def change_term(block):
            block["readiness"]["at_window"]["Ok"][0]["consensus"]["term"] += 1

        def change_deadline(block):
            block["measurement"]["releases"][4]["deadline_mono_ns"] += 1

        def add_write(block):
            block["write_counters"]["after"]["Ok"][0]["ack_count"] += 1

        with TemporaryDirectory(prefix="real-marked-probes-", dir=scratch_dir()) as temporary:
            copy_dir = Path(temporary) / "evidence"
            shutil.copytree(source, copy_dir)
            for name, file_name, edit, reason in (
                ("missing linked proof", "block-000.json", drop_proof, "server marks do not cover all measured GETs"),
                ("changed authority", "block-000.json", change_term, "member slot 0 not ready at_window"),
                ("foreign absolute timer deadline", "block-001.json", change_deadline, "wrong Linux absolute deadline"),
                ("added write in measured window", "block-000.json", add_write, "write counter summary disagrees"),
            ):
                with self.subTest(case=name):
                    original = (source / file_name).read_bytes()
                    altered = read_json(original)
                    edit(altered)
                    forged = encoded(altered)
                    target = copy_dir / file_name
                    target.write_bytes(forged)
                    sealed = copy.deepcopy(manifest)
                    sealed["files"][file_name] = digest(forged)
                    new_manifest = encoded(sealed)
                    (copy_dir / "manifest.json").write_bytes(new_manifest)
                    try:
                        with self.assertRaisesRegex(ValueError, reason):
                            verify_pair(copy_dir, spec, digest(new_manifest), allow_local_calibration=True)
                    finally:
                        target.write_bytes(original)


class FixedPairTests(unittest.TestCase):
    def quickack(self, variant, window, cumulative=0):
        stamps = dict(schema_version=2, quickack_variant=variant, reference_sha256="b" * 64, map_sha256="a" * 64)

        def trigger(calls=0, skipped=0):
            return dict(attempts=calls, successes=calls, skipped=skipped, failures=0, unbound=0)

        def snapshot(n):
            return dict(value=trigger(n if variant in ("C", "E") else 0, n if variant in ("B", "D") else 0),
                        window_update=trigger())
        slots = [{"endpoint": i} for i in (0, 1, 2, 0)]
        snap = [{**dict(slot=slot, variant=variant, expected_values=n, passed=True),
                 "before": snapshot(cumulative * n), "after": snapshot((cumulative + 1) * n)}
                for slot, n in enumerate((2, 1, 1))]
        return {**stamps, "planned": len(slots), "slots": snap, "passed": True, "window": window}, slots, stamps

    def test_variant_and_between_window_receipts(self):
        for variant in "ABCDE":
            with self.subTest(variant=variant):
                first, slots, stamp = self.quickack(variant, "block-000-measurement")
                second, _, _ = self.quickack(variant, "block-001-measurement", 1)
                seq = {}
                fixed_quickack(first, stamp, slots, first["window"], seq, "first")
                fixed_quickack(second, stamp, slots, second["window"], seq.copy(), "second")
                with self.assertRaisesRegex(ValueError, "belongs to a different window"):
                    fixed_quickack(first, stamp, slots, second["window"], seq.copy(), "copied")
                if variant != "A":
                    with self.assertRaisesRegex(ValueError, "discontinuous across windows"):
                        fixed_quickack(dict(first, window=second["window"]), stamp,
                                       slots, second["window"], seq.copy(), "renamed")
                malformed = copy.deepcopy(second)
                malformed["slots"][0]["after"]["value"]["unbound"] = 1
                with self.assertRaisesRegex(ValueError, "unsettled, failed or unbound"):
                    fixed_quickack(malformed, stamp, slots, second["window"], seq.copy(), "unbound")

    def test_signed_observed_successors(self):
        phase = {"phase": {"planned": 2, "attempts": [{"endpoint_slot": 0}] * 2},
                 "transport": {"rows": [
                     {"id": 0, "generation": 75_001, "correlation": 11, "invoke_submit_ns": 10,
                      "grpc_request_stream_poll_ns": 21, "grpc_decoded_response_ns": 25, "invoke_done_ns": 30},
                     {"id": 1, "generation": 75_001, "correlation": 12, "invoke_submit_ns": 14,
                      "grpc_request_stream_poll_ns": 20, "grpc_decoded_response_ns": 22, "invoke_done_ns": 23},
                 ]}}
        evidence = {"schema_version": 1, "phase": "h4-ax42", "passed": True, "issues": [],
                    "repeated_stages": 0, "planned": 2, "rows": [
                        {"id": 0, "endpoint": 0, "generation": 75_001, "correlation": 11, "submit_ns": 10,
                         "poll_ns": 21, "decoded_ns": 25, "done_ns": 30, "successor_id": None,
                         "successor_id_delta": None},
                        {"id": 1, "endpoint": 0, "generation": 75_001, "correlation": 12, "submit_ns": 14,
                         "poll_ns": 20, "decoded_ns": 22, "done_ns": 23, "successor_id": 0,
                         "successor_id_delta": -1},
                    ]}
        self.assertEqual(fixed_successors(evidence, phase, "reordered"),
                         {"0": {"terminal_id": 0, "k_histogram": {-1: 1}}})
        evidence["rows"][1]["successor_id_delta"] = 1
        with self.assertRaisesRegex(ValueError, "incorrect or tied SDK successor"):
            fixed_successors(evidence, phase, "forged")

    def test_live_fixed_pair_after_resealing(self):
        root = os.environ.get("OD7_FIXED_PAIR_LOCAL")
        if root is None:
            self.skipTest("set OD7_FIXED_PAIR_LOCAL to a captured §159 variant directory")
        root = Path(root)
        source = root / "calibration"
        raw_reference = (root / "reference.json").read_bytes()
        manifest_raw = (source / "manifest.json").read_bytes()
        manifest = read_json(manifest_raw)
        spec = read_json((root / "config.json").read_bytes())
        spec.update(attempt_id="159-calibration", group="fixed-policy", requires_gates=[])
        result = verify_pair(source, spec, digest(manifest_raw), allow_local_calibration=True,
                             fixed_reference_raw=raw_reference)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["fixed_owners"]["quickack_variant"], spec["quickack_variant"])
        self.assertEqual(len(result["fixed_owners"]["windows"]), 8)
        with TemporaryDirectory(prefix="fixed-pair-probes-", dir=scratch_dir()) as temporary:
            copy_dir = Path(temporary) / "evidence"
            shutil.copytree(source, copy_dir)

            @contextmanager
            def reseal(name, altered):
                forged = encoded(altered)
                (copy_dir / name).write_bytes(forged)
                sealed = copy.deepcopy(manifest)
                sealed["files"][name] = digest(forged)
                raw = encoded(sealed)
                (copy_dir / "manifest.json").write_bytes(raw)
                try:
                    yield digest(raw)
                finally:
                    (copy_dir / name).write_bytes((source / name).read_bytes())

            for name, altered, error in (
                ("quickack-block-001-measurement.json",
                 read_json((source / "quickack-block-000-measurement.json").read_bytes()),
                 "belongs to a different window"),
                ("owners-block-001-before.json",
                 dict(read_json((source / "owners-block-001-before.json").read_bytes()), adapter_variants=["Z"] * 3),
                 "invalid fixed boundary"),
            ):
                with reseal(name, altered) as anchor:
                    with self.assertRaisesRegex(ValueError, error):
                        verify_pair(copy_dir, spec, anchor, allow_local_calibration=True,
                                    fixed_reference_raw=raw_reference)


def reseal_export(archive):
    expanded = archive / "data"
    export_path = expanded / "export-receipt.json"
    export = read_json(export_path.read_bytes())
    for path in export["files"]:
        raw = (expanded / path).read_bytes()
        export["files"][path] = {"sha256": digest(raw), "bytes": len(raw)}
    export_path.write_bytes(encoded(export))
    with tarfile.open(archive / "evidence.tar.gz", "w:gz") as packed:
        for path in (*export["files"], "export-receipt.json"):
            packed.add(expanded / path, arcname=path)
    receipt = archive / "verified-transfer.json"
    transfer = read_json(receipt.read_bytes())
    transfer.update(manifest_sha256=digest(export_path.read_bytes()), archive_sha256=digest((archive / "evidence.tar.gz").read_bytes()))
    receipt.write_bytes(encoded(transfer))


def bootstrap_copy_probes(stage, build_dir):
    build, source, build_sha = verify_build(build_dir)
    stage_receipt = read_json((stage / "attempt-receipt.json").read_bytes())
    registration_sha = stage_receipt["registration_sha256"]
    spec = registered_roster()[0]
    reports = []

    def run(directory, receipt):
        return verify_exported_pair(directory, spec, build, source, build_sha, registration_sha, receipt)

    original = run(stage, stage_receipt)
    for kind, expected in (
        ("success-without-run", "run.json is absent without a corroborating bootstrap refusal"),
        ("wrong-registration-link", "controller launch bindings disagree"),
        ("changed-verdict-cause", "harness transcript does not substantiate grid refusal"),
    ):
        with TemporaryDirectory(prefix="bootstrap-negative-", dir=scratch_dir()) as temporary:
            copy_dir = Path(temporary) / "attempt"
            shutil.copytree(stage, copy_dir)
            copied = read_json((copy_dir / "attempt-receipt.json").read_bytes())
            raw = copy_dir / "archive/data/evidence"
            if kind == "success-without-run":
                copied.update(status="completed", exit_code=0)
            elif kind == "wrong-registration-link":
                copied["registration_sha256"] = "0" * 64
            else:
                verdict = read_json((raw / "verdict.json").read_bytes())
                verdict["error"] = "grid thread absent"
                raw_verdict = encoded(verdict)
                (raw / "verdict.json").write_bytes(raw_verdict)
                manifest = read_json((raw / "manifest.json").read_bytes())
                manifest["files"]["verdict.json"] = digest(raw_verdict)
                (raw / "manifest.json").write_bytes(encoded(manifest))
            for path in ("attempt-receipt.json", "archive/data/attempt-receipt.json"):
                (copy_dir / path).write_bytes(encoded(copied))
            reseal_export(copy_dir / "archive")
            try:
                run(copy_dir, copied)
            except ValueError as error:
                reason = str(error)
            else:
                reason = "accepted"
        reports.append({"case": kind, "expected": expected, "reason": reason, "rejected_as_expected": expected in reason})
    return original, reports


def premeasurement_copy_probes(stage, build_dir):
    build, source, build_sha = verify_build(build_dir)
    receipt = read_json((stage / "attempt-receipt.json").read_bytes())
    spec = registered_roster()[0]

    def run(directory):
        return verify_exported_pair(directory, spec, build, source, build_sha, receipt["registration_sha256"], receipt)

    original = run(stage)
    verdicts = []
    for kind, expected in (
        ("forged-preload-count", "premeasurement preload evidence is inconsistent"),
        ("forged-placement-readback", "grid CPU readback differs at member 0"),
    ):
        with TemporaryDirectory(prefix="premeasurement-negative-", dir=scratch_dir()) as temporary:
            copied = Path(temporary) / "attempt"
            shutil.copytree(stage, copied)
            expanded = copied / "archive/data"
            if kind == "forged-preload-count":
                path = expanded / "evidence/preload.json"
                body = read_json(path.read_bytes())
                body["operations"] -= 1
                changed = encoded(body)
                path.write_bytes(changed)
                manifest_path = expanded / "evidence/manifest.json"
                manifest = read_json(manifest_path.read_bytes())
                manifest["files"]["preload.json"] = digest(changed)
                manifest_path.write_bytes(encoded(manifest))
            else:
                path = expanded / "control/placement_ready.json"
                body = read_json(path.read_bytes())
                body["after"][0]["mask"] = [2]
                path.write_bytes(encoded(body))
            reseal_export(copied / "archive")
            try:
                run(copied)
            except ValueError as fault:
                reason = str(fault)
            else:
                reason = "accepted"
        verdicts.append({"case": kind, "expected": expected, "reason": reason, "rejected_as_expected": expected in reason})
    return original, verdicts


class BootstrapTests(unittest.TestCase):
    def test_failed_real_bootstrap_and_resealed_false_links(self):
        stage, build = (os.environ.get(name) for name in ("OD7_AX42_BOOTSTRAP_STAGE", "OD7_AX42_BOOTSTRAP_BUILD"))
        if not stage or not build:
            self.skipTest("set OD7_AX42_BOOTSTRAP_STAGE and OD7_AX42_BOOTSTRAP_BUILD to the first AX42 export and build")
        original, findings = bootstrap_copy_probes(Path(stage), Path(build))
        self.assertEqual(original["status"], "technical_stop")
        self.assertEqual(original["issued_ids"], original["issued_blocks"])
        self.assertEqual(original["issued_ids"], 0)
        self.assertFalse(original["admission_gate_evaluated"])
        for case in findings:
            with self.subTest(case=case["case"]):
                self.assertTrue(case["rejected_as_expected"], case["reason"])

    def test_real_post_placement_stop_claims_assignment_only(self):
        stage, build = (os.environ.get(name) for name in ("OD7_AX42_PREMEASUREMENT_STAGE", "OD7_AX42_PREMEASUREMENT_BUILD"))
        if not stage or not build:
            self.skipTest("set OD7_AX42_PREMEASUREMENT_STAGE and OD7_AX42_PREMEASUREMENT_BUILD to the second AX42 closed stop")
        result, findings = premeasurement_copy_probes(Path(stage), Path(build))
        self.assertEqual((result["status"], result["preloaded_operations"], result["issued_blocks"], result["issued_ids"]),
                         ("technical_stop", 271, 0, 0))
        self.assertTrue(result["grid_cpu_assignment_verified"])
        self.assertFalse(result["grid_cpu_execution_verified"])
        for case in findings:
            with self.subTest(case=case["case"]):
                self.assertTrue(case["rejected_as_expected"], case["reason"])

    def test_successful_raw_pair_without_run_is_incomplete(self):
        source = os.environ.get("OD7_AX42_LOCAL_GET")
        if not source:
            self.skipTest("set OD7_AX42_LOCAL_GET to the live local AX42-schema calibration export")
        with TemporaryDirectory(prefix="missing-success-run-", dir=scratch_dir()) as temporary:
            copy_dir = Path(temporary) / "evidence"
            shutil.copytree(source, copy_dir)
            (copy_dir / "run.json").unlink()
            manifest = read_json((copy_dir / "manifest.json").read_bytes())
            manifest["files"].pop("run.json")
            new_raw = encoded(manifest)
            (copy_dir / "manifest.json").write_bytes(new_raw)
            with self.assertRaisesRegex(ValueError, "required evidence missing from manifest: run.json"):
                verify_pair(copy_dir, registered_roster()[0], digest(new_raw), allow_local_calibration=True)


def encoded(document):
    return json.dumps(document, separators=(",", ":")).encode("utf-8")


class Section153Tests(unittest.TestCase):
    def test_baseline_and_resealed_negative_cases(self):
        noop = os.environ.get("OD7_AX42_SECTION153_NOOP")
        owner_get = os.environ.get("OD7_AX42_SECTION153_GET")
        if not noop or not owner_get:
            self.skipTest("set OD7_AX42_SECTION153_NOOP and OD7_AX42_SECTION153_GET to the §153 exports")
        noop, owner_get = Path(noop), Path(owner_get)
        result = verify_section153(noop, owner_get)
        self.assertEqual(result["status"], "baseline_verified")
        self.assertFalse(result["diagnostic_gate_evaluated"])
        for mode, phase in result["phases"].items():
            self.assertEqual(phase["noop"], 12_288, mode)
            self.assertEqual(phase["owner_get"], 1_024, mode)
            self.assertEqual(len(phase["roles"]), 2)
        altered_plan = read_json((owner_get / "c1-plan.json").read_bytes())
        first, second = altered_plan["slots"][:2]
        for field in ("partitions", "owner", "endpoint"):
            first[field], second[field] = second[field], first[field]
        with self.assertRaisesRegex(ValueError, "changed partition order"):
            verify_shared_get_plan(encoded(altered_plan), 1_024)
        with TemporaryDirectory(prefix="section153-probes-", dir=scratch_dir()) as temporary:
            destination = Path(temporary) / "get"
            shutil.copytree(owner_get, destination)
            manifest_name = "manifest.json"
            original_manifest = read_json((owner_get / manifest_name).read_bytes())
            changed_path = destination / "paced.json"
            original = changed_path.read_bytes()
            for kind, reason in (("missing_id", "incomplete ID denominator"), ("false_sdk_reply", "inconsistent monotonic clock")):
                with self.subTest(kind=kind):
                    document = read_json(original)
                    rows = document["phase"]["attempts"]
                    if kind == "missing_id":
                        rows.pop()
                    else:
                        rows[4]["primary"]["reply_ns"] = rows[4]["primary"]["start_ns"] - 1
                    raw = encoded(document)
                    changed_path.write_bytes(raw)
                    manifest = copy.deepcopy(original_manifest)
                    manifest["files"][changed_path.name] = digest(raw)
                    (destination / manifest_name).write_bytes(encoded(manifest))
                    with self.assertRaisesRegex(ValueError, reason):
                        verify_section153(noop, destination)


if __name__ == "__main__":
    unittest.main()
