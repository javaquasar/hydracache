"""Verify §195 placement on a copy of the archived C registration and a fake /proc."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import place

DATA = Path("target/od7-pipeline-075")
ARCHIVE = DATA / "section-191/unpacked/11"


class Placement(unittest.TestCase):
    def setUp(self):
        area = DATA / "section-195/placement"
        area.mkdir(exist_ok=True, parents=True)
        tmp = tempfile.TemporaryDirectory(dir=area)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proc = self.root / "proc"
        self.controller = int((ARCHIVE / "controller.pid").read_text())
        self.grid = place.read(ARCHIVE / "grid.json")
        shutil.copyfile(ARCHIVE / "role.json", self.root / "role.json")
        self.masks = {0: place.CPUS.copy(), self.controller: place.CPUS.copy()}
        self.calls = []
        self.stamp = 8_000_000_000
        self.fake_stat(self.proc / str(self.controller), self.controller, 100, 1)
        fields = []
        original = place.read(ARCHIVE / "placement.json")
        for slot, member in enumerate(self.grid["members"]):
            pid = member["pid"]
            member["connection_generation"] = 75001 + slot
            member["hc2_connections"] = 1
            process = self.proc / str(pid)
            self.fake_stat(process, pid, 101, self.controller)
            fields.append(dict(
                slot=slot, pid=pid, connection_generation=member["connection_generation"],
                registration_sha256=self.grid["registration_sha256"], attempt=1, accepted=True,
                error_code=None, start_mono_ns=300, finish_mono_ns=400))
            names = [row for row in original["start"]["tasks"] if row[0] == slot]
            grid = []
            for _, tid, name, *_ in names:
                task = process / "task" / str(tid)
                self.fake_stat(task, tid, tid + 100, self.controller)
                (task / "comm").write_text(name + "\n")
                self.masks[tid] = place.CPUS.copy()
                if name == place.GRID_COMM:
                    grid.append(tid)
            witness = {
                "schema_version": 1, "event": "grid_drive_completed", "pid": pid,
                "tid": grid[0], "start_ticks": grid[0] + 100, "comm": place.GRID_COMM,
                "observed_monotonic_ns": 200,
            }
            trace = self.root / "traces" / f"member-{slot}"
            trace.mkdir(parents=True)
            self.dump(trace / "grid-drive-thread.json", {"Ok": witness})
        self.dump(self.root / "grid.json", self.grid)
        (self.root / "connect-194.jsonl").write_text("".join(json.dumps(row) + "\n" for row in fields))

    @staticmethod
    def dump(path, payload):
        path.write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def fake_stat(path, pid, start, parent):
        path.mkdir(parents=True, exist_ok=True)
        # The command may contain right parentheses. Read fields after the final one.
        (path / "stat").write_text(f"{pid} (a grid) command) S {parent} " + "0 " * 17 + str(start))

    def set_affinity(self, tid, mask):
        self.calls.append((tid, mask.copy()))
        self.masks[tid] = mask.copy()

    def prepare(self):
        return place.prepare(self.root, self.controller, proc=self.proc,
                             get_affinity=self.masks.__getitem__, set_affinity=self.set_affinity,
                             now=lambda: self.stamp)

    def reject(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.prepare()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / "placed").exists())

    def test_archived_c_group_pins_before_barrier(self):
        actual = []
        touch = Path.touch

        def verify_before_touch(path, **kwargs):
            self.assertTrue((path.parent / "placement.json").is_file())
            actual.append(path.name)
            touch(path, **kwargs)

        with patch.object(Path, "touch", verify_before_touch):
            self.prepare()
        self.assertEqual(actual, ["placed"])
        receipt = place.read(self.root / "placement.json")
        self.assertEqual(receipt["registration_sha256"], self.grid["registration_sha256"])
        self.assertEqual(receipt["controller_cpu"], list(range(8)))
        self.assertEqual(receipt["observer_cpu"], [7])
        expected = [(0, {7})]
        for slot, row in enumerate(receipt["members"]):
            self.assertGreaterEqual(len(row["grid_group"]), 2)
            for task in row["grid_group"]:
                self.assertEqual(task["after_cpu"], [slot + 2])
                expected.append((task["tid"], {slot + 2}))
        self.assertCountEqual(self.calls, expected)

    def test_rejects_leader_change_and_wrong_mask(self):
        self.grid["leader_slot"] = 0
        self.dump(self.root / "grid.json", self.grid)
        self.reject("expected leader 2")
        self.grid["leader_slot"] = 2
        self.dump(self.root / "grid.json", self.grid)
        self.masks[0] = {0, 1, 2}
        self.reject("CPU masks")

    def test_invalid_connect_generation_cannot_pin(self):
        path = self.root / "connect-194.jsonl"
        path.write_text(path.read_text().replace("75002", "75021"))
        self.reject("SDK connect sequence")

    def test_stale_witness_and_unrelated_process_cannot_pin(self):
        path = self.root / "traces/member-1/grid-drive-thread.json"
        obj = place.read(path)
        obj["Ok"]["start_ticks"] += 1
        self.dump(path, obj)
        self.reject("witness is stale")
        obj["Ok"]["start_ticks"] -= 1
        self.dump(path, obj)
        pid = self.grid["members"][2]["pid"]
        self.fake_stat(self.proc / str(pid), pid, 101, 42)
        self.reject("not a live child")

    def test_wrong_readback_leaves_no_barrier(self):
        self.set_affinity = lambda tid, mask: None
        with self.assertRaisesRegex(ValueError, "observer affinity failed"):
            self.prepare()
        self.assertFalse((self.root / "placed").exists())


if __name__ == "__main__":
    unittest.main()
