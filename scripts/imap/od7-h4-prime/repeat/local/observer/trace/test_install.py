"""Verify the standalone installer against the actual frozen source package."""
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

import install

ROOT = Path(__file__).resolve().parents[7]
DATA = ROOT / "target/od7-pipeline-075"
BASE = DATA / "section-161/source-plain-04/source.tar.gz"
BUFFER = DATA / "section-162/buffer03-overlay.tar.gz"
MOUNT = DATA / "section-170/developer"


class Installer(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="observer-install-", dir=MOUNT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        inputs = {path.as_posix() for path in install.INPUTS}
        for path, prefix in ((BASE, ""), (BUFFER, "src/")):
            with tarfile.open(path, "r:gz") as archive:
                for name in sorted(archive.getnames()):
                    if not name.startswith(prefix) or name.removeprefix(prefix) not in inputs:
                        continue
                    member = archive.getmember(name)
                    self.assertTrue(member.isfile())
                    dest = self.root / name.removeprefix(prefix)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(archive.extractfile(member).read())

    def tree(self):
        return {f.relative_to(self.root).as_posix(): f.read_bytes()
                for f in self.root.rglob("*") if f.is_file()}

    def test_check_pins_all_and_writes_nothing(self):
        initial = self.tree()
        _, proposed = install.prepare(self.root)
        self.assertEqual(len(proposed), 12)
        self.assertEqual(initial, self.tree())

    def test_receipt_matches_exact_overlay(self):
        initial = self.tree()
        receipt = install.install(self.root)
        changed = self.tree()
        self.assertEqual({name: install.digest(raw) for name, raw in initial.items()}, receipt["inputs"])
        self.assertEqual({name: install.digest(raw) for name, raw in changed.items()
                          if name != install.RECEIPT.as_posix()}, receipt["outputs"])
        with self.assertRaisesRegex(ValueError, "existing path"):
            install.install(self.root)
        self.assertEqual(self.tree(), changed)

    def test_reject_modified_input_before_any_writes(self):
        fixture = self.root / install.FIXTURE / "imap_od7_ax42.rs"
        fixture.write_bytes(fixture.read_bytes() + b"\n// changed")
        initial = self.tree()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            install.install(self.root)
        self.assertEqual(self.tree(), initial)

    def test_reject_nonfresh_new_module_before_any_writes(self):
        path = self.root / install.RAFT / "od7_local_progress.rs"
        path.write_text("preexisting")
        initial = self.tree()
        with self.assertRaisesRegex(ValueError, "unexpected existing path"):
            install.install(self.root)
        self.assertEqual(initial, self.tree())

    def test_legacy_measures_keep_off_and_on_identity_receipt_is_separate(self):
        _, outputs = install.prepare(self.root)
        fixture = outputs[install.FIXTURE / "imap_od7_ax42.rs"].decode()
        self.assertIn('cfg.local_diagnostic() && cfg.observation_sensors == Some(Sensors::Off)', fixture)
        self.assertIn('fixed_probe:warmup_polls,progress_identities:None', fixture)
        self.assertIn('format!("identities-{index:03}.json")', fixture)
        self.assertIn('let identities = (sensors == Sensors::Server)', fixture)
        self.assertIn('let progress_capture = progress_marked', fixture)
        daemon = outputs[install.SERVER / "src/grid_host.rs"].decode()
        self.assertIn("progress::observe_http(progress_http, request).await", daemon)
        self.assertIn("self.read_transport.try_reserve()", daemon)
        self.assertIn("permit.send(batch)", daemon)

    def test_owner_call_clock_and_proof_ordering(self):
        _, outputs = install.prepare(self.root)
        owner = outputs[install.SERVER / "src/imap_owner_read.rs"].decode()
        call = owner.index("let progress_invoked = progress::active_time();")
        begin = owner.index("let (pending, outbound) = raft.begin_read_index()", call)
        related = owner.index("ticket.mark(progress::Kind::OwnerBegin", begin)
        self.assertLess(call, begin)
        self.assertLess(begin, related)
        self.assertIn("progress_invoked.unwrap_or(0)", owner[related:related + 200])
        raft_read = outputs[install.RAFT / "read_index.rs"].decode()
        release = raft_read.index("ticket.mark(progress::Kind::ProofRelease,")
        send = raft_read.index("let delivered = pending.completed.send(index);")
        result = raft_read.index("ticket.mark(progress::Kind::ProofReleaseResult,")
        self.assertLess(release, send)
        self.assertLess(send, result)

    def test_local_spawn_and_enqueue_markers_follow_membership_rows(self):
        _, outputs = install.prepare(self.root)
        reader = outputs[install.RAFT / "od7_local_progress.rs"].decode()
        member = reader.index("ticket.mark_meta(Kind::DispatchMember")
        enqueue = reader.index("ticket.mark(Kind::Enqueue")
        self.assertLess(member, enqueue)
        self.assertIn("drop(batches);", reader[member:enqueue])
        daemon = outputs[install.SERVER / "src/grid_host.rs"].decode()
        member = daemon.index("ticket.mark_meta(progress::Kind::PeerMessage")
        marker = daemon.index("ticket.mark(progress::Kind::PeerSpawn")
        launch = daemon.index("sends.spawn(progress::observe_task(progress_peer")
        self.assertLess(member, marker)
        self.assertLess(marker, launch)

    @unittest.skipIf(os.name == "nt", "Windows user may not have symlink permission")
    def test_reject_redirect_before_writes(self):
        real = self.root / install.RAFT / "read_index.rs"
        other = self.root / "other.rs"
        shutil.copyfile(real, other)
        real.unlink()
        real.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "redirected source path"):
            install.install(self.root)


if __name__ == "__main__":
    unittest.main()
