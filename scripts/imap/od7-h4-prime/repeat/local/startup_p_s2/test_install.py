"""Verify the frozen input, runtime cases and early stopping boundary of §175a."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import unittest


MODULE = Path(__file__).with_name("install.py")
SPEC = importlib.util.spec_from_file_location("od7_175a_installer", MODULE)
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


@contextmanager
def extracted():
    home = installer.ROOT / "target/od7-pipeline-075/section-175a/developer"
    home.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home) as folder:
        source = Path(folder) / "src"
        source.mkdir()
        archive = installer.DEFAULT_LOCK.with_name("source.tar.gz")
        with tarfile.open(archive, "r:gz") as bundle:
            for entry in bundle.getmembers():
                member = PurePosixPath(entry.name)
                assert entry.isfile() and not member.is_absolute() and ".." not in member.parts
                target = source / member
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(bundle.extractfile(entry).read())
        yield source


class OverlayTest(unittest.TestCase):
    def test_exact_frozen_copy_and_overlay_contract(self):
        prefix = "crates/hydracache-server/"
        with extracted() as source:
            lock = json.loads(installer.DEFAULT_LOCK.read_bytes())
            pristine = {name: installer.sha((source/name).read_bytes()) for name in lock["files"]}
            receipt = installer.install(source)
            self.assertEqual(receipt["policies"], {"P": "none", "S2": "before_timer"})
            updated = {p.relative_to(source).as_posix(): installer.sha(p.read_bytes())
                       for p in source.rglob("*") if p.is_file()}
            delta = {name: digest for name, digest in updated.items()
                     if pristine.get(name) != digest and name != installer.STAMP}
            self.assertEqual(receipt["outputs"], delta)
            self.assertEqual(json.loads((source / installer.STAMP).read_bytes()), receipt)
            with self.assertRaisesRegex(ValueError, "fresh isolated"):
                installer.install(source)

            grid = (source / (prefix + "src/grid_host.rs")).read_text("utf8")
            timer = grid[grid.index("fn spawn_grid_drive"):grid.index("fn spawn_admission_drive")]
            self.assertLess(timer.index('election_gate("tick")'), timer.index("let timer_origin"))
            self.assertLess(timer.index("let timer_origin"), timer.index("interval_at(timer_origin"))
            campaign = grid[grid.index('election_gate("campaign")'):grid.index("    let cache = networked_member_cache")]
            self.assertLess(campaign.index('event("campaign_begin"'), campaign.index("let campaign = raft.campaign()"))
            self.assertLess(campaign.index("let campaign = raft.campaign()"), campaign.index('event("campaign_return"'))
            call = grid[grid.index("async fn drive_grid_once"):]
            self.assertLess(call.index("startup::before_tick("), call.index("handles.raft.tick()"))
            self.assertLess(call.index("handles.raft.tick()"), call.index("startup::after_tick("))
            for event in ("vote_send_submit", "vote_send_return", "vote_step_begin", "vote_step_return"):
                self.assertEqual(grid.count(f'event("{event}"'), 1)

            server = (source / (prefix + "src/od7_local_startup.rs")).read_text("utf8")
            gate = server[server.index("pub(super) async fn election_gate"):server.index("pub(super) fn close_if_requested")]
            self.assertIn("init().filter(|trace| trace.barrier)", gate)
            self.assertIn("else { return Ok(()) }", gate)
            self.assertLess(gate.index("else { return Ok(()) }"), gate.index("std::fs::read_to_string("))
            self.assertIn("let rows = record.then(||", server)
            self.assertIn("trace.rows.is_some() && !trace.closed.load", server)
            self.assertIn("event == \"first_tick\" && trace.omit_first_tick", server)
            self.assertIn("writer.tick_index < 16", server)

            fixture = (source / (prefix + "tests/support/imap_od7_ax42.rs")).read_text("utf8")
            entry = fixture[fixture.index('let initial = match admission.check("initial"'):]
            self.assertLess(entry.index('"stable-after-initial-refusal"'), entry.index('"initial", std::array::from_fn'))
            self.assertLess(entry.index("wait_for_full_tick_prefix"), entry.index('admission.check("startup-final"'))
            self.assertIn("initial.leader.term != 1 || placement.leader.term != 1", entry)
            self.assertIn("exercise_owner_controls()?", entry)
            self.assertLess(entry.index('output.join("startup-only.json")'), entry.index("planned::preload("))
            self.assertIn('expect("local loopback preflight")', fixture)

    def test_reject_modified_frozen_source_before_writing(self):
        with extracted() as source:
            cargo = source / "Cargo.toml"
            cargo.write_bytes(cargo.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "changed §175 source input: Cargo.toml"):
                installer.install(source)
            self.assertFalse((source / "od7-local-startup-overlay.json").exists())

    def test_fail_closed_for_ambiguous_patch_anchor(self):
        with self.assertRaisesRegex(ValueError, "unrecognized P/S2 overlay anchor"):
            installer.once("anchor anchor", "anchor", "replacement")
        with self.assertRaisesRegex(ValueError, "unrecognized P/S2 overlay anchor"):
            installer.once("other", "anchor", "replacement")


if __name__ == "__main__":
    unittest.main()
