import csv
import json
from pathlib import Path
import unittest

from od7_verify_h32 import PARTITIONS, fixture_partition, fnv1a64, verify_plan


class PlanEvidenceTests(unittest.TestCase):
    def test_registered_fnv_vectors(self):
        vectors = Path(__file__).resolve().parents[2] / "docs/testing/imap/0.75/partition-hash-fnv1a64-vectors.tsv"
        with vectors.open(encoding="utf-8") as file:
            for row in csv.DictReader(file, delimiter="\t"):
                with self.subTest(case=row["case"]):
                    actual = fnv1a64(bytes.fromhex(row["frame_hex"]))
                    self.assertEqual(actual, int(row["unsigned_hash_hex"], 16))
                    self.assertEqual(actual % PARTITIONS, int(row["partition_271"]))

    def test_detects_duplicate_key_and_wrong_predecessor(self):
        primary = [i % 3 for i in range(PARTITIONS)]
        keys = {}
        for i in range(10_000):
            key = f"synthetic-{i}"
            keys.setdefault(fixture_partition(key), key)
            if len(keys) == PARTITIONS:
                break
        plan = {
            "family": "write", "route": "owner", "placement": {"primary": primary},
            "keys": [[keys[i]] for i in range(PARTITIONS)],
            "slots": [
                {"id": i, "owner": primary[i % PARTITIONS], "endpoint": primary[i % PARTITIONS],
                 "partitions": [i % PARTITIONS], "operation": "delete" if i < PARTITIONS else "put",
                 "use_index": i // PARTITIONS, "predecessors": [] if i < PARTITIONS else [0]}
                for i in range(PARTITIONS + 1)
            ],
        }
        def verify():
            return verify_plan(json.dumps(plan).encode(), PARTITIONS + 1)

        self.assertEqual(verify()["partitions_used"], 271)
        plan["slots"][-1]["predecessors"] = [1]
        with self.assertRaisesRegex(ValueError, "predecessor"):
            verify()
        plan["slots"][-1]["predecessors"] = [0]
        plan["keys"][1] = plan["keys"][0]
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            verify()


if __name__ == "__main__":
    unittest.main()
