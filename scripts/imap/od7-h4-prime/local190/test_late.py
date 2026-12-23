"""Offline regression checks for the §190 archive reader."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from late import ATTEMPTS, analyze, classify, phase, queue_at, verify

REPO = Path(__file__).resolve().parents[4]
SECTION = REPO / "target/od7-pipeline-075/section-189"


class ArchiveTests(unittest.TestCase):
    def test_hash_set_fails_on_change_missing_and_extra(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            root = folder / "data"
            root.mkdir()
            manifest = folder / "SHA256SUMS"
            content = b"original"
            digest = hashlib.sha256(content).hexdigest()
            manifest.write_text(f"{digest}  ./one\n", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "file set changed"):
                verify(root, manifest)
            (root/"one").write_bytes(content)
            self.assertEqual(verify(root, manifest), 1)
            (root/"one").write_bytes(content+b"-different")
            with self.assertRaisesRegex(ValueError, "content mismatch"):
                verify(root, manifest)
            (root/"one").write_bytes(content)
            (root/"another").touch()
            with self.assertRaisesRegex(ValueError, "file set changed"):
                verify(root, manifest)

    def test_duplicate_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            manifest = root/"manifest"
            for names in (["one","one"], ["../one"], ["one\\another"]):
                with self.subTest(names=names):
                    manifest.write_text("".join(f"{'0'*64}  ./{n}\n" for n in names),
                                        encoding="ascii")
                    with self.assertRaisesRegex(ValueError, "unsafe or duplicate entry"):
                        verify(root, manifest)

    def test_share_exact_boundaries_by_stage(self):
        row = dict(owner_slot=0, permit_ns=10, done_ns=15,
                   primary=dict(start_ns=11, reply_ns=13))
        for t, field in ((10,"pre_sdk"), (11,"sdk_waiting"), (12,"sdk_waiting"),
                         (13,"post_reply"), (14,"post_reply")):
            with self.subTest(t=t):
                self.assertEqual(queue_at([row], t)[0][field], 1)
        self.assertEqual(queue_at([row], 9)[0]["active"], 0)
        self.assertEqual(queue_at([row], 15)[0]["active"], 0)
        self.assertEqual(classify([0,2], [2,0]), "reverse")
        self.assertEqual(classify([1,0], [2,0]), "other_incoming_target")

    def test_phase_refuses_foreign_route(self):
        attempt = dict(id=0, issue=None, owner_slot=0, endpoint_slot=1,
                       scheduled_ns=0, released_ns=0, permit_ns=1,
                       primary=dict(start_ns=2, reply_ns=3, issue=None), done_ns=4)
        blob = {"measurement": {"ledger": {"attempts": [attempt]},
                 "clock": {"start_mono_ns": 10},
                 "dispatch": {"releases": [{"id": 0}], "reaps": [{"id": 0}]}}}
        with patch("late.read", return_value=blob):
            with self.assertRaisesRegex(ValueError, "route or terminal chronology"):
                phase(Path("."), "arm")

    @unittest.skipUnless((SECTION / "unpacked/05").is_dir(), "historical archives missing")
    def test_complete_source_replay(self):
        result = analyze(SECTION)["attempts"]
        self.assertEqual(set(result), set(ATTEMPTS))
        by_id = {r["id"]: r for case in result.values() for r in case["events"]}
        self.assertEqual({k:r["remaining_ns"] for k,r in by_id.items()},
                         {161:-903_335, 989:-4_753_527, 990:-6_510_122,
                          8190:-164_649, 6890:-157_957, 6892:-40_393})
        self.assertEqual([by_id[i]["late_even_without_issue_lag"]
                          for i in (161,989,990,8190,6890,6892)], [True]*3+[False]*3)
        self.assertEqual([q["active"] for q in by_id[6890]["imap_by_slot"]["next_due"]], [30,26,8])
        self.assertEqual(by_id[6892]["stop"], "disabled")


if __name__ == "__main__":
    unittest.main()
