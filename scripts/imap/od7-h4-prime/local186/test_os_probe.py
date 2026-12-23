"""Portable replay checks using an explicitly synthetic /proc and statvfs fixture."""

import json
from pathlib import Path
import tempfile
import unittest

import os_probe as probe


ATTEMPT = "synthetic-attempt"
POSITION = "synthetic-position"
SPECIFICATION = "a" * 64


def fixture_point(claim, point, index):
    ppid = 20
    clock = 20_000_000_000 + index * 10_000_000
    ns = dict(link="net:[25]", inode=25)
    sample = dict(device=3, inode=6, fsid=1, frsize=1, blocks=probe.FLOOR * 2,
                  bfree=probe.FLOOR + 100, bavail=probe.FLOOR)
    processes = {}
    for pid, role in enumerate(probe.ROLES, start=30):
        stat = f"{pid} (local worker) S {ppid}" + " 0" * 9 + f" {index} 0" + " 0" * 6 + " 1900"
        status = (f"Pid:\t{pid}\nTgid:\t{pid}\nPPid:\t{ppid}\nVmRSS:\t50 kB\n"
                  "Cpus_allowed:\t000000ff\nCpus_allowed_list:\t0-7\n")
        ready = dict(pid=pid, tid=pid, clk_tck=100, affinity=list(range(8)), ready_ns=19_900_000_000)
        processes[role] = dict(pid=pid, ready=ready, exit_code=None, netns=ns,
                               tasks={str(pid): dict(stat=stat, status=status, affinity=list(range(8)))})
    return dict(binding=claim, point=point, monotonic_ns=clock, boottime_ns=clock,
                collector_pid=ppid, clk_tck=100, online="0-7\n", collector_netns=ns,
                meminfo="MemTotal: 1024 kB\nMemAvailable: 1000 kB\n",
                network_dev="Inter-| Receive | Transmit\n face | bytes | bytes\n lo:" + " 0" * 16,
                loopback=dict(ifindex="1\n", flags="0x9\n", operstate="unknown\n"),
                processes=processes, volumes=dict(evidence=sample, persistent=dict(sample, inode=7),
                                                 temporary=dict(sample, device=4, inode=8, fsid=2)))


class OfflineReplay(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.folder = Path(storage.name)
        (self.folder / "raw").mkdir()
        self.claim = probe.binding(ATTEMPT, POSITION, SPECIFICATION)
        probe.write(self.folder / "claim.json", self.claim)
        for index, point in enumerate(probe.POINTS):
            probe.write(self.folder / f"raw/{point}.json", fixture_point(self.claim, point, index))
        probe.write(self.folder / "raw/lifecycle.json",
                    dict(binding=self.claim, finished_ns=21_000_000_000, exits=dict.fromkeys(probe.ROLES, 0)))
        raw = probe.read_raw(self.folder)
        inventory_hash = self.reseal_inventory()
        probe.write(self.folder / "report.json", probe.reconstruct(raw, self.claim, inventory_hash))

    def reseal_inventory(self):
        raw = probe.read_raw(self.folder)
        inventory = {name: dict(bytes=len(data), sha256=probe.digest(data)) for name, data in raw.items()}
        encoded = probe.encoded(inventory)
        (self.folder / "inventory.json").write_bytes(encoded)
        return probe.digest(encoded)

    def mutate_checkpoint(self, point, change):
        path = self.folder / f"raw/{point}.json"
        current = json.loads(path.read_bytes())
        change(current)
        path.write_bytes(probe.encoded(current))

    def replay(self):
        return probe.verify(self.folder, ATTEMPT, POSITION, SPECIFICATION)

    def test_reads_all_points_and_bounds_shared_device(self):
        report = self.replay()
        self.assertEqual(report["scope"], "local_os")
        self.assertEqual(report["issued_gets"], 0)
        self.assertIs(report["execution_authorized"], False)
        self.assertEqual(set(report["missing"]), set(probe.MISSING_STAND))
        self.assertEqual(set(report["checkpoints"]), set(probe.POINTS))
        prewarm = report["checkpoints"]["prewarm"]
        self.assertEqual(set(prewarm["processes"]), set(probe.ROLES))
        self.assertEqual(len(prewarm["volumes"]), 2)
        shared = prewarm["volumes"][0]
        self.assertEqual(set(shared["roles"]), {"evidence", "persistent"})
        self.assertEqual(shared["headroom_bytes"], 0)

    def test_missing_checkpoint_refuses_replay(self):
        (self.folder / "raw/prewarm.json").unlink()
        with self.assertRaisesRegex(ValueError, "raw file set"):
            self.replay()

    def test_late_file_refuses_replay(self):
        (self.folder / "raw/late.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "raw file set"):
            self.replay()

    def test_raw_substitution_refuses_replay(self):
        self.mutate_checkpoint("between", lambda point: point.update(online="0-6\n"))
        with self.assertRaisesRegex(ValueError, "inventory mismatch"):
            self.replay()

    def test_resealed_thread_substitution_still_refuses_replay(self):
        def substitute(point):
            child = point["processes"]["local_peer_1"]
            thread = child["tasks"][str(child["pid"])]
            thread["affinity"] = [0]
        self.mutate_checkpoint("between", substitute)
        self.reseal_inventory()
        with self.assertRaisesRegex(ValueError, "thread CPU mask mismatch"):
            self.replay()

    def test_other_attempt_refuses_replay(self):
        with self.assertRaisesRegex(ValueError, "claim mismatch"):
            probe.verify(self.folder, "other-attempt", POSITION, SPECIFICATION)

    def test_wrong_report_refuses_replay(self):
        path = self.folder / "report.json"
        result = json.loads(path.read_bytes())
        result["execution_authorized"] = True
        path.write_bytes(probe.encoded(result))
        with self.assertRaisesRegex(ValueError, "report mismatch"):
            self.replay()

    def test_missing_local_memory_stays_missing(self):
        self.mutate_checkpoint("prewarm", lambda point: point.update(meminfo=None))
        inventory_hash = self.reseal_inventory()
        raw = probe.read_raw(self.folder)
        report = probe.reconstruct(raw, self.claim, inventory_hash)
        self.assertIn("prewarm.memory", report["missing"])
        self.assertIsNone(report["checkpoints"]["prewarm"]["memory"])

    def test_one_byte_short_shared_device_uses_lowest_observation(self):
        def exhaust(point):
            point["volumes"]["persistent"]["bavail"] = probe.FLOOR - 1
        self.mutate_checkpoint("first_id", exhaust)
        inventory_hash = self.reseal_inventory()
        raw = probe.read_raw(self.folder)
        report = probe.reconstruct(raw, self.claim, inventory_hash)
        self.assertIn("first_id.volume_floor.evidence+persistent", report["missing"])
        self.assertEqual(report["checkpoints"]["first_id"]["volumes"][0]["headroom_bytes"], -1)

    def test_changed_start_time_is_reported_at_recheck(self):
        def substitute(point):
            thread = point["processes"]["local_peer_1"]["tasks"]["30"]
            thread["stat"] = thread["stat"].replace("1900", "1901")
        self.mutate_checkpoint("recheck", substitute)
        inventory_hash = self.reseal_inventory()
        raw = probe.read_raw(self.folder)
        report = probe.reconstruct(raw, self.claim, inventory_hash)
        self.assertIn("recheck.local_peer_1.threads_changed", report["missing"])


if __name__ == "__main__":
    unittest.main()
