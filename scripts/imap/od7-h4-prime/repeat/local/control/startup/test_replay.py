"""Replay mutations on sealed §162 startup evidence without a cluster."""
from copy import deepcopy
import json
from pathlib import Path
import tarfile
import unittest

import install_term
import replay


ROOT = Path(__file__).resolve().parents[7]
WORK = ROOT / "target/od7-pipeline-075/section-162"
ARCHIVE = WORK / "runs/z02-early-base.tar.gz"
OVERLAY = WORK / "early01-overlay.tar.gz"


def json_bytes(value):
    return json.dumps(value, sort_keys=True).encode()


@unittest.skipUnless(ARCHIVE.is_file(), "needs the original §162 early01 ordinary start")
class TermReplay(unittest.TestCase):
    def setUp(self):
        side = json.loads(ARCHIVE.with_suffix("").with_suffix(".json").read_bytes())
        self.blobs = replay.load_archive(ARCHIVE, side)
        receipt = side["receipt"]
        self.spec = dict(tag=receipt["tag"], position="early", delays_ms=[0]*3,
                         harness_sha256=receipt["harness_sha256"], server_sha256=receipt["server_sha256"])
        self.side = side

    def reseal(self):
        manifest = {n.removeprefix("evidence/"): replay.sha(v) for n,v in self.blobs.items()
                    if n.startswith("evidence/") and n != "evidence/manifest.json"}
        self.blobs["evidence/manifest.json"] = json_bytes(dict(schema_version=1, files=manifest))

    def fake_term_refusal(self):
        receipt = dict(self.side["receipt"], exit_code=1, native_exit=101)
        self.side["receipt"] = receipt
        self.blobs["receipt.json"] = json_bytes(receipt)
        note = json.loads(self.blobs["evidence/verdict.json"])
        self.blobs["evidence/verdict.json"] = json_bytes(dict(note, passed=False, error=replay.TERM_ERROR))
        for n in ("startup-only.json", "owner-controls-162.json", "owners-startup-final.json"):
            del self.blobs["evidence/"+n]
        stable = json.loads(self.blobs["evidence/owners-stable.json"])
        altered = deepcopy(stable["observation"]["Ok"]["placement"])
        altered["leader"]["term"] += 1
        self.blobs["evidence/term-probe-163.json"] = json_bytes(dict(
            schema_version=1, controlled_input=True, actual_initial_term=1, actual_stable_term=1,
            initial_probe=altered, stable_probe=altered, member_pids=stable["member_pids"]))
        self.blobs["startup/refused-tick-drain.json"] = json_bytes(dict(
            boundary="term", target_tick_returns=16, stop_created=True, closed=[True]*3,
            observed_before_stop=[16]*3, observed_after_close=[16]*3, placement_admitted=False))
        self.spec["term_control"] = True
        self.reseal()

    def result(self):
        # Bytes of the original archive were verified at setup. Here mutate only the
        # inner payload to exercise term-branch expectations, without a synthetic tar.
        return replay.audit_archive(self.blobs, self.side, self.spec)[0]

    def test_controlled_term_requires_two_clones_and_the_real_refusal_error(self):
        self.fake_term_refusal()
        self.assertEqual(self.result()["outcome"], "controlled_term_refused")
        proof = json.loads(self.blobs["evidence/term-probe-163.json"])
        proof["initial_probe"]["leader"]["term"] = 3
        self.blobs["evidence/term-probe-163.json"] = json_bytes(proof)
        self.reseal()
        with self.assertRaisesRegex(ValueError, "controlled placements differ"):
            self.result()

    def test_live_stable_term_receipt_is_distinct_from_controlled_input(self):
        self.fake_term_refusal()
        self.spec["term_control"] = False
        del self.blobs["evidence/term-probe-163.json"]
        for key in ("initial", "stable"):
            name = f"evidence/owners-{key}.json"
            boundary = json.loads(self.blobs[name])
            boundary["observation"]["Ok"]["placement"]["leader"]["term"] = 2
            self.blobs[name] = json_bytes(boundary)
        self.reseal()
        with self.assertRaisesRegex(ValueError, "live term refusal lacks evidence"):
            self.result()
        for i in range(3):
            name = f"startup/member-{i}.jsonl"
            rows = replay.lines(self.blobs[name])
            for row in rows:
                if row["event"] == "state" and row["data"]["term"] == 1:
                    row["data"]["term"] = 2
            self.blobs[name] = b"".join(json_bytes(row)+b"\n" for row in rows)
        self.assertEqual(self.result()["outcome"], "native_start_refused")

    def test_drained_count_requires_the_native_close_receipt(self):
        self.fake_term_refusal()
        close = json.loads(self.blobs["startup/refused-tick-drain.json"])
        close["observed_after_close"][0] = 15
        self.blobs["startup/refused-tick-drain.json"] = json_bytes(close)
        with self.assertRaisesRegex(ValueError, "seal the full tick drain"):
            self.result()

    def test_failed_tick_is_not_a_complete_witness(self):
        self.fake_term_refusal()
        name = "startup/member-0.jsonl"
        rows = replay.lines(self.blobs[name])
        next(row for row in rows if row["event"] == "tick_return")["data"]["succeeded"] = False
        self.blobs[name] = b"".join(json_bytes(row)+b"\n" for row in rows)
        with self.assertRaisesRegex(ValueError, "incorrect tick"):
            self.result()


@unittest.skipUnless(OVERLAY.is_file(), "needs the original §162 early01 overlay")
class FixtureProbe(unittest.TestCase):
    def test_pinned_input_and_original_branch(self):
        with tarfile.open(OVERLAY) as archive:
            data = archive.extractfile("src/"+install_term.FIXTURE.as_posix()).read()
        out = install_term.transform(data).decode()
        self.assertEqual(out.count(install_term.REFUSAL), 1)
        before, after = out.split(install_term.REFUSAL)
        self.assertIn("let placement = stable_probe;", before)
        self.assertIn("term probe requires its local startup-only mode", out)
        self.assertIn('admission.check("startup-final"', after)
        with self.assertRaisesRegex(ValueError, "byte-exact early01"):
            install_term.transform(data+b"\n")


if __name__ == "__main__":
    unittest.main()
