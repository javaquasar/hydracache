import json
import unittest
from pathlib import Path

from od7_verify_h31 import replay, replay_phases


FIXTURE = Path(__file__).resolve().parents[2] / "docs/testing/imap/0.75/od7-local-145"


class ClockEvidenceTests(unittest.TestCase):
    def test_recorded_controls(self):
        result = replay(FIXTURE)
        self.assertEqual(result["closed"]["elapsed_ns"], 29_000_000)
        self.assertEqual(result["paced"]["rpc_count"], 5)
        self.assertEqual(result["restore_failure"]["first_failure_id"], 3)

    def test_rejects_moved_reply_and_reused_failed_key(self):
        cases = [
            ("paced", lambda row: row["primary"].update(reply_ns=row["done_ns"]),
             "clock order"),
            ("restore-failure", lambda row: row.update(key_return_ns=row["done_ns"]),
             "failed key reused"),
        ]
        for name, mutate, reason in cases:
            with self.subTest(name=name):
                phases = {
                    mode: json.loads((FIXTURE / f"h31-{mode}.json").read_text(encoding="utf-8"))
                    for mode in ("closed", "paced", "restore-failure")
                }
                mutate(phases[name]["attempts"][-1])
                with self.assertRaisesRegex(ValueError, reason):
                    replay_phases(phases)


if __name__ == "__main__":
    unittest.main()
