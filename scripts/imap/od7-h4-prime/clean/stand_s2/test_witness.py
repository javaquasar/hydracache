"""Synthetic controls for the offline stand witness verifier."""

import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import witness


WORK = Path(__file__).resolve().parents[5] / "target/od7-pipeline-075/section-175c/tester"


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def fixture():
    roster = dict(parent=21, id="a" * 32,
                  members=[dict(slot=slot, pid=30 + slot, start=80 + slot) for slot in range(3)])
    proofs = {name: dict(row, id=roster["id"], parent=roster["parent"])
              for row in roster["members"]
              for name in (f"ready-{row['slot']}.json", f"release-tick-{row['slot']}.json")}
    proofs["release-campaign-2.json"] = proofs["ready-2.json"].copy()
    members = [dict(pid=row["pid"], slot=row["slot"], grid_tid=40 + row["slot"],
                    grid_start_ticks=row["start"] + 1) for row in roster["members"]]
    request = dict(schema_version=1, harness_pid=21, members=members)
    sample = [dict(pid=row["pid"], slot=row["slot"], selected={"Ok": placed},
                   tasks={"Ok": [dict(tid=row["pid"], start_ticks={"Ok": row["start"]})]})
              for row, placed in zip(roster["members"], members, strict=True)]
    placement = dict(accepted=True, request=request, request_sha256=witness.digest(encode(request)))
    threads = dict(schema_version=1, accepted=True, harness_pid=21,
                   method="executed_async_grid_drive", members=sample)
    pairs = [dict(primary=part % 3, backup=(part + 1) % 3) for part in range(271)]
    layout = dict(ports=[20101, 20102, 20103], identities=["one", "two", "three"])
    map_pin = witness.map_digest(layout, pairs)
    reference = dict(leader_slot=2, quickack_variant="B", roster=layout, owners=pairs, map_sha256=map_pin)
    ref_pin = witness.digest(encode(reference))
    owner_state = dict(leader_slot=2, owners=pairs, placement=dict(
        leader=dict(node_id="three", term=1), members=[dict(node_id=id_) for id_ in layout["identities"]],
        primary=[pair["primary"] for pair in pairs]))
    attempt = dict(attempt_id="calibration-b-linux", order="AAAA", quickack_variant="B",
                   map_sha256=map_pin, reference_sha256=ref_pin)
    docs = {
        "config.json": dict(network=dict(kind="private_netns"), observation_sensors="off",
                            quickack_variant="B", order=attempt["order"]),
        "attempt-receipt.json": dict(exit_code=0, status="completed", attempt=attempt),
        "evidence/verdict.json": dict(passed=True, error=None),
        "evidence/placement-admission.json": placement,
        "evidence/placement-after.json": placement,
        "evidence/placement-threads-admission.json": threads,
        "evidence/placement-threads-after.json": threads,
        "evidence/owners-reference.json": dict(reference=reference, sha256=ref_pin),
        "evidence/s2-admission.json": dict(roster=roster, proofs=proofs, order=[2, 0, 1], profile="clean-s2"),
        "stand-s2/gate/roster.json": roster,
        **{f"stand-s2/gate/{key}": value for key, value in proofs.items()},
    }
    owner_boundaries = ["initial", "stable", "before-preload", "final"]
    owner_boundaries += [f"block-{block:03}-{phase}" for block in range(4)
                         for phase in ("before", "before-issue", "after")]
    for boundary in owner_boundaries:
        docs[f"evidence/owners-{boundary}.json"] = dict(
            passed=True, error=None, boundary=boundary, reference_sha256=ref_pin, map_sha256=map_pin,
            harness_pid=21, member_pids=[30, 31, 32], observation={"Ok": owner_state},
            quickack_variant="B", adapter_variants=["B"] * 3)
    log = witness.WARNING + b"\n"
    logs = {"stand-s2/member-0.log": log, "stand-s2/member-1.log": log, "stand-s2/member-2.log": b""}
    for i, (name, slot) in enumerate(witness.BOUNDARIES.items()):
        stamp = i * 10 + 1
        if name == "finished":
            stamp = 100
        sizes = [len(log), len(log), 0]
        if name == "admitted":
            sizes[1] = 4
        docs[f"stand-s2/boundaries/{name}.json"] = dict(
            boundary=name, schema_version=1, parent_pid=21, target_slot=slot,
            observed_before_mono_ns=stamp, observed_after_mono_ns=stamp + 1,
            buffered_event_time="unknown", members=[
                dict(slot=n, pid=None if name == "start" else 30 + n,
                     visible_bytes=None if name == "start" else size) for n, size in enumerate(sizes)])
    return {**{name: encode(doc) for name, doc in docs.items()}, **logs}, map_pin


