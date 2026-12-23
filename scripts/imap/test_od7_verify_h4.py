"""Negative controls for the local H4 evidence checker."""

import copy
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from od7_verify_h4 import (PAYLOAD, SEED, manifest_sources, paced_offset, resource_deltas,
                          schedule_control, verify_phase, verify_run)
from od7_verify_fixture import digest, read_json


def phase_fixture(mode="c1", count=5, get=False):
    attempts, releases, reaps, slots = [], [], [], []
    previous_done = 0
    value_hash = digest(SEED.to_bytes(8, "big") + bytes(PAYLOAD - 8))
    for i in range(count):
        scheduled = previous_done if mode == "c1" else paced_offset(i)
        slept = mode == "paced" and i % 2 == 1
        released = scheduled + 10
        done = released + 50
        releases.append({
            "id": i, "sequence": 2 * i,
            "decision_ns": scheduled - 10 if slept else max(scheduled + 1, previous_done + 1),
            "wake_kind": "closed" if mode == "c1" else "slept" if slept else "already_due",
            "wake_ns": released - 2 if slept else None,
        })
        attempts.append({
            "id": i, "scheduled_ns": scheduled, "released_ns": released, "permit_ns": released + 1,
            "worker_start_ns": released + 2, "done_ns": done, "issue": None, "restore": None,
            "primary": {"start_ns": released + 4 if get else None,
                        "reply_ns": released + 49 if get else None, "issue": None},
            "owner_slot": 0 if get else None, "endpoint_slot": 0 if get else None,
            "key_ready_ns": released + 3 if get else None,
            "observed_value_sha256": value_hash if get else None, "key_return_ns": None,
        })
        reaps.append({"id": i, "sequence": 2 * i + 1, "reaped_ns": done + 1})
        slots.append({"owner": 0, "endpoint": 0, "operation": "get", "predecessors": []})
        previous_done = done
    return {
        "phase": {"planned": count, "elapsed_ns": done + 2, "peak_active": 1,
                  "first_failure_id": None, "attempts": attempts},
        "releases": releases, "reaps": reaps, "active_at_window_end": 1,
        "window_end_ns": attempts[-1]["permit_ns"] + 1,
    }, {"seed": SEED, "payload_bytes": PAYLOAD, "family": "read", "slots": slots,
        "placement": {"leader": {"epoch": 1}}}


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.closed, self.plan = phase_fixture()
        self.paced, _ = phase_fixture("paced")

    def test_schedule_matches_duration(self):
        self.assertEqual(paced_offset(2_500), 1_432_512_259)
        self.assertEqual(paced_offset(7_500), 4_297_536_778)
        self.assertEqual(schedule_control(), {
            "planned": 12_288, "different_ids": 12_282,
            "rounded_period_final_minus_current_ns": 1_182, "current_slot_2500_ns": 1_432_512_259,
        })

    def test_positive_noop_reports_distinct_clocks_and_full_denominators(self):
        closed = verify_phase(self.closed, "c1", 5, "synthetic C1")
        paced = verify_phase(self.paced, "paced", 5, "synthetic paced")
        self.assertEqual(closed["wake_kinds"], {"closed": 5})
        self.assertEqual(paced["wake_kinds"], {"already_due": 3, "slept": 2})
        self.assertEqual(paced["timing"]["scheduled_to_wake"]["count"], 2)
        self.assertIsNone(paced["timing"]["sdk_call_to_reply"])
        self.assertEqual(paced["completed_during_drain"], 1)

    def test_missing_and_duplicate_attempt_id(self):
        evidence = copy.deepcopy(self.closed)
        evidence["phase"]["attempts"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete ID denominator"):
            verify_phase(evidence, "c1", 5, "missing ID")
        self.closed["phase"]["attempts"][1]["id"] = 0
        with self.assertRaisesRegex(ValueError, "duplicate or reordered attempt ID"):
            verify_phase(self.closed, "c1", 5, "duplicate ID")

    def test_early_release_and_sequence_reordering(self):
        self.paced["phase"]["attempts"][1]["released_ns"] = paced_offset(1) - 1
        with self.assertRaisesRegex(ValueError, "inconsistent monotonic clock"):
            verify_phase(self.paced, "paced", 5, "early release")
        self.closed["releases"][1]["sequence"], self.closed["reaps"][0]["sequence"] = 1, 2
        with self.assertRaisesRegex(ValueError, "admission exceeded limit"):
            verify_phase(self.closed, "c1", 5, "reordered release")

    def test_c1_timer_or_spacing(self):
        flipped = copy.deepcopy(self.closed)
        flipped["releases"][2]["wake_kind"] = "slept"
        with self.assertRaisesRegex(ValueError, "timer in C1"):
            verify_phase(flipped, "c1", 5, "timer in C1")
        self.closed["phase"]["attempts"][1]["scheduled_ns"] += 1
        with self.assertRaisesRegex(ValueError, "C1 did not follow settlement"):
            verify_phase(self.closed, "c1", 5, "spacing in C1")

    def test_false_sdk_in_noop(self):
        self.closed["phase"]["attempts"][0]["primary"] = {"start_ns": 12, "reply_ns": 13, "issue": None}
        with self.assertRaisesRegex(ValueError, "SDK or key evidence in no-op"):
            verify_phase(self.closed, "c1", 5, "fabricated SDK")

    def test_wrong_paced_schedule_and_wake(self):
        wrong = copy.deepcopy(self.paced)
        evidence, _ = phase_fixture("paced", 8)
        evidence["phase"]["attempts"][7]["scheduled_ns"] = 7 * paced_offset(1)
        with self.assertRaisesRegex(ValueError, "paced schedule"):
            verify_phase(evidence, "paced", 8, "rounded period")
        wrong["releases"][1]["wake_ns"] = paced_offset(1) - 1
        with self.assertRaisesRegex(ValueError, "sleep: inconsistent monotonic clock"):
            verify_phase(wrong, "paced", 5, "early wake")

    def test_wrong_limit_and_unfinished_worker(self):
        not_drained = copy.deepcopy(self.paced)
        self.paced["phase"]["peak_active"] = 1_025
        with self.assertRaisesRegex(ValueError, "peak exceeds admission limit"):
            verify_phase(self.paced, "paced", 5, "wrong limit")
        not_drained["phase"]["attempts"][-1]["done_ns"] = None
        with self.assertRaisesRegex(ValueError, "unfinished worker"):
            verify_phase(not_drained, "paced", 5, "missing completion")
        self.closed["reaps"].pop()
        with self.assertRaisesRegex(ValueError, "missing or extra reaps"):
            verify_phase(self.closed, "c1", 5, "drain lost last worker")

    def test_first_failure_no_green_partial(self):
        self.paced["phase"]["first_failure_id"] = 2
        self.paced["phase"]["attempts"][2]["issue"] = {"kind": "in_flight_limit", "limit": 1_024}
        with self.assertRaisesRegex(ValueError, "first failure at ID 2"):
            verify_phase(self.paced, "paced", 5, "overload")

    def test_get_hash_route_and_mutations(self):
        evidence, plan = phase_fixture(get=True)
        result = verify_phase(evidence, "c1", 5, "positive GET", plan)
        self.assertEqual(result["get"]["rpc_count"], 5)
        self.assertEqual(result["timing"]["sdk_call_to_reply"]["count"], 5)
        for field, value, reason in (
            ("observed_value_sha256", "0" * 64, "read value hash"),
            ("endpoint_slot", 2, "wrong owner or endpoint"),
            ("mutation_method", "put", "mutation in diagnostic window"),
        ):
            with self.subTest(field=field):
                wrong = copy.deepcopy(evidence)
                wrong["phase"]["attempts"][2][field] = value
                with self.assertRaisesRegex(ValueError, reason):
                    verify_phase(wrong, "c1", 5, "GET mutation", plan)


def write_json(path, value):
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    path.write_bytes(raw)
    return digest(raw)


def change(document, path, value):
    for key in path[:-1]:
        document = document[key]
    document[path[-1]] = value


def mark_overload(document):
    phase = document["phase"]
    phase["first_failure_id"] = 1
    attempt = phase["attempts"][1]
    attempt["issue"] = {"kind": "in_flight_limit", "limit": 1_024}
    for field in ("permit_ns", "worker_start_ns", "done_ns"):
        attempt[field] = None


def scratch_dir():
    scratch = Path(os.environ.get("OD7_H4_TEST_SCRATCH", Path(__file__).resolve().parents[2] /
                                   "target/od7-pipeline-075/h4/checker"))
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


class ManifestTests(unittest.TestCase):
    def test_bad_anchor_and_changed_bytes(self):
        with TemporaryDirectory(prefix="manifest-", dir=scratch_dir()) as temporary:
            path = Path(temporary)
            receipt = path / "component.json"
            receipt_sha = write_json(receipt, {"value": 10})
            sha = write_json(path / "manifest.json", {"schema_version": 1, "files": {receipt.name: receipt_sha}})
            get, _, reported_sha = manifest_sources(path, sha)
            self.assertEqual(reported_sha, sha)
            self.assertEqual(get(receipt.name), {"value": 10})
            with self.assertRaisesRegex(ValueError, "manifest SHA-256 mismatch"):
                manifest_sources(path, "0" * 64)
            write_json(receipt, {"value": 11})
            with self.assertRaisesRegex(ValueError, "file SHA-256 mismatch"):
                get(receipt.name)
            write_json(path / "undeclared.json", {})
            with self.assertRaisesRegex(ValueError, "does not match the evidence directory"):
                manifest_sources(path, sha)


class ResourceTests(unittest.TestCase):
    def test_cpu_and_context_switches(self):
        process = {"role": "generator", "slot": None, "pid": 101}
        snapshots = []
        for i in range(2):
            switches = {"voluntary": 1 + i * 2, "involuntary": 2 + i * 3}
            snapshots.append([{**process, "usage": {"Ok": {
                "start_ticks": 200, "user_ticks": 10 + i * 3, "system_ticks": 22 + i,
                "threads": {"101": {"Ok": switches}, str(102 + i): {"Err": "NotFound"}},
            }}}])
        resources = dict(zip(("before", "after"), snapshots))
        result, identities = resource_deltas(resources, [process], 100, 8, "synthetic resource counters")
        self.assertEqual(identities, [(101, 200)])
        self.assertEqual(result[0]["cpu_ns_per_completion"], 5_000_000)
        self.assertEqual(result[0]["context_switches_matched_tids"], 1)
        self.assertEqual(result[0]["voluntary"], 2)
        self.assertEqual(result[0]["involuntary"], 3)
        self.assertEqual(result[0]["context_switches_unavailable_before"], ["102"])
        self.assertEqual(result[0]["context_switches_unavailable_after"], ["103"])
        snapshots[1][0]["usage"]["Ok"]["start_ticks"] = 201
        with self.assertRaisesRegex(ValueError, "process start changed"):
            resource_deltas(resources, [process], 100, 8, "reused process")


class ExportTests(unittest.TestCase):
    def probe_export(self, kind, cases):
        source = os.environ.get("OD7_H4_TEST_" + kind.upper())
        if not source:
            self.skipTest(f"set OD7_H4_TEST_{kind.upper()} to replay the actual export")
        source = Path(source)
        self.assertEqual(set(verify_run(source, kind)["phases"]), {"c1", "paced"})
        with TemporaryDirectory(prefix=f"resealed-{kind}-", dir=scratch_dir()) as temporary:
            copy_dir = Path(temporary)
            manifest_name = "manifest.json"
            manifest = read_json((source / manifest_name).read_bytes())
            for name in manifest["files"]:
                shutil.copyfile(source / name, copy_dir / name)
            for name, file_name, edit, reason in cases:
                with self.subTest(case=name):
                    path = copy_dir / file_name
                    original = (source / file_name).read_bytes()
                    document = read_json(original)
                    edit(document)
                    resealed = copy.deepcopy(manifest)
                    resealed["files"][file_name] = write_json(path, document)
                    manifest_sha = write_json(copy_dir / manifest_name, resealed)
                    try:
                        with self.assertRaisesRegex(ValueError, reason):
                            verify_run(copy_dir, kind, manifest_sha)
                    finally:
                        path.write_bytes(original)

    def test_noop_export_semantics_after_resealing(self):
        self.probe_export("noop", (
            ("missing ID", "c1.json", lambda obj: obj["phase"]["attempts"].pop(), "incomplete ID denominator"),
            ("duplicate ID", "c1.json", lambda obj: change(obj, ("phase", "attempts", 1, "id"), 0),
             "duplicate or reordered attempt ID"),
            ("early release", "paced.json", lambda obj: change(obj, ("phase", "attempts", 1, "released_ns"), 1),
             "inconsistent monotonic clock"),
            ("timer in C1", "c1.json", lambda obj: change(obj, ("releases", 1, "wake_kind"), "slept"),
             "timer in C1"),
            ("fake SDK", "c1.json", lambda obj: change(obj, ("phase", "attempts", 1, "primary", "start_ns"), 1),
             "SDK or key evidence in no-op"),
            ("limit", "paced.json", lambda obj: change(obj, ("schedule", "limit"), 1),
             "wrong schedule or configured in-flight limit"),
            ("rounded period", "paced.json", lambda obj: change(
                obj, ("phase", "attempts", 2_500, "scheduled_ns"), 2_500 * paced_offset(1)), "paced schedule"),
            ("reordered reap", "paced.json", lambda obj: obj["reaps"].reverse(), "reordered reap journal"),
            ("not drained", "paced.json", lambda obj: obj["reaps"].pop(), "missing or extra reaps"),
            ("worker never finished", "c1.json", lambda obj: change(obj, ("phase", "attempts", 0, "done_ns"), None),
             "unfinished worker"),
            ("false failure summary", "c1.json", lambda obj: change(obj, ("phase", "first_failure_id"), 0),
             "first failure ID 0 lacks a failed operation"),
            ("overload", "paced.json", mark_overload, "first failure at ID 1"),
        ))

    def test_owner_get_export_semantics_after_resealing(self):
        self.probe_export("owner_get", (
            ("wrong value", "c1.json", lambda obj: change(
                obj, ("phase", "attempts", 1, "observed_value_sha256"), "0" * 64), "read value hash"),
            ("wrong endpoint", "c1.json", lambda obj: change(obj, ("phase", "attempts", 1, "endpoint_slot"),
                (obj["phase"]["attempts"][1]["endpoint_slot"] + 1) % 3), "wrong owner or endpoint"),
            ("changed write counters", "paced-placement-after.json", lambda obj: change(
                obj, ("write_counters", "Ok", 0, "ack_count"), obj["write_counters"]["Ok"][0]["ack_count"] + 1),
             "write counters changed during GET window"),
            ("preload in measured window", "paced-preload.json", lambda obj: change(obj, ("outside_window",), False),
             "wrong preload count or window"),
            ("different leader term", "c1-placement-after.json", lambda obj: change(
                obj, ("placement", "Ok", "leader", "term"), obj["placement"]["Ok"]["leader"]["term"] + 1),
             "placement or leader changed"),
            ("wrong plan binding", "c1-admission.json", lambda obj: change(obj, ("plan_sha256",), "0" * 64),
             "plan SHA-256 does not match receipts"),
        ))


if __name__ == "__main__":
    unittest.main()
