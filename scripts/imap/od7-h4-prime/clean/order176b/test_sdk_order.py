"""Boundary tests plus mutations on copies of the §176b raw receipts."""
from copy import deepcopy
from itertools import product
import sys
import unittest
from pathlib import Path

from sdk_order import METRICS, RATE, audit, check_ack, check_boundary, clocks, gate, inversions, read, sha, validate_reference


stage = Path("target/od7-pipeline-075/section-176b")


class Computation(unittest.TestCase):
    def test_strict_pairs_exhaustive(self):
        for size in range(8):
            for times in product(range(3), repeat=size):
                pairs = sum(a > b for i, a in enumerate(times) for b in times[i+1:])
                self.assertEqual(pairs, inversions(times))

    def test_first_five_is_chronological(self):
        # IDs 5..9 to F1 enter before IDs 0..4 to F0.
        order = clocks([5, 6, 7, 8, 9, 0, 1, 2, 3, 4], [0] * 5 + [1] * 5)
        self.assertEqual(order["all"]["first_five"], [5, 6, 7, 8, 9])
        self.assertEqual(order["0"]["first_five"], [0, 1, 2, 3, 4])

    def test_ties_and_rank(self):
        out = clocks([0, 1, 2, 3, 4, 4], [0, 0, 0, 0, 1, 0])
        self.assertEqual((0, 1, 0, 1), tuple(out["all"][k] for k in (
            "pair_inversions", "tied_pairs", "actual_5_plus", "reverse_ties_5_plus")))
        self.assertEqual(0, out["0"]["scheduled_5_plus"])
        out = clocks([0, 4, 1, 2, 3], [2, 1, 1, 1, 1])
        self.assertEqual(out["1"]["first_changed_rank"], (0, 1, 2))
        self.assertEqual(out["1"]["first_drop"][1]["id"], 2)

    def test_all_six_metrics_on_either_edge(self):
        a = dict.fromkeys(METRICS, 1_000_000)
        for key in METRICS:
            for delta in (-50_001, -50_000, 50_000, 50_001):
                with self.subTest(key=key, delta=delta):
                    b = a | {key: a[key] + delta}
                    verdicts = gate(a, b)
                    self.assertEqual(verdicts[key], abs(delta) == 50_000)
                    self.assertTrue(all(ok for k, ok in verdicts.items() if k != key))
        with self.assertRaises(ValueError):
            gate(a, dict(list(a.items())[1:]))


class Mutations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = stage / "rust02"
        cls.p = read(cls.root / "export/positions.json")["positions"][3]
        refs = stage / "registration-01"
        cls.build = read(refs / "summary.json")["build"]
        cls.ref = read(refs / cls.p["position"] / "reference.json")
        cls.inputs = cls.root / "local-04-aa-1-cap4/evidence"
        cls.plan = read(cls.inputs / "plan.json")
        cls.raw = read(cls.inputs / "measurement.json")

    def test_stage_arm_binding_build_and_order(self):
        validate_reference(self.p, self.ref, self.build)
        for key, value in (("variant", "original"), ("phase", "comparison"), ("traversal", 2)):
            other = deepcopy(self.ref)
            other["order176b"]["position"][key] = value
            with self.assertRaisesRegex(ValueError, "position"):
                validate_reference(self.p, other, self.build)
        other = deepcopy(self.ref)
        other["blocks"].reverse()
        with self.assertRaisesRegex(ValueError, "dispatch"):
            validate_reference(self.p, other, self.build)
        with self.assertRaisesRegex(ValueError, "build"):
            validate_reference(self.p, self.ref, self.build | {"daemon_sha256": "0"*64})
        other = deepcopy(self.ref)
        other["plans"].pop("block-001-warmup")
        with self.assertRaisesRegex(ValueError, "contracts"):
            validate_reference(self.p, other, self.build)

    def test_cap4_warmup_and_maps(self):
        positions = read(self.root / "export/positions.json")["positions"]
        # The short cap4 measurement has the same length as the long warmup.
        # Its ordered key sequence is different even though all partitions are still present.
        short = positions[1]["blocks"][0]["measurement"]["contract"]
        other = deepcopy(self.ref)
        name = "block-000-warmup"
        self.assertNotEqual(other["plans"][name]["ordered_keys_sha256"], short["ordered_keys_sha256"])
        other["plans"][name] = short
        with self.assertRaisesRegex(ValueError, "contracts"):
            validate_reference(self.p, other, self.build)
        for change in ("term", "primary", "backup", "page"):
            witness = read(self.inputs / "owners-after.json")
            observation = witness["Ok"]["observation"]
            if change == "term":
                observation["placement"]["leader"]["term"] += 1
            elif change == "page":
                observation["pages"][0]["primary"].pop()
            else:
                observation["owners"][0][change] = 3
            with self.assertRaises(ValueError):
                check_boundary(witness, self.plan, self.ref)

    def test_stop_and_drain(self):
        outcome = audit(self.raw, self.plan, RATE, True)
        self.assertFalse(outcome["passed"])
        self.assertEqual(outcome["drained"], 1024)
        self.assertEqual(outcome["stop_id"], 3710)
        self.assertEqual(outcome["released"], 3711)
        self.assertEqual(outcome["reaped"], outcome["admitted"])
        self.assertEqual(outcome["clocks"]["sdk"]["all"]["rows"], outcome["admitted"])
        for change in ("missing", "route", "hash", "clock", "reap", "promotion", "timestamp"):
            broken = deepcopy(self.raw)
            rows = broken["phase"]["attempts"]
            if change == "missing":
                del rows[12]
            elif change == "route":
                rows[23]["endpoint_slot"] = 3
            elif change == "hash":
                rows[7]["read_key_sha256"] = ""
            elif change == "clock":
                rows[5]["scheduled_ns"] += 1
            elif change == "reap":
                broken["reaps"].pop()
            elif change == "promotion":
                broken["passed"] = True
            else:
                rows[3]["primary"]["start_ns"] = 0
            with self.assertRaises(ValueError):
                audit(broken, self.plan, RATE, True)

    def test_ack_and_diagnostic_scope(self):
        outcome = audit(self.raw, self.plan, RATE, True)
        event = read(self.inputs / "quickack-block-000-measurement.json")
        digest = sha(self.inputs / "local.json")
        check_ack(event, [4125, 4081, 4082], outcome, self.ref, digest)
        for family in ("window_update", "value"):
            other = deepcopy(event)
            other["slots"][0]["after"][family]["failures"] += 1
            with self.assertRaisesRegex(ValueError, "ack counters"):
                check_ack(other, [4125, 4081, 4082], outcome, self.ref, digest)


if __name__ == "__main__":
    stage = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else Path(
        "target/od7-pipeline-075/section-176b")
    unittest.main()