class WitnessTests(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        tmp = self.enterContext(TemporaryDirectory(dir=WORK))
        self.folder = Path(tmp) / "calibration-b-linux"
        self.archive = self.folder / "archive"
        self.archive.mkdir(parents=True)
        self.blobs, pin = fixture()
        self.enterContext(patch.object(witness, "MAP", pin))

    def write(self, *, bad_native=False, duplicate=None):
        blobs = dict(self.blobs)
        native = {name.removeprefix("evidence/"): witness.digest(raw)
                  for name, raw in blobs.items() if name.startswith("evidence/")}
        if bad_native:
            del native["s2-admission.json"]
        blobs["evidence/manifest.json"] = encode(dict(schema_version=1, files=native))
        files = {name: dict(sha256=witness.digest(raw), bytes=len(raw)) for name, raw in blobs.items()}
        identity = dict(key=self.folder.name, scope="synthetic", area="attempts", session="synthetic")
        export = encode(dict(schema_version=1, files=files, **identity))
        blobs["export-receipt.json"] = export
        path = self.archive / "evidence.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            members = list(blobs.items())
            if duplicate:
                members.append((duplicate, blobs[duplicate]))
            for name, raw in members:
                member = tarfile.TarInfo(name)
                member.size = len(raw)
                archive.addfile(member, io.BytesIO(raw))
        transfer = dict(**identity, archive_sha256=witness.digest(path.read_bytes()),
                        manifest_sha256=witness.digest(export), files_checked=len(files))
        (self.archive / "verified-transfer.json").write_bytes(encode(transfer))

    def edit(self, name, keys, value):
        doc = json.loads(self.blobs[name])
        item = doc
        for key in keys[:-1]:
            item = item[key]
        item[keys[-1]] = value
        self.blobs[name] = encode(doc)

    def reject(self, reason):
        self.write()
        with self.assertRaisesRegex(witness.WitnessError, reason):
            witness.verify(self.folder)

    def test_complete_archive_and_warning_visibility(self):
        self.write()
        result = witness.verify(self.folder)
        self.assertEqual(result["result"], "PASS")
        self.assertEqual(result["gate_receipts"], 7)
        self.assertEqual(result["placement_identity_matches"], 3)
        self.assertEqual(len(result["owners"]["boundaries"]), 16)
        warnings = result["log_observations"]["warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertEqual(warnings[0]["first_observation"], "admitted")
        self.assertEqual(warnings[1]["first_observation"], "stop-0-before")
        self.assertTrue(warnings[1]["crosses_previous_boundary"])
        self.assertEqual({row["event_time"] for row in warnings}, {"unknown"})
        self.assertEqual(json.loads(encode(result)), result)

    def test_missing_listener(self):
        del self.blobs["stand-s2/gate/ready-1.json"]
        self.reject("missing required witness .*ready-1")

    def test_stale_ticket(self):
        self.edit("stand-s2/gate/release-campaign-2.json", ("id",), "b" * 32)
        self.reject("S2 gate receipt differs")

    def test_native_admission_is_required(self):
        del self.blobs["evidence/s2-admission.json"]
        self.reject("missing required witness .*s2-admission")

    def test_native_manifest_binds_admission(self):
        self.write(bad_native=True)
        with self.assertRaisesRegex(witness.WitnessError, "native manifest differs"):
            witness.verify(self.folder)

    def test_exited_process_cannot_be_substituted(self):
        self.edit("evidence/placement-threads-after.json",
                  ("members", 1, "tasks", "Ok", 0, "start_ticks", "Ok"), 100)
        self.reject("task identity differs")

    def test_owner_mutations(self):
        for keys, value in (
            (("leader_slot",), 1), (("placement", "leader", "term"), 2),
            (("owners", 10, "backup"), 0),
        ):
            with self.subTest(keys=keys):
                name = "evidence/owners-initial.json"
                raw = self.blobs[name]
                self.edit(name, ("observation", "Ok", *keys), value)
                self.reject("differs in leader, term, or map")
                self.blobs[name] = raw

    def test_nonmonotonic_log_offset(self):
        self.edit("stand-s2/boundaries/stop-0-before.json", ("members", 0, "visible_bytes"), 2)
        self.reject("invalid byte boundary")

    def test_wrong_boundary_pid(self):
        self.edit("stand-s2/boundaries/finished.json", ("members", 0, "pid"), 60)
        self.reject("log boundary finished PID differs")

    def test_no_success_from_refusal(self):
        self.edit("attempt-receipt.json", ("exit_code",), 101)
        self.reject("technical refusal")

    def test_archive_sha_mismatch(self):
        self.write()
        path = self.archive / "evidence.tar.gz"
        with path.open("ab") as stream:
            stream.write(b"alteration")
        with self.assertRaisesRegex(witness.WitnessError, "archive checksum differs"):
            witness.verify(self.folder)

    def test_duplicate_archive_member(self):
        self.write(duplicate="stand-s2/member-0.log")
        with self.assertRaisesRegex(witness.WitnessError, "duplicate archive member"):
            witness.verify(self.folder)
