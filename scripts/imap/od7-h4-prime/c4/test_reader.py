"""Offline tests for the sealed C4 reader."""

import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import reader


WORK = reader.HERE.parents[3] / "target/od7-pipeline-075/section-160"
TEST_OUT = WORK / "c4-reader"
RETAINED = WORK / "prime-03/attempts/calibration-b-c1-1/archive"
BUILD = WORK / "build-plain-01/build-receipt.json"


def spec_for(size=128):
    arm = {"generator": "c4", "marked": False}
    return {"schema_version": 2, "kind": "owner_get", "network": {"kind": "private_netns"},
            "quickack_variant": "B", "stage": "calibration", "order": "ABBA",
            "operations_per_block": 1024, "warmup_operations": 271,
            "arm_a": dict(arm), "arm_b": dict(arm), "payload_bytes": size}


def phase_for(size):
    count = 8
    expected_hash = hashlib.sha256((75007).to_bytes(8, "big") + bytes(size - 8)).hexdigest()
    rows = []
    releases = []
    reaps = []
    slots = []
    for index in range(count):
        begin = 0 if index < 4 else rows[index - 4]["done_ns"]
        released = begin if index < 4 else begin + 1
        worker = released + 10 + index
        rows.append({"id": index, "scheduled_ns": begin, "released_ns": released, "permit_ns": released,
                     "worker_start_ns": worker, "key_ready_ns": worker,
                     "primary": {"start_ns": worker + 1, "reply_ns": worker + 2, "issue": None},
                     "done_ns": worker + 3, "key_return_ns": None, "issue": None, "restore": None,
                     "owner_slot": index % 3, "endpoint_slot": index % 3,
                     "observed_value_sha256": expected_hash, "observed_value_bytes": size})
        releases.append({"id": index, "sequence": index if index < 4 else 2 * index - 3,
                         "decision_ns": released, "wake_kind": "closed", "wake_ns": None})
        reaps.append({"id": index, "sequence": 4 + 2 * index if index < count - 4 else count + index,
                      "reaped_ns": rows[-1]["done_ns"] + 1})
        slots.append({"id": index, "operation": "get", "owner": index % 3,
                      "endpoint": index % 3, "predecessors": []})
    phase = {"planned": count, "attempts": rows, "first_failure_id": None, "peak_active": 4, "elapsed_ns": 200}
    block = {"phase": phase, "releases": releases, "reaps": reaps, "stop_reason": None, "passed": True,
             "timer": None, "transport": None, "active_at_window_end": 4, "window_end_ns": 20,
             "clock": {"bridge_before_ns": 1000, "bridge_after_ns": 1002, "start_mono_ns": 1001, "start_lead_ns": 0}}
    plan = {"seed": 75007, "payload_bytes": size, "placement": {"leader": {"epoch": 1}}, "slots": slots}
    return block, plan


