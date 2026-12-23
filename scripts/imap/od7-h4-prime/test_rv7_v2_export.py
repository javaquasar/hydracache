"""V2 controls. Historical input stays immutable. No cluster or real GETs."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import rv7_v2_export as v2

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "target/od7-pipeline-075/section-189/unpacked/04"


def edit(path, change):
    data = v2.read(path)
    change(data)
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")


def project(source: Path, *, pids=None):
    """Only for tests: the full historical 04 was interrupted, not a V3 run."""
    source.mkdir(parents=True, exist_ok=True)
    if not (ARCHIVE / "grid.json").is_file():
        raise unittest.SkipTest("local §189/04 historical projection unavailable")
    for pattern in ("grid.json", "build.txt", "listeners/ready-*.json", "results/ready-*.json",
                    "commands/[012].json", "index-[012].json", "results/[012]-[012].json",
                    "idle-before.json", "idle-after.json", "native-before.json", "native-after.json",
                    "i5-native/128-saturation.json", "i5-native/128-*/*.json"):
        for path in ARCHIVE.glob(pattern):
            dest = source / path.relative_to(ARCHIVE)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    # §189 did not capture dashboard indices. Supply explicit simulator values
    # only in this test projection, never infer them from the archived GETs.
    def synthetic_progress(snapshot):
        for status in snapshot["status"]:
            status.update(commit=10, applied=10, dashboard=dict(commit_index=10, applied_index=10))
    for label in ("idle-before", "idle-after", "native-before", "native-after"):
        edit(source / (label + ".json"), synthetic_progress)
    if pids is not None:
        for slot, pid in enumerate(pids):
            def bind(data):
                row = data["members"][slot]
                row["pid"] = row["s2_listener"]["pid"] = pid
            edit(source / "grid.json", bind)
            for name in (f"listeners/ready-{slot}", f"results/ready-{slot}",
                         *(f"results/{i}-{slot}" for i in range(3))):
                edit(source / (name + ".json"), lambda data: data.update(pid=pid))


def observation(source: Path):
    """Synthetic independent issue stream and preload times. Never real evidence."""
    grid = v2.read(source / "grid.json")
    phases = []
    for label in [f"saturation-{w}" for w in (1, 2, 4, 8, 16, 32)] + list(v2.v3.LOADS):
        path = source / f"i5-native/128-{label}/phase.json"
        if not path.exists():
            continue
        data = v2.read(path)["measurement"]
        start = data["clock"]["start_mono_ns"]
        phases.append(v2.Phase(label, start - 2, start - 1, tuple(range(10_000))))
        closed = start + max(row["released_ns"] for row in data["ledger"]["attempts"])
        drained = start + data["ledger"]["elapsed_ns"]
    return v2.Observation(grid["registration_id"], grid["registration_sha256"],
                          tuple(m["pid"] for m in grid["members"]), tuple(phases),
                          closed, drained, 0, 0, v2.RESERVE, v2.inventory(source))


def verify(source, exported, witness):
    return v2.verify(source, exported, run_id=witness.run_id,
                     registration_sha256=witness.registration_sha256,
                     member_pids=witness.member_pids, witness=witness)


class InventoryTests(unittest.TestCase):
    def test_shared_file_identity(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "raw"
            path.write_bytes(b"abc")
            same_volume = {(path.stat().st_dev, path.stat().st_ino)}
            with self.assertRaisesRegex(ValueError, "overlapping"):
                v2.inventory(d, seen=same_volume)

    def test_digest_and_relative_name(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "group").mkdir()
            (root / "group/raw").write_bytes(b"abc")
            self.assertEqual(v2.inventory(root),
                             (("group/raw", 3, v2.sha256(b"abc").hexdigest()),))

    def test_linked_copy_is_not_independent(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "original").write_bytes(b"abc")
            (root / "linked").hardlink_to(root / "original")
            with self.assertRaisesRegex(ValueError, "independent"):
                v2.inventory(root)

    def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError, "empty"):
                v2.inventory(d)

    def test_escaped_directory(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "source").mkdir()
            try:
                (root / "source/redirect").symlink_to(root, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
            with self.assertRaisesRegex(ValueError, "redirected"):
                v2.inventory(root / "source")


@unittest.skipUnless((ARCHIVE / "grid.json").exists(), "requires local §189/04 archive")
class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.source = Path(temp.name) / "source"
        cls.copy = Path(temp.name) / "copy"
        project(cls.source)
        cls.w = observation(cls.source)
        shutil.copytree(cls.source, cls.copy)

    def test_complete_replay(self):
        result = verify(self.source, self.copy, self.w)
        self.assertEqual((result["issued"], result["terminal"], result["active"]), (80000, 80000, 0))
        self.assertEqual(result["files"], 76)
        self.assertFalse(result["release_eligible"])
        self.assertNotIn("stop_authorized", result)

    def test_same_directory(self):
        with self.assertRaisesRegex(ValueError, "separate"):
            verify(self.source, self.source, self.w)

    def test_observer_gaps(self):
        for field, value in (("active", 1), ("active", False), ("foreign_issues", 1),
                             ("reserve_min_bytes", v2.RESERVE - 1), ("closed_ns", None),
                             ("closed_ns", 1), ("drained_ns", self.w.closed_ns),
                             ("phases", self.w.phases[1:]), ("manifest", self.w.manifest[:-1])):
            with self.subTest(field=field, value=str(value)[:20]), self.assertRaises(ValueError):
                verify(self.source, self.copy, replace(self.w, **{field: value}))

    def test_disagreeing_session(self):
        for field, value in (("run_id", "wrong"), ("registration_sha256", "0" * 64),
                             ("member_pids", self.w.member_pids[::-1])):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "grid identity"):
                verify(self.source, self.copy, replace(self.w, **{field: value}))

    def test_disagreeing_controller_stream(self):
        first = self.w.phases[0]
        for phase in (replace(first, preload_start_ns=1),
                      replace(first, preload_end_ns=self.w.closed_ns),
                      replace(first, issued=first.issued[1:]),
                      replace(first, issued=(1,) + first.issued[1:])):
            with self.subTest(first=phase.issued[0]), self.assertRaises(ValueError):
                verify(self.source, self.copy, replace(self.w, phases=(phase,) + self.w.phases[1:]))

    def test_incomplete_or_corrupt_copy(self):
        path = self.copy / "build.txt"
        before = path.read_bytes()
        self.addCleanup(path.write_bytes, before)
        for data in (None, before[:-1], bytes([before[0] ^ 1]) + before[1:]):
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
            with self.subTest(missing=data is None), self.assertRaisesRegex(ValueError, "export differs"):
                verify(self.source, self.copy, self.w)

    def test_extra_receipt_in_both(self):
        for root in (self.source, self.copy):
            extra = root / "commands/3.json"
            extra.write_bytes(b"{}")
            self.addCleanup(extra.unlink)
        with self.assertRaisesRegex(ValueError, "required files"):
            verify(self.source, self.copy, replace(self.w, manifest=v2.inventory(self.source)))

    def test_missing_snapshot_in_both(self):
        for root in (self.source, self.copy):
            path = root / "idle-after.json"
            self.addCleanup(path.write_bytes, path.read_bytes())
            path.unlink()
        with self.assertRaisesRegex(ValueError, "required files"):
            verify(self.source, self.copy, replace(self.w, manifest=v2.inventory(self.source)))

    def corrupt_both(self, name, mutate):
        for root in (self.source, self.copy):
            path = root / name
            self.addCleanup(path.write_bytes, path.read_bytes())
            edit(path, mutate)
        return replace(self.w, manifest=v2.inventory(self.source))

    def test_idle_overlap(self):
        w = self.corrupt_both("idle-after.json", lambda d: d["status"][0].update(at_ns=1))
        with self.assertRaisesRegex(ValueError, "overlapping idle"):
            verify(self.source, self.copy, w)

    def test_duplicate_status(self):
        w = self.corrupt_both("idle-before.json", lambda d: d.update(status=[d["status"][0]] * 3))
        with self.assertRaisesRegex(ValueError, "duplicated"):
            verify(self.source, self.copy, w)

    def test_regressed_dashboard(self):
        def regress(data):
            data["status"][1].update(commit=9, applied=9, dashboard=dict(commit_index=9, applied_index=9))
        w = self.corrupt_both("native-after.json", regress)
        with self.assertRaisesRegex(ValueError, "regressed consensus"):
            verify(self.source, self.copy, w)

    def test_readiness(self):
        w = self.corrupt_both("native-after.json", lambda d: d["status"][2]["imap"].update(ready=False))
        with self.assertRaisesRegex(ValueError, "readiness"):
            verify(self.source, self.copy, w)

    def test_present_but_unregistered_voters(self):
        def substitute(snapshot):
            for row in snapshot["status"]:
                row["voters"] = [1, 2, 3]
        for name in ("idle-before", "idle-after", "native-before", "native-after"):
            w = self.corrupt_both(name + ".json", substitute)
        with self.assertRaisesRegex(ValueError, "voter set"):
            verify(self.source, self.copy, w)

    def test_wrong_bytes(self):
        w = self.corrupt_both("i5-native/128-saturation-1/phase.json", lambda d:
                              d["measurement"]["ledger"]["attempts"][1].update(observed_value_sha256="0"*64))
        with self.assertRaisesRegex(ValueError, "unexpected GET value"):
            verify(self.source, self.copy, w)

    def test_duplicate_terminal(self):
        def duplicate(d):
            reaps = d["measurement"]["dispatch"]["reaps"]
            reaps[-1]["id"] = reaps[0]["id"]
        w = self.corrupt_both("i5-native/128-saturation-1/phase.json", duplicate)
        with self.assertRaisesRegex(ValueError, "reap"):
            verify(self.source, self.copy, w)

    def test_preload(self):
        w = self.corrupt_both("i5-native/128-saturation-1/preload.json", lambda d: d["confirmed"].pop())
        with self.assertRaisesRegex(ValueError, "preload"):
            verify(self.source, self.copy, w)


if __name__ == "__main__":
    unittest.main()
