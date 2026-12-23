"""Replay archived local inputs and mutate copies in memory."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_block import (
    check_block, check_contract, check_map, check_phase, check_s2, cpu_samples, depth, latency_metrics, private_readers,
)

ROOT = Path(__file__).resolve().parents[5]
ARCHIVE = (ROOT / "target/od7-pipeline-075/section-160/cal4-01/attempts"
           / "c4-b-128-1/archive/data/evidence")
S2 = (ROOT / "target/od7-pipeline-075/section-176b/rust02"
      / "local-01-calibration-1-original/evidence/s2-admission.json")


def read(path):
    return json.loads(path.read_bytes())


class C4BlockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.block = read(ARCHIVE / "block-000.json")
        cls.plan = read(ARCHIVE / "plan.json")
        cls.reference = read(ARCHIVE / "owners-reference.json")["reference"]
        cls.pair, _ = private_readers(128)

    def check(self, phase):
        return check_phase(phase, self.plan, 1024, 128, "measurement")

    def test_archived_real_phases(self):
        for size in (128, 4096):
            folder = ARCHIVE if size == 128 else ARCHIVE.parents[3] / "c4-b-4096-1/archive/data/evidence"
            block, full = read(folder / "block-000.json"), read(folder / "plan.json")
            for name, count in (("warmup", 271), ("measurement", 1024)):
                with self.subTest(size=size, phase=name):
                    plan = dict(full, slots=full["slots"][:count])
                    observed = check_phase(block[name], plan, count, size, name)
                    self.assertEqual(observed["continuous"]["refills"], count - 4)
                    self.assertEqual(observed["continuous"]["drained_slots"], 4)
                    self.assertEqual(sum(observed["metrics"][role]["count"] for role in ("F0", "F1", "L2")), count)
                    for histogram in observed["depths"].values():
                        self.assertEqual(sum(histogram["window_ns"]), block[name]["window_end_ns"])

    def test_partial_block(self):
        changed = deepcopy(self.block["measurement"])
        changed["phase"]["attempts"].pop()
        with self.assertRaisesRegex(ValueError, "complete successful attempt"):
            self.check(changed)

    def test_duplicate_attempt_id(self):
        changed = deepcopy(self.block["measurement"])
        changed["phase"]["attempts"][99]["id"] = 98
        with self.assertRaisesRegex(ValueError, "wrong GET ID"):
            self.check(changed)

    def test_wrong_owner(self):
        changed = deepcopy(self.block["measurement"])
        row = changed["phase"]["attempts"][99]
        row["owner_slot"] = (row["owner_slot"] + 1) % 3
        with self.assertRaisesRegex(ValueError, "wrong owner or endpoint"):
            self.check(changed)

    def test_missing_value(self):
        changed = deepcopy(self.block["measurement"])
        del changed["phase"]["attempts"][99]["observed_value_bytes"]
        with self.assertRaisesRegex(ValueError, "actual value length"):
            self.check(changed)

    def test_wrong_value_hash(self):
        changed = deepcopy(self.block["measurement"])
        changed["phase"]["attempts"][99]["observed_value_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "wrong read value hash"):
            self.check(changed)

    def test_missing_reply(self):
        changed = deepcopy(self.block["measurement"])
        changed["phase"]["attempts"][99]["primary"]["reply_ns"] = None
        with self.assertRaises(ValueError):
            self.check(changed)

    def test_forged_peak_without_refill(self):
        changed = deepcopy(self.block["measurement"])
        changed["reaps"][1]["sequence"], changed["releases"][4]["sequence"] = 5, 6
        with self.assertRaisesRegex(ValueError, "alternate one reap"):
            self.check(changed)

    def test_drain_before_window_boundary(self):
        changed = deepcopy(self.block["measurement"])
        changed["reaps"][-1]["reaped_ns"] = changed["window_end_ns"] - 1
        with self.assertRaisesRegex(ValueError, "C4 drain"):
            self.check(changed)

    def test_contract_substitution(self):
        ref = self.reference
        endpoint = check_map(ref["roster"], ref["owners"], self.plan["placement"], ref["map_sha256"], self.pair)
        name = "block-000-measurement"
        block = next(block for block in ref["blocks"] if block["name"] == name)
        entry = dict(block=block, contract=deepcopy(ref["plans"][name]))
        check_contract(entry, self.plan, name, 128, "calibration", "measurement", self.pair, endpoint)
        entry["contract"]["ordered_endpoints_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "workload contract differs"):
            check_contract(entry, self.plan, name, 128, "calibration", "measurement", self.pair, endpoint)

    def test_quickack_snapshot_substitution(self):
        name = "block-000-measurement"
        ack = read(ARCHIVE / f"quickack-{name}.json")
        stamp = {key: ack[key] for key in ("schema_version", "reference_sha256", "quickack_variant", "map_sha256")}
        self.pair.fixed_quickack(ack, stamp, self.plan["slots"], name, {}, name)
        ack["slots"][0]["after"]["value"]["skipped"] -= 1
        with self.assertRaisesRegex(ValueError, "wrong QUICKACK Value count"):
            self.pair.fixed_quickack(ack, stamp, self.plan["slots"], name, {}, name)

    def test_s2_membership_and_missing_release(self):
        s2 = read(S2)
        self.assertEqual(len(check_s2(s2)), 4)
        del s2["Ok"]["proofs"]["release-tick-2.json"]
        with self.assertRaisesRegex(ValueError, "wrong S2 process proof"):
            check_s2(s2)

    def test_depth_keeps_sub_peak_time_and_boundary(self):
        observed = depth([(0, 3), (2, 4), (4, 6), (0, 0)], 3, 7)
        self.assertEqual(observed["window_ns"], [0, 2, 1, 0, 0])
        self.assertEqual(observed["drain_ns"], [1, 3, 0, 0, 0])
        with self.assertRaisesRegex(ValueError, "exceeded C4"):
            depth([(0, 2)] * 5, 1, 2)

    def test_sdk_boundary_includes_equal_value(self):
        attempts = [dict(scheduled_ns=0, primary=dict(start_ns=1, reply_ns=ns + 1))
                    for ns in (1_199_999, 1_200_000, 1_200_001)]
        observed = latency_metrics(attempts, self.pair, "synthetic")
        self.assertEqual(observed["sdk_ge_1200000"], 2)
        self.assertEqual(observed["reply_from_schedule_p99_ns"], 1_200_002)
        self.assertEqual(observed["reply_from_sdk_p99_ns"], 1_200_001)

    def test_cpu_issued_window_from_process_ticks(self):
        run = read(ARCHIVE / "run.json")
        phase = self.block["measurement"]
        report = cpu_samples(phase, self.pair, run["processes"], run["clk_tck"], "measurement")
        snapshots = phase["resources"]
        rows = phase["phase"]["attempts"]
        completed = sum(row["done_ns"] <= phase["window_end_ns"] for row in rows)
        ticks = []
        for before, after in zip(snapshots["before"], snapshots["window_end"]):
            ticks.append(sum(after["usage"]["Ok"][k] - before["usage"]["Ok"][k]
                             for k in ("user_ticks", "system_ticks")))
        self.assertAlmostEqual(report["window"]["cluster_cpu_ns_per_completion"],
                               sum(ticks[1:]) * 1e9 / run["clk_tck"] / completed)
        self.assertAlmostEqual(report["window"]["processes"][0]["cpu_ns_per_completion"],
                               ticks[0] * 1e9 / run["clk_tck"] / completed)

    def test_indexed_blocks_preserve_quickack_continuity(self):
        # Compose temporary loopback-format evidence from two archived C4 blocks.
        destination = ROOT / "target/od7-pipeline-075/section-177/tester"
        destination.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination, prefix="test-indexed-") as temporary:
            previous_ack = {}
            for index in (0, 1):
                folder = Path(temporary) / str(index)
                folder.mkdir()
                archived = read(ARCHIVE / f"block-{index:03d}.json")

                def save(name, value):
                    raw = json.dumps(value, separators=(",", ":")).encode()
                    (folder / name).write_bytes(raw)
                    return hashlib.sha256(raw).hexdigest()

                local = dict(position="synthetic-index-control", policy="B", payload_bytes=128,
                             map_sha256=self.reference["map_sha256"], roster=self.reference["roster"],
                             local_loopback=True, diagnostic_only=True, qualification=False, limit=4, rate=None,
                             network="loopback", netem=False, grid_verified=False, block_index=index,
                             stage="calibration", order="ABBA", clk_tck=100)
                local["warmup"] = save("warmup-plan.json", dict(self.plan, slots=self.plan["slots"][:271]))
                local["measurement"] = save("plan.json", self.plan)
                sha = save("local.json", local)
                save("preload.json", {"Ok": 271})
                snapshots = archived["measurement"]["resources"]["before"]
                parent = snapshots[0]["process"]["pid"]
                nonce = "1" * 32
                members = []
                proofs = {}
                for slot, sample in enumerate(snapshots[1:]):
                    member = dict(slot=slot, pid=sample["process"]["pid"], start=sample["usage"]["Ok"]["start_ticks"])
                    members.append(member)
                    proof = dict(member, id=nonce, parent=parent)
                    for kind in ("ready", "release-tick"):
                        proofs[f"{kind}-{slot}.json"] = proof
                    if slot == 2:
                        proofs["release-campaign-2.json"] = proof
                s2 = {"Ok": dict(profile="clean-s2", order=[2, 0, 1], proofs=proofs,
                                 roster=dict(id=nonce, parent=parent, members=members))}
                save("s2-admission.json", s2)
                save("s2-final.json", s2)
                for boundary in ("initial", "preload", "before", "before-issue", "after"):
                    save(f"owners-{boundary}.json", read(S2.parent / f"owners-{boundary}.json"))
                contracts = []
                for phase in ("warmup", "measurement"):
                    name = f"block-{index:03d}-{phase}"
                    block = next(block for block in self.reference["blocks"] if block["name"] == name)
                    contracts.append(dict(block=block, contract=self.reference["plans"][name]))
                    save(f"{phase}.json", archived[phase])
                    save(f"{phase}-issue.json", None)
                    ack = read(ARCHIVE / f"quickack-{name}.json")
                    ack["reference_sha256"] = sha
                    save(f"quickack-{name}.json", ack)
                save("contracts-before.json", contracts)
                save("contracts-after.json", contracts)
                save("result.json", dict(position=local["position"], passed=True, diagnostic_only=True,
                                         qualification=False, index=index, local_reference_sha256=sha))
                report = check_block(folder, "B", 128, 271, 1024, index=index, previous_ack=previous_ack)
                self.assertEqual(report["index"], index)
                self.assertEqual(len(previous_ack), 6)
                if index == 0:
                    prior = deepcopy(previous_ack)
            self.assertTrue(all(previous_ack[(slot, "value")]["skipped"] > prior[(slot, "value")]["skipped"]
                                for slot in range(3)))


if __name__ == "__main__":
    unittest.main()
