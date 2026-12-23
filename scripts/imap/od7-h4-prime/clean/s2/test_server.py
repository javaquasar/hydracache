import hashlib
import tarfile
import tempfile
import unittest
from pathlib import Path

import server


ROOT = Path(__file__).resolve().parents[5]
ARCHIVE = ROOT / "target/od7-pipeline-075/section-175/source-plain-175/source.tar.gz"


class ServerOverlayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tarfile.open(ARCHIVE) as archive:
            with archive.extractfile(server.GRID.as_posix()) as source:
                cls.original = source.read()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.src = Path(temporary.name) / "src"
        self.grid = self.src / server.GRID
        self.gate = self.src / server.GATE
        self.grid.parent.mkdir(parents=True)
        self.grid.write_bytes(self.original)

    def test_exact_frozen_input_installs_only_two_files(self):
        self.assertEqual(hashlib.sha256(self.original).hexdigest(), server.GRID_SHA256)
        server.install(self.src)
        changed = {path.relative_to(self.src) for path in self.src.rglob("*") if path.is_file()}
        self.assertEqual(changed, {server.GRID, server.GATE})
        self.assertEqual(self.gate.read_bytes(), (server.HERE / "gate.rs").read_bytes())
        text = self.grid.read_text(encoding="utf-8")
        self.assertEqual(text.count("od7_s2_gate::serve(server.handle(handle).serve("), 2)
        stack = text[text.index("async fn networked_member_stack("):text.index("fn next_member_generation(")]
        order = ["Gate::from_env()?", "spawn_grid_drive(", "spawn_admission_drive(",
                 "spawn_cluster_transport(", "before_tick(", "release_tick.send(()).map_err(",
                 "before_campaign(", "raft.campaign()?"]
        checkpoints = [stack.index(anchor) for anchor in order]
        self.assertEqual(checkpoints, sorted(checkpoints))
        drive = text[text.index("fn spawn_grid_drive("):text.index("fn spawn_admission_drive(")]
        self.assertLess(drive.index("wait_tick.await"), drive.index("tokio::time::interval(GRID_DRIVE_INTERVAL)"))
        self.assertIn("const GRID_DRIVE_INTERVAL: Duration = Duration::from_millis(50);", text)
        with self.assertRaisesRegex(ValueError, "frozen §175"):
            server.install(self.src)

    def test_changed_grid_is_refused_before_any_overlay_write(self):
        changed = self.original + b"\n"
        self.grid.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "frozen §175"):
            server.install(self.src)
        self.assertEqual(self.grid.read_bytes(), changed)
        self.assertFalse(self.gate.exists())

    def test_existing_gate_is_never_replaced(self):
        self.gate.write_bytes(b"first result")
        with self.assertRaises(FileExistsError):
            server.install(self.src)
        self.assertEqual(self.grid.read_bytes(), self.original)
        self.assertEqual(self.gate.read_bytes(), b"first result")


if __name__ == "__main__":
    unittest.main()
