"""Model procfs without starting processes or changing host scheduler settings."""
from hashlib import sha256
from itertools import count
from pathlib import PurePosixPath
import unittest

from snapshot197 import SnapshotError, snapshot


ROOT = PurePosixPath("/proc")
BOOT = b"79c7ab12-c68c-4c94-b2ba-ae23033382f3\n"
BOOT_FILE = "sys/kernel/random/boot_id"
SCHEDSTATS = "sys/kernel/sched_schedstats"


class ProcPath:
    def __init__(self, path, proc):
        self.path = path
        self.proc = proc

    def __truediv__(self, key):
        return ProcPath(self.path / key, self.proc)

    @property
    def name(self):
        return self.path.name

    def key(self):
        return str(self.path.relative_to(ROOT))

    def get(self, entries):
        source = entries.get(self.key())
        if source is None:
            raise FileNotFoundError(self.key())
        return source.pop(0) if isinstance(source, list) else source

    def read_bytes(self):
        return self.get(self.proc.files)

    def read_text(self, encoding, errors="strict"):
        return self.read_bytes().decode(encoding, errors)

    def iterdir(self):
        return (self / str(tid) for tid in self.get(self.proc.rosters))


class ProcModel:
    def __init__(self):
        self.path = ProcPath(ROOT, self)
        self.files = {BOOT_FILE: BOOT, SCHEDSTATS: b"0\n"}
        self.rosters = {}
        self.ticks = count(100)

    @staticmethod
    def stat(tid, start, *, user=33, system=4, name="worker) (x\nthread", state="S"):
        fields = ["0"] * 50
        fields[0] = state
        fields[11] = str(user)
        fields[12] = str(system)
        fields[19] = str(start)
        return f"{tid} ({name}) {' '.join(fields)}\n".encode()

    def process(self, pid, *tids):
        root = f"{pid}/task"
        self.rosters[root] = (pid, *tids)
        self.files[f"{pid}/stat"] = self.stat(pid, pid * 10)
        for tid in (pid, *tids):
            folder = f"{root}/{tid}"
            self.files[folder + "/stat"] = self.stat(tid, tid * 10)
            self.files[folder + "/status"] = (
                f"Name:\tworker\nTgid:\t{pid}\nPid:\t{tid}\n"
                "voluntary_ctxt_switches:\t94\nnonvoluntary_ctxt_switches:\t64\n"
                "Cpus_allowed_list:\t0-2,5,7-8\n"
            ).encode()
            self.files[folder + "/schedstat"] = b"150000 0 11\n"

    def read(self, processes=None, *, namespace="time:[1900]"):
        reader = namespace if callable(namespace) else lambda _: namespace
        return snapshot({"self": 17} if processes is None else processes,
                        proc_root=self.path, clock=lambda: next(self.ticks),
                        ticks_per_second=100, namespace_reader=reader)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.proc = ProcModel()
        self.proc.process(17, 26)

    def test_snapshot_schema_preserves_zero_and_expected_units(self):
        self.proc.process(80)
        data = self.proc.read({"client": 17, "member-0": 80})
        self.assertEqual(data["boot_sha256"], sha256(BOOT).hexdigest())
        self.assertEqual(data["time_namespace"], "time:[1900]")
        self.assertEqual(data["clock"], "CLOCK_MONOTONIC")
        self.assertEqual(data["ticks_per_second"], 100)
        self.assertEqual(data["sched_schedstats"], 0)
        proc = data["processes"]["client"]
        self.assertEqual((proc["pid"], proc["start_ticks"]), (17, 170))
        task = proc["tasks"][1]
        self.assertEqual((task["tid"], task["start_ticks"]), (26, 260))
        self.assertEqual(task["name"], "worker) (x\nthread")
        self.assertEqual(task["allowed_cpus"], [0, 1, 2, 5, 7, 8])
        self.assertEqual((task["cpu_ns"], task["runqueue_wait_ns"], task["timeslices"]), (150000, 0, 11))
        self.assertEqual((task["user_ticks"], task["system_ticks"]), (33, 4))
        self.assertEqual((task["voluntary_ctxt_switches"], task["nonvoluntary_ctxt_switches"]), (94, 64))
        bounds = [data["started_ns"], proc["started_ns"], task["started_ns"], task["finished_ns"],
                  proc["finished_ns"], data["finished_ns"]]
        self.assertEqual(bounds, sorted(set(bounds)))

    def test_missing_optional_counters_stay_missing(self):
        del self.proc.files[SCHEDSTATS]
        del self.proc.files["17/task/26/schedstat"]
        key = "17/task/26/status"
        self.proc.files[key] = self.proc.files[key].replace(b"voluntary_ctxt_switches:\t94\n", b"")
        data = self.proc.read()
        task = data["processes"]["self"]["tasks"][1]
        self.assertIsNone(data["sched_schedstats"])
        for field in ("cpu_ns", "runqueue_wait_ns", "timeslices", "voluntary_ctxt_switches"):
            self.assertIsNone(task[field])
        self.assertEqual(task["nonvoluntary_ctxt_switches"], 64)

    def test_tid_reuse_rejected_between_reads(self):
        key = "17/task/26/stat"
        self.proc.files[key] = [self.proc.files[key], self.proc.stat(26, 264)]
        with self.assertRaisesRegex(SnapshotError, "task identity changed"):
            self.proc.read()

    def test_pid_reuse_rejected_even_with_same_roster(self):
        self.proc.files["17/stat"] = [self.proc.files["17/stat"], self.proc.stat(17, 174)]
        with self.assertRaisesRegex(SnapshotError, "process identity changed"):
            self.proc.read()

    def test_roster_change_and_missing_task_block_snapshot(self):
        self.proc.rosters["17/task"] = [(17, 26), (17, 26, 30)]
        with self.assertRaisesRegex(SnapshotError, "task roster changed"):
            self.proc.read()
        self.proc.rosters["17/task"] = (17, 26)
        del self.proc.files["17/task/26/status"]
        with self.assertRaisesRegex(SnapshotError, "entry disappeared"):
            self.proc.read()

    def test_status_identity_and_cpu_mask(self):
        key = "17/task/26/status"
        status = self.proc.files[key]
        self.proc.files[key] = status.replace(b"Pid:\t26", b"Pid:\t18")
        with self.assertRaisesRegex(SnapshotError, "status identity"):
            self.proc.read()
        self.proc.files[key] = status.replace(b"0-2,5,7-8", b"0-2,2")
        with self.assertRaisesRegex(SnapshotError, "overlapping CPU range"):
            self.proc.read()

    def test_bad_schedstat_and_cpu_tick_regression(self):
        key = "17/task/26/schedstat"
        self.proc.files[key] = b"150000 0\n"
        with self.assertRaisesRegex(SnapshotError, "three schedstat"):
            self.proc.read()
        self.proc.files[key] = b"150000 0 11\n"
        key = "17/task/26/stat"
        self.proc.files[key] = [self.proc.files[key], self.proc.stat(26, 260, user=32)]
        with self.assertRaisesRegex(SnapshotError, "CPU ticks regressed"):
            self.proc.read()

    def test_boot_clock_and_scheduler_configuration(self):
        self.proc.files[BOOT_FILE] = [BOOT, b"a51ff09d-c48d-4c1b-85eb-299fd3cee3f9\n"]
        with self.assertRaisesRegex(SnapshotError, "boot, clock namespace or scheduler"):
            self.proc.read()
        self.proc.files[BOOT_FILE] = BOOT
        self.proc.files[SCHEDSTATS] = [b"0\n", b"1\n"]
        with self.assertRaisesRegex(SnapshotError, "boot, clock namespace or scheduler"):
            self.proc.read()
        self.proc.files[SCHEDSTATS] = b"0\n"
        names = iter(("time:[1900]", "time:[1901]"))
        with self.assertRaisesRegex(SnapshotError, "boot, clock namespace or scheduler"):
            self.proc.read(namespace=lambda _: next(names))

    def test_reject_duplicate_processes(self):
        with self.assertRaisesRegex(SnapshotError, "distinct positive PIDs"):
            self.proc.read({"client": 17, "member-0": 17})


if __name__ == "__main__":
    unittest.main()