class C4Tests(unittest.TestCase):
    def test_private_readers_preserve_other_payloads_and_imports(self):
        before = list(sys.path)
        p128, v128 = reader.private_readers(128)
        p4096, v4096 = reader.private_readers(4096)
        self.assertEqual(sys.path, before)
        self.assertIs(v128.pair, p128)
        self.assertIs(v4096.pair, p4096)
        self.assertIsNot(p128, p4096)
        self.assertEqual((p128.PAYLOAD, p4096.PAYLOAD), (128, 4096))
        self.assertNotIn(p128, sys.modules.values())
        self.assertNotIn(v4096, sys.modules.values())

    def test_registrations_include_size_and_unmarked_arms(self):
        self.assertEqual(reader.c4_registration(spec_for(), "calibration"), 128)
        full = {**spec_for(4096), "stage": "policy_comparison", "order": "BAABABBA",
                "warmup_operations": 1024, "operations_per_block": 12_288}
        self.assertEqual(reader.c4_registration(full, "policy_comparison"), 4096)
        for update in ({"payload_bytes": 2048}, {"order": "BAAB"}, {"quickack_variant": "E"},
                       {"arm_b": {"generator": "c4", "marked": True}}, {"warmup_operations": 1024},
                       {"arm_b": {"generator": "c4", "marked": 0}}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                reader.c4_registration({**spec_for(), **update}, "calibration")

    def test_positive_clocks_actual_value_hash_and_dispatch_both_sizes(self):
        for size in (128, 4096):
            pair, _ = reader.private_readers(size)
            raw, plan = phase_for(size)
            report = pair.verify_block_ledger(raw, "c4", 8, "synthetic", plan)
            four = reader.verify_four_slots(raw, 8, size, "synthetic")
            self.assertEqual(report["status"], "verified")
            self.assertEqual(four["refills"], 4)
            self.assertEqual(four["drained_slots"], 4)
            self.assertEqual(report["active_at_window_end"], 4)

    def test_rejects_serial_batch_reordered_and_bad_drain(self):
        raw, _ = phase_for(128)
        serial, batch, false_done, bad_drain, missing, wrong_size = (copy.deepcopy(raw) for _ in range(6))
        serial["releases"][1]["sequence"] = 2
        batch["reaps"][1]["sequence"] = 5
        false_done["phase"]["attempts"][4]["scheduled_ns"] += 1
        bad_drain["reaps"][-1]["reaped_ns"] = bad_drain["window_end_ns"] - 1
        missing["reaps"].pop()
        wrong_size["phase"]["attempts"][0]["observed_value_bytes"] = 4096
        for changed, reason in ((serial, "first four"), (batch, "alternate"), (false_done, "GET settlement"),
                                (bad_drain, "last four"), (missing, "complete successful"), (wrong_size, "value length")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                reader.verify_four_slots(changed, 8, 128, "synthetic")

    def test_legacy_reuse_rejects_relabelled_actual_hash_and_owner(self):
        pair, _ = reader.private_readers(4096)
        raw, plan = phase_for(4096)
        for key, value, reason in (("observed_value_sha256", "0" * 64, "read value hash"),
                                   ("endpoint_slot", 1, "wrong owner or endpoint"),
                                   ("worker_start_ns", 101, "monotonic")):
            mutated = copy.deepcopy(raw)
            mutated["phase"]["attempts"][0][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, reason):
                pair.verify_block_ledger(mutated, "c4", 8, "synthetic", plan)

    def test_api_rejects_early_technical_stop_without_comparison(self):
        pair, prime = reader.private_readers(128)
        with patch.object(prime, "verify_attempt",
                          return_value={"status": "technical_stop", "qualification": False}):
            with self.assertRaisesRegex(ValueError, "did not complete"):
                reader.verify_attempt("unused", spec_for(), "calibration", "unused", {})

    def test_comparison_keeps_intra_attempt_drift_visible_and_ungated(self):
        pair, _ = reader.private_readers(128)
        scopes = ("all", "follower_slot_0", "follower_slot_1")
        a = {name: [pair.ReadSample(100, 100, 100, 100)] for name in scopes}
        b = {name: [pair.ReadSample(120, 120, 120, 120)] for name in scopes}
        result = pair.compare_read_arms(a, b, (1000,), gate=False)
        self.assertEqual(result["status"], "verified")
        self.assertFalse(result["equivalence_required"])
        self.assertEqual(result["p99"]["all"]["reply_from_schedule"]["outcome"], "outside_5_percent")


def load(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_bytes((json.dumps(data, sort_keys=True, indent=2) + "\n").encode())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def convert_phase(raw, size, value_hash):
    rows, releases, reaps = raw["phase"]["attempts"], raw["releases"], raw["reaps"]
    initial = releases[0]["decision_ns"]
    num = len(rows)
    for i, (row, release) in enumerate(zip(rows, releases)):
        if i < 4:
            row["scheduled_ns"] = 0
            issue = initial
        else:
            reap = reaps[i - 4]
            row["scheduled_ns"] = rows[reap["id"]]["done_ns"]
            issue = reap["reaped_ns"]
        row.update(permit_ns=issue, released_ns=issue, observed_value_bytes=size, observed_value_sha256=value_hash)
        release.update(decision_ns=issue, sequence=i if i < 4 else 2 * i - 3)
    for i, reap in enumerate(reaps):
        if i < num - 4:
            reap["sequence"] = 4 + 2 * i
        else:
            reap["sequence"] = num + i
            reap["reaped_ns"] = max(reap["reaped_ns"], raw["window_end_ns"])
    raw.update(active_at_window_end=4, transport=None)
    raw["phase"]["peak_active"] = 4


def converted_archive(directory, size):
    """Keep retained CPU/network and replace the historical dispatcher with test data."""
    archive = directory / "archive"
    shutil.copytree(RETAINED, archive)
    data = archive / "data"
    evidence = data / "evidence"
    arm = {"generator": "c4", "marked": False}
    receipt = load(data / "attempt-receipt.json")
    spec = {**receipt["attempt"], "arm_a": arm, "arm_b": arm, "payload_bytes": size}
    reference = load(evidence / "owners-reference.json")["reference"]
    reference["payload_bytes"] = size
    pair, _ = reader.private_readers(size)
    plan_path = evidence / "plan.json"
    plan = load(plan_path)
    plan["payload_bytes"] = size
    keys, missing = [None] * 271, 271
    for i in range(400_000):
        key = f"od7-h32-75007-read-owner-{size}-h4-ax42-{i}"
        partition = pair.fixture_partition(key)
        if keys[partition] is None:
            keys[partition] = [key]
            missing -= 1
            if missing == 0:
                break
    plan["keys"] = keys
    save(plan_path, plan)
    plan_sha = digest(plan_path)
    for block in reference["blocks"]:
        block["dispatch"].update(arm=arm, payload_bytes=size, load_source=reader.LOAD, limit=4,
                                 sdk_request_stages_observed=False)
        slots = plan["slots"][:block["count"]]
        fields = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
        serialized = {key: block[key] for key in ("name", "phase", "count", "prefix")}
        serialized["dispatch"] = dict(sorted(block["dispatch"].items()))
        reference["plans"][block["name"]].update(
            ordered_keys_sha256=pair.compact_sha([keys[row["partitions"][0]][0] for row in slots]),
            schedule_sha256=pair.compact_sha([serialized, [{key: row[key] for key in fields} for row in slots]]))
    reference_path = directory / "reference.json"
    save(reference_path, reference)
    spec["reference_sha256"] = digest(reference_path)
    receipt["attempt"] = spec
    save(data / "attempt-receipt.json", receipt)
    config = load(data / "config.json")
    config.update(arm_a=arm, arm_b=arm, payload_bytes=size)
    save(data / "config.json", config)
    (evidence / "owners-block-001-measurement-poll-successors.json").unlink()
    (evidence / "owners-block-002-measurement-poll-successors.json").unlink()
    good_hash = hashlib.sha256((75007).to_bytes(8, "big") + bytes(size - 8)).hexdigest()
    for path in evidence.glob("*.json"):
        row = load(path)
        name = path.name
        if "reference_sha256" in row:
            row["reference_sha256"] = spec["reference_sha256"]
        if name == "owners-reference.json":
            row = {"sha256": spec["reference_sha256"], "reference": reference}
        elif name.startswith("owners-"):
            row["plans"] = {name: {"Ok": reference["plans"][name]} for name in row.get("plans", {})}
        elif name == "run.json":
            row.update(arm_a=arm, arm_b=arm, payload_bytes=size, rate=None, paced_in_flight_limit=None,
                       closed_in_flight_limit=4, load_source=reader.LOAD)
        elif name == "preload.json":
            row.update(plan_sha256=plan_sha, value_sha256=good_hash)
        elif name.startswith("block-"):
            for name_phase in ("warmup", "measurement"):
                convert_phase(row[name_phase], size, good_hash)
            row.update(generator="c4", marked=False, plan_sha256=plan_sha, server_marks=None,
                       server_off={"Ok": {"epoch": row["index"] + 1, "unchanged": True,
                                          "expected_total_file_bytes": [0, 0, 0],
                                          "receipts": [{"written": 0, "dropped": 0, "total_file_bytes": 0}] * 3}})
        elif name.startswith("cpu-block-"):
            row["generator"] = "c4"
        if name not in {"manifest.json", "plan.json"}:
            save(path, row)
    seal_test_archive(archive, reference, spec)
    return archive, reference_path, spec


def seal_test_archive(archive, reference, spec):
    data = archive / "data"
    evidence = data / "evidence"
    manifest = evidence / "manifest.json"
    save(manifest, {"schema_version": 1, "files": {p.name: digest(p) for p in evidence.glob("*.json") if p != manifest}})
    stdout = data / "harness.stdout.log"
    lines = stdout.read_text(encoding="utf-8").splitlines()
    lines[0] = " ".join(("OD7_H4_PRIME_ATTEMPT", spec["scope"], spec["attempt_id"], spec["reference_sha256"],
                         reference["build"]["harness_sha256"], reference["build"]["daemon_sha256"]))
    lines[-1] = " ".join(("OD7_H4_PRIME_MANIFEST", spec["scope"], spec["attempt_id"], digest(manifest)))
    stdout.write_text("\n".join(lines) + "\n", encoding="utf-8")
    export = data / "export-receipt.json"
    seal = load(export)
    seal["files"] = {p.relative_to(data).as_posix(): {"bytes": p.stat().st_size, "sha256": digest(p)}
                     for p in data.rglob("*") if p.is_file() and p != export}
    save(export, seal)
    bundle = archive / "evidence.tar.gz"
    with tarfile.open(bundle, "w:gz", compresslevel=1) as output:
        for name in [*seal["files"], export.name]:
            output.add(data / name, arcname=name, recursive=False)
    path = archive / "verified-transfer.json"
    receipt = load(path)
    receipt.update(archive_sha256=digest(bundle), manifest_sha256=digest(export), files_checked=len(seal["files"]))
    save(path, receipt)


@unittest.skipUnless(RETAINED.is_dir() and BUILD.is_file(), "retained plain calibration archive unavailable")
class SealedReplayTests(unittest.TestCase):
    def test_sealed_api_both_sizes_and_invalid_actual_value_length(self):
        TEST_OUT.mkdir(parents=True, exist_ok=True)
        build = load(BUILD)
        for size in reader.PAYLOAD_SIZES:
            with self.subTest(size=size), tempfile.TemporaryDirectory(dir=TEST_OUT) as temporary:
                archive, reference, spec = converted_archive(Path(temporary), size)
                report = reader.verify_attempt(reference, spec, "calibration", archive, build)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["payload_bytes"], size)
                self.assertFalse(report["comparison"]["equivalence_required"])
                self.assertEqual(report["comparison"]["p99"]["all"]["reply_from_schedule"]["count_per_arm"], 2048)
                self.assertEqual(len(report["cpu_windows"]), 8)
                self.assertEqual(report["blocks"][0]["measurement"]["continuous_c4"]["refills"], 1020)
                self.assertEqual(report["six_p99"]["all"]["reply_from_sdk"]["count_per_arm"], 2048)
                if size == 4096:
                    path = archive / "data/evidence/block-002.json"
                    changed = load(path)
                    changed["measurement"]["phase"]["attempts"][-1]["observed_value_bytes"] = 128
                    save(path, changed)
                    seal_test_archive(archive, load(reference), spec)
                    with self.assertRaisesRegex(ValueError, "actual value length"):
                        reader.verify_attempt(reference, spec, "calibration", archive, build)
                else:
                    path = archive / "data/evidence/cpu-block-000-measurement.json"
                    changed = load(path)
                    changed["boundaries"]["after"]["reactors"][0]["Ok"]["nr_migrations"] += 1
                    save(path, changed)
                    seal_test_archive(archive, load(reference), spec)
                    with self.assertRaisesRegex(ValueError, "migration or counter reset"):
                        reader.verify_attempt(reference, spec, "calibration", archive, build)
