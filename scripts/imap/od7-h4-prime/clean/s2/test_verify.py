"""Synthetic mutations for the offline reader. No service is started."""

from copy import deepcopy
import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

import verify


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def s2_sample():
    members = [dict(slot=i, pid=i + 10, start=30 + i) for i in range(3)]
    roster = dict(id="1" * 32, parent=9, members=members)
    proofs = {f"{point}-{member['slot']}.json": dict(member, id=roster["id"], parent=9)
              for member in members for point in ("ready", "release-tick")}
    proofs["release-campaign-2.json"] = dict(members[2], id=roster["id"], parent=9)
    result = {"s2/" + name: encode(row) for name, row in proofs.items()}
    result["s2/roster.json"] = encode(roster)
    result["evidence/s2-admission.json"] = encode(dict(roster=roster, proofs=proofs,
                                                     order=[2, 0, 1], profile="clean-s2"))
    return result


class ArchiveTest(unittest.TestCase):
    def replay(self, members):
        destination = Path(__file__).resolve().parents[5] / "target/od7-pipeline-075/section-175b/tester"
        destination.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination) as folder:
            path = Path(folder) / "sample.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                for name, raw in members:
                    item = tarfile.TarInfo(name)
                    item.size = len(raw)
                    archive.addfile(item, io.BytesIO(raw))
            raw = path.read_bytes()
            return verify.read_archive(path, dict(bytes=len(raw), files=len(members),
                                                  sha256=verify.digest(raw)))

    def test_archive_full_checksums(self):
        blobs = {"receipt.json": b"{}"}
        self.assertEqual(self.replay([*blobs.items(), ("SHA256SUMS", verify.manifest(blobs))]), blobs)

    def test_archive_resealed_with_stale_inner_digest(self):
        original = {"receipt.json": b"{}"}
        with self.assertRaisesRegex(ValueError, "member checksum"):
            self.replay([("receipt.json", b'{"a":1}'), ("SHA256SUMS", verify.manifest(original))])

    def test_archive_resealed_with_duplicate_name(self):
        with self.assertRaisesRegex(ValueError, "duplicate archive member"):
            self.replay([("receipt.json", b"{}"), ("receipt.json", b"{}")])

    def test_archive_resealed_with_traversal(self):
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.replay([("../receipt.json", b"{}")])

    def test_duplicate_json_key(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            verify.decode(b'{"slot":1,"slot":2}')


class GateTest(unittest.TestCase):
    def test_all_release_witnesses(self):
        self.assertEqual(verify.check_s2(s2_sample(), 9, [10, 11, 12]), "1" * 32)

    def test_missing_tick_release(self):
        blobs = s2_sample()
        del blobs["s2/release-tick-1.json"]
        with self.assertRaisesRegex(ValueError, "missing or unexpected"):
            verify.check_s2(blobs, 9, [10, 11, 12])

    def test_foreign_stale_and_replaced_witness(self):
        for key, value in (("parent", 8), ("id", "2" * 32), ("start", 33), ("pid", 13)):
            with self.subTest(key=key):
                blobs = s2_sample()
                name = "s2/release-campaign-2.json"
                row = verify.decode(blobs[name])
                blobs[name] = encode(dict(row, **{key: value}))
                admission = verify.decode(blobs["evidence/s2-admission.json"])
                admission["proofs"]["release-campaign-2.json"] = verify.decode(blobs[name])
                blobs["evidence/s2-admission.json"] = encode(admission)
                with self.assertRaisesRegex(ValueError, "invalid S2 witness"):
                    verify.check_s2(blobs, 9, [10, 11, 12])

    def test_off_recording(self):
        verify.check_off({"raw/member-0/od7-read-trace.tsv": b""})
        for name, raw in (("evidence/block-001.json", b"{}"), ("evidence/preload.json", b"{}"),
                          ("raw/member-0/od7-read-trace.tsv", b"row\n"),
                          ("startup/member-0.jsonl", b"{}\n")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify.check_off({name: raw})


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.case = dict(mode="c1", variant="E", order="ABBABAAB")
        arm = dict(generator="c1", marked=False)
        self.config = dict(schema_version=2, network=dict(kind="local_loopback"),
                           stage="aa", kind="owner_get", observation_sensors="off",
                           quickack_variant="E", arm_a=arm, arm_b=arm, order="ABBABAAB",
                           operations_per_block=16384, warmup_operations=1024, control=dict(pacer_cpu=4))
        self.launch = dict(argv=["taskset", "--cpu-list", "0,5-7", "/tmp/hc2_daemon_process-build",
                                 "--ignored", "--nocapture", "--test-threads=1", "--exact", "od7_s2_local"],
                           env=dict(HC_OD7_S2_LOCAL="startup-only", HC_OD7_REPEAT_OBSERVATION="off",
                                    HYDRACACHE_OD7_QUICKACK_VARIANT="E"))

    def test_registered_selector(self):
        self.assertEqual(verify.check_launch(self.config, self.launch, self.case),
                         (self.launch["argv"], self.launch["env"]))

    def test_workload_selector_rejected(self):
        self.launch["argv"][-1] = "od7_local_162"
        with self.assertRaisesRegex(ValueError, "launch path"):
            verify.check_launch(self.config, self.launch, self.case)

    def test_instrumentation_rejected(self):
        self.launch["env"]["HYDRACACHE_OD7_LOCAL_TRACE_BUFFER"] = "1"
        with self.assertRaisesRegex(ValueError, "recorder differs"):
            verify.check_launch(self.config, self.launch, self.case)


class OwnerTest(unittest.TestCase):
    def setUp(self):
        self.pairs = [dict(primary=0, backup=1)] * 271
        self.roster = dict(ports=[3, 4, 5], identities=["a", "b", "c"])
        self.reference = dict(owners=self.pairs, roster=self.roster, quickack_variant="B")
        observed = dict(leader_slot=2, owners=self.pairs,
                        placement=dict(leader=dict(node_id="c", term=1),
                                       members=[dict(node_id=name) for name in "abc"],
                                       primary=[0] * 271))
        self.proof = dict(boundary="stable", reference_sha256="pin", member_pids=[10, 11, 12],
                          harness_pid=9, quickack_variant="B", adapter_variants=["B"] * 3,
                          observation={"Ok": observed}, passed=True)
        self.reseal(self.proof)

    def reseal(self, proof):
        row = proof["observation"]["Ok"]
        proof["map_sha256"] = verify.map_digest(self.roster, row["leader_slot"], row["owners"])

    def observe(self, proof):
        return verify.owner_observation(proof, "stable", self.reference, "pin", [10, 11, 12], 9)

    def test_all_pairs_and_first_term(self):
        self.assertEqual(self.observe(self.proof), dict(passed=True, leader=2, term=1, matching_pairs=271))

    def test_changed_leader(self):
        proof = deepcopy(self.proof)
        observed = proof["observation"]["Ok"]
        observed["leader_slot"] = 1
        observed["placement"]["leader"]["node_id"] = "b"
        self.reseal(proof)
        with self.assertRaisesRegex(ValueError, "changed leader"):
            self.observe(proof)

    def test_changed_term(self):
        proof = deepcopy(self.proof)
        proof["observation"]["Ok"]["placement"]["leader"]["term"] = 2
        with self.assertRaisesRegex(ValueError, "changed leader, term"):
            self.observe(proof)

    def test_last_pair_swapped_and_resealed(self):
        proof = deepcopy(self.proof)
        observed = proof["observation"]["Ok"]
        observed["owners"][-1] = dict(primary=1, backup=0)
        observed["placement"]["primary"][-1] = 1
        self.reseal(proof)
        with self.assertRaisesRegex(ValueError, "owner pair"):
            self.observe(proof)

    def test_nonfirst_term_native_refusal(self):
        proof = deepcopy(self.proof)
        proof["observation"]["Ok"]["placement"]["leader"]["term"] = 2
        proof["passed"] = False
        self.assertEqual(self.observe(proof), dict(passed=False, leader=2, term=2, matching_pairs=271))


if __name__ == "__main__":
    unittest.main()
